"""Own-account commands against synthetic responses; curl is replaced, sockets stay disabled."""
import json
import os
import re
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cli_session import NotInstalled, installed

from olx_cli import account, cli, client

CONV = "00000000-0000-4000-8000-000000000001"
ME, THEM = 111, 222
MESSAGE = {"id": "m1", "user_id": THEM, "user_uuid": "u", "created_at": "2026-01-01T10:00:00+00:00",
           "read_at": None, "text": "Is it free?", "attachments": [], "sent_from_mobile": False}
CONVERSATION = {"id": CONV, "user_id": ME, "read_only": False, "archived": False, "unread_count": 1,
                "respondent": {"id": THEM, "name": "Buyer", "type": "buyer", "blocked": False},
                "ad": {"id": 900, "title": "Sample ad", "category": {"id": "1", "type": "real_estate"}},
                "context": {"ignored": "extra fields are dropped"}, "messages": [MESSAGE]}
AD = {"id": 900, "title": "Sample ad", "status": "ACTIVE", "statusCause": "ACTIVE", "price": "12345", "currency": "EUR",
      "priceType": "FIXED", "validTo": "2027-01-01T00:00:00+00:00", "activatedAt": "2026-12-01T00:00:00+00:00",
      "daysToExpire": 25, "editable": True, "canRefreshForFree": False, "photos": ["a", "b"],
      "stats": {"views": 10, "observed": 1, "phones": 2, "status": "OK"}, "messageCounters": {"total": 1, "new": 1},
      "reposting": False}
VIEW = {"id": 900, "category_id": 1167, "courier": False, "city_id": 7, "description": "old text", "person": "Seller",
        "phone": "0700000000", "title": "Sample ad", "private_business": "private", "latitude": 1.0,
        "images": [{"id": 1, "filename": "f1-RO", "rotation": 0, "width": 10, "height": 20, "url": "x;s={width}x{height}"},
                   {"id": 2, "filename": "f2-RO", "rotation": 0, "width": 30, "height": 40, "url": "y;s={width}x{height}"}],
        "parameters": {"m": "50", "price": {"price": 12345, "free": 0, "exchange": 0, "arranged": 1, "budget": 0, "currency": "EUR"}},
        "product_safety_regulation": {"placed_before_2024": False}}


@pytest.fixture
def curl(tmp_path, monkeypatch):
    for suffix in ("CONFIG", "CACHE", "STATE", "DATA"):
        monkeypatch.setenv(f"XDG_{suffix}_HOME", str(tmp_path / suffix.lower()))
    monkeypatch.setattr(account.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(tmp_path / "no-chrome"))  # never the real one
    settings = client.Settings.load()
    client.json_write(account.auth_file(settings), {"access_token": "SECRET-TOKEN", "expires_at": time.time() + 600})
    seen = []
    routes = {}

    class Done:
        def __init__(self, status, body):
            to = body.get("redirect", "") if isinstance(body, dict) else ""
            text = body if isinstance(body, str) else "Found." if to else json.dumps(body) if body is not None else ""
            self.stdout = text.encode() + b"\n" + f"{status} {to}".encode()

    def run(argv, input, capture_output, timeout):
        assert argv == ["curl", "-K", "-"]  # secrets travel on stdin only
        config = input.decode()
        url = re.search(r'^url = "(.*)"$', config, re.M)[1]
        method = re.search(r"^request = (\w+)$", config, re.M)[1]
        body = re.search(r'^data-raw = "(.*)"$', config, re.M)
        headers = dict(re.findall(r'^header = "([^:]+): (.*)"$', config, re.M))
        seen.append({"method": method, "url": url, "headers": headers,
                     "body": json.loads(body[1].replace('\\"', '"').replace("\\\\", "\\")) if body else None})
        reply = routes[(method, url.split("?")[0])]
        return Done(*(reply(seen[-1]) if callable(reply) else reply))

    monkeypatch.setattr(account.subprocess, "run", run)
    return seen, routes


