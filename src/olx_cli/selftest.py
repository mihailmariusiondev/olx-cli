"""Run the task commands against public pages or the packaged fixtures."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .client import Client, Failure, ORIGIN, ROBOTS, utc
from .schema import resource


class FixtureClient(Client):
    def request(self, url, rules=None, force=False):
        fixtures = resource("fixtures.json")
        search = ORIGIN + "/imobiliare/apartamente-garsoniere-de-vanzare/sibiu/"
        detail = fixtures["detail"]["ad"]["ad"]["url"]
        if url == ROBOTS:
            return 200, "User-agent: *\nDisallow: /api/", utc(), None
        kind = {search: "search", detail: "detail"}.get(url)
        if kind is None:
            raise Failure(4, "fixture_missing", "No fixture for the requested page.",
                          "Check the packaged selftest fixtures.")
        body = "window.__PRERENDERED_STATE__=" + json.dumps(json.dumps(fixtures[kind]))
        return 200, body, utc(), None


def run(settings, live, execute, parser):
    results = []
    listing = snapshot = None
    source = Client if live else FixtureClient
    search = ["--city", "ocna-sibiului_33457" if live else "sibiu"]

    def probe(name, *flags, reason=None):
        if reason:
            results.append({"command": name, "status": "n.a.", "reason": reason})
            return {}
        if any(row.get("exit_code") == 5 for row in results) and name not in ("diff", "history"):
            results.append({"command": name, "status": "fail", "reason": "Stopped after OLX blocked a request."})
            return {}
        args = parser.parse_args([name, *flags])
        client = source(isolated, fresh=name in ("search", "snapshot", "detail", "raw", "drift"),
                        command=name, interval=10 if live else 0)
        client.snapshot_page_limit = 1
        progress = {"results": 0, "pages": 0, "details": 0}
        try:
            outcome, data = execute(args, client, progress)
            if name in ("detail", "raw", "history") and outcome == "not_found":
                raise Failure(4, "selftest_missing", f"{name} did not return the discovered listing.",
                              "Rerun after OLX publishes an available listing.")
        except Failure as error:
            results.append({"command": name, "status": "fail", "reason": str(error), "exit_code": error.exit_code})
            return {}
        row = {"command": name, "status": "ok", "reason": outcome,
               "items": len(data.get("items", [])), "requests": client.requests}
        if client.warnings:
            row["warnings"] = list(dict.fromkeys(client.warnings))
        results.append(row)
        return data

    with TemporaryDirectory(prefix="olx-selftest-") as tmp:
        isolated = replace(settings, data=Path(tmp))
        probe("doctor", *(["--live"] if live else []))
        found = probe("search", *search, "--limit", "3")
        listing = next((row for row in found.get("items", []) if row["url"].startswith(ORIGIN + "/d/oferta/")), None)
        listing_url = [listing["url"]] if listing else []
        for name in ("detail", "raw"):
            probe(name, *listing_url, reason=None if listing else "Search returned no public OLX listing URL.")
        snapshot = probe("snapshot", *search)
        if snapshot:
            probe("diff", "--snapshot-id", str(snapshot["snapshot_id"]))
        else:
            probe("diff", reason="No local snapshot was created.")
        rows = snapshot.get("items") or []
        if rows:
            probe("history", str(rows[0]["id"]))
        else:
            probe("history", reason="The test snapshot has no listing IDs.")
        probe("drift", *(["--live"] if live else []))
    return {"mode": "live" if live else "offline", "checks": results}
