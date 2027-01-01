"""Command line and schema v2 output."""
import argparse
import csv
import difflib
import json
import math
import os
import signal
import sqlite3
import sys
import traceback
from importlib.metadata import version

from cli_session.cli import hint
from protego import Protego

from . import account, history, listings, selftest
from .client import ORIGIN, PRODUCT, ROBOTS, Client, Failure, Settings, json_read, upstream, usage
from .schema import resource, validate

EXIT_CODES = {
    0: "ok, empty or not found", 1: "local failure", 2: "usage",
    3: "session required", 4: "upstream unavailable or shape changed",
    5: "blocked or disallowed by robots.txt", 6: "write sent, outcome unconfirmed",
}


PAGE_ROWS = 40  # assumed rows per search page, only for the --dry-run estimate
EXPORT_COMMANDS = ("search", "snapshot", "detail", "diff", "history", "seller")
LISTS = ("search", "snapshot", "diff", "history", "seller", "chats", "my-ads", "saved-searches", "favorites", "payments", "invoices", "orders", "notifications", "ratings")
FORMAT_HELP = "export rows directly as CSV or JSON Lines; omit --json when exporting"


ARGV = []  # the arguments being parsed: a usage error's hint quotes them with the typo fixed


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        failure = usage(message)
        failure.next_step = hint(parser(), ARGV, message)
        raise failure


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


def nonnegative_int(text):
    if not text.isdigit():
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return int(text)