def run_cli(capsys, *argv):
    code = cli.main(["--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_auth_status_and_expired_token(curl, capsys):
    code, env = run_cli(capsys, "auth-status")
    assert code == 0 and env["data"]["logged_in"] is True and "SECRET" not in json.dumps(env)
    client.json_write(account.auth_file(client.Settings.load()), {"access_token": "x", "expires_at": 1})
    code, env = run_cli(capsys, "chats")
    assert (code, env["error"]["code"]) == (3, "auth_required")
    assert curl[0] == []


def test_chats_and_chat_read(curl, capsys):
    seen, routes = curl
    routes[("GET", account.CHAT + "/api/conversations")] = (200, {"data": [CONVERSATION], "metadata": {"total_elements": 1}})
    code, env = run_cli(capsys, "chats", "--unread")
    row = env["data"]["items"][0]
    assert code == 0 and env["data"]["total"] == 1
    assert (row["id"], row["ad_id"], row["unread_count"], row["last_message"]["from"]) == (CONV, 900, 1, "them")
    assert "context" not in row
    assert seen[-1]["url"].endswith("?archived=0&my_ads=1&offset=0&unread=1")
    assert seen[-1]["headers"]["Authorization"] == "Bearer SECRET-TOKEN" and seen[-1]["headers"]["X-Api-Version"] == "2"
    routes[("GET", f"{account.CHAT}/api/conversations/{CONV}")] = (200, {"data": CONVERSATION})
    code, env = run_cli(capsys, "chat", CONV)
    assert env["data"]["items"][0]["text"] == "Is it free?"
    routes[("GET", f"{account.CHAT}/api/conversations/{CONV}")] = (404, {"message": "Not Found"})
    code, env = run_cli(capsys, "chat", CONV)
    assert (code, env["outcome"]) == (0, "not_found")


def test_reply_previews_until_confirmed(curl, capsys):
    seen, routes = curl
    routes[("POST", f"{account.CHAT}/api/conversations/{CONV}/messages")] = (201, {"data": {"id": "m2"}})
    for extra in ((), ("--confirm", "--dry-run")):
        code, env = run_cli(capsys, "reply", CONV, "--text", "Yes, it is", *extra)
        assert (code, env["outcome"]) == (0, "preview") and seen == []
        request = env["data"]["requests"][0]
        assert request["body"]["message"]["text"] == "Yes, it is" and request["url"].endswith(f"{CONV}/messages")
        assert "Authorization" not in request["headers"]
    code, env = run_cli(capsys, "reply", CONV, "--text", "Yes, it is", "--confirm")
    assert env["outcome"] == "sent" and seen[0]["body"]["message"]["text"] == "Yes, it is"
    assert re.fullmatch(r"[0-9a-f-]{36}", seen[0]["body"]["message"]["message_id"])
    code, env = run_cli(capsys, "reply", CONV, "--text", " ")
    assert code == 2


def test_ads_and_ad(curl, capsys):
    seen, routes = curl
    routes[("POST", account.GRAPHQL)] = lambda r: (200, {"data": {"myAds": (
        {"ad": AD} if r["body"]["operationName"] == "Ad" else {"ads": {"totalCount": 1, "items": [AD]}})}})
    routes[("GET", f"{client.ORIGIN}/api/v1/offers/900/posting-view/")] = (200, {"data": VIEW})
    code, env = run_cli(capsys, "my-ads", "--status", "waiting")
    row = env["data"]["items"][0]
    assert (row["status"], row["days_to_expire"], row["views"], row["messages_new"]) == ("ACTIVE", 25, 10, 1)
    assert seen[-1]["body"]["variables"]["filters"]["status"] == "WAITING" and seen[-1]["headers"]["site"] == "olxro"
    code, env = run_cli(capsys, "my-ad", "900")
    assert [i["filename"] for i in env["data"]["images"]] == ["f1-RO", "f2-RO"] and env["data"]["description"] == "old text"


def test_stats_per_day(curl, capsys):
    seen, routes = curl
    history = {"period": {"from": "2000-01-01T00:00:00+0000", "to": "2000-01-31T00:00:00+0000"},
               "statistics": [{"date": "2000-01-10T00:00:00+0000", "page_views": 5, "messages": 0},
                              {"date": "2000-01-11T00:00:00+0000", "page_views": 7, "messages": 2}]}
    routes[("POST", account.GRAPHQL)] = (200, {"data": {"myAds": {"statsHistory": history}}})
    code, env = run_cli(capsys, "stats", "900")
    assert seen[-1]["body"]["variables"] == {"adId": "900"}
    assert env["data"]["days"][1] == {"date": "2000-01-11", "views": 7, "conversations": 2}
    assert (env["data"]["from"], env["data"]["totals"]) == ("2000-01-01", {"views": 12, "conversations": 2})
    routes[("POST", account.GRAPHQL)] = (200, {"data": {"myAds": {"statsHistory": None}}})
    assert run_cli(capsys, "stats", "901")[1]["outcome"] == "not_found"


def edit_routes(routes):
    routes[("GET", f"{client.ORIGIN}/api/v1/offers/900/posting-view/")] = (200, {"data": VIEW})
    routes[("GET", f"{client.ORIGIN}/api/v1/users/me/")] = (200, {"data": {"email": "owner@example.invalid"}})
    routes[("POST", account.GRAPHQL)] = (200, {"data": {"myAds": {"ad": {"id": 900, "reposting": False}}}})
    routes[("PUT", f"{account.POSTING}/api/v2/offers/900")] = (200, {"data": {"id": 900}})


def test_edit_ad_preview_builds_the_exact_put(curl, capsys):
    seen, routes = curl
    edit_routes(routes)
    code, env = run_cli(capsys, "edit-ad", "900", "--price", "90000", "--description", "new text", "--photo-order", "2,1")
    assert (code, env["outcome"]) == (0, "preview")
    put = env["data"]["requests"][-1]
    assert [s["method"] for s in seen] == ["GET", "GET", "POST"]  # reads only: nothing was written
    assert put["method"] == "PUT" and put["url"] == f"{account.POSTING}/api/v2/offers/900"
    assert list(put["body"]) == ["brand", "lang", "category_id", "courier", "city_id", "description", "email", "parameters",
                                 "person", "phone", "images", "title", "private_business", "components_data",
                                 "product_safety_regulation"]
    body = put["body"]
    assert body["parameters"]["price"]["price"] == "90000" and body["description"] == "new text"
    assert [i["filename"] for i in body["images"]] == ["f2-RO", "f1-RO"]
    assert body["images"][0]["url"] == "https://frankfurt.apollo.olxcdn.com:443/v1/files/f2-RO/image"
    assert body["components_data"] == {"reposting": {"action": "ad_changed", "data": '{"reposting":false}'}}
    assert put["headers"]["postingId"] and "Authorization" not in put["headers"]


def test_edit_ad_confirm_sends_only_the_put(curl, capsys):
    seen, routes = curl
    edit_routes(routes)
    code, env = run_cli(capsys, "edit-ad", "900", "--price", "1", "--confirm")
    assert env["outcome"] == "sent" and seen[-1]["method"] == "PUT" and seen[-1]["body"]["parameters"]["price"]["price"] == "1"
    assert [s["method"] for s in seen].count("PUT") == 1


def test_edit_ad_photo_one_steps_and_validation(curl, tmp_path, capsys):
    seen, routes = curl
    edit_routes(routes)
    code, env = run_cli(capsys, "edit-ad", "900", "--photo-1", str(png(tmp_path)))
    steps = env["data"]["requests"]
    assert [(s["method"], s["url"]) for s in steps] == [
        ("POST", client.ORIGIN + "/api/v1/apollo/token"), ("POST", account.APOLLO),
        ("PUT", account.POSTING + "/api/v2/offers/900")]
    assert steps[-1]["body"]["images"][0]["width"] == 640 and steps[-1]["body"]["images"][0]["filename"].startswith("<")
    assert run_cli(capsys, "edit-ad", "900")[0] == 2
    assert run_cli(capsys, "edit-ad", "900", "--photo-order", "1,1")[0] == 2


def test_blocked_response_sets_cooldown(curl, capsys):
    seen, routes = curl
    routes[("GET", f"{account.CHAT}/api/conversations")] = (403, None)
    code, env = run_cli(capsys, "chats")
    assert (code, env["error"]["code"]) == (5, "blocked")
    code, env = run_cli(capsys, "chats")
    assert (code, env["error"]["code"]) == (5, "cooldown") and len(seen) == 1


def test_expired_session_is_exit_3(curl, capsys):
    seen, routes = curl
    routes[("GET", f"{account.CHAT}/api/conversations")] = (401, None)
    assert run_cli(capsys, "chats")[0] == 3


def png(tmp_path):
    path = tmp_path / "p.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + (640).to_bytes(4, "big") + (480).to_bytes(4, "big") + b"\0" * 8)
    return path


def test_failed_write_after_sending_is_flagged(curl, capsys):
    seen, routes = curl
    url = ("POST", f"{account.CHAT}/api/conversations/{CONV}/messages")
    for reply in ((200, "<html>not json</html>"), (0, None), (502, None), (302, None)):
        routes[url] = reply
        code, env = run_cli(capsys, "reply", CONV, "--text", "hi", "--confirm")
        assert code == 6 and env["error"]["write_happened"] == "unknown" and env["error"]["retryable"] is False, reply
        assert "may have been applied" in env["error"]["next_step"]
    routes[url] = timeout
    code, env = run_cli(capsys, "reply", CONV, "--text", "hi", "--confirm")
    assert (code, env["error"]["code"], env["error"]["write_happened"]) == (6, "upstream", "unknown")
    routes[url] = (400, {"error": "bad"})  # refused outright: nothing was applied
    code, env = run_cli(capsys, "reply", CONV, "--text", "hi", "--confirm")
    assert (env["error"]["code"], env["error"]["write_happened"]) == ("rejected", False)


@pytest.mark.parametrize("answer", [(403, None), (429, None), (403, {"error": "forbidden"}), (429, {"error": "x"})])
def test_a_write_olx_blocks_is_unconfirmed(curl, capsys, answer):
    """A 403 has come back for a change that was applied."""
    seen, routes = curl
    edit_routes(routes)
    routes[("POST", f"{account.CHAT}/api/conversations/{CONV}/messages")] = routes[("PUT", f"{account.POSTING}/api/v2/offers/900")] = answer
    for argv, look in ((("reply", CONV, "--text", "hi"), f"olx chat {CONV}"), (("edit-ad", "900", "--price", "1"), "olx my-ad 900")):
        client.json_write(client.Settings.load().state / "http.json", {})  # no cooldown yet
        code, env = run_cli(capsys, *argv, "--confirm")
        error = env["error"]
        assert (code, env["outcome"], error["code"], error["write_happened"], error["retryable"]) == (6, "unconfirmed", "upstream", "unknown", False)
        assert look in error["next_step"]
        assert (client.json_read(client.Settings.load().state / "http.json").get("cooldown_until", 0) > time.time()) == (answer != (403, {"error": "forbidden"}))
    assert [s["method"] for s in seen].count("PUT") == 1


@pytest.mark.parametrize("stop", ["disk", "bug", "interrupt", "sigterm", "error-200"])
def test_whatever_stops_the_command_once_the_write_left_is_unconfirmed(curl, capsys, monkeypatch, stop):
    seen, routes = curl

    def reply(request):
        if stop == "sigterm":
            os.kill(os.getpid(), signal.SIGTERM)
        if stop in ("bug", "interrupt"):
            raise ZeroDivisionError if stop == "bug" else KeyboardInterrupt
        if stop == "disk":
            monkeypatch.setattr(client, "json_write", lambda *_: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        return 200, {"errors": [{"message": "x"}]} if stop == "error-200" else {}
    routes[("POST", f"{account.CHAT}/api/conversations/{CONV}/messages")] = reply
    old = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(RuntimeError("nobody turned SIGTERM into an envelope")))
    try:
        code, env = run_cli(capsys, "reply", CONV, "--text", "hi", "--confirm")
        assert (code, env["outcome"], env["error"]["code"], env["error"]["write_happened"]) == (6, "unconfirmed", "upstream", "unknown"), env
        assert f"olx chat {CONV}" in env["error"]["next_step"] and len(seen) == 1
        if stop in ("bug", "interrupt", "sigterm"):  # the same stop in a read wrote nothing
            routes[("GET", f"{account.CHAT}/api/conversations")] = reply
            code, env = run_cli(capsys, "chats")
            assert (code, env["error"]["code"], env["error"]["write_happened"]) == (1, "local_error", False)
    finally:
        signal.signal(signal.SIGTERM, old)


def test_a_cooldown_that_was_already_running_sent_nothing(curl, capsys):
    seen, _ = curl
    client.json_write(client.Settings.load().state / "http.json", {"last": 0, "cooldown_until": time.time() + 600, "exit_code": 5})
    code, env = run_cli(capsys, "reply", CONV, "--text", "hi", "--confirm")
    assert (code, env["error"]["code"], env["error"]["write_happened"], seen) == (5, "cooldown", False, [])


def test_every_list_says_whether_it_was_cut(curl, capsys):
    seen, routes = curl
    cut = lambda *argv: tuple(run_cli(capsys, *argv)[1]["data"][key] for key in ("truncated", "next_cursor"))
    routes[("GET", account.CHAT + "/api/conversations")] = (200, {"data": [CONVERSATION], "metadata": {"total_elements": 3}})
    assert cut("chats") == (True, 1) and cut("chats", "--cursor", "2") == (False, None) and "offset=2" in seen[-1]["url"]
    routes[("GET", account.CHAT + "/api/conversations")] = (200, {"data": [], "metadata": {"total_elements": 3}})
    assert cut("chats") == (True, None)  # an empty page never sends the caller round in circles
    routes[("POST", account.GRAPHQL)] = (200, {"data": {"myAds": {"ads": {"totalCount": 2, "items": [AD]}}}})
    assert cut("my-ads", "--limit", "1") == (True, 1) and cut("my-ads", "--cursor", "1") == (False, None)
    routes[("GET", f"{O}/api/v1/users/me/")] = (200, {"data": ME_ROW})
    routes[("GET", f"{O}/api/v1/invoicing/invoiceslist/")] = (200, {"data": {"invoices": [{"id": 1}, {"id": 2}], "total_items": 5}})
    assert cut("invoices") == (True, None)
    routes[("GET", f"{account.HUB}/notifications")] = (200, [{"id": "n1"}])
    routes[("GET", f"{account.HUB}/notifications/newNotificationCount")] = (200, 3)
    assert cut("notifications", "--limit", "1") == (True, None) and cut("notifications", "--limit", "2") == (False, None)
    routes[("GET", f"{O}/api/v1/users/me/paid-products/")] = (200, {"data": []})
    assert cut("packages") == (False, None)
    asked = len(seen)
    for name, flag in (("invoices", "--offset"), ("notifications", "--cursor")):  # both answered the first rows again
        code, env = run_cli(capsys, name, flag, "2")
        assert code == 2 and "--limit" in env["error"]["message"] and len(seen) == asked


def test_photo_one_on_an_ad_without_photos(curl, tmp_path, capsys):
    seen, routes = curl
    edit_routes(routes)
    routes[("GET", f"{client.ORIGIN}/api/v1/offers/900/posting-view/")] = (200, {"data": {**VIEW, "images": []}})
    code, env = run_cli(capsys, "edit-ad", "900", "--photo-1", str(png(tmp_path)))
    assert code == 0 and len(env["data"]["requests"][-1]["body"]["images"]) == 1


def test_confirmed_photo_path_uploads_then_puts(curl, tmp_path, capsys, monkeypatch):
    seen, routes = curl
    edit_routes(routes)
    routes[("POST", client.ORIGIN + "/api/v1/apollo/token")] = (200, {"data": {"token": "APOLLO-TOKEN", "expiry": "1"}})
    routes[("POST", account.APOLLO)] = (200, {"data": {"filename": "uploaded-RO"}})
    code, env = run_cli(capsys, "edit-ad", "900", "--photo-1", str(png(tmp_path)), "--confirm")
    assert env["outcome"] == "sent"
    writes = [(s["method"], s["url"]) for s in seen if not (s["method"] == "GET" or s["url"] == account.GRAPHQL)]
    assert writes == [("POST", client.ORIGIN + "/api/v1/apollo/token"), ("POST", account.APOLLO),
                      ("PUT", account.POSTING + "/api/v2/offers/900")]
    upload = next(s for s in seen if s["url"] == account.APOLLO)
    assert upload["headers"]["Authorization"] == "Bearer APOLLO-TOKEN" and upload["headers"]["Content-Type"] == "image/png"
    images = seen[-1]["body"]["images"]
    assert images[0]["filename"] == "uploaded-RO" and images[0]["url"].endswith("/uploaded-RO/image")
    assert [i["filename"] for i in images[1:]] == ["f2-RO"]


def test_expired_token_renews_itself_with_the_refresh_token(curl, capsys):
    seen, routes = curl
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "R1"})
    routes[("POST", account.AUTH)] = (200, {"access_token": "NEW", "refresh_token": "R2", "expires_in": 1200})
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = (200, {"data": {
        "active": {"read": 1, "unread": 0}, "buying": {"read": 0, "unread": 0}, "selling": {"read": 1, "unread": 0}}})
    code, env = run_cli(capsys, "counters")
    assert code == 0 and env["data"]["selling"] == {"read": 1, "unread": 0}
    assert seen[0]["url"] == account.AUTH and seen[0]["body"] == {
        "grant_type": "refresh_token", "client_id": account.CLIENT_ID, "refresh_token": "R1"}
    assert "Authorization" not in seen[0]["headers"] and seen[1]["headers"]["Authorization"] == "Bearer NEW"
    saved = client.json_read(path)  # rotation: the new refresh token replaces the old one
    assert (saved["access_token"], saved["refresh_token"]) == ("NEW", "R2")
    assert run_cli(capsys, "auth-status")[1]["data"]["renews_itself"] is True


