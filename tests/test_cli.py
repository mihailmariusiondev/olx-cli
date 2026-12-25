import copy
import io
import json
import socket
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
from cli_session import NotInstalled, installed
from pytest_socket import SocketBlockedError

from olx_cli import cli, client

ROUTE = client.ORIGIN + "/imobiliare/apartamente-garsoniere-de-vanzare/sibiu/"
DETAIL = "https://www.olx.ro/d/oferta/synthetic-apartment-IDfixture1.html"
ROBOTS = b"User-agent: *\nDisallow: /api/\nDisallow: /*?q=\nAllow: /\n"
MISSING = object()


def html(state):
    return ('<meta name="version" content="synthetic-build"/>'
            '<script>window.__PRERENDERED_STATE__=' + json.dumps(json.dumps(state)) + ';</script>').encode()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for suffix in ("CONFIG", "CACHE", "STATE", "DATA"):
        monkeypatch.setenv(f"XDG_{suffix}_HOME", str(tmp_path / suffix.lower()))
    monkeypatch.delenv("OLX_MAX_AGE", raising=False)
    monkeypatch.setattr(client.time, "sleep", lambda seconds: None)
    calls = []
    routes = {client.ROBOTS: ROBOTS}

    class Response(io.BytesIO):
        status = 200
        headers = {}

    class Opener:
        def open(self, request, timeout):
            assert request.get_method() == "GET"
            calls.append(request.full_url)
            reply = routes[request.full_url]
            if isinstance(reply, (HTTPError, URLError)):
                raise reply
            if isinstance(reply, int):
                raise HTTPError(request.full_url, reply, "", {"Retry-After": "90"}, io.BytesIO())
            if isinstance(reply, IncompleteRead):
                response = Response()
                response.read = lambda size: (_ for _ in ()).throw(reply)
                return response
            if isinstance(reply, tuple):
                response = Response(reply[0])
                response.headers = reply[1]
                return response
            return Response(reply)

    monkeypatch.setattr(client, "build_opener", lambda *_: Opener())
    fixture = cli.resource("fixtures.json")
    routes[ROUTE] = html(fixture["search"])
    routes[DETAIL] = html(fixture["detail"])
    return routes, calls, fixture


def envelope(capsys):
    env = json.loads(capsys.readouterr().out)
    assert set(env) == {"schema_version", "ok", "outcome", "exit_code", "data", "error"}
    assert env["schema_version"] == 2
    if not env["ok"]:
        assert set(env["error"]) == {"code", "message", "retryable", "write_happened", "next_step"}
        assert env["error"]["write_happened"] is False
    return env


def test_no_sockets():
    with pytest.raises(SocketBlockedError):
        socket.socket()


def test_live_request_refused_outside_a_mise_install(setup, monkeypatch, capsys):
    _, calls, _ = setup
    monkeypatch.setattr(installed, "INSTALLS", Path("/nonexistent"))
    with pytest.raises(NotInstalled):
        client.Client(client.Settings.load(), fresh=True).get(ROUTE)
    assert calls == []
    assert "not from a mise install" in capsys.readouterr().err


def test_doctor_and_drift(setup, capsys):
    _, calls, _ = setup
    assert cli.main(["--json", "doctor"]) == 0
    doc = envelope(capsys)["data"]
    assert (doc["auth_source"], doc["secret_names"], doc["robots"]["status"]) == ("none", [], "not_cached")
    assert set(doc["exit_codes"]) == set("0123456")
    assert cli.main(["drift", "--json"]) == 0
    assert envelope(capsys)["data"]["coverage"]["implemented"] == 4
    assert not calls
    assert cli.main(["doctor", "--live", "--json"]) == 0
    assert envelope(capsys)["data"]["robots"]["api_allowed"] is False
    assert calls == [client.ROBOTS]
    assert cli.main(["drift", "--live", "--json"]) == 0
    assert envelope(capsys)["data"]["web_builds"] == ["synthetic-build"]
    assert calls == [client.ROBOTS, ROUTE, DETAIL]


def test_search_detail_cache_and_filters(setup, capsys):
    routes, calls, _ = setup
    routes[ROUTE + "?currency=EUR"] = routes[ROUTE]
    assert cli.main(["--json", "search", "--city", "Sibiu", "--details",
                     "--price-min", "70000", "--price-max", "80000", "--currency", "eur",
                     "--rooms", "2", "--surface-min", "52", "--floor", "parter", "--seller", "private"]) == 0
    data = envelope(capsys)["data"]
    row, = data["items"]
    assert (row["rooms"], row["floor"], row["price"], row["currency"], row["usable_m2"]) == (2, 0, 80000, "EUR", 52)
    assert row["year_built"] is None and row["year_built_label"] == "Dupa 2000"
    assert row["price_per_m2"] == 1538.46
    assert row["source_url"] == DETAIL and row["retrieved_utc"] and row["detail_status"] == "found"
    assert row["views"] is None and row["previous_price"] is None
    assert data["metrics"]["requests"] == 3 and calls == [client.ROBOTS, ROUTE + "?currency=EUR", DETAIL]
    assert cli.main(["detail", DETAIL, "--json"]) == 0
    assert envelope(capsys)["data"]["metrics"]["requests"] == 0
    assert cli.main(["search", "--city", "Sibiu", "--rooms", "3", "--json"]) == 0
    assert envelope(capsys)["outcome"] == "empty"
    assert calls == [client.ROBOTS, ROUTE + "?currency=EUR", DETAIL, ROUTE]