def order(text):
    try:
        return [int(part) for part in text.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("expected positions such as 2,1,3") from None


KINDS = {"apartments": "apartment", "houses": "house", "lands": "land"}  # the plural spellings of the sibling CLIs


def kind(text):
    return KINDS.get(text, text)


def setting(text):
    key, _, value = text.partition("=")
    if not key or value not in ("0", "1"):
        raise argparse.ArgumentTypeError("expected KEY=0 or KEY=1")
    return key, value


def fields(text):
    return [f for f in text.split(",") if f]


def since(text):
    """YYYY-MM-DD or Nd, kept as typed: the cursor's fingerprint is made of it, and an instant would change on every run."""
    try:
        listings.since_utc(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD or a number of days such as 7d") from None
    return text


HELP_NOTES = r"""Using it:
- `--json doctor` first. Public reads need no credentials. A town name several places share needs --county; use the listing url of a search for `detail`.
- A truncated answer carries next_cursor: pass it to --cursor. --dry-run prints the estimate. --details only when those fields are needed. `selftest` is offline, --live checks the site. `snapshot` records in local SQLite and only sends GETs; `diff` and `history` are offline.
- Own account: the session is copied from the user's Chrome profile files (OLX_CHROME_PROFILE, or auth-login) and renewed over HTTP; auth-status says whether it holds. Exit 3: log in again.
- Account reads take --limit / --offset; docs/COVERAGE.md maps every site page. `seller SLUG` reads a seller's public page.
- Search: `--json search --county Cluj --deal rent --kind apartments --price-max 500 --limit 5` (the flags of the storia, publi24 and imobiliare CLIs; --transaction, --property, --estate, --category, --max-price, --amount, --all-pages are aliases; --fields id,price trims rows).
- Read ok, outcome, exit_code and next_step, not the message text. A wrong flag exits 2 with the corrected command.
- In a pipe use `set -o pipefail`; never `| head -c` the JSON: use jq or --limit."""


def parser():
    p = Parser(prog="olx", description="Read public OLX.ro real estate pages.", formatter_class=argparse.RawDescriptionHelpFormatter,
               epilog="Exit codes: " + "; ".join(f"{k} {v}" for k, v in EXIT_CODES.items()) + ". "
               "Writes (reply, mark-read, ad-action, edit-ad, notification-settings --set) only preview: add --confirm after the account holder approved "
               "that exact preview. One request at a time; on exit 5 wait for the cooldown, never loop; on exit 6 run the read next_step names before "
               "anything is sent again. A run stops after 20 requests (200 with --all) and returns next_cursor. The first sign-in needs a browser."
               "\n" + HELP_NOTES)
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
        "seller": "a seller's public ad page by slug (the part after /oferte/user/): seller card and one page of ads",
        "doctor": "inspect local configuration, robots.txt and HTTP state",
        "drift": "check packaged page shapes and optionally verify against OLX",
        "selftest": "exercise read commands on fixtures or on public OLX pages",
        "auth-login": "copy the signed-in OLX session token from the user's Chrome profile files (the commands also do it by themselves when the session is gone)",
        "auth-status": "show whether a saved session token is still valid (no network)",
        "chats": "list your own chat conversations (needs auth-login)",
        "chat": "read one of your conversations by its UUID",
        "reply": "send a chat reply; previews unless --confirm",
        "counters": "unread and read conversation counts (cheap to poll)",
        "mark-read": "mark a conversation read; previews unless --confirm",
        "ad-action": "activate, deactivate, finish or remove your ad; previews unless --confirm",
        "my-ads": "list your own ads with status, expiry and view counts",
        "my-ad": "read one of your own ads by numeric ID, with photo order",
        "stats": "per-day views and conversations of one of your ads (last 30 days)",
        "edit-ad": "change price, description or photos of your ad; previews unless --confirm",
        "profile": "your account profile (name, ids, business flag)",
        "contact-details": "the contact details your ads use (name, phone, city)",
        "wallet": "wallet, bonus points and refund balances",
        "packages": "your bought ad packages with slots left and expiry",
        "notification-settings": "read your e-mail and push notification settings; --set KEY=0|1 changes them (previews unless --confirm)",
        "connected-apps": "apps connected to your account",
        "invoice-data": "your saved invoicing data",
        "gdpr-requests": "your data-download and forget requests",
        "seller-type": "private or business seller status and posting permission",
        "tax-status": "DAC7 tax-reporting status of your account",
        "kyc": "identity (KYC) verification status for payments",
        "saved-searches": "your saved searches",
        "favorites": "your saved (observed) ads",
        "payments": "your payment history",
        "invoices": "your invoices with their download links",
        "orders": "OLX Delivery orders, as buyer (purchases) or seller (sales)",
        "notifications": "your notification-hub entries and the new-notification count",
        "ratings": "your ratings: counters, pending to give, or given",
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
            cmd.add_argument("--dry-run", action="store_true", help="send nothing; print the estimated and the maximum request count")
            cmd.add_argument("--deal", "--transaction", choices=("sale", "rent"), default="sale")
            cmd.add_argument("--property", "--kind", "--estate", "--category", type=kind, choices=("apartment", "house", "land"), default="apartment",
                             help="property type; the plural spellings (apartments, houses) work too")
            cmd.add_argument("--county", help="OLX county name or slug (județ), for example Cluj or Brasov")
            cmd.add_argument("--city", help="city name or OLX slug_ID, for example Cluj-Napoca; a name several towns share needs --county too")
            for field, unit in (("price", "selected currency"), ("surface", "m²")):
                for bound, label in (("min", "lower"), ("max", "upper")):
                    cmd.add_argument(f"--{field}-{bound}", f"--{bound}-{field}", type=nonnegative,
                                     help=f"inclusive {label} {field} bound in {unit}; omit when unspecified")
            cmd.add_argument("--currency", type=str.upper, choices=("EUR", "RON"),
                             help="show every price converted by OLX to this currency, price bounds included; it hides no ad (default: OLX's own choice, EUR for real estate)")
            cmd.add_argument("--rooms", type=positive, help="number of rooms (4 includes OLX's 4+ category)")
            cmd.add_argument("--floor", help="floor number or OLX label, for example parter")
            cmd.add_argument("--seller", choices=("private", "agency"))
        if name == "search":
            group = cmd.add_mutually_exclusive_group()
            group.add_argument("--limit", "--amount", "--count", "--max", type=positive, default=40, help="maximum matched rows (default 40)")
            group.add_argument("--all", "--all-pages", action="store_true", help="make extra requests to walk every page; use only when every result is requested")
            cmd.add_argument("--cursor", help="resume a prior bounded search with the same filters")
            cmd.add_argument("--details", action="store_true", help="fetch one detail page per result, inside the request budget (20 per run, 200 with --all)")
            cmd.add_argument("--sort", choices=tuple(listings.SORTS), help="OLX's own order: price-asc, price-desc or newest (default: OLX relevance)")
            cmd.add_argument("--posted-since", type=since, metavar="DATE|Nd",
                             help="only listings first published on or after DATE (YYYY-MM-DD) or in the last N days (e.g. 7d)")
        if name == "seller":
            cmd.add_argument("user", help="seller slug: the part after /oferte/user/ in the seller page URL")
            cmd.add_argument("--page", "--cursor", type=positive, default=1, help="page number (10 ads per page); next_cursor is the next one")
            cmd.add_argument("--limit", "--amount", "--count", "--max", type=positive, default=10, help="rows to keep of the page (default 10, the site's page size)")
        if name in ("detail", "raw"):
            cmd.add_argument("url", help="same-origin public HTTPS URL or /path for raw")
        if name == "diff":
            cmd.add_argument("--snapshot-id", type=positive, help="choose a local snapshot number to compare with its predecessor (example: olx diff --snapshot-id 123)")
        if name == "history":
            cmd.add_argument("listing_id", type=positive)
        if name in ACCOUNT:
            cmd.add_argument("--profile", help="named account (token file auth-NAME.json); default: OLX_PROFILE or the unnamed one")
        if name == "chats":
            cmd.add_argument("--unread", action="store_true", help="only conversations with unread messages")
            cmd.add_argument("--archived", action="store_true", help="the archive instead of the inbox")
            cmd.add_argument("--buying", action="store_true", help="conversations on other sellers' ads instead of your own")
            cmd.add_argument("--offset", "--cursor", type=nonnegative_int, default=0)
        if name in ("chat", "reply", "mark-read"):
            cmd.add_argument("conversation", help="conversation UUID from chats")
        if name == "ad-action":
            cmd.add_argument("ad_id", type=positive, help="numeric ad ID from my-ads")
            cmd.add_argument("action", choices=tuple(account.ACTIONS))
        if name == "reply":
            cmd.add_argument("--text", required=True, help="message text (up to 5000 characters)")
        if name == "my-ads":
            cmd.add_argument("--status", choices=account.STATUSES, default="active")
            cmd.add_argument("--limit", "--amount", "--count", "--max", type=positive, default=50)
            cmd.add_argument("--offset", "--cursor", type=nonnegative_int, default=0)
        if name in LISTS:
            cmd.add_argument("--fields", type=fields, metavar="A,B", help="keep only these keys of each row (for example id,title,price)")
        if name in ("my-ad", "stats", "edit-ad"):
            cmd.add_argument("ad_id", type=positive, help="numeric ad ID from my-ads")
        if name == "edit-ad":
            cmd.add_argument("--price", type=positive, help="new asking price in the ad's own currency (whole units)")
            text = cmd.add_mutually_exclusive_group()
            text.add_argument("--description", help="new description text")
            text.add_argument("--description-file", help="read the new description from a file")
            cmd.add_argument("--photo-order", type=order, help="new photo order as 1-based positions, for example 2,1,3")
            cmd.add_argument("--photo-1", metavar="FILE", help="replace the main photo with this JPEG or PNG")
        if name in LISTINGS:
            cmd.add_argument("--limit", "--amount", "--count", "--max", type=positive, default=50, help="rows to return (default 50)")
            cmd.add_argument("--offset", "--cursor", type=nonnegative_int, default=0, help="rows to skip; take next_cursor from the previous reply")
        if name == "orders":
            cmd.add_argument("--side", choices=account.ORDER_SIDES, default="purchases", help="purchases (you buy) or sales (you sell)")
        if name == "ratings":
            cmd.add_argument("--tab", choices=tuple(account.RATING_TABS), default="counters")
        if name == "notification-settings":
            cmd.add_argument("--set", action="append", default=[], metavar="KEY=0|1", type=setting, help="change one setting; repeatable")
        if name in ("reply", "edit-ad", "mark-read", "ad-action", "notification-settings"):
            cmd.add_argument("--confirm", action="store_true", help="really send; without it the exact request is only printed")
            cmd.add_argument("--dry-run", action="store_true", help="print the request even with --confirm")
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
        "auth_source": "saved-token" if account.auth_file(settings).is_file() else "none",
        "secret_names": ["auth.json"] if account.auth_file(settings).is_file() else [],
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
                         for access in ("implemented", "account", "robots_disallowed", "evidence_only")}}