def test_refused_refresh_is_a_login_error_not_a_cooldown(curl, capsys):
    seen, routes = curl
    client.json_write(account.auth_file(client.Settings.load()), {"access_token": "OLD", "expires_at": 1, "refresh_token": "R1"})
    routes[("POST", account.AUTH)] = (403, {"error": "invalid_grant", "error_description": "Unknown or invalid refresh token."})
    code, env = run_cli(capsys, "chats")
    assert (code, env["error"]["code"]) == (3, "auth_required")
    assert client.json_read(client.Settings.load().state / "http.json").get("cooldown_until") is None
    client.json_write(account.auth_file(client.Settings.load()), {"access_token": "OLD", "expires_at": 1})
    assert run_cli(capsys, "chats")[0] == 3 and len(seen) == 1  # no refresh token: nothing is sent at all


def test_profiles_use_separate_token_files(curl, capsys):
    seen, routes = curl
    client.json_write(account.auth_file(client.Settings.load(), "shop"), {"access_token": "SHOP", "expires_at": time.time() + 600})
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = (200, {"data": {"active": {}, "buying": {}, "selling": {}}})
    assert run_cli(capsys, "counters", "--profile", "shop")[0] == 0
    assert seen[-1]["headers"]["Authorization"] == "Bearer SHOP"
    assert run_cli(capsys, "counters", "--profile", "../x")[0] == 2


