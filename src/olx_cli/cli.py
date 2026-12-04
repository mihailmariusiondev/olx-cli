"""Command line and schema v2 output."""
import argparse
import csv
import re
from datetime import datetime, timedelta, timezone
import json
import math
import os
import sqlite3
import sys
from importlib.metadata import version

from protego import Protego

from . import history, listings, selftest
from .client import Client, Failure, ORIGIN, PRODUCT, ROBOTS, Settings, json_read, upstream, usage
from .schema import resource, validate

EXIT_CODES = {
    0: "ok, empty or not found", 1: "local failure", 2: "usage",
    3: "session required", 4: "upstream unavailable or shape changed",
    5: "blocked or disallowed by robots.txt",
}


EXPORT_COMMANDS = ("search", "snapshot", "detail", "diff", "history")
FORMAT_HELP = "export rows directly as CSV or JSON Lines; omit --json when exporting"


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        if message.startswith("unrecognized arguments") or "invalid choice:" in message or "invalid int value:" in message:
            message = "Unrecognized argument or command. Check --help for exact spelling."
        raise usage(message)


def nonnegative(text):
    try:
        result = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a nonnegative number") from None
    if not math.isfinite(result) or result < 0:
        raise argparse.ArgumentTypeError("expected a finite nonnegative number")
    return result


def positive(text):
    try:
        result = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if result < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return result


def since(text):
    """YYYY-MM-DD or Nd -> UTC ISO start, compared as a string with each row's created_utc."""
    try:
        if re.fullmatch(r"\d{1,4}d", text):
            start = datetime.now(timezone.utc) - timedelta(days=int(text[:-1]))
        else:
            start = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD or a number of days such as 7d") from None
    return start.isoformat()


def parser():
    p = Parser(prog="olx", description="Read public OLX.ro real estate pages.")
    p.add_argument("--json", action="store_true", help="emit one JSON envelope; omit --json when exporting CSV or JSON Lines")
    p.add_argument("--format", choices=("jsonl", "csv"), help=FORMAT_HELP +
                   " (search, detail, snapshot, diff or history only; defaults to the JSON envelope)")
    sub = p.add_subparsers(dest="command", required=True)
    descriptions = {
        "search": "find OLX listings; use --surface-min and --surface-max for area in square metres",
        "detail": "read a public listing by URL",
        "snapshot": "record a complete search in the local SQLite database",
        "diff": "compare a local snapshot with the previous one for the same search",
        "history": "show all local price observations for one numeric listing ID",
        "raw": "GET the original body of an allowed OLX real estate page",
        "doctor": "inspect local configuration, robots.txt and HTTP state",
        "drift": "check packaged page shapes and optionally verify against OLX",
        "selftest": "exercise read commands on fixtures or on public OLX pages",
    }
    for name, desc in descriptions.items():
        cmd = sub.add_parser(name, description=desc, help=desc)
        cmd.add_argument("--json", action="store_true", help="emit one JSON envelope; omit --json when exporting CSV or JSON Lines",
                         default=argparse.SUPPRESS)
        if name in ("search", "snapshot", "detail", "raw"):
            cmd.add_argument("--fresh", action="store_true", help="fetch fresh page bodies")
        if name in ("search", "snapshot", "detail", "raw", "drift"):
            cmd.add_argument("--soft-drift", action="store_true", help="compatibility flag; optional drift warns by default")
        if name in ("search", "snapshot", "detail", "raw", "doctor", "drift"):
            cmd.add_argument("--max-age", type=int, metavar="SECONDS", help="override cache max age")
        if name in EXPORT_COMMANDS:
            cmd.add_argument("--format", choices=("jsonl", "csv"), default=argparse.SUPPRESS, help=FORMAT_HELP)
        if name in ("search", "snapshot"):
            cmd.add_argument("--deal", choices=("sale", "rent"), default="sale")
            cmd.add_argument("--property", choices=("apartment", "house", "land"), default="apartment")
            cmd.add_argument("--county", help="OLX county name or slug (județ), for example Cluj or Brasov")
            cmd.add_argument("--city", help="city name or OLX slug_ID, for example Cluj-Napoca; a name several towns share needs --county too")
            for field, unit in (("price", "selected currency"), ("surface", "m²")):
                for bound, label in (("min", "lower"), ("max", "upper")):
                    cmd.add_argument(f"--{field}-{bound}", type=nonnegative,
                                     help=f"inclusive {label} {field} bound in {unit}; omit when unspecified")
            cmd.add_argument("--currency", type=str.upper, choices=("EUR", "RON"))
            cmd.add_argument("--rooms", type=positive, help="number of rooms (4 includes OLX's 4+ category)")
            cmd.add_argument("--floor", help="floor number or OLX label, for example parter")
            cmd.add_argument("--seller", choices=("private", "agency"))
        if name == "search":
            group = cmd.add_mutually_exclusive_group()
            group.add_argument("--limit", type=positive, default=40, help="maximum matched rows (default 40)")
            group.add_argument("--all", action="store_true", help="make extra requests to walk every page; use only when every result is requested")
            cmd.add_argument("--cursor", help="resume a prior bounded search with the same filters")
            cmd.add_argument("--details", action="store_true", help="fetch details sequentially for each result")
            cmd.add_argument("--sort", choices=tuple(listings.SORTS), help="OLX's own order: price-asc, price-desc or newest (default: OLX relevance)")
            cmd.add_argument("--posted-since", type=since, metavar="DATE|Nd",
                             help="only listings first published on or after DATE (YYYY-MM-DD) or in the last N days (e.g. 7d)")
        if name in ("detail", "raw"):
            cmd.add_argument("url", help="same-origin public HTTPS URL or /path for raw")
        if name == "diff":
            cmd.add_argument("--snapshot-id", type=positive, help="choose a local snapshot number to compare with its predecessor (example: olx diff --snapshot-id 123)")
        if name == "history":
            cmd.add_argument("listing_id", type=positive)
        if name in ("doctor", "drift", "selftest"):
            live_help = {"doctor": "fetch robots.txt once", "drift": "fetch a live listing page and one listing detail",
                         "selftest": "test public OLX reads with at least ten seconds between requests"}
            cmd.add_argument("--live", action="store_true", help=live_help[name])
    return p


