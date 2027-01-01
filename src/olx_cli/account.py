"""Own-account commands: chat inbox, own ads and ad edits.

The bearer token comes from the user's Chrome profile files (`auth-login`) and is renewed over plain HTTP. Every write
previews unless --confirm. Requests go through curl for its HTTP/2; the token reaches it on stdin, never argv.
"""
import base64
import fcntl
import hashlib
import json
import re
import secrets
import struct
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from cli_session import chrome_cookies

from .client import AGENT, CHALLENGE, ORIGIN, Failure, json_read, json_write, upstream, usage, utc

CHAT = "https://api.chat.olx.ro"
GRAPHQL = "https://production-graphql.eu-sharedservices.olxcdn.com/graphql"
POSTING = "https://posting-services.prd.01.eu-west-1.eu.olx.org"
APOLLO = "https://frankfurt.apollo.olxcdn.com/v1/temp-files"
STATUSES = ("active", "waiting", "unpaid", "finished", "moderated")

ADS_QUERY = ("query Ads($limit:Int,$offset:Int,$filters:MyAdsAdsFiltersInput,$sorting:MyAdsAdSortingInput)"
             "{myAds{ads(limit:$limit,offset:$offset,filters:$filters,sorting:$sorting){totalCount items{%s}}}}")
AD_FIELDS = ("id title status statusCause price currency priceType validTo activatedAt daysToExpire editable "
             "canRefreshForFree photos stats{views observed phones status} messageCounters{total new}")


AUTH = "https://auth.olx.ro/oauth/token"
CLIENT_ID = "dw3D30a6jvixBTU9DbLG5zMEaXvsLBoO"  # the site's public single-page-app client id, sent by every page
AUTHORIZE = "https://auth.olx.ro/authorize"
REDIRECT = ORIGIN + "/d/callback/"
SIGN_IN = ("auth0", "auth0_compat")  # the cookies of auth.olx.ro that say who is signed in


def auth_file(settings, profile=None):
    """One token file per profile (a named account): auth.json, or auth-NAME.json."""
    if profile and not re.fullmatch(r"[a-z0-9_-]{1,32}", profile):
        raise usage("--profile takes lowercase letters, digits, - and _.")
    return settings.data / (f"auth-{profile}.json" if profile else "auth.json")