ME_URL = ("GET", f"{client.ORIGIN}/api/v1/users/me/")
GRANT = {"access_token": "NEW", "refresh_token": "R2", "expires_in": 1200}


def grants(seen):
    """The refresh tokens that left, in order."""
    return [s["body"]["refresh_token"] for s in seen if s["url"] == account.AUTH]


def test_a_named_login_leaves_the_default_token_file_alone(curl, monkeypatch, tmp_path, capsys):
    seen, routes = curl
    default = account.auth_file(client.Settings.load())
    before = default.read_bytes()
    routes[("POST", account.AUTH)] = (0, None)
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("EXPIRED", "CR1", -50)])))
    code = run_cli(capsys, "auth-login", "--profile", "shop")[0]
    assert default.read_bytes() == before
    assert code == 3 and seen == []  # nothing says whose session an expired one is
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path / "2", [entry("SHOP", "CR1", 900)])))
    routes[ME_URL] = (200, {"data": {"id": 7}})
    code, env = run_cli(capsys, "auth-login", "--profile", "shop")
    assert code == 0 and env["data"]["account"] == 7 and default.read_bytes() == before
    assert run_cli(capsys, "auth-status")[1]["data"].keys() == {"logged_in", "seconds_left", "renews_itself", "saved_utc", "file"}


def test_a_chrome_token_goes_to_one_profile_only(curl, monkeypatch, tmp_path, capsys):
    seen, routes = curl
    client.json_write(account.auth_file(client.Settings.load()), {"access_token": "OLD", "expires_at": 1})
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("EXPIRED", "CR1", -50)])))
    routes[("POST", account.AUTH)] = (0, None)
    assert run_cli(capsys, "counters")[0] == 4 and grants(seen) == ["CR1"]
    run_cli(capsys, "auth-login", "--profile", "shop")
    assert grants(seen) == ["CR1"]
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path / "2", [entry("SHOP", "CR2", 900)])))
    routes[ME_URL] = (200, {"data": {"id": 7}})
    assert run_cli(capsys, "auth-login", "--profile", "shop")[0] == 0
    assert run_cli(capsys, "counters")[0] == 3 and run_cli(capsys, "auth-login")[0] == 3  # CR2 is the shop's: the default would send it too


def test_a_named_profile_never_becomes_another_account(curl, monkeypatch, tmp_path, capsys):
    seen, routes = curl
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("SOMEONE-ELSE", "CR1", 900)])))
    path = account.auth_file(client.Settings.load(), "shop")
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "account": 7})
    before = path.read_bytes()
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = (200, {"data": {"active": {}, "buying": {}, "selling": {}}})
    code, env = run_cli(capsys, "counters", "--profile", "shop")
    assert (code, seen) == (3, []) and "olx auth-login --profile shop" in env["error"]["next_step"]
    routes[ME_URL] = (200, {"data": {"id": 8}})
    code, env = run_cli(capsys, "auth-login", "--profile", "shop")
    assert (code, env["error"]["code"]) == (3, "wrong_account") and "account 8" in env["error"]["message"] and "account 7" in env["error"]["next_step"]
    assert seen[-1]["headers"]["Authorization"] == "Bearer SOMEONE-ELSE" and path.read_bytes() == before
    routes[ME_URL] = (200, {"data": {"id": 7}})
    assert run_cli(capsys, "auth-login", "--profile", "shop")[0] == 0
    client.json_write(path, {**client.json_read(path), "expires_at": 1})
    routes[("POST", account.AUTH)] = (200, GRANT)
    assert run_cli(capsys, "counters", "--profile", "shop")[0] == 0 and client.json_read(path)["account"] == 7  # a renewal keeps it


COUNTERS = (200, {"data": {"active": {}, "buying": {}, "selling": {}}})


@pytest.mark.parametrize("answer", [(0, None), (502, None), (429, None), (200, "<html>"), "timeout", "no curl"])
def test_the_saved_renewal_token_survives_an_outage(curl, capsys, answer):
    """The Chrome session cannot help: only the saved token brings the account back."""
    seen, routes = curl
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "R1"})
    before = path.read_bytes()

    def fail(request):
        assert path.read_bytes() == before  # a kill while curl runs finds the token too
        if answer == "timeout":
            timeout(request)
        if answer == "no curl":
            raise FileNotFoundError("curl")
        return answer
    routes[("POST", account.AUTH)] = fail
    assert run_cli(capsys, "counters")[0] != 0 and path.read_bytes() == before
    client.json_write(client.Settings.load().state / "http.json", {})
    routes[("POST", account.AUTH)] = (200, GRANT)
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    assert run_cli(capsys, "counters")[0] == 0 and grants(seen) == ["R1", "R1"] and client.json_read(path)["refresh_token"] == "R2"