def test_detail_preserves_displayed_and_converted_prices(setup, capsys):
    routes, _, fixture = setup
    detail = fixture["detail"]["ad"]["ad"]
    detail["price"] = {
        "displayValue": "80 000,50 €",
        "regularPrice": {"value": 420000, "currencyCode": "RON"},
    }
    detail["createdTime"] = "2026-01-01T02:00:00+02:00"
    routes[DETAIL] = html(fixture["detail"])
    assert cli.main(["detail", DETAIL, "--json"]) == 0
    row, = envelope(capsys)["data"]["items"]
    assert (row["price"], row["currency"], row["price_source"]) == (80000.50, "EUR", "display")
    assert (row["site_regular_price"], row["site_regular_currency"]) == (420000, "RON")
    assert row["created_utc"] == "2026-01-01T00:00:00+00:00"


def test_exchange_ad_without_regular_price(setup, capsys):
    routes, _, fixture = setup
    ad = fixture["search"]["listing"]["listing"]["ads"][0]
    # Price block exactly as captured live on a swap ("Schimb") ad, 13/12/2026.
    ad["price"] = {"budget": False, "free": False, "exchange": True, "displayValue": "Schimb", "regularPrice": None}
    routes[ROUTE] = html(fixture["search"])
    for cmd in ("search", "snapshot"):
        assert cli.main([cmd, "--city", "Sibiu", "--json"]) == 0
        env = envelope(capsys)
        assert not [w for w in env["data"]["warnings"] if "regularPrice" in w]
    row = env["data"]["items"][0]
    assert row["price"] is None and row["price_source"] is None


def test_mistyped_regular_price_is_still_drift(setup, capsys):
    routes, _, fixture = setup
    fixture["search"]["listing"]["listing"]["ads"][0]["price"]["regularPrice"] = "45000"
    routes[ROUTE] = html(fixture["search"])
    assert cli.main(["search", "--city", "Sibiu", "--json"]) == 4
    assert envelope(capsys)["error"]["message"] == "search: state.listing.listing.ads[0].price.regularPrice should be object or null."


def test_pagination_cursor_duplicates_and_export(setup, capsys):
    routes, calls, fixture = setup
    first = fixture["search"]
    listing = first["listing"]["listing"]
    duplicate = listing["ads"][0]
    listing.update(totalPages=2, totalElements=2, visibleElements=2, ads=[duplicate, duplicate])
    second = copy.deepcopy(first)
    second["listing"]["listing"].update(pageNumber=1, ads=[duplicate, dict(duplicate, id=102)])
    routes[ROUTE] = html(first)
    routes[ROUTE + "?page=2"] = html(second)
    assert cli.main(["search", "--city", "Sibiu", "--all", "--json"]) == 0
    result = envelope(capsys)["data"]
    assert [r["id"] for r in result["items"]] == [101, 102]
    assert result["metrics"]["pages"] == 2
    assert calls == [client.ROBOTS, ROUTE, ROUTE + "?page=2"]
    assert cli.main(["search", "--city", "Sibiu", "--limit", "1", "--json"]) == 0
    cursor = envelope(capsys)["data"]["next_cursor"]
    assert cli.main(["search", "--city", "Sibiu", "--cursor", cursor, "--format", "jsonl"]) == 0
    output = capsys.readouterr()
    assert [json.loads(line)["id"] for line in output.out.splitlines()] == [102]
    summary = json.loads(output.err)
    assert summary["metrics"]["requests"] == 0
    assert any("externalUrl" in warning for warning in summary["warnings"])
    assert cli.main(["search", "--city", "Sibiu", "--all", "--format", "csv"]) == 0
    assert capsys.readouterr().out.startswith("id,url,title,")


def test_a_body_cut_half_way_is_a_retryable_network_failure(setup, capsys):
    routes, _, _ = setup
    routes[ROUTE] = IncompleteRead(b"half")
    assert cli.main(["--json", "search", "--city", "Sibiu"]) == 4
    error = envelope(capsys)["error"]
    assert (error["code"], error["retryable"]) == ("network", True)


@pytest.mark.parametrize("blocked", [403, 429, (b"<title>Just a moment</title>", {})])
def test_block_stops_and_persists(setup, capsys, blocked):
    routes, calls, _ = setup
    routes[ROUTE] = blocked
    cmd = ["search", "--city", "Sibiu", "--details", "--json"]
    assert cli.main(cmd) == 5
    assert envelope(capsys)["error"]["code"] == "blocked"
    assert cli.main(cmd) == 5
    assert envelope(capsys)["error"]["code"] == "cooldown"
    assert calls == [client.ROBOTS, ROUTE]


@pytest.mark.parametrize("status,exit_code,outcome", [(401, 3, "error"), (503, 4, "error"), (404, 0, "not_found")])
def test_error_mapping(setup, capsys, status, exit_code, outcome):
    routes, calls, _ = setup
    routes[DETAIL] = status
    assert cli.main(["--json", "detail", DETAIL]) == exit_code
    env = envelope(capsys)
    assert (env["exit_code"], env["outcome"]) == (exit_code, outcome)
    assert calls == [client.ROBOTS, DETAIL]