@contextmanager
def auth_lock(client):
    """One renewal or login at a time over every profile: they can hold the same Chrome token, and a token sent twice gets its whole family revoked."""
    client.settings.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(client.settings.data / "auth.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def auth_from_chrome(client):
    """Take the user's Chrome tab's session from the profile's files (see from_chrome for the shared-family risk).
    A named profile keeps the id of its first account and takes no other: Chrome's files do not say whose session it is, so OLX is asked."""
    path = auth_file(client.settings, client.profile)
    with auth_lock(client):
        saved = json_read(path) or {}
        cookies = chrome_sign_in(client)
        fresh = from_chrome(client, path, saved)
        by_cookie = not fresh
        if by_cookie:
            # from_chrome may have marked a token on disk; no account here, so the check below names another one
            fresh = signed_in(client, {k: v for k, v in (json_read(path) or saved).items() if k != "account"}, [cookies])
        if not fresh:
            raise Failure(3, "auth_required", "The user's Chrome profile holds no newer OLX session.", "Open olx.ro once in the user's Chrome, signed in, then retry.")
        fresh.pop("stopped", None)
        fresh["sign_in"] = cookies  # empty too: an older one may be another account's
        if client.profile:
            if not by_cookie:  # signed_in already asked
                fresh["account"] = whoami(client, fresh["access_token"])
            if saved.get("account", fresh["account"]) != fresh["account"]:
                raise Failure(3, "wrong_account", f"Chrome is signed in to OLX account {fresh['account']}; profile {client.profile!r} is account {saved['account']}. Nothing was saved.",
                              f"Sign in to account {saved['account']} at olx.ro in the user's Chrome, then retry.")
        json_write(path, fresh)
    return auth_status(client)


def auth_status(client):
    saved = json_read(auth_file(client.settings, client.profile)) or {}
    left = int(saved.get("expires_at", 0) - time.time())
    return {"logged_in": left > 0, "seconds_left": max(left, 0), "renews_itself": bool(saved.get("refresh_token")),
            "saved_utc": saved.get("saved_utc"), "file": str(auth_file(client.settings, client.profile)),
            **({"signs_in_again": True} if saved.get("sign_in") else {}), **({"stopped": True} if "stopped" in saved else {}),
            **({"account": saved["account"]} if "account" in saved else {})}


def token(client):
    """The saved access token; when it is about to expire a saved refresh token renews it over plain HTTP (no browser)."""
    path = auth_file(client.settings, client.profile)
    saved = json_read(path) or {}
    if saved.get("expires_at", 0) > time.time() + 30:
        return saved["access_token"]
    with auth_lock(client):
        return renew(client, path)


def chrome_entry(profile):
    """The OLX session the user's Chrome tab last wrote to localStorage, read from the newest write-ahead log of its Local Storage database on disk
    (no CDP, no browser). Tables Chrome already compacted are Snappy-compressed and not read: None when the newest write is no longer in the log.
    shortcut: the log only; add a Snappy + LevelDB table reader if compaction makes this miss often."""
    logs = sorted(Path(profile, "Default", "Local Storage", "leveldb").glob("*.log"))
    if not logs:
        return None
    data = logs[-1].read_bytes()
    hits = list(re.finditer(rb"@@auth0spajs@@::[A-Za-z0-9]+::default::openid profile email offline_access", data))
    start = hits and data.find(b'{"body"', hits[-1].end(), hits[-1].end() + 64)  # a removal leaves no value after the last key
    if not hits or start < 0:
        return None
    try:
        entry, _ = json.JSONDecoder().raw_decode(data[start:].decode("utf-8", "replace"))
        return {"access_token": entry["body"]["access_token"], "expires_at": entry["expiresAt"], "refresh_token": entry["body"].get("refresh_token")}
    except (ValueError, KeyError, TypeError):
        return None


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def spent(client, path, mark):
    """Whether any profile already took this token of the tab. The broken file of another one must not stop this one."""
    for file in path.parent.glob("auth*.json"):
        try:
            if mark in json_read(file).get("used_chrome_tokens", []):
                return True
        except (OSError, ValueError, AttributeError, TypeError):
            client.warnings.append(f"{file.name} is not a readable token file; skipped.")
    return False


def from_chrome(client, path, saved):
    """The saved session is gone: take the user's Chrome tab's own (OLX_CHROME_PROFILE). A refresh token of the tab is taken once, by one profile (its hash is kept):
    shared-family risk, the tab keeps its copy, and if the tab or this CLI rotates the token first the other copy is replayed, which makes Auth0 revoke the whole family."""
    entry = chrome_entry(client.settings.chrome_profile)
    if not entry or (entry["refresh_token"] and spent(client, path, digest(entry["refresh_token"]))):
        return None
    out = {**saved, "used_chrome_tokens": saved.get("used_chrome_tokens", [])[-19:] + ([digest(entry["refresh_token"])] if entry["refresh_token"] else [])}
    if entry["expires_at"] > time.time() + 60:
        return {**out, **entry, "saved_utc": utc()}
    if not entry["refresh_token"] or client.profile:  # a named profile asks whose session it is first, and an expired one cannot tell
        return None
    with client.gate():  # a running cool-down raises here: nothing leaves and the token stays unused
        pass
    json_write(path, out)  # before it leaves: with no answer the next run would replay it
    return exchange(client, entry["refresh_token"], out)


def refuse(client, asked, status, said):
    """Keeps OLX's own words of a refused renewal, for the error message and the token file: how long a session lives is known only from them."""
    words = " ".join(str(said[k]) for k in ("error", "error_description") if said.get(k))
    client.refused = [*getattr(client, "refused", []), f"{utc()} {asked}: {status} {words}".strip()[:300]]


def grant(client, fields):
    """One token grant: the new pair, or None when OLX refuses it."""
    status, body = call(client, "POST", AUTH, None, {"client_id": CLIENT_ID, **fields}, bearer=False)
    if status != 200 or not body or "access_token" not in body:
        refuse(client, fields["grant_type"], f"HTTP {status}", body if isinstance(body, dict) else {})
        return None
    return {"access_token": body["access_token"], "expires_at": time.time() + body.get("expires_in", 1200),
            **({"refresh_token": body["refresh_token"]} if body.get("refresh_token") else {}), "saved_utc": utc()}


def exchange(client, refresh_token, keep):
    """The refresh-token grant; the reply carries the next refresh token (rotation: the old one is dead), which lives no longer than the first."""
    fresh = grant(client, {"grant_type": "refresh_token", "refresh_token": refresh_token})
    return fresh and {**keep, "refresh_token": refresh_token, **fresh}


def chrome_sign_in(client):
    """The sign-in cookies in the user's Chrome profile files; {} when nobody is signed in there. Nothing is written there."""
    found = {c["name"]: c["value"] for c in chrome_cookies(str(client.settings.chrome_profile), "auth.olx.ro") if c["name"] in SIGN_IN}
    return found if "auth0" in found else {}


def whoami(client, access_token):
    status, body = call(client, "GET", f"{ORIGIN}/api/v1/users/me/", {**REST, "Authorization": "Bearer " + access_token}, bearer=False)
    return check(status, body, "the profile")["data"]["id"]


def authorize(client, cookies):
    """A new session out of a sign-in that still lives, with no page and no password: /authorize with prompt=none answers
    with a redirect that carries a code, exchanged as the site does it (PKCE). None when OLX wants more than the cookie."""
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = urlencode({"client_id": CLIENT_ID, "scope": "openid profile email offline_access", "redirect_uri": REDIRECT, "response_type": "code",
                       "response_mode": "query", "prompt": "none", "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    try:
        _, to = call(client, "GET", f"{AUTHORIZE}?{query}", {"Accept": "text/html", "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}, bearer=False)
    except Failure as exc:
        if exc.code != "shape_changed":  # a page where a redirect was due: a challenge or a form
            raise
        refuse(client, "sign-in cookie", str(exc), {})
        return None
    back = parse_qs(urlsplit(to).query) if isinstance(to, str) and to.startswith(REDIRECT) else {}
    if back.get("state") != [state] or "code" not in back:
        refuse(client, "sign-in cookie", "no code", {k: v[0] for k, v in back.items()})
        return None
    return grant(client, {"grant_type": "authorization_code", "code": back["code"][0], "code_verifier": verifier, "redirect_uri": REDIRECT})


def signed_in(client, saved, candidates):
    """The first sign-in among `candidates` that OLX still accepts, as a saved session; a named profile takes its own account only."""
    tried = []
    for cookies in candidates:
        if not cookies or cookies in tried:
            continue
        tried.append(cookies)
        fresh = authorize(client, cookies)
        if not fresh:
            continue
        if client.profile:
            fresh["account"] = whoami(client, fresh["access_token"])
            if saved.get("account", fresh["account"]) != fresh["account"]:
                continue
        return {**saved, **fresh, "sign_in": cookies}
    return None


def renew(client, path):
    saved = json_read(path) or {}
    if saved.get("expires_at", 0) > time.time() + 30:  # another command renewed it while this one waited
        return saved["access_token"]
    cookies = {} if client.profile else chrome_sign_in(client)  # a named profile has only the sign-in its `auth-login` saved
    seen = digest(cookies.get("auth0", ""))
    fresh = None
    if saved.get("stopped") != seen:  # after a refusal nothing is sent again until the sign-in in Chrome changes, or `auth-login`
        try:
            # rotation: the reply carries the next refresh token and the old one is dead, so it is saved before anything else.
            # Until then the file keeps the old one: after a cut or a lost answer the next run tries it again.
            if saved.get("refresh_token"):
                fresh = exchange(client, saved["refresh_token"], saved)
            # a refresh token dies for good some time after the sign-in, rotated or not: the sign-in itself outlives it
            fresh = fresh or signed_in(client, saved, [saved.get("sign_in"), cookies])
        except Failure as exc:
            if exc.code == "auth_required":  # a challenge or a block says nothing about the session: the cool-down holds, then one more try
                json_write(path, {**saved, "stopped": seen, "refused": [*getattr(client, "refused", []), f"{utc()} {exc}"]})
            raise
    if not fresh and not client.profile:  # Chrome may be signed in to another account, and a write would go out from it
        fresh = from_chrome(client, path, saved)
        if fresh:
            fresh["sign_in"] = cookies  # the saved one may be another account's
    refused = getattr(client, "refused", None) or saved.get("refused")
    if not fresh:
        if saved.get("refresh_token") or saved.get("sign_in") or cookies:  # something was tried
            json_write(path, {**(json_read(path) or saved), "stopped": seen, **({"refused": refused} if refused else {})})
        said = f" OLX said: {'; '.join(refused)}." if refused else ""
        if client.profile:
            raise Failure(3, "auth_required", f"The session of profile {client.profile!r} ended.{said}",
                          f"Sign in to that account at olx.ro in the user's Chrome, then run olx auth-login --profile {client.profile}.")
        raise Failure(3, "auth_required", f"No valid OLX session token, and the user's Chrome holds no newer one.{said}",
                      "Open olx.ro once in the user's Chrome, signed in, then retry.")
    fresh.pop("stopped", None)
    if refused:
        fresh["refused"] = refused
    json_write(path, fresh)
    return fresh["access_token"]


def quote(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def call(client, method, url, headers=None, body=None, bearer=True, raw=None, write=None):
    """One paced request. Returns (status, parsed JSON or None). 401 -> exit 3, 403/429 -> cooldown and exit 5.
    `write` is (what, where to read it back) of a write, kept in client.wrote once it leaves."""
    head = {"User-Agent": AGENT, "Accept": "application/json", **(headers or {})}
    if bearer:
        head["Authorization"] = "Bearer " + token(client)
    if body is not None:
        head["Content-Type"] = "application/json"
    config = "".join(f"header = {quote(f'{k}: {v}')}\n" for k, v in head.items())
    config += f"url = {quote(url)}\nrequest = {method}\nsilent\nshow-error\nhttp2\nmax-time = 60\n"
    if body is not None:
        config += f"data-raw = {quote(json.dumps(body, ensure_ascii=False))}\n"
    if raw is not None:
        config += f"data-binary = {quote('@' + str(raw))}\n"
    config += 'write-out = "\\n%{http_code} %{redirect_url}"\n'
    with client.gate() as state:
        client.pause(state, max(client.interval, 2))
        before, client.wrote = client.wrote, write or client.wrote
        try:
            done = subprocess.run(["curl", "-K", "-"], input=config.encode(), capture_output=True, timeout=90)
        except FileNotFoundError:
            client.wrote = before  # nothing left
            raise Failure(1, "local_error", "curl is not installed.", "Install curl and run the command again.") from None
        except (OSError, subprocess.TimeoutExpired):
            raise Failure(4, "network", "OLX request failed.", "Check connectivity and that curl is installed.", True) from None
        finally:
            client.stamp(state)
        client.requests += 1
        text, _, last = done.stdout.rpartition(b"\n")
        code, _, to = last.partition(b" ")
        status = int(code or 0)
        challenge = text.lstrip().startswith(b"<") and bool(CHALLENGE.search(text[:100000].decode("utf-8", "replace")))  # with any status
        if challenge or status == 429 or status == 403 and not text.lstrip().startswith(b'{"error"'):  # Auth0 answers its JSON errors with 403
            client.stamp(state, cooldown_until=time.time() + (3600 if status == 429 else 21600), exit_code=5)
            raise Failure(5, "blocked", f"OLX returned HTTP {status}" + (" with a challenge." if challenge else "."),
                          "Wait for the cooldown to expire: the next command after it tries again by itself. If OLX still asks, open olx.ro in the user's "
                          "Chrome and solve it there.", True)
    if status == 401:
        raise Failure(3, "auth_required", "OLX rejected the session token.", "Open olx.ro once in the user's Chrome, signed in, then retry.")
    if status == 0 or status >= 500:
        raise upstream("upstream", f"OLX returned HTTP {status or 'no response'}.")
    if to and url.startswith(AUTHORIZE):  # its answer is the address it sends to
        return status, to.decode()
    try:
        return status, json.loads(text) if text.strip() else None
    except ValueError:
        raise upstream("shape_changed", f"OLX returned a non-JSON body (HTTP {status}).") from None


def check(status, body, what):
    if not 200 <= status < 300:
        detail = json.dumps(body, ensure_ascii=False)[:300] if body else ""
        raise upstream("rejected" if status >= 400 and status not in (403, 408) else "unexpected_status", f"OLX refused {what} (HTTP {status}) {detail}".strip())
    return body


def unconfirmed(exc, what, look):
    """The request may have left and nothing proves what it did: exit 6, never retried."""
    exc.exit_code, exc.code, exc.write_happened, exc.retryable = 6, "upstream", "unknown", False
    exc.next_step = f"Not confirmed: the {what} may have been applied. Check {look} (after the cooldown, if one started) before repeating it."
    return exc


def write(client, method, url, headers, body, what, look):
    """The one call that changes the account; returns (status, reply). If it fails after the request may have left, flag it so nobody retries blindly."""
    token(client)  # renewed here: a renewal that fails sent no write
    try:
        status, reply = call(client, method, url, headers, body, write=(what, look))
        check(status, reply, what)
        if isinstance(reply, dict) and (reply.get("error") or reply.get("errors")):
            raise upstream("unexpected_status", f"OLX answered {what} with HTTP {status} and an error: {json.dumps(reply, ensure_ascii=False)[:300]}")
    except Failure as exc:
        if exc.code in ("network", "upstream", "shape_changed", "unexpected_status", "blocked"):  # not "cooldown": nothing was sent
            raise unconfirmed(exc, what, look) from None
        raise
    return status, reply


def graphql(client, name, query, variables):
    status, body = call(client, "POST", GRAPHQL, {"site": "olxro", "X-Client": "DESKTOP"},
                        {"operationName": name, "query": query, "variables": variables})
    check(status, body, name)
    if not body or body.get("errors"):
        raise upstream("graphql", f"OLX GraphQL {name} returned errors.")
    return body["data"]["myAds"]


def chat_headers(version=None):
    return {"X-Site-Code": "olxro", "X-Client": "DESKTOP", **({"X-Api-Version": version} if version else {})}


def message_row(message, me):
    return {"id": message["id"], "from": "me" if message["user_id"] == me else "them",
            "created_at": message["created_at"], "read_at": message.get("read_at"),
            "text": message.get("text"), "attachments": len(message.get("attachments") or [])}


def conversation_row(c):
    last = (c.get("messages") or [None])[-1]
    return {"id": c["id"], "ad_id": c["ad"]["id"], "ad_title": c["ad"]["title"], "archived": c["archived"],
            "respondent": {"name": c["respondent"]["name"], "type": c["respondent"]["type"], "blocked": c["respondent"]["blocked"]},
            "unread_count": c["unread_count"], "last_message": message_row(last, c["user_id"]) if last else None}


def chats(client, unread, archived, buying, offset):
    query = f"archived={int(archived)}&my_ads={int(not buying)}&offset={offset}" + ("&unread=1" if unread else "")
    status, body = call(client, "GET", f"{CHAT}/api/conversations?{query}", chat_headers("2"))
    rows = [conversation_row(c) for c in check(status, body, "the inbox")["data"]]
    return page(rows, offset, len(rows), body["metadata"]["total_elements"])


def chat(client, conversation):
    status, body = call(client, "GET", f"{CHAT}/api/conversations/{conversation}", chat_headers("2"))
    if status == 404:
        return None
    c = check(status, body, "the conversation")["data"]
    return {**conversation_row(c), "items": [message_row(m, c["user_id"]) for m in c["messages"]]}


def send_plan(conversation, text):
    return [{"method": "POST", "url": f"{CHAT}/api/conversations/{conversation}/messages", "headers": chat_headers(),
             "body": {"message": {"text": text, "message_id": str(uuid.uuid4()), "attachments": []}}}]


def ad_row(a):
    return {"id": a["id"], "title": a["title"], "status": a["status"], "status_cause": a.get("statusCause"),
            "price": a["price"], "currency": a["currency"], "price_type": a["priceType"], "valid_to": a["validTo"],
            "activated_at": a["activatedAt"], "days_to_expire": a["daysToExpire"], "editable": a["editable"],
            "can_refresh_for_free": a.get("canRefreshForFree"), "photos": len(a["photos"]),
            "views": a["stats"]["views"], "observed": a["stats"]["observed"], "phones": a["stats"]["phones"],
            "messages_total": a["messageCounters"]["total"], "messages_new": a["messageCounters"]["new"]}


def ads(client, status, limit, offset):
    data = graphql(client, "Ads", ADS_QUERY % AD_FIELDS, {
        "limit": limit, "offset": offset, "filters": {"query": "", "status": status.upper()},
        "sorting": {"field": "createdAt", "direction": "desc"}})["ads"]
    return page([ad_row(a) for a in data["items"]], offset, limit, data["totalCount"])


STATS_QUERY = "query AdStats($adId:String!){myAds{statsHistory(adId:$adId){period{from to} statistics{date page_views messages}}}}"


def stats(client, ad_id):
    """Per-day page views and new conversations of one own ad (the site's "Vezi statisticile" panel)."""
    history = graphql(client, "AdStats", STATS_QUERY, {"adId": str(ad_id)})["statsHistory"]
    if not history:
        return None
    days = [{"date": d["date"][:10], "views": d["page_views"], "conversations": d["messages"]} for d in history["statistics"]]
    return {"id": ad_id, "from": history["period"]["from"][:10], "to": history["period"]["to"][:10], "days": days,
            "totals": {"views": sum(d["views"] for d in days), "conversations": sum(d["conversations"] for d in days)}}


def posting_view(client, ad):
    status, body = call(client, "GET", f"{ORIGIN}/api/v1/offers/{ad}/posting-view/", {"Version": "v1.20"})
    if status == 404:
        return None
    return check(status, body, "the edit form")["data"]


def ad(client, ad_id):
    data = graphql(client, "Ad", f"query Ad($adId:String!){{myAds{{ad(adId:$adId){{{AD_FIELDS} reposting}}}}}}",
                   {"adId": str(ad_id)})["ad"]
    view = posting_view(client, ad_id) if data else None
    if not data or not view:
        return None
    return {**ad_row(data), "reposting": data["reposting"], "description": view["description"],
            "images": [{"position": i, "filename": m["filename"], "width": m["width"], "height": m["height"]}
                       for i, m in enumerate(view["images"], 1)]}


def image_size(path):
    """(width, height) of a JPEG or PNG; the CLI reads headers only. shortcut: no WebP/HEIC, convert first."""
    head = Path(path).read_bytes()
    if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
        return struct.unpack(">II", head[16:24])
    if head[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(head):
            marker, size = head[i + 1], struct.unpack(">H", head[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return struct.unpack(">HH", head[i + 5:i + 9])[::-1]  # SOF: length, precision, height, width
            i += 2 + size
    raise usage("--photo-1 takes a JPEG or PNG file.")


def image_entry(filename, width, height):
    return {"filename": filename, "rotation": 0, "width": width, "height": height,
            "url": f"https://frankfurt.apollo.olxcdn.com:443/v1/files/{filename}/image"}


def edit_plan(client, ad_id, price, description, order, photo):
    """Build the exact edit request (reads only): the list of requests, or None for an unknown ad."""
    view = posting_view(client, ad_id)
    if view is None:
        return None
    status, me = call(client, "GET", f"{ORIGIN}/api/v1/users/me/", {"Version": "v1.19"})
    email = check(status, me, "the profile")["data"]["email"]
    reposting = graphql(client, "AdRepostingStatus", "query AdRepostingStatus($adId:String!){myAds{ad(adId:$adId){id reposting}}}",
                        {"adId": str(ad_id)})["ad"]["reposting"]
    images = [image_entry(m["filename"], m["width"], m["height"]) for m in view["images"]]
    if order:
        if sorted(order) != list(range(1, len(images) + 1)):
            raise usage(f"--photo-order must list every position 1..{len(images)} once.")
        images = [images[i - 1] for i in order]
    plan = []
    if photo:
        width, height = image_size(photo)
        plan = [{"method": "POST", "url": f"{ORIGIN}/api/v1/apollo/token", "headers": {}, "body": None},
                {"method": "POST", "url": APOLLO, "headers": {"Authorization": "Bearer <apollo token>", "Expires": "<now+6h>",
                 "Content-Type": "<file type>"}, "body": f"<bytes of {Path(photo).name}>"}]
        images[:1] = [image_entry("<filename from the upload>", width, height)]
    params = dict(view["parameters"])
    if price is not None:
        params["price"] = {**params["price"], "price": str(price)}
    elif "price" in params:
        params["price"] = {**params["price"], "price": str(params["price"]["price"])}
    body = {"brand": "olxro", "lang": "ro", "category_id": view["category_id"], "courier": view["courier"],
            "city_id": view["city_id"], "description": description if description is not None else view["description"],
            "email": email, "parameters": params, "person": view["person"], "phone": view["phone"], "images": images,
            "title": view["title"], "private_business": view["private_business"],
            "components_data": {"reposting": {"action": "ad_changed", "data": json.dumps({"reposting": reposting}, separators=(",", ":"))}},
            "product_safety_regulation": view["product_safety_regulation"]}
    plan.append({"method": "PUT", "url": f"{POSTING}/api/v2/offers/{ad_id}", "body": body, "headers": {
        "X-Client": "DESKTOP", "X-Platform": "d", "X-Platform-Type": "mobile-html5", "Accept-Language": "ro",
        "postingId": str(uuid.uuid4())}})
    return plan


def run_plan(client, plan, photo):
    """Send an edit plan for real: apollo token, photo upload, then the PUT with the new file name."""
    sent = []
    filename = None
    if photo:
        status, body = call(client, "POST", plan[0]["url"])
        apollo = check(status, body, "the photo token")["data"]["token"]
        mime = "image/png" if Path(photo).read_bytes()[:4] == b"\x89PNG" else "image/jpeg"
        status, body = call(client, "POST", APOLLO, {"Authorization": "Bearer " + apollo, "Content-Type": mime,
                            "Expires": datetime.fromtimestamp(time.time() + 21600, timezone.utc).isoformat()},
                            bearer=False, raw=photo)
        filename = check(status, body, "the photo upload")["data"]["filename"]
        sent += [{"step": "apollo token", "status": 200}, {"step": "photo upload", "status": status}]
    put = plan[-1]
    if filename:
        image = put["body"]["images"][0]
        image["filename"], image["url"] = filename, image_entry(filename, 0, 0)["url"]
    status, _ = write(client, "PUT", put["url"], put["headers"], put["body"], "edit", f"`olx my-ad {put['url'].rsplit('/', 1)[1]}`")
    sent.append({"step": "edit", "status": status})
    return {"sent": sent}


def preview(plan):
    return "preview", {"requests": plan, "next_step": "Add --confirm to send; nothing was sent."}


def send_reply(client, plan):
    step = plan[0]
    status, _ = write(client, step["method"], step["url"], step["headers"], step["body"], "message", f"`olx chat {step['url'].split('/')[-2]}`")
    return {"sent": [{"step": "reply", "status": status, "message_id": step["body"]["message"]["message_id"]}]}


def counters(client):
    """Unread/read conversation counts: the cheap thing to poll."""
    status, body = call(client, "GET", f"{CHAT}/api/conversations/counters", chat_headers())
    data = check(status, body, "the counters")["data"]
    return {"active": data["active"], "buying": data["buying"], "selling": data["selling"]}


def mark_read_plan(conversation):
    return [{"method": "POST", "url": f"{CHAT}/api/conversations/{conversation}/read", "headers": chat_headers(),
             "body": {"event_uuid": str(uuid.uuid4())}}]


ACTIONS = {"activate": "ACTIVATE", "deactivate": "DEACTIVATE", "finish": "FINISH", "remove": "REMOVE"}
ACTION_MUTATION = ("mutation UpdateAd($adId:Int,$action:MyAdsAction){myAds{updateAd(adId:$adId,action:$action)"
                   "{adId status message activateResult{status code}}}}")


def action_plan(ad_id, action):
    return [{"method": "POST", "url": GRAPHQL, "headers": {"site": "olxro", "X-Client": "DESKTOP"},
             "body": {"operationName": "UpdateAd", "query": ACTION_MUTATION,
                      "variables": {"adId": ad_id, "action": ACTIONS[action]}}}]


def send_action(client, plan, ad_id, action):
    """OLX answers a refused action with HTTP 200 too: the outcome is in updateAd, read as the site's own script does
    (sent when activateResult.status or updateAd.status is a success)."""
    request, look = plan[0], f"`olx my-ad {ad_id}`"
    status, reply = write(client, request["method"], request["url"], request["headers"], request["body"], action, look)
    try:
        ad = reply["data"]["myAds"]["updateAd"]
        result = ad.get("activateResult") or {}
        result.get("status")
    except (KeyError, TypeError, AttributeError):  # GraphQL errors, no updateAd or another shape: no proof either way
        ad = result = {}
    if result.get("status") == "success" or ad.get("status") == "SUCCESS":
        return {"sent": [{"step": "ad-action", "status": status}]}
    answer = json.dumps(reply, ensure_ascii=False)[:300]
    refused = result.get("status") == "error" or ad.get("status") in ("ERROR_VALIDATION", "FAILED", "FAILED_CLIENT_ERROR", "LIMIT_ERROR")
    if refused and result.get("code") not in ("error_timeout", "error_unknown"):
        raise upstream("rejected", f"OLX refused {action}: {answer}")
    raise unconfirmed(upstream("upstream", f"OLX did not say whether {action} was applied: {answer}"), action, look)


def send_one(client, plan, what, step, look):
    """Send a one-request plan through the write path."""
    request = plan[0]
    status, _ = write(client, request["method"], request["url"], request["headers"], request["body"], what, look)
    return {"sent": [{"step": step, "status": status}]}


# --- account pages (captured in a browser on 2026-12-15, docs/COVERAGE.md): plain reads, one table -----------------------------
RPS = "https://ro.ps.prd.eu.olx.org"
RATINGS = "https://rating-cdn.css.olx.io/ratings"
HUB = "https://notification-hub.olxgroup.com/api/v1"
REST = {"Version": "v1.19", "X-Client": "DESKTOP"}
PS = {"Origin": ORIGIN, "X-Authenticated-Fetch": "true"}
# name -> (url template, headers); {id} and {uuid} come from users/me/
PLAIN = {
    "profile": (f"{ORIGIN}/api/v1/users/me/", REST),
    "contact-details": (f"{ORIGIN}/api/v1/users/{{id}}/contact-details/", REST),
    "wallet": (f"{ORIGIN}/api/v1/users/me/wallet/summary/", REST),
    "packages": (f"{ORIGIN}/api/v1/users/me/paid-products/?types%5B0%5D=ads_package", REST),
    "notification-settings": (f"{ORIGIN}/api/v1/users/me/notifications/", REST),
    "connected-apps": (f"{ORIGIN}/api/v1/users/me/connected-applications/", REST),
    "invoice-data": (f"{ORIGIN}/api/v1/users/me/invoice-data/?metadata-version=v2&scope=settings", REST),
    "gdpr-requests": (f"{ORIGIN}/api/v1/users/me/gdpr/request/", REST),
    "seller-type": ("https://trader.olxgroup.com/api/v2/uacc/trader/me/?market=olxro", {"Origin": ORIGIN, "X-Client": "DESKTOP"}),
    "tax-status": (f"{RPS}/dac7/v2/accounts/tax-status", PS),
    "kyc": (f"{RPS}/kyc/v2/accounts/{{uuid}}", PS),
}
FAVORITES_QUERY = ("query Favorites($limit:Int,$offset:Int){clientCompatibleObservedAds(limit:$limit,offset:$offset)"
                   "{data{id title url status created_time valid_to_time params{key value{... on PriceParam{value currency}}}}"
                   "metadata{total_elements}}}")
RATING_TABS = {"counters": "v1/protected/olxro/user/me/counters", "pending": "v1/protected/olxro/user/me/pendingRatings",
               "given": "v2/protected/olxro/user/me/placedRatings", "received": "v2/protected/olxro/user/me/receivedRatings"}
ORDER_SIDES = ("purchases", "sales")


def get(client, url, headers, what):
    status, body = call(client, "GET", url, headers)
    return check(status, body, what)


def me(client):
    return get(client, f"{ORIGIN}/api/v1/users/me/", REST, "the profile")["data"]


def page(rows, offset, limit, total):
    """A bounded list: `limit` rows from `offset`, with the cursor for the rest."""
    rows = rows[:limit]
    more = offset + len(rows) < total
    return {"items": rows, "total": total, "offset": offset, "truncated": more, "next_cursor": offset + len(rows) if more and rows else None}


def plain(client, name):
    url, headers = PLAIN[name]
    if "{" in url:
        who = me(client)
        url = url.format(id=who["id"], uuid=who["uuid"])
    body = get(client, url, headers, name)
    data = body["data"] if "data" in body else body  # the trader service answers without the envelope
    return {"items": data} if isinstance(data, list) else data


def listing(client, name, args):
    """The paged account lists; returns the page() shape."""
    offset, limit = args.offset, args.limit
    if offset and name in ("invoices", "notifications"):
        raise usage(f"{name} cannot skip rows (--offset, --cursor): raise --limit instead.")
    if name == "saved-searches":
        body = get(client, f"{ORIGIN}/api/v1/users/me/observed-searches/?offset={offset}", REST, "the saved searches")
        return page(body["data"], offset, limit, body["metadata"]["total_elements"])
    if name == "payments":
        body = get(client, f"{ORIGIN}/api/v1/users/{me(client)['id']}/payments/?offset={offset}", REST, "the payments")
        return page(body["data"], offset, limit, body["metadata"]["total_elements"])
    if name == "invoices":
        body = get(client, f"{ORIGIN}/api/v1/invoicing/invoiceslist/?user={me(client)['id']}&page=1", REST, "the invoices")
        # shortcut: page 1 only, the site pages its list by an unseen size, so there is no cursor
        return {**page(body["data"]["invoices"], 0, limit, body["data"]["total_items"]), "next_cursor": None}
    if name == "orders":
        body = get(client, f"{RPS}/order-overview/v1/{args.side}?offset={offset}&limit={limit}", PS, "the orders")["data"]
        return page(body["entries"], offset, limit, body["total"])
    if name == "favorites":
        status, body = call(client, "POST", f"{ORIGIN}/apigateway/graphql", {"X-Client": "DESKTOP"},
                            {"operationName": "Favorites", "query": FAVORITES_QUERY, "variables": {"limit": limit, "offset": offset}})
        check(status, body, "the favourites")
        if body.get("errors"):
            raise upstream("graphql", "OLX GraphQL Favorites returned errors.")
        data = body["data"]["clientCompatibleObservedAds"]
        return page(data["data"], offset, limit, data["metadata"]["total_elements"])
    if name == "notifications":
        rows = get(client, f"{HUB}/notifications?q={limit}", {"Origin": ORIGIN, "X-Site-Code": "olxro"}, "the notifications")
        count = get(client, f"{HUB}/notifications/newNotificationCount", {"Origin": ORIGIN, "X-Site-Code": "olxro"}, "the notification count")
        return {**page(rows, 0, limit, len(rows)), "truncated": len(rows) >= limit, "next_cursor": None, "new": count}  # q=limit has no offset: a full answer may be cut
    # ratings
    tail = RATING_TABS[args.tab]
    query = "" if args.tab == "counters" else f"?offset={offset}&limit={limit}" + ("&filterByDeleted=" if args.tab == "given" else "")
    body = get(client, f"{RATINGS}/{tail}{query}", {"Origin": ORIGIN, "X-Platform-Type": "desktop"}, "the ratings")
    return body if args.tab == "counters" else page(body["entries"], offset, limit, body["totalCount"])


def settings_plan(client, changes):
    """Notification settings: read the whole object, change the named keys, send the whole object back."""
    current = plain(client, "notification-settings")
    unknown = sorted(set(changes) - set(current))
    if unknown:
        raise usage(f"Unknown setting {unknown[0]!r}. The settings are: {', '.join(sorted(current))}.")
    new = {**current, **{key: int(value) for key, value in changes.items()}}
    return [{"method": "PUT", "url": f"{ORIGIN}/api/v1/users/me/notifications/", "headers": REST, "body": new}]