def doctor(client, live):
    settings = client.settings
    if live:
        rules, stamp = client.robots(live=True)
    else:
        cached = client.cached(ROBOTS)
        rules = Protego.parse(cached["body"] if cached["status"] == 200 else "") if cached else None
        stamp = cached["retrieved_utc"] if cached else None
    return {
        "version": version("olx-cli"), "python": sys.version.split()[0],
        "auth_source": "none", "secret_names": [],
        "config": {"path": str(settings.config), "exists": settings.config.is_file(),
                   "keys": ["OLX_MAX_AGE"], "env_names_present": [
                       key for key in ("OLX_MAX_AGE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
                                       "XDG_DATA_HOME", "OLX_MIN_INTERVAL") if key in os.environ]},
        "cache": str(settings.cache), "cache_max_age_seconds": settings.max_age,
        "state": str(settings.state), "history": str(settings.data / "history.sqlite3"),
        "http_state": json_read(client.clock),
        "robots": {"source_url": ROBOTS, "retrieved_utc": stamp,
                   "status": "observed" if rules is not None else "not_cached",
                   "listings_allowed": rules.can_fetch(ORIGIN + "/imobiliare/", PRODUCT) if rules else None,
                   "api_allowed": rules.can_fetch(ORIGIN + "/api/v1/offers/", PRODUCT) if rules else None},
        "exit_codes": EXIT_CODES,
    }


def drift(client, live):
    fixtures = resource("fixtures.json")
    builds = set()
    for kind, fixture in fixtures.items():
        validate(fixture, kind, client.command, client.warnings)
    if live:
        example = ORIGIN + "/imobiliare/apartamente-garsoniere-de-vanzare/sibiu/"
        page = client.get(example)
        if page is None:
            raise upstream("drift_missing", "OLX did not return the reference search page.")
        state, build = listings.decode(page, "search", client)
        if build:
            builds.add(build)
        listing = state["listing"]["listing"]
        first = next((a["url"] for a in listing["ads"] if a["url"].startswith(ORIGIN + "/d/oferta/")), None)
        if first is None or (page := client.get(first)) is None:
            raise upstream("drift_missing", "OLX returned no usable detail for the drift probe.")
        _, build = listings.decode(page, "detail", client)
        if build:
            builds.add(build)
    inventory = resource("endpoints.json")
    return {"mode": "live" if live else "offline", "checks": sorted(fixtures),
            "web_builds": sorted(builds), "fixture_build": inventory["web_build"],
            "coverage": {access: sum(r["access"] == access for r in inventory["endpoints"])
                         for access in ("implemented", "robots_disallowed", "evidence_only")}}


def execute(args, client, progress):
    path = client.settings.data / "history.sqlite3"
    if args.command == "selftest":
        return "ok", selftest.run(client.settings, args.live, execute, parser())
    if args.command == "doctor":
        return "ok", doctor(client, args.live)
    if args.command == "drift":
        return "ok", drift(client, args.live)
    if args.command in ("search", "snapshot"):
        query = listings.Search.from_args(args)
        snapshot = args.command == "snapshot"
        data = listings.search(client, query, None if snapshot or args.all else args.limit,
                               None if snapshot else args.cursor, not snapshot and args.details, progress,
                               None if snapshot else args.sort, None if snapshot else args.posted_since)
        if snapshot:
            if progress["pages"] == 0:
                raise upstream("snapshot_missing", "OLX returned no verifiable search page.")
            if data["site_capped"]:
                raise upstream("snapshot_capped", "OLX truncated the search. Use a narrower location.")
            data.update(history.save(path, query, data["items"]))
        return "ok" if data["items"] else "empty", data
    if args.command == "detail":
        row, build = listings.detail(client, args.url)
        progress["details"] = int(row is not None)
        progress["results"] = int(row is not None)
        return ("ok" if row else "not_found"), {"items": [row] if row else [], "web_build": build}
    if args.command == "diff":
        data = history.diff(path, args.snapshot_id)
        if data is None:
            return "not_found", {"items": []}
        if data["previous_snapshot_id"] is None:
            return "no_baseline", data
        return ("ok" if data["items"] else "empty"), data
    if args.command == "history":
        items = history.history(path, args.listing_id)
        return ("ok" if items else "not_found"), {"items": items}
    page = client.get(ORIGIN + args.url if args.url.startswith("/") else args.url)
    if page:
        url = page.source_url
        if url.startswith(ORIGIN + "/d/oferta/"):
            listings.decode(page, "detail", client)
        elif any(url.startswith(f"{ORIGIN}/imobiliare/{category}/") for category in listings.CATEGORIES.values()):
            listings.decode(page, "search", client)
    return ("ok" if page else "not_found"), (vars(page) if page else None)