def test_robots_and_redirect_policy(setup, capsys):
    _, calls, _ = setup
    assert cli.main(["raw", ROUTE + "?q=test", "--json"]) == 5
    assert envelope(capsys)["error"]["code"] == "robots_disallowed"
    assert cli.main(["raw", "/api/v1/offers/", "--json"]) == 2
    assert envelope(capsys)["error"]["code"] == "usage"
    assert cli.main(["raw", "https://example.invalid/imobiliare/", "--json"]) == 2
    envelope(capsys)
    assert calls == [client.ROBOTS]


def test_snapshot_diff_history(setup, capsys):
    routes, calls, fixture = setup
    command = ["snapshot", "--city", "Sibiu", "--json"]
    state = fixture["search"]
    listing = state["listing"]["listing"]
    initial = listing["ads"][0]
    listing["ads"].append(dict(initial, id=102))
    listing.update(totalElements=2, visibleElements=2)
    routes[ROUTE] = html(state)
    assert cli.main(command) == 0
    first = envelope(capsys)["data"]["snapshot_id"]
    assert cli.main(["diff", "--json"]) == 0
    assert envelope(capsys)["outcome"] == "no_baseline"
    listing["ads"] = [initial, dict(initial, id=103)]
    initial["price"]["regularPrice"]["value"] = 78000
    routes[ROUTE] = html(state)
    assert cli.main(command) == 0
    second = envelope(capsys)["data"]["snapshot_id"]
    assert first != second
    assert cli.main(["diff", "--json"]) == 0
    diffs = envelope(capsys)["data"]["items"]
    assert [(r["id"], r["change"]) for r in diffs] == [(101, "repriced"), (102, "removed"), (103, "new")]
    assert cli.main(["history", "101", "--json"]) == 0
    assert [r["price"] for r in envelope(capsys)["data"]["items"]] == [80000, 78000]
    assert calls == [client.ROBOTS, ROUTE, ROUTE]


def test_incomplete_snapshot_never_saved(setup, capsys):
    routes, calls, fixture = setup
    state = fixture["search"]
    state["listing"]["listing"]["totalPages"] = 2
    routes[ROUTE] = html(state)
    routes[ROUTE + "?page=2"] = 429
    assert cli.main(["snapshot", "--city", "Sibiu", "--json"]) == 5
    assert envelope(capsys)["data"]["metrics"]["pages"] == 1
    assert cli.main(["diff", "--json"]) == 0
    assert envelope(capsys)["outcome"] == "not_found"
    assert calls == [client.ROBOTS, ROUTE, ROUTE + "?page=2"]


def test_usage_and_help(setup, capsys):
    _, calls, _ = setup
    for command in ("search", "detail", "snapshot", "diff", "history", "raw", "doctor", "drift", "selftest"):
        with pytest.raises(SystemExit) as stop:
            cli.main([command, "--help"])
        assert stop.value.code == 0 and "usage: olx " + command in capsys.readouterr().out
    assert not calls


def test_sort_and_posted_since(setup, capsys):
    routes, calls, fixture = setup
    routes[ROUTE + "?search%5Border%5D=created_at%3Adesc"] = html(fixture["search"])
    assert cli.main(["--json", "search", "--city", "Sibiu", "--sort", "newest", "--posted-since", "2026-01-01"]) == 0
    data = envelope(capsys)["data"]
    assert len(data["items"]) == 1 and data["query"]["sort"] == "newest"
    assert cli.main(["--json", "search", "--city", "Sibiu", "--sort", "newest", "--posted-since", "2026-01-02"]) == 0
    assert envelope(capsys)["outcome"] == "empty"
    assert cli.main(["--json", "search", "--posted-since", "yesterday"]) == 2
    capsys.readouterr()
    ads = fixture["search"]["listing"]["listing"]["ads"]
    ads.append({**ads[0], "id": ads[0]["id"] + 1})
    routes[ROUTE] = html(fixture["search"])
    search = ["--json", "search", "--city", "Sibiu", "--posted-since", "9999d", "--limit", "1"]
    assert cli.main(search) == 0
    first = envelope(capsys)["data"]
    assert cli.main([*search, "--cursor", first["next_cursor"]]) == 0  # "9999d" is the same search a minute later
    assert envelope(capsys)["data"]["items"][0]["id"] != first["items"][0]["id"]


def test_an_ad_that_does_not_state_a_filtered_field_is_counted(setup, capsys):
    routes, _, fixture = setup
    ad = fixture["search"]["listing"]["listing"]["ads"][0]
    ad["params"] = [p for p in ad["params"] if p["key"] != "m"]
    routes[ROUTE] = html(fixture["search"])
    assert cli.main(["--json", "search", "--city", "Sibiu", "--surface-min", "50"]) == 0
    env = envelope(capsys)
    assert env["outcome"] == "empty" and env["data"]["unverified"] == 1
    assert cli.main(["--json", "search", "--city", "Sibiu", "--surface-min", "50", "--price-max", "1"]) == 0
    assert envelope(capsys)["data"]["unverified"] == 0  # its price already rules it out
    capsys.readouterr()