LISTINGS = ("saved-searches", "favorites", "payments", "invoices", "orders", "notifications", "ratings")
ACCOUNT = ("auth-login", "auth-status", "chats", "chat", "reply", "counters", "mark-read", "ad-action", "my-ads", "my-ad", "stats", "edit-ad",
           *account.PLAIN, *LISTINGS)


def account_command(args, client):
    cmd = args.command
    client.profile = args.profile or os.environ.get("OLX_PROFILE") or None
    if cmd == "auth-login":
        return "ok", account.auth_from_chrome(client)
    if cmd == "auth-status":
        return "ok", account.auth_status(client)
    if cmd == "counters":
        data = account.counters(client)
    elif cmd == "chats":
        data = account.chats(client, args.unread, args.archived, args.buying, args.offset)
    elif cmd == "chat":
        data = account.chat(client, args.conversation)
    elif cmd == "my-ads":
        data = account.ads(client, args.status, args.limit, args.offset)
    elif cmd == "my-ad":
        data = account.ad(client, args.ad_id)
    elif cmd == "stats":
        data = account.stats(client, args.ad_id)
    elif cmd in account.PLAIN and not (cmd == "notification-settings" and args.set):
        data = account.plain(client, cmd)
    elif cmd == "notification-settings":
        plan = account.settings_plan(client, dict(args.set))
        if not args.confirm or args.dry_run:
            return account.preview(plan)
        return "sent", account.send_one(client, plan, "settings change", cmd, "`olx notification-settings`")
    elif cmd in LISTINGS:
        data = account.listing(client, cmd, args)
    elif cmd in ("mark-read", "ad-action"):
        plan = account.mark_read_plan(args.conversation) if cmd == "mark-read" else account.action_plan(args.ad_id, args.action)
        if not args.confirm or args.dry_run:
            return account.preview(plan)
        return "sent", account.send_one(client, plan, "read mark", cmd, f"`olx chat {args.conversation}`") if cmd == "mark-read" else account.send_action(client, plan, args.ad_id, args.action)
    elif cmd == "reply":
        if not args.text.strip() or len(args.text) > 5000:
            raise usage("The message must have 1 to 5000 characters.")
        plan = account.send_plan(args.conversation, args.text)
        if not args.confirm or args.dry_run:
            return account.preview(plan)
        return "sent", account.send_reply(client, plan)
    else:
        text = args.description
        if args.description_file:
            text = open(args.description_file, encoding="utf-8").read().strip()
        if args.price is None and text is None and not args.photo_order and not args.photo_1:
            raise usage("Give at least one of --price, --description, --description-file, --photo-order, --photo-1.")
        plan = account.edit_plan(client, args.ad_id, args.price, text, args.photo_order, args.photo_1)
        if plan is None:
            return "not_found", None
        if not args.confirm or args.dry_run:
            return account.preview(plan)
        return "sent", account.run_plan(client, plan, args.photo_1)
    return ("ok" if data else "not_found"), data