def export(rows, fmt, stream):
    if fmt == "jsonl":
        for row in rows:
            print(json.dumps(row, ensure_ascii=False), file=stream)
    elif rows:
        columns = list(dict.fromkeys(key for row in rows for key in row))
        out = csv.DictWriter(stream, fieldnames=columns)
        out.writeheader()
        for row in rows:
            out.writerow({key: json.dumps(value, ensure_ascii=False)
                          if isinstance(value, (dict, list)) else value for key, value in row.items()})


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in argv[:argv.index("--")] if "--" in argv else "--json" in argv
    progress = {"results": 0, "pages": 0, "details": 0}
    client = None
    args = None
    error = None
    try:
        args = parser().parse_args(argv)
        if args.format and args.command not in EXPORT_COMMANDS:
            raise usage("This command does not export rows.")
        if args.json and getattr(args, "format", None):
            raise usage("Choose either --json or --format.")
        client = Client(Settings.load(getattr(args, "max_age", None)),
                        getattr(args, "fresh", False) or args.command == "snapshot"
                        or (args.command == "drift" and args.live),
                        args.command, nonnegative(os.environ.get("OLX_MIN_INTERVAL", "0")))
        outcome, data = execute(args, client, progress)
    except argparse.ArgumentTypeError as exc:
        error = usage(f"OLX_MIN_INTERVAL: {exc}.")
    except Failure as exc:
        error = exc
    except (OSError, sqlite3.Error) as exc:
        error = Failure(1, "local_error", f"Local state error ({type(exc).__name__}).",
                        "Check filesystem permissions and available disk space.")
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        error = upstream("shape_changed", "OLX or local state contains an unexpected value.")
    if client:
        progress.update(requests=client.requests, cache_hits=client.cache_hits)
    if error:
        result = {"schema_version": 2, "ok": False, "outcome": "usage" if error.code == "usage" else "error", "exit_code": error.exit_code,
                  "data": {"metrics": progress} if client else None, "error": {
                      "code": error.code, "message": str(error), "retryable": error.retryable,
                      "write_happened": False, "next_step": error.next_step}}
        print(json.dumps(result, ensure_ascii=False) if json_mode else f"{error.code}: {error}",
              file=sys.stdout if json_mode else sys.stderr)
        return error.exit_code
    warnings = list(dict.fromkeys(client.warnings))
    if args.command == "selftest":
        failed = any(row["status"] == "fail" for row in data["checks"])
        status = 4 if failed else 0
        if json_mode:
            print(json.dumps({"schema_version": 2, "ok": not failed, "outcome": "error" if failed else "ok",
                              "exit_code": status, "data": data, "error": {
                                  "code": "selftest_failed", "message": "One or more read checks failed.",
                                  "retryable": False, "write_happened": False,
                                  "next_step": "See each failed check for its reason."} if failed else None}))
        else:
            print(f'{"Command":<12} {"Status":<6} Reason')
            for row in data["checks"]:
                print(f'{row["command"]:<12} {row["status"]:<6} {row["reason"]}')
        return status
    fmt = getattr(args, "format", None)
    if fmt:
        export(data["items"], fmt, sys.stdout)
        if args.command in ("search", "snapshot", "detail"):
            summary = {"metrics": progress, "next_cursor": data.get("next_cursor"),
                       "site_capped": data.get("site_capped"), "outcome": outcome}
            if warnings:
                summary["warnings"] = warnings
            print(json.dumps(summary), file=sys.stderr)
    elif args.command == "raw" and not json_mode and data:
        for warning in warnings:
            print(f"drift warning: {warning}", file=sys.stderr)
        print(data["body"], end="")
    else:
        if warnings and isinstance(data, dict):
            data["warnings"] = warnings
        if isinstance(data, dict) and args.command in ("search", "snapshot", "detail", "doctor", "drift"):
            data["metrics"] = progress
        print(json.dumps({"schema_version": 2, "ok": True, "outcome": outcome,
                          "exit_code": 0, "data": data, "error": None}, ensure_ascii=False,
                         indent=None if json_mode else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