def test_currency_is_asked_of_the_site_and_hides_no_ad(setup, capsys):
    """The list shows real estate in EUR, so `--currency RON` used to filter every ad out and answer "empty"."""
    routes, calls, fixture = setup
    lei = copy.deepcopy(fixture["search"])
    ads = lei["listing"]["listing"]["ads"]
    ads[0]["price"].update(displayValue="404 800,50 lei", regularPrice={"value": 404800, "currencyCode": "RON"})
    ads.append({**copy.deepcopy(ads[0]), "id": ads[0]["id"] + 1, "price": {"displayValue": "Schimb", "regularPrice": None}})
    routes[ROUTE + "?currency=RON"] = html(lei)
    assert cli.main(["--json", "search", "--city", "Sibiu", "--currency", "RON"]) == 0
    assert [(r["price"], r["currency"]) for r in envelope(capsys)["data"]["items"]] == [(404800.5, "RON"), (None, None)]
    assert cli.main(["--json", "search", "--city", "Sibiu", "--currency", "RON", "--price-min", "400000"]) == 0
    assert len(envelope(capsys)["data"]["items"]) == 1
    assert cli.main(["--json", "search", "--city", "Sibiu", "--currency", "RON", "--price-min", "400000", "--details"]) == 0
    row, = envelope(capsys)["data"]["items"]  # the detail page still shows 80 000 EUR
    assert (row["price"], row["currency"], row["price_label"], row["price_per_m2"], row["detail_status"]) == (404800.5, "RON", "404 800,50 lei", 7784.62, "found")
    routes[ROUTE + "?currency=RON"] = html(fixture["search"])  # the site ignored the parameter
    assert cli.main(["--json", "search", "--city", "Sibiu", "--currency", "RON", "--fresh"]) == 4
    assert envelope(capsys)["error"]["code"] == "drift"


@pytest.mark.parametrize("where", [["--city", "Sibbiu"], ["--county", "Sibbiu"], ["--county", "Sibiu", "--city", "Sibbiu"]])
def test_an_unknown_place_is_an_error_not_an_empty_answer(setup, capsys, where):
    routes, _, fixture = setup
    base = ROUTE.removesuffix("sibiu/")
    routes.update({base + "sibbiu/": 404, base + "sibbiu-judet/": 404, base + "sibiu-judet/": html(fixture["search"])})
    assert cli.main(["--json", "search", *where]) == 2
    assert "'sibbiu'" in envelope(capsys)["error"]["message"]


def test_a_bare_town_name_says_which_county_was_read(setup, capsys):
    """OLX answers a name several towns share with one of them: an empty page there says nothing about the others."""
    routes, _, fixture = setup
    assert cli.main(["--json", "search", "--city", "Sibiu"]) == 0
    assert any("OLX read sibiu in sibiu county" in w for w in envelope(capsys)["data"]["warnings"])
    fixture["search"]["listing"]["listing"].update(ads=[], totalElements=0, visibleElements=0, totalPages=0)
    empty = routes[ROUTE] = html(fixture["search"])
    assert cli.main(["--json", "search", "--city", "Sibiu", "--fresh"]) == 2
    assert "--county" in envelope(capsys)["error"]["message"]
    routes[ROUTE.replace("sibiu/", "sibiu-judet/")] = empty
    assert cli.main(["--json", "search", "--county", "Sibiu", "--city", "Sibiu"]) == 0  # the county is certain: really empty
    result = envelope(capsys)
    assert result["outcome"] == "empty" and not any("OLX read" in w for w in result["data"].get("warnings", []))


def test_shared_city_name_resolves_inside_the_county(setup, capsys):
    routes, calls, fixture = setup
    other = copy.deepcopy(fixture["search"])
    other["listing"]["friendlyLinks"]["metadata"]["names"]["location"]["region"]["normalized_name"] = "alba-judet"
    routes[ROUTE] = html(other)  # the bare name belongs to a town in another county
    county = client.ORIGIN + "/imobiliare/apartamente-garsoniere-de-vanzare/sibiu-judet/"
    routes[county] = routes[county.replace("sibiu-judet", "sibiu_33555")] = html(fixture["search"])
    assert cli.main(["--json", "search", "--county", "Sibiu", "--city", "Sibiu"]) == 0
    assert len(envelope(capsys)["data"]["items"]) == 1
    resolved = county.replace("sibiu-judet", "sibiu_33555")
    assert calls == [client.ROBOTS, county, resolved]  # the bare name's page is never read
    calls.clear()
    assert cli.main(["--json", "search", "--county", "Sibiu", "--city", "Sibiu", "--fresh"]) == 0
    assert calls == [county, resolved] and envelope(capsys)["data"]["metrics"]["requests"] == 2  # robots.txt is read once a day, not once per cache window


def test_robots_is_read_once_a_day_not_once_per_cache_window(setup, capsys):
    _, calls, _ = setup
    assert cli.main(["--json", "search", "--city", "Sibiu"]) == 0 and calls == [client.ROBOTS, ROUTE]
    capsys.readouterr()
    path = client.Client(client.Settings.load()).cache_path(client.ROBOTS)
    cached = json.loads(path.read_text())
    path.write_text(json.dumps({**cached, "fetched": cached["fetched"] - 7200}))  # older than OLX_MAX_AGE (1 h), younger than a day
    assert cli.main(["--json", "search", "--city", "Sibiu", "--fresh"]) == 0 and calls == [client.ROBOTS, ROUTE, ROUTE]


def test_county_page_without_the_town_falls_back_to_the_bare_name(setup, capsys):
    routes, calls, fixture = setup
    county = client.ORIGIN + "/imobiliare/apartamente-garsoniere-de-vanzare/alba-judet/"
    routes[county] = html(fixture["search"])  # no listing of this town there
    assert cli.main(["--json", "search", "--county", "Alba", "--city", "Sibiu"]) == 2
    assert calls == [client.ROBOTS, county, ROUTE]  # then the bare name's page, which is not Alba's either
    assert envelope(capsys)["error"]["code"] == "usage"