def sign_in(monkeypatch, value="SESSION"):
    """The sign-in cookie of the user's Chrome (`value` None: signed out)."""
    cookies = [{"name": "auth0", "value": value}, {"name": "did", "value": "D"}] if value else []
    monkeypatch.setattr(account, "chrome_cookies", lambda profile, domain: cookies)


def silent(routes, outcome="code=C1"):
    """/authorize answers with a redirect that carries the state it was sent."""
    routes[("GET", account.AUTHORIZE)] = lambda r: (302, {"redirect": f"{account.REDIRECT}?{outcome}&state=" + re.search(r"state=([^&]+)", r["url"])[1]})


def refused_then_granted(routes):
    routes[("POST", account.AUTH)] = lambda r: (403, {"error": "invalid_grant", "error_description": "Unknown or invalid refresh token."}) if r["body"]["grant_type"] == "refresh_token" else (200, GRANT)


def test_a_refresh_token_that_died_is_replaced_from_the_sign_in_without_a_browser(curl, monkeypatch, capsys):
    seen, routes = curl
    sign_in(monkeypatch)
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "DEAD"})
    refused_then_granted(routes)
    silent(routes)
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    code, env = run_cli(capsys, "counters")
    assert code == 0 and "SESSION" not in json.dumps(env)
    ask, swap = seen[1], seen[2]["body"]
    assert ask["headers"]["Cookie"] == "auth0=SESSION" and "prompt=none" in ask["url"] and (swap["grant_type"], swap["code"]) == ("authorization_code", "C1")
    saved = client.json_read(path)
    assert (saved["access_token"], saved["refresh_token"], saved["sign_in"]) == ("NEW", "R2", {"auth0": "SESSION"})
    assert len(saved["refused"]) == 1 and saved["refused"][0].endswith("refresh_token: HTTP 403 invalid_grant Unknown or invalid refresh token.")
    sign_in(monkeypatch, None)  # Chrome signs out: the saved sign-in still serves
    client.json_write(path, {**saved, "expires_at": 1})
    assert run_cli(capsys, "counters")[0] == 0 and run_cli(capsys, "auth-status")[1]["data"]["signs_in_again"]


@pytest.mark.parametrize("answer", [(403, "<html><title>Just a moment...</title>"), (200, "<html><title>Just a moment...</title>")])
@pytest.mark.parametrize("step", ["token", "authorize"])
def test_a_captcha_stops_is_said_and_is_tried_again_after_the_cooldown(curl, monkeypatch, capsys, step, answer):
    """A challenge says nothing about the session: it must not leave the account stopped until somebody signs in again."""
    seen, routes = curl
    sign_in(monkeypatch)
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "R1"})
    if step == "token":
        routes[("POST", account.AUTH)] = answer
    else:
        refused_then_granted(routes)
        routes[("GET", account.AUTHORIZE)] = answer
    code, env = run_cli(capsys, "counters")
    assert (code, env["error"]["code"]) == (5, "blocked") and "challenge" in env["error"]["message"], env
    assert "stopped" not in client.json_read(path)
    sent = len(seen)
    assert run_cli(capsys, "counters")[1]["error"]["code"] == "cooldown" and len(seen) == sent  # it stops
    client.json_write(client.Settings.load().state / "http.json", {})  # the cooldown is over
    routes[("POST", account.AUTH)] = (200, GRANT)
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    assert run_cli(capsys, "counters")[0] == 0


def test_every_request_is_added_to_the_shared_count(curl, capsys, tmp_path):
    seen, routes = curl
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    assert run_cli(capsys, "counters")[0] == 0
    assert len(json.loads((tmp_path / "counts/olx.json").read_text())) == len(seen) == 1
    (tmp_path / "counts/olx.json").write_text("not json")  # what cannot be counted is not sent
    assert run_cli(capsys, "counters")[1]["error"]["code"] == "local_error" and len(seen) == 1


@pytest.mark.parametrize("answer", ["login_required", (200, "<html><form>password</form>")])
def test_a_refusal_is_tried_once_until_the_sign_in_changes(curl, monkeypatch, capsys, answer):
    seen, routes = curl
    sign_in(monkeypatch)
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "DEAD"})
    refused_then_granted(routes)
    if answer == "login_required":
        silent(routes, "error=login_required")
    else:
        routes[("GET", account.AUTHORIZE)] = answer
    assert run_cli(capsys, "counters")[0] == 3 and len(seen) == 2
    assert client.json_read(path)["refresh_token"] == "DEAD"
    client.json_write(client.Settings.load().state / "http.json", {})
    code, env = run_cli(capsys, "counters")
    assert (code, env["error"]["code"], len(seen)) == (3, "auth_required", 2)  # nothing more is sent
    assert "HTTP 403 invalid_grant" in env["error"]["message"] and "DEAD" not in env["error"]["message"]
    assert answer != "login_required" or "sign-in cookie: no code login_required" in env["error"]["message"]
    sign_in(monkeypatch, "SIGNED-IN-AGAIN")
    silent(routes)
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    assert run_cli(capsys, "counters")[0] == 0 and "stopped" not in client.json_read(path)


def test_an_outage_at_the_sign_in_stops_nothing(curl, monkeypatch, capsys):
    seen, routes = curl
    sign_in(monkeypatch)
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "DEAD"})
    refused_then_granted(routes)
    routes[("GET", account.AUTHORIZE)] = (502, None)
    assert run_cli(capsys, "counters")[0] == 4 and "stopped" not in client.json_read(path)
    silent(routes)
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    assert run_cli(capsys, "counters")[0] == 0


def test_a_named_profile_keeps_its_own_sign_in(curl, monkeypatch, capsys):
    seen, routes = curl
    refused_then_granted(routes)
    silent(routes)
    routes[ME_URL] = (200, {"data": {"id": 7}})
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    sign_in(monkeypatch)
    code, env = run_cli(capsys, "auth-login", "--profile", "shop")  # nothing in Local Storage: the sign-in alone is enough
    assert code == 0 and env["data"]["account"] == 7
    path = account.auth_file(client.Settings.load(), "shop")
    client.json_write(path, {**client.json_read(path), "expires_at": 1})
    sign_in(monkeypatch, "ANOTHER-ACCOUNT")
    before = len(seen)
    assert run_cli(capsys, "counters", "--profile", "shop")[0] == 0
    assert seen[before + 1]["headers"]["Cookie"] == "auth0=SESSION"
    client.json_write(path, {**client.json_read(path), "expires_at": 1, "account": 8})
    assert run_cli(capsys, "counters", "--profile", "shop")[0] == 3  # its cookie answers another account: nothing is saved as this one
    before = path.read_bytes()
    code, env = run_cli(capsys, "auth-login", "--profile", "shop")
    assert (code, env["error"]["code"]) == (3, "wrong_account") and path.read_bytes() == before