def execute(args, client, progress):
    path = client.settings.data / "history.sqlite3"
    if args.command == "selftest":
        return "ok", selftest.run(client.settings, args.live, execute, parser())
    if args.command == "doctor":
        return "ok", doctor(client, args.live)
    if args.command in ACCOUNT:
        return account_command(args, client)
    if args.command == "drift":
        return "ok", drift(client, args.live)
    if args.command in ("search", "snapshot"):
        query = listings.Search.from_args(args)
        snapshot = args.command == "snapshot"
        every = snapshot or args.all
        budget = listings.BUDGET_ALL if every else listings.BUDGET
        details = not snapshot and args.details
        if args.dry_run:
            rows = args.limit if not every else None  # PAGE_ROWS is assumed: no capture of the search page size exists
            estimate = budget if rows is None else min(budget, -(-rows // PAGE_ROWS) + (rows if details else 0))
            return "ok", {"dry_run": True, "estimated_requests": estimate, "max_requests": budget, "items": []}
        data = listings.search(client, query, None if every else args.limit,
                               None if snapshot else args.cursor, details, progress,
                               None if snapshot else args.sort, None if snapshot else args.posted_since, budget)
        if snapshot:
            if data["site_capped"]:
                raise upstream("snapshot_capped", "OLX truncated the search. Use a narrower location.")
            if data["next_cursor"]:  # a partial snapshot would make diff report the unread rest as removed
                data["snapshot_id"] = None
                client.warnings.append(f"The snapshot needs more than {budget} requests, so it was not saved. Narrow the filters.")
            else:
                data.update(history.save(path, query, data["items"]))
        data["truncated"] = bool(data["next_cursor"] or data["site_capped"])
        return "ok" if data["items"] else "empty", data
    if args.command == "seller":
        data = listings.seller(client, args.user, args.page)
        if data:
            if len(data["items"]) > args.limit:  # the next page would skip the rows cut here
                data.update(items=data["items"][:args.limit], truncated=True, next_cursor=None)
        return ("ok" if data and data["items"] else "empty" if data else "not_found"), data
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


def project(rows, wanted):
    known = {key for row in rows for key in row}
    for field in wanted:
        if rows and field not in known:
            close = difflib.get_close_matches(field, sorted(known), 1, 0.6)
            raise Failure(2, "usage", f"unknown field {field!r} in --fields", (f"Did you mean {close[0]!r}? " if close else "") +
                          "The fields of this command's rows: " + ", ".join(sorted(known)) + ".")
    return [{field: row.get(field) for field in wanted} for row in rows]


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
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # a stopped write still gets its envelope
    argv = list(sys.argv[1:] if argv is None else argv)
    ARGV[:] = argv
    json_mode = "--json" in argv[:argv.index("--")] if "--" in argv else "--json" in argv
    progress = {"results": 0, "pages": 0, "details": 0}
    client = None
    args = None
    error = None
    try:
        args = parser().parse_args(argv)
        if args.format and args.command not in EXPORT_COMMANDS:
            raise usage("This command does not export rows.")
        if args.json and args.format:
            raise usage("Choose either --json or --format.")
        client = Client(Settings.load(getattr(args, "max_age", None)),
                        getattr(args, "fresh", False) or args.command == "snapshot"
                        or (args.command == "drift" and args.live),
                        args.command, nonnegative(os.environ.get("OLX_MIN_INTERVAL", "0")))
        outcome, data = execute(args, client, progress)
        if isinstance(data, dict) and "items" in data and args.command != "chat":  # CONTRACT rule 8; how a long conversation is cut was never observed
            data = {"truncated": False, "next_cursor": None, **data}
        if getattr(args, "fields", None) and isinstance(data, dict) and "items" in data:
            data["items"] = project(data["items"], args.fields)
    except argparse.ArgumentTypeError as exc:
        error = usage(f"OLX_MIN_INTERVAL: {exc}.")
    except Failure as exc:
        error = exc
    except (OSError, sqlite3.Error) as exc:
        error = Failure(1, "local_error", f"Local state error ({type(exc).__name__}).",
                        "Check filesystem permissions and available disk space.")
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        error = upstream("shape_changed", "OLX or local state contains an unexpected value.")
    except KeyboardInterrupt:
        error = Failure(1, "local_error", "Interrupted.", "Run the command again.")
    except Exception as exc:  # noqa: BLE001 -- the trace goes to stderr and the envelope says it
        traceback.print_exc()
        error = Failure(1, "local_error", f"Unexpected error ({type(exc).__name__}).", "Report it with the trace on stderr.")
    if client and client.wrote and error and error.code not in ("rejected", "auth_required") and error.exit_code != 6:  # only a refusal or a sign-out proves nothing changed
        error = account.unconfirmed(error, *client.wrote)
    if client:
        progress.update(requests=client.requests, cache_hits=client.cache_hits)
    if error:
        result = {"schema_version": 2, "ok": False, "outcome": "usage" if error.code == "usage" else "unconfirmed" if error.exit_code == 6 else "error", "exit_code": error.exit_code,
                  "data": {"metrics": progress} if client else None, "error": {
                      "code": error.code, "message": str(error), "retryable": error.retryable,
                      "write_happened": error.write_happened, "next_step": error.next_step}}
        print(json.dumps(result, ensure_ascii=False) if json_mode else f"{error.code}: {error}" + (f" {error.next_step}" if error.exit_code == 6 else ""),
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
    fmt = args.format
    if fmt:
        export(data["items"] if data else [], fmt, sys.stdout)  # an unknown seller has no data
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