@pytest.mark.parametrize(("reply", "status", "code", "step"), [
    (401, 3, "auth_required", "Use a public OLX page."),
    (403, 5, "blocked", "Wait for the cooldown to expire."),
    (429, 5, "blocked", "Wait for the cooldown to expire."),
    ((b"<title>Just a moment</title>", {}), 5, "blocked", "Wait for the cooldown to expire."),
    (URLError("simulated offline"), 4, "network", "Check connectivity before trying again."),
])
def test_failure_next_step(setup, capsys, reply, status, code, step):
    routes, calls, _ = setup
    routes[ROUTE] = reply
    command = ["--json", "search", "--city", "sibiu"]
    assert cli.main(command) == status
    error = envelope(capsys)["error"]
    assert (error["code"], error["next_step"]) == (code, step)
    assert calls == [client.ROBOTS, ROUTE]
    if status == 5:
        assert cli.main(command) == 5 and envelope(capsys)["error"]["code"] == "cooldown"
        assert calls == [client.ROBOTS, ROUTE]


@pytest.mark.parametrize("mistyped", [False, True])
def test_drift_reports_required_fields_and_never_saves_snapshot(setup, capsys, mistyped):
    routes, _, fixture = setup
    offer = fixture["search"]["listing"]["listing"]["ads"][0]
    if mistyped:
        offer["title"] = {"text": offer["title"]}
    else:
        del offer["title"]
    routes[ROUTE] = html(fixture["search"])
    for cmd in ("search", "snapshot", "raw"):
        args = [ROUTE] if cmd == "raw" else ["--city", "sibiu"]
        assert cli.main(["--json", cmd, *args]) == 4
        error = envelope(capsys)["error"]
        assert error["code"] == "drift"
        reason = "should be string." if mistyped else "is missing."
        assert error["message"] == f"{cmd}: state.listing.listing.ads[0].title {reason}"
        assert error["next_step"] == "Keep the last verified data and report the changed OLX response shape."
    assert cli.main(["--json", "diff"]) == 0
    assert envelope(capsys)["outcome"] == "not_found"


@pytest.mark.parametrize("external", [
    pytest.param(MISSING, id="missing"), None, "", {}, 123,
])
def test_optional_drift_warns_and_preserves_raw_body(setup, capsys, external):
    routes, calls, fixture = setup
    ad = fixture["detail"]["ad"]["ad"]
    ad.pop("externalUrl", None)
    if external is not MISSING:
        ad["externalUrl"] = external
    ad["extraUpstreamField"] = {"future": "value"}
    routes[DETAIL] = html(fixture["detail"])
    path = "state.ad.ad.externalUrl"
    for flags in (["--json"], [], ["--json", "--soft-drift"]):
        assert cli.main(["detail", *flags, DETAIL]) == 0
        data = envelope(capsys)["data"]
        assert any(path in warning for warning in data["warnings"])
        assert all("extraUpstreamField" not in warning for warning in data["warnings"])
        assert data["items"][0]["id"] == ad["id"]
        assert data["items"][0]["external_url"] == ("" if external == "" else None)
    assert cli.main(["--json", "raw", DETAIL]) == 0
    raw = envelope(capsys)["data"]
    assert any(path in warning for warning in raw["warnings"])
    assert raw["body"] == routes[DETAIL].decode()
    assert calls == [client.ROBOTS, DETAIL]


def test_selftest_runs_all_reads_offline(setup, capsys):
    _, calls, _ = setup
    assert cli.main(["--json", "selftest"]) == 0
    data = envelope(capsys)["data"]
    assert data["mode"] == "offline"
    assert {c["command"] for c in data["checks"]} == {
        "doctor", "search", "detail", "raw", "snapshot", "diff", "history", "drift",
    }
    assert all(c["status"] == "ok" and c["requests"] == 0 for c in data["checks"])
    assert not calls


def test_live_selftest_stops_after_block(setup, capsys):
    routes, calls, _ = setup
    routes[client.ROBOTS] = 403
    assert cli.main(["--json", "selftest", "--live"]) == 4
    data = envelope(capsys)["data"]
    assert data["checks"][0]["exit_code"] == 5
    assert next(c for c in data["checks"] if c["command"] == "drift")["status"] == "fail"
    assert calls == [client.ROBOTS]


def test_selftest_drift_rows_name_command_and_field(setup, capsys, monkeypatch):
    _, _, fixture = setup
    del fixture["search"]["listing"]["listing"]["ads"][0]["title"]
    monkeypatch.setattr(cli.selftest, "resource", lambda _: fixture)
    expected = "search: state.listing.listing.ads[0].title is missing."
    assert cli.main(["--json", "selftest"]) == 4
    rows = envelope(capsys)["data"]["checks"]
    assert next(row for row in rows if row["command"] == "search") == {
        "command": "search", "status": "fail", "reason": expected, "exit_code": 4,
    }
    assert cli.main(["selftest"]) == 4
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    [], ["search", "--rooms", "0"], ["search", "--limit", "0"],
    ["search", "--price-min", "-1"], ["search", "--surface-max", "inf"],
    ["search", "--limit", "1", "--all"], ["search", "--format", "csv"],
])
def test_invalid_cli_input(setup, capsys, args):
    _, calls, _ = setup
    assert cli.main(["--json", *args]) == 2
    assert envelope(capsys)["error"]["code"] == "usage"
    assert not calls