def test_a_taken_chrome_session_drops_the_sign_in_saved_for_another(curl, monkeypatch, tmp_path, capsys):
    """Chrome's cookies read empty: account A's saved cookie must not stay with account B's session."""
    seen, routes = curl
    sign_in(monkeypatch, None)
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("B", "BR", 900)])))
    path = account.auth_file(client.Settings.load())
    old = {"access_token": "A", "expires_at": 1, "sign_in": {"auth0": "COOKIE-A"}}
    client.json_write(path, old)
    assert run_cli(capsys, "auth-login")[0] == 0 and not client.json_read(path)["sign_in"]
    client.json_write(path, old)
    silent(routes, "error=login_required")  # A's cookie is refused, so the renewal takes the tab's session
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    assert run_cli(capsys, "counters")[0] == 0 and not client.json_read(path)["sign_in"]


def test_a_login_that_signs_in_by_cookie_keeps_the_used_tab_token(curl, monkeypatch, tmp_path, capsys):
    seen, routes = curl
    sign_in(monkeypatch)
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("EXPIRED", "CR1", -50)])))
    refused_then_granted(routes)
    silent(routes)
    assert run_cli(capsys, "auth-login")[0] == 0 and run_cli(capsys, "auth-login")[0] == 0
    assert [s["body"].get("refresh_token") for s in seen if s["url"] == account.AUTH].count("CR1") == 1


def test_a_renewal_without_a_new_token_keeps_the_old_one(curl, capsys):
    _, routes = curl
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "R1"})
    routes[("POST", account.AUTH)] = (200, {"access_token": "NEW"})
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    assert run_cli(capsys, "counters")[0] == 0 and client.json_read(path)["refresh_token"] == "R1"


@pytest.mark.parametrize("broken", ["", '{"a', "null", "[]"])
def test_a_broken_file_of_another_profile_does_not_stop_the_default(curl, monkeypatch, tmp_path, capsys, broken):
    _, routes = curl
    settings = client.Settings.load()
    client.json_write(account.auth_file(settings), {"access_token": "OLD", "expires_at": 1})
    account.auth_file(settings, "shop").write_text(broken)
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("EXPIRED", "CR1", -50)])))
    routes[("POST", account.AUTH)] = (200, GRANT)
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = COUNTERS
    code, env = run_cli(capsys, "counters")
    assert code == 0 and "auth-shop.json" in env["data"]["warnings"][0]


def test_logins_and_renewals_at_once_send_a_token_once(curl, monkeypatch, tmp_path):
    seen, routes = curl
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("EXPIRED", "CR1", -50)])))
    settings = client.Settings.load()
    client.json_write(account.auth_file(settings), {"access_token": "OLD", "expires_at": 1})
    routes[("POST", account.AUTH)] = (200, GRANT)

    def start(work, profile):
        one = client.Client(settings)
        one.profile = profile
        try:
            work(one)
        except client.Failure as exc:
            assert exc.exit_code == 3
    with ThreadPoolExecutor() as pool:
        with client.Client(settings).gate():  # hold every request until all of them have read the files
            jobs = [pool.submit(start, *job) for job in ((account.token, None), (account.auth_from_chrome, None), (account.auth_from_chrome, "shop")) * 2]
            threading.Event().wait(0.3)
        for job in jobs:
            job.result()
    assert grants(seen) == ["CR1"]


def test_mark_read_and_ad_action_preview_then_send(curl, capsys):
    seen, routes = curl
    routes[("POST", f"{account.CHAT}/api/conversations/{CONV}/read")] = (200, {})
    routes[("POST", account.GRAPHQL)] = (200, {"data": {"myAds": {"updateAd": {"adId": 900, "status": "SUCCESS"}}}})
    code, env = run_cli(capsys, "mark-read", CONV)
    assert env["outcome"] == "preview" and seen == []
    assert re.fullmatch(r"[0-9a-f-]{36}", env["data"]["requests"][0]["body"]["event_uuid"])
    assert run_cli(capsys, "mark-read", CONV, "--confirm")[1]["outcome"] == "sent"
    code, env = run_cli(capsys, "ad-action", "900", "remove")
    body = env["data"]["requests"][0]["body"]
    assert env["outcome"] == "preview" and body["variables"] == {"adId": 900, "action": "REMOVE"} and len(seen) == 1
    assert run_cli(capsys, "ad-action", "900", "finish", "--confirm")[1]["outcome"] == "sent"
    assert seen[-1]["body"]["variables"]["action"] == "FINISH"
    assert run_cli(capsys, "ad-action", "900", "explode")[0] == 2


def update_ad(**fields):
    return 200, {"data": {"myAds": {"updateAd": {"adId": 900, "status": None, "message": None, "activateResult": None, **fields}}}}


@pytest.mark.parametrize("reply", [update_ad(status="FAILED", message="Limit reached"), update_ad(status="LIMIT_ERROR", message="Limit reached"),
                                   update_ad(activateResult={"status": "error", "code": "error_payment_required"}, message="Limit reached")])
def test_an_ad_action_olx_refuses_is_not_sent(curl, capsys, reply):
    seen, routes = curl
    routes[("POST", account.GRAPHQL)] = reply
    code, env = run_cli(capsys, "ad-action", "900", "activate", "--confirm")
    assert (code, env["ok"], env["error"]["code"], env["error"]["write_happened"]) == (4, False, "rejected", False)
    assert "Limit reached" in env["error"]["message"] and len(seen) == 1


def timeout(request):
    raise subprocess.TimeoutExpired("curl", 90)


@pytest.mark.parametrize("reply", [(200, {"errors": [{"message": "downstream timeout"}]}), (200, {"data": {"myAds": {"updateAd": None}}}), (200, None), (200, ["odd"]), (200, {"data": {"myAds": {"updateAd": "odd"}}}), update_ad(activateResult="odd"),
                                   update_ad(status="UNKNOWN"), update_ad(status="FAILED", activateResult={"status": "error", "code": "error_timeout"}),
                                   (408, None), (502, None), (0, None), (200, "<html>not json</html>"), timeout])
def test_an_ad_action_without_a_clear_answer_is_unconfirmed_and_sent_once(curl, capsys, reply):
    seen, routes = curl
    routes[("POST", account.GRAPHQL)] = reply
    code, env = run_cli(capsys, "ad-action", "900", "finish", "--confirm")
    assert (code, env["exit_code"], env["ok"], env["error"]["write_happened"], env["error"]["retryable"]) == (6, 6, False, "unknown", False)
    assert "Not confirmed" in env["error"]["next_step"] and "olx my-ad 900" in env["error"]["next_step"] and len(seen) == 1


def test_an_ad_action_that_activates_is_sent(curl, capsys):
    seen, routes = curl
    routes[("POST", account.GRAPHQL)] = update_ad(activateResult={"status": "success", "code": "activated_from_free_limit"})
    assert run_cli(capsys, "ad-action", "900", "activate", "--confirm")[1]["outcome"] == "sent"