def test_relative_date():
    assert cli.since("7d") == "7d" and cli.listings.since_utc("7d").endswith("+00:00")


@pytest.mark.parametrize("url", [
    "http://www.olx.ro/imobiliare/",
    "https://www.olx.ro/imobiliare/#other",
    "https://www.olx.ro/d/oferta/not-a-listing",
    "https://www.olx.ro/robots.txt?x=1",
    "https://www.olx.ro/api/v1/offers/",
    "https://wrong.example/imobiliare/",
])
def test_public_url_gate(setup, capsys, url):
    _, calls, _ = setup
    assert cli.main(["raw", "--json", url]) == 2
    assert envelope(capsys)["error"]["code"] == "usage"
    assert not calls


def test_snapshot_safe_rejections(setup, capsys):
    routes, _, fixture = setup
    routes[ROUTE] = 404
    assert cli.main(["snapshot", "--json", "--city", "Sibiu"]) == 2
    assert "sibiu" in envelope(capsys)["error"]["message"]
    listing = fixture["search"]["listing"]["listing"]
    listing.update(visibleElements=2, totalElements=1)
    routes[ROUTE] = html(fixture["search"])
    assert cli.main(["snapshot", "--json", "--city", "Sibiu"]) == 4
    assert envelope(capsys)["error"]["code"] == "snapshot_capped"
    listing.update(visibleElements=2, totalPages=2)
    routes[ROUTE] = html(fixture["search"])
    routes[ROUTE + "?page=2"] = 404
    assert cli.main(["snapshot", "--json", "--city", "Sibiu"]) == 4
    assert envelope(capsys)["error"]["code"] == "pagination"
    assert cli.main(["diff", "--json"]) == 0
    assert envelope(capsys)["outcome"] == "not_found"


def test_missing_page_state(setup, capsys):
    routes, _, _ = setup
    routes[ROUTE] = b"<title>Unexpected page</title>"
    assert cli.main(["search", "--json", "--city", "Sibiu"]) == 4
    assert envelope(capsys)["error"]["message"] == "search: state has no readable prerendered state."


def test_reject_mismatched_page(setup, capsys):
    routes, _, fixture = setup
    fixture["search"]["listing"]["listing"]["pageNumber"] = 1
    routes[ROUTE] = html(fixture["search"])
    assert cli.main(["search", "--json", "--city", "Sibiu"]) == 4
    assert envelope(capsys)["error"]["code"] == "pagination"


def test_wrong_detail_id(setup, capsys):
    routes, _, fixture = setup
    fixture["detail"]["ad"]["ad"]["id"] += 1
    routes[DETAIL] = html(fixture["detail"])
    assert cli.main(["search", "--json", "--city", "Sibiu", "--details"]) == 4
    assert envelope(capsys)["error"]["code"] == "listing_mismatch"


def test_filters_exclude(setup, capsys):
    for flag, value in (("--price-min", "80001"), ("--price-max", "79999"), ("--surface-max", "51")):
        assert cli.main(["search", "--json", "--city", "Sibiu", flag, value]) == 0
        assert envelope(capsys)["outcome"] == "empty"


@pytest.mark.parametrize("location", ["https://wrong.example/imobiliare/", client.ROBOTS])
def test_redirect_stays_in_public_listing_scope(setup, capsys, location):
    routes, calls, _ = setup
    routes[ROUTE] = HTTPError(ROUTE, 302, "", {"Location": location}, io.BytesIO())
    assert cli.main(["search", "--json", "--city", "Sibiu"]) == 4
    assert envelope(capsys)["error"]["code"] == "upstream"
    assert calls == [client.ROBOTS, ROUTE]


def test_global_export_format(setup, capsys):
    assert cli.main(["--format", "csv", "--json", "doctor"]) == 2
    assert envelope(capsys)["error"]["code"] == "usage"



def test_config_example_uses_supported_defaults(setup, capsys):
    _, calls, _ = setup
    example = Path(__file__).resolve().parents[1] / "config.example"
    config_path = client.Settings.load().config
    config_path.parent.mkdir(parents=True)
    config = example.read_text(encoding="utf-8")
    config_path.write_text(config, encoding="utf-8")
    assert cli.main(["doctor", "--json"]) == 0
    data = envelope(capsys)["data"]
    assert data["config"]["exists"]
    assert data["cache_max_age_seconds"] == 3600
    config_path.write_text(config.replace("3600", "7200"), encoding="utf-8")
    assert cli.main(["doctor", "--json"]) == 0
    assert envelope(capsys)["data"]["cache_max_age_seconds"] == 7200
    assert calls == []


@pytest.mark.parametrize("status, low, high", [(429, 50, 70), (503, 0, 5)])  # a block waits a minute at least; a server error as long as it says
def test_retry_after_0_shortens_only_a_server_error(setup, capsys, status, low, high):
    routes, _, _ = setup
    routes[ROUTE] = HTTPError(ROUTE, status, "", {"Retry-After": "0"}, io.BytesIO())
    assert cli.main(["--json", "search", "--city", "sibiu"]) == (5 if status == 429 else 4)
    envelope(capsys)
    left = json.loads((client.Settings.load().state / "http.json").read_text())["cooldown_until"] - client.time.time()
    assert low < left < high


# Chaos matrix: session / cooldown / drift / block cells not covered above.
def test_expired_cooldown_lets_reads_through_again(setup, capsys):
    routes, calls, _ = setup
    routes[ROUTE] = 429
    assert cli.main(["--json", "search", "--city", "sibiu"]) == 5
    envelope(capsys)
    clock = client.Settings.load().state / "http.json"
    state = json.loads(clock.read_text())
    assert state["cooldown_until"] > __import__("time").time() + 80  # Retry-After: 90 is honored
    state["cooldown_until"] = 1
    clock.write_text(json.dumps(state))
    routes[ROUTE] = html(setup[2]["search"])
    assert cli.main(["--json", "search", "--city", "sibiu"]) == 0
    assert envelope(capsys)["ok"] is True


@pytest.mark.parametrize("garbage", ["", "{not json", '"x"'])
def test_corrupt_clock_file_fails_closed_never_ok(setup, capsys, garbage):
    routes, calls, _ = setup
    clock = client.Settings.load().state / "http.json"
    clock.parent.mkdir(parents=True, exist_ok=True)
    clock.write_text(garbage)
    code = cli.main(["--json", "search", "--city", "sibiu"])
    env = json.loads(capsys.readouterr().out)
    assert code != 0 and env["ok"] is False and env["error"]["code"]
    assert ROUTE not in calls


@pytest.mark.parametrize("body", [b"", b"<html></html>", b"\x00\xff garbage"])
@pytest.mark.parametrize("command", [["search", "--city", "sibiu"], ["detail", DETAIL]])
def test_200_without_page_state_is_drift_not_ok(setup, capsys, body, command):
    routes, _, _ = setup
    routes[ROUTE] = routes[DETAIL] = body
    assert cli.main(["--json", *command]) == 4
    env = envelope(capsys)
    assert env["ok"] is False and env["error"]["code"] == "drift"


@pytest.mark.parametrize("status", [500, 503])
def test_server_errors_are_retryable_exit_4(setup, capsys, status):
    routes, _, _ = setup
    routes[ROUTE] = status
    assert cli.main(["--json", "search", "--city", "sibiu"]) == 4
    error = envelope(capsys)["error"]
    assert error["code"] == "upstream" and error["retryable"] is True


def test_jsonl_export_keeps_rows_on_stdout_and_drift_warnings_on_stderr(setup, capsys):
    routes, _, fixture = setup
    fixture["detail"]["ad"]["ad"].pop("externalUrl", None)
    routes[DETAIL] = html(fixture["detail"])
    assert cli.main(["--format", "jsonl", "detail", DETAIL]) == 0
    out, err = capsys.readouterr()
    assert [json.loads(line)["id"] for line in out.splitlines()] == [101]
    assert any("state.ad.ad.externalUrl" in w for w in json.loads(err.splitlines()[-1])["warnings"])


def test_usage_errors_name_the_bad_word_and_the_fix(setup, capsys):
    _, calls, _ = setup
    for argv, token, fix in (
        (["--json", "doctr"], "doctr", "Did you mean `olx --json doctor`?"),
        (["--json", "search", "--cit", "Sibiu"], "--cit", "Did you mean `olx --json search --city Sibiu`?"),
        (["--json", "search", "--deal", "sael"], "sael", "Did you mean `olx --json search --deal sale`?"),
        (["--json", "search", "--zzz"], "--zzz", "Run `olx search --help`."),
    ):
        assert cli.main(argv) == 2
        env = envelope(capsys)
        error = env["error"]
        assert env["outcome"] == "usage" and token in error["message"] and error["next_step"] == fix
    assert not calls


def test_sibling_spellings_are_aliases(setup, capsys):
    _, calls, _ = setup
    assert cli.main(["--json", "search", "--transaction", "sale", "--kind", "apartments", "--city", "Sibiu",
                     "--min-price", "70000", "--max-price", "80000", "--min-surface", "52", "--amount", "5"]) == 0
    assert len(envelope(capsys)["data"]["items"]) == 1
    assert cli.parser().parse_args(["search", "--estate", "houses"]).property == "house"
    assert cli.parser().parse_args(["search", "--category", "land"]).property == "land"
    assert cli.parser().parse_args(["search", "--all-pages"]).all is True and cli.parser().parse_args(["my-ads", "--max", "4"]).limit == 4


def test_fields_projection_and_truncated(setup, capsys):
    _, calls, _ = setup
    assert cli.main(["--json", "search", "--city", "Sibiu", "--fields", "id,price"]) == 0
    data = envelope(capsys)["data"]
    assert set(data["items"][0]) == {"id", "price"} and data["truncated"] is False
    assert cli.main(["--json", "search", "--city", "Sibiu", "--fields", "prise"]) == 2
    error = envelope(capsys)["error"]
    assert "'prise'" in error["message"] and "Did you mean 'price'?" in error["next_step"]