def test_a_renewal_that_fails_before_the_ad_action_sent_nothing(curl, capsys):
    seen, routes = curl
    client.json_write(account.auth_file(client.Settings.load()), {"access_token": "OLD", "expires_at": 0, "refresh_token": "R1"})
    routes[("POST", account.AUTH)] = (502, None)
    code, env = run_cli(capsys, "ad-action", "900", "finish", "--confirm")
    assert (code, env["error"]["write_happened"]) == (4, False) and [r["url"] for r in seen] == [account.AUTH]


def test_a_png_cut_inside_its_header_is_a_usage_error(curl, tmp_path, capsys):
    edit_routes(curl[1])
    photo = png(tmp_path)
    photo.write_bytes(photo.read_bytes()[:20])
    code, env = run_cli(capsys, "edit-ad", "900", "--photo-1", str(photo))
    assert (code, env["error"]["code"]) == (2, "usage") and "JPEG or PNG" in env["error"]["message"]


def test_image_size_reads_jpeg_and_png(tmp_path):
    jpg = tmp_path / "a.jpg"
    jpg.write_bytes(b"\xff\xd8" + b"\xff\xe0\x00\x04\x00\x00" + b"\xff\xc0\x00\x11\x08\x02\x58\x03\x20" + b"\x00" * 12)
    assert account.image_size(jpg) == (800, 600)
    assert account.image_size(png(tmp_path)) == (640, 480)


def chrome_profile(tmp_path, entries):
    """A Local Storage write-ahead log with the Auth0 entries Chrome wrote, oldest first."""
    log = tmp_path / "chrome" / "Default" / "Local Storage" / "leveldb" / "000001.log"
    log.parent.mkdir(parents=True)
    key = b"_https://www.olx.ro\x00\x01@@auth0spajs@@::" + account.CLIENT_ID.encode() + b"::default::openid profile email offline_access"
    log.write_bytes(b"".join(b"\x00\x01" + key + b"\x80\x04\x01" + json.dumps(e).encode() for e in entries))
    return tmp_path / "chrome"


def entry(access, refresh, left):
    return {"body": {"access_token": access, "refresh_token": refresh, "expires_in": 1200}, "expiresAt": time.time() + left}


def test_the_session_is_read_from_the_user_chromes_log_without_a_browser(curl, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("OLD", "R0", -50), entry("NEWEST", "R1", 900)])))
    code, env = run_cli(capsys, "auth-login")
    assert code == 0 and env["data"]["logged_in"] and "NEWEST" not in json.dumps(env)
    saved = client.json_read(account.auth_file(client.Settings.load()))
    assert (saved["access_token"], saved["refresh_token"]) == ("NEWEST", "R1") and account.digest("R1") in saved["used_chrome_tokens"]


def test_a_dead_refresh_chain_takes_the_user_chromes_token_once(curl, monkeypatch, tmp_path, capsys):
    seen, routes = curl
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("EXPIRED", "CR1", -50)])))
    path = account.auth_file(client.Settings.load())
    client.json_write(path, {"access_token": "OLD", "expires_at": 1, "refresh_token": "DEAD"})
    replies = iter([(400, {"error": "invalid_grant"}), (200, {"access_token": "NEW", "refresh_token": "R2", "expires_in": 1200})])
    routes[("POST", account.AUTH)] = lambda _request: next(replies)
    routes[("GET", f"{account.CHAT}/api/conversations/counters")] = (200, {"data": {
        "active": {"read": 1, "unread": 0}, "buying": {"read": 0, "unread": 0}, "selling": {"read": 1, "unread": 0}}})
    code, env = run_cli(capsys, "counters")
    assert code == 0 and [s["body"]["refresh_token"] for s in seen if s["url"] == account.AUTH] == ["DEAD", "CR1"]
    assert client.json_read(path)["refresh_token"] == "R2"
    client.json_write(path, {**client.json_read(path), "expires_at": 1, "refresh_token": "DEAD2"})
    routes[("POST", account.AUTH)] = (400, {"error": "invalid_grant"})
    code, env = run_cli(capsys, "counters")
    assert code == 3 and "Open olx.ro once in the user's Chrome" in env["error"]["next_step"]  # CR1 was used already


def test_a_chrome_token_whose_renewal_gets_no_answer_is_not_sent_again(curl, monkeypatch, tmp_path, capsys):
    seen, routes = curl
    monkeypatch.setenv("OLX_CHROME_PROFILE", str(chrome_profile(tmp_path, [entry("EXPIRED", "CR1", -50)])))
    settings = client.Settings.load()
    client.json_write(account.auth_file(settings), {"access_token": "OLD", "expires_at": 1})
    clock = client.Client(settings, False, "counters", 0).clock
    client.json_write(clock, {"cooldown_until": time.time() + 60, "exit_code": 5})
    assert run_cli(capsys, "counters")[0] == 5 and seen == []
    client.json_write(clock, {})
    routes[("POST", account.AUTH)] = (0, None)
    assert run_cli(capsys, "counters")[0] == 4  # sent in spite of the cool-down before: that run had not used it
    assert run_cli(capsys, "counters")[0] == 3 and len(seen) == 1  # a replay would close the Chrome session too


def test_no_curl_means_nothing_was_sent(curl, monkeypatch, capsys):
    monkeypatch.setattr(account.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("curl")))
    code, env = run_cli(capsys, "ad-action", "900", "finish", "--confirm")
    assert code == 1 and env["error"]["write_happened"] is False and "curl" in env["error"]["message"]


def test_a_removed_or_missing_log_entry_is_no_session(tmp_path):
    assert account.chrome_entry(tmp_path / "none") is None
    profile = chrome_profile(tmp_path, [])
    assert account.chrome_entry(profile) is None


def test_a_removal_after_the_last_session_write_means_no_session(tmp_path):
    profile = chrome_profile(tmp_path, [entry("GONE", "R9", 900)])
    log = next(profile.glob("Default/Local Storage/leveldb/*.log"))
    key = b"@@auth0spajs@@::" + account.CLIENT_ID.encode() + b"::default::openid profile email offline_access"
    log.write_bytes(log.read_bytes() + b"\x00\x00" + key + b"\x8b\n\x01META:https")  # Chrome's delete record: the key, then the next record
    assert account.chrome_entry(profile) is None


ME_ROW = {"id": 7, "uuid": "00000000-0000-4000-8000-0000000000aa", "name": "Owner"}
O = client.ORIGIN