def test_seller_page_reads_card_and_ads(setup, capsys):
    routes, calls, fixture = setup
    ads = fixture["search"]["listing"]["listing"]["ads"]
    state = {"categories": fixture["search"]["categories"],
             "userListing": {"seller": {"data": {"id": 5, "name": "Agent", "is_business": True, "user_ads_url": "https://www.olx.ro/oferte/user/AbC12/", "extra": 1}},
                             "userListing": {"pageNumber": 1, "totalElements": 25, "totalPages": 3, "ads": ads}}}
    routes[client.ORIGIN + "/oferte/user/AbC12/"] = html(state)
    routes[client.ORIGIN + "/oferte/user/AbC12/?page=2"] = html(state)
    assert cli.main(["--json", "seller", "AbC12"]) == 0
    data = envelope(capsys)["data"]
    assert data["seller"] == {"id": 5, "name": "Agent", "created": None, "is_business": True, "last_seen": None,
                              "user_ads_url": "https://www.olx.ro/oferte/user/AbC12/", "type": None}
    assert (data["total"], data["pages"], data["next_cursor"], data["truncated"]) == (25, 3, 2, True) and data["items"][0]["id"] == ads[0]["id"]
    state["userListing"]["userListing"]["ads"] = [ads[0], dict(ads[0], id=102)]
    routes[client.ORIGIN + "/oferte/user/Two22/"] = html(state)
    assert cli.main(["--json", "seller", "Two22", "--limit", "1"]) == 0
    cut = envelope(capsys)["data"]
    assert (len(cut["items"]), cut["truncated"], cut["next_cursor"]) == (1, True, None)  # page 2 would skip the row cut here
    assert cli.main(["--json", "seller", "AbC12", "--cursor", "2"]) == 0 and calls[-1].endswith("/oferte/user/AbC12/?page=2")
    capsys.readouterr()
    routes[client.ORIGIN + "/oferte/user/Bad99/"] = html({"userListing": {}})
    assert cli.main(["--json", "seller", "Bad99"]) == 4
    assert envelope(capsys)["error"]["code"] == "drift"
    assert cli.main(["--json", "seller", "a b"]) == 2
    assert "/oferte/user/" in envelope(capsys)["error"]["message"]
    routes[client.ORIGIN + "/oferte/user/Gone99/"] = 404
    assert cli.main(["--format", "csv", "seller", "Gone99"]) == 0 and capsys.readouterr().out == ""


def paged(routes, fixture, pages):
    """A search of `pages` pages, one distinct ad each, and a detail page for every ad."""
    base, detail = fixture["search"], fixture["detail"]
    ad = base["listing"]["listing"]["ads"][0]
    for n in range(1, pages + 1):
        row = dict(ad, id=1000 + n, url=f"https://www.olx.ro/d/oferta/ad-ID{n}.html")
        state = copy.deepcopy(base)
        state["listing"]["listing"].update(totalPages=pages, totalElements=pages, visibleElements=pages,
                                           pageNumber=n - 1, ads=[row])
        routes[ROUTE + (f"?page={n}" if n > 1 else "")] = html(state)
        page = copy.deepcopy(detail)
        page["ad"]["ad"].update(id=row["id"], url=row["url"])
        routes[row["url"]] = html(page)


@pytest.mark.parametrize("flags, ceiling", [([], 20), (["--all"], 200)])
def test_request_budget_stops_with_a_cursor(setup, capsys, flags, ceiling):
    routes, calls, fixture = setup
    paged(routes, fixture, 300)
    assert cli.main(["search", "--city", "Sibiu", *(flags or ["--limit", "9999"]), "--json"]) == 0
    data = envelope(capsys)["data"]
    assert len(calls) == ceiling  # robots.txt plus ceiling - 1 pages
    assert data["truncated"] and data["max_requests"] == ceiling
    assert data["next_cursor"].endswith(f":{ceiling}:0")
    assert cli.main(["search", "--city", "Sibiu", "--cursor", data["next_cursor"], "--limit", "1", "--json"]) == 0
    assert [r["id"] for r in envelope(capsys)["data"]["items"]] == [1000 + ceiling]


def test_details_spend_the_same_budget(setup, capsys):
    routes, calls, fixture = setup
    paged(routes, fixture, 300)
    assert cli.main(["search", "--city", "Sibiu", "--limit", "9999", "--details", "--json"]) == 0
    data = envelope(capsys)["data"]
    assert len(calls) == 20  # robots.txt, then pages and details alternating
    assert len(data["items"]) == 9
    assert data["next_cursor"].endswith(":10:0") and data["metrics"]["details"] == 9


def test_dry_run_sends_nothing(setup, capsys):
    _, calls, _ = setup
    for flags, estimate, ceiling in ((["--limit", "10"], 1, 20), (["--limit", "40", "--details"], 20, 20), (["--all"], 200, 200)):
        assert cli.main(["search", "--city", "Sibiu", *flags, "--dry-run", "--json"]) == 0
        data = envelope(capsys)["data"]
        assert (data["estimated_requests"], data["max_requests"]) == (estimate, ceiling)
    assert cli.main(["snapshot", "--city", "Sibiu", "--dry-run", "--json"]) == 0
    assert envelope(capsys)["data"]["max_requests"] == 200
    assert calls == []


def test_truncated_snapshot_is_not_saved(setup, capsys):
    routes, calls, fixture = setup
    paged(routes, fixture, 300)
    assert cli.main(["snapshot", "--city", "Sibiu", "--json"]) == 0
    data = envelope(capsys)["data"]
    assert len(calls) == 200 and data["truncated"] and data["next_cursor"] and data["snapshot_id"] is None
    assert cli.main(["diff", "--json"]) == 0
    assert envelope(capsys)["outcome"] == "not_found"