def test_plain_account_reads_use_the_right_urls_and_headers(curl, capsys):
    seen, routes = curl
    routes[("GET", f"{O}/api/v1/users/me/")] = (200, {"data": ME_ROW})
    routes[("GET", f"{O}/api/v1/users/7/contact-details/")] = (200, {"data": {"person": "Owner", "phone": "0700000000"}})
    routes[("GET", f"{O}/api/v1/users/me/wallet/summary/")] = (200, {"data": {"total": {"value": 0, "unit": "EUR"}}})
    routes[("GET", f"{account.RPS}/kyc/v2/accounts/{ME_ROW['uuid']}")] = (200, {"data": {"status": "X"}})
    routes[("GET", f"{account.RPS}/dac7/v2/accounts/tax-status")] = (200, {"data": {"status": {"name": "OK"}}})
    routes[("GET", "https://trader.olxgroup.com/api/v2/uacc/trader/me/")] = (200, {"userTradingType": "private"})  # no data envelope
    routes[("GET", f"{O}/api/v1/users/me/paid-products/")] = (200, {"data": []})
    for name, key in (("profile", "name"), ("contact-details", "phone"), ("wallet", "total"), ("kyc", "status"), ("tax-status", "status"),
                      ("seller-type", "userTradingType"), ("packages", "items")):
        code, env = run_cli(capsys, name)
        assert code == 0 and key in env["data"], name
    assert [s["url"] for s in seen if "users/7" in s["url"]] == [f"{O}/api/v1/users/7/contact-details/"]
    last = next(s for s in seen if s["url"].endswith("/dac7/v2/accounts/tax-status"))
    assert last["url"].endswith("/dac7/v2/accounts/tax-status") and last["headers"]["X-Authenticated-Fetch"] == "true"
    assert last["headers"]["Authorization"] == "Bearer SECRET-TOKEN" and last["method"] == "GET"


def test_account_lists_are_bounded_and_resumable(curl, capsys):
    seen, routes = curl
    rows = [{"id": i} for i in range(5)]
    routes[("GET", f"{O}/api/v1/users/me/observed-searches/")] = (200, {"data": rows, "metadata": {"total_elements": 9}})
    code, env = run_cli(capsys, "saved-searches", "--limit", "2", "--offset", "3")
    data = env["data"]
    assert [r["id"] for r in data["items"]] == [0, 1] and (data["total"], data["truncated"], data["next_cursor"]) == (9, True, 5)
    assert seen[-1]["url"].endswith("observed-searches/?offset=3")
    code, env = run_cli(capsys, "saved-searches", "--fields", "id", "--limit", "1")
    assert env["data"]["items"] == [{"id": 0}]
    code, env = run_cli(capsys, "saved-searches", "--fields", "idd")
    assert code == 2 and "id" in env["error"]["next_step"]


def test_orders_ratings_favorites_notifications_invoices_payments(curl, capsys):
    seen, routes = curl
    routes[("GET", f"{O}/api/v1/users/me/")] = (200, {"data": ME_ROW})
    routes[("GET", f"{account.RPS}/order-overview/v1/sales")] = (200, {"data": {"entries": [{"id": "o1"}], "total": 1}})
    code, env = run_cli(capsys, "orders", "--side", "sales")
    assert env["data"]["items"] == [{"id": "o1"}] and seen[-1]["url"].endswith("/sales?offset=0&limit=50")
    routes[("GET", f"{account.RATINGS}/v1/protected/olxro/user/me/counters")] = (200, {"receivedRatings": 0, "placedRatings": 0, "pendingRatings": 0})
    code, env = run_cli(capsys, "ratings")
    assert env["data"]["pendingRatings"] == 0
    routes[("GET", f"{account.RATINGS}/v2/protected/olxro/user/me/placedRatings")] = (200, {"totalCount": 0, "entries": []})
    code, env = run_cli(capsys, "ratings", "--tab", "given")
    assert (code, env["data"]["items"]) == (0, []) and seen[-1]["url"].endswith("placedRatings?offset=0&limit=50&filterByDeleted=")
    routes[("POST", f"{O}/apigateway/graphql")] = (200, {"data": {"clientCompatibleObservedAds": {"data": [{"id": 1, "title": "Sample ad"}], "metadata": {"total_elements": 1}}}})
    code, env = run_cli(capsys, "favorites")
    assert env["data"]["items"][0]["title"] == "Sample ad" and seen[-1]["body"]["variables"] == {"limit": 50, "offset": 0}
    routes[("POST", f"{O}/apigateway/graphql")] = (200, {"errors": [{"message": "bad"}]})
    code, env = run_cli(capsys, "favorites")
    assert (code, env["error"]["code"]) == (4, "graphql")
    routes[("GET", f"{account.HUB}/notifications")] = (200, [{"id": "n1"}])
    routes[("GET", f"{account.HUB}/notifications/newNotificationCount")] = (200, 3)
    code, env = run_cli(capsys, "notifications", "--limit", "5")
    assert env["data"]["new"] == 3 and seen[-2]["url"].endswith("notifications?q=5")
    routes[("GET", f"{O}/api/v1/invoicing/invoiceslist/")] = (200, {"data": {"invoices": [{"download_url": "u"}] * 3, "total_items": 3}})
    code, env = run_cli(capsys, "invoices", "--limit", "2")
    assert len(env["data"]["items"]) == 2 and env["data"]["total"] == 3 and seen[-1]["url"].endswith("?user=7&page=1")
    routes[("GET", f"{O}/api/v1/users/7/payments/")] = (200, {"data": [{"id": 1}], "metadata": {"total_elements": 1}})
    code, env = run_cli(capsys, "payments")
    assert env["data"]["items"] == [{"id": 1}] and not env["data"]["truncated"]


def test_notification_settings_read_and_gated_write(curl, capsys):
    seen, routes = curl
    current = {"emailAdvices": 0, "pushAdvices": 1}
    url = f"{O}/api/v1/users/me/notifications/"
    routes[("GET", url)] = (200, {"data": current})
    routes[("PUT", url)] = (200, {"data": current})
    code, env = run_cli(capsys, "notification-settings")
    assert env["data"] == current
    for extra in ((), ("--confirm", "--dry-run")):
        code, env = run_cli(capsys, "notification-settings", "--set", "emailAdvices=1", *extra)
        assert env["outcome"] == "preview" and env["data"]["requests"][0]["body"] == {"emailAdvices": 1, "pushAdvices": 1}
    assert [s["method"] for s in seen] == ["GET"] * 3  # no write until --confirm
    code, env = run_cli(capsys, "notification-settings", "--set", "emailAdvices=1", "--confirm")
    assert env["outcome"] == "sent" and seen[-1]["method"] == "PUT" and seen[-1]["body"] == {"emailAdvices": 1, "pushAdvices": 1}
    code, env = run_cli(capsys, "notification-settings", "--set", "nope=1")
    assert code == 2 and "emailAdvices" in env["error"]["message"]
    code, env = run_cli(capsys, "notification-settings", "--set", "emailAdvices=2")
    assert code == 2 and "KEY=0 or KEY=1" in env["error"]["message"]


def test_curl_call_refused_outside_a_mise_install(curl, monkeypatch):
    seen, _ = curl
    monkeypatch.setattr(installed, "INSTALLS", Path("/nonexistent"))
    with pytest.raises(NotInstalled):
        account.call(client.Client(client.Settings.load()), "GET", "https://www.olx.ro/api/v1/x", bearer=False)
    assert seen == []
