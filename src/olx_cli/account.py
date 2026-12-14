"""Own-account commands: chat inbox, own ads and ad edits.

The bearer token comes from a signed-in Chrome tab (`auth login`). Every write
previews unless --confirm. Requests go through curl over HTTP/2 because
www.olx.ro refuses other TLS clients; the token reaches curl on stdin, never argv.
"""
import fcntl
import hashlib
import json
import os
import re
import struct
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

from .client import AGENT, ORIGIN, Failure, json_read, json_write, upstream, usage, utc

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


def auth_file(settings, profile=None):
    """One token file per profile (a second account): auth.json, or auth-NAME.json."""
    if profile and not re.fullmatch(r"[a-z0-9_-]{1,32}", profile):
        raise usage("--profile takes lowercase letters, digits, - and _.")
    return settings.data / (f"auth-{profile}.json" if profile else "auth.json")


def auth_login(client, port, keep_refresh):
    """Bootstrap from a signed-in Chrome tab: copy the access token (about 20 minutes) and, with keep_refresh, move the refresh token.
    Moved, not copied: OLX's Auth0 revokes the whole token family when a rotated refresh token is replayed, so the tab must never use it again
    (Chrome signs itself in again with its own session cookie)."""
    settings = client.settings
    import websocket
    try:
        pages = json.load(urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5))
    except OSError:
        raise Failure(4, "chrome_unreachable", f"No Chrome DevTools on port {port}.",
                      "Start Chrome with remote debugging and sign in to olx.ro.") from None
    page = next((p for p in pages if p.get("type") == "page" and p["url"].startswith(ORIGIN + "/")), None)
    if not page:
        raise Failure(3, "auth_required", "No open www.olx.ro tab in that Chrome.", "Open OLX, signed in, and retry.")
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=10, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"returnByValue": True, "expression":
            "(()=>{const k=Object.keys(localStorage).find(k=>k.startsWith('@@auth0spajs@@::')&&k.includes('::default::'));"
            "return k&&localStorage[k]})()"}}))
        value = json.loads(ws.recv()).get("result", {}).get("result", {}).get("value")
    finally:
        ws.close()
    try:
        entry = json.loads(value)
        token, expires, refresh = entry["body"]["access_token"], entry["expiresAt"], entry["body"].get("refresh_token")
    except (TypeError, KeyError, ValueError):
        raise Failure(3, "auth_required", "The OLX tab holds no signed-in session.", "Sign in to olx.ro and retry.") from None
    if expires < time.time() + 60:
        raise Failure(3, "auth_required", "The token in the tab is about to expire.", "Reload the OLX tab and retry.")
    saved = {"access_token": token, "expires_at": expires, "saved_utc": utc()}
    if keep_refresh and refresh:
        saved["refresh_token"] = refresh
    json_write(auth_file(settings, client.profile), saved)
    if keep_refresh and refresh:  # only once saved: drop it from the tab so the tab never replays it
        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=10, suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 2, "method": "Runtime.evaluate", "params": {"expression":
                "Object.keys(localStorage).filter(k=>k.startsWith('@@auth0spajs@@::')&&k.includes('::default::')).forEach(k=>localStorage.removeItem(k))"}}))
            ws.recv()
        finally:
            ws.close()
    return auth_status(client)


def auth_from_chrome(client):
    """Take the owner Chrome tab's session from the profile's files (see from_chrome for the shared-family risk)."""
    path = auth_file(client.settings, client.profile)
    fresh = from_chrome(client, json_read(path) or {})
    if not fresh:
        raise Failure(3, "auth_required", "The owner Chrome profile holds no newer OLX session.", "Open olx.ro once in the owner Chrome, signed in, then retry.")
    json_write(path, fresh)
    return auth_status(client)


def auth_status(client):
    saved = json_read(auth_file(client.settings, client.profile)) or {}
    left = int(saved.get("expires_at", 0) - time.time())
    return {"logged_in": left > 0, "seconds_left": max(left, 0), "renews_itself": bool(saved.get("refresh_token")),
            "saved_utc": saved.get("saved_utc"), "file": str(auth_file(client.settings, client.profile))}


def token(client):
    """The saved access token; when it is about to expire a saved refresh token renews it over plain HTTP (no browser)."""
    path = auth_file(client.settings, client.profile)
    saved = json_read(path) or {}
    if saved.get("expires_at", 0) > time.time() + 30:
        return saved["access_token"]
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:  # two commands renewing at once would replay the same refresh token and get the family revoked
        fcntl.flock(lock, fcntl.LOCK_EX)
        return renew(client, path)


def chrome_entry(profile):
    """The OLX session the owner Chrome's tab last wrote to localStorage, read from the newest write-ahead log of its Local Storage database on disk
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


def from_chrome(client, saved):
    """The saved session is gone: take the owner Chrome tab's own (OLX_CHROME_PROFILE). A refresh token of the tab is used at most once here (its hash is kept):
    shared-family risk, the tab keeps its copy, and if the tab or this CLI rotates the token first the other copy is replayed, which makes Auth0 revoke the whole family."""
    entry = chrome_entry(client.settings.chrome_profile)
    used = saved.get("used_chrome_tokens", [])
    if not entry or (entry["refresh_token"] and digest(entry["refresh_token"]) in used):
        return None
    out = {"used_chrome_tokens": used[-19:] + ([digest(entry["refresh_token"])] if entry["refresh_token"] else [])}
    if entry["expires_at"] > time.time() + 60:
        return {**out, "access_token": entry["access_token"], "expires_at": entry["expires_at"], "saved_utc": utc(),
                **({"refresh_token": entry["refresh_token"]} if entry["refresh_token"] else {})}
    return exchange(client, entry["refresh_token"], out) if entry["refresh_token"] else None


def exchange(client, refresh_token, keep):
    """One refresh-token grant; the reply carries the next refresh token (rotation: the old one is dead). None when OLX refuses it."""
    status, body = call(client, "POST", AUTH, None, {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": refresh_token}, bearer=False)
    if status != 200 or not body or "access_token" not in body:
        return None
    return {**keep, "access_token": body["access_token"], "expires_at": time.time() + body.get("expires_in", 1200),
            "refresh_token": body.get("refresh_token", refresh_token), "saved_utc": utc()}


def renew(client, path):
    saved = json_read(path) or {}
    if saved.get("expires_at", 0) > time.time() + 30:  # another command renewed it while this one waited
        return saved["access_token"]
    keep = {"used_chrome_tokens": saved.get("used_chrome_tokens", [])}
    # rotation: the reply carries the next refresh token and the old one is dead, so it is saved before anything else
    fresh = exchange(client, saved["refresh_token"], keep) if saved.get("refresh_token") else None
    fresh = fresh or from_chrome(client, saved)
    if not fresh:
        raise Failure(3, "auth_required", "No valid OLX session token, and the owner Chrome holds no newer one.",
                      "Open olx.ro once in the owner Chrome, signed in, then retry.")
    json_write(path, fresh)
    return fresh["access_token"]


def quote(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def call(client, method, url, headers=None, body=None, bearer=True, raw=None):
    """One paced request. Returns (status, parsed JSON or None). 401 -> exit 3, 403/429 -> cooldown and exit 5."""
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
    config += 'write-out = "\\n%{http_code}"\n'
    with client.gate() as state:
        client.pause(state, max(client.interval, 2))
        try:
            done = subprocess.run(["curl", "-K", "-"], input=config.encode(), capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            raise Failure(4, "network", "OLX request failed.", "Check connectivity and that curl is installed.", True) from None
        finally:
            client.stamp(state)
        client.requests += 1
        text, _, code = done.stdout.rpartition(b"\n")
        status = int(code or 0)
        if status in (403, 429) and not text.lstrip().startswith(b'{"error"'):  # Auth0 answers its JSON errors with 403
            client.stamp(state, cooldown_until=time.time() + (3600 if status == 429 else 21600), exit_code=5)
            raise Failure(5, "blocked", f"OLX returned HTTP {status}.", "Wait for the cooldown to expire.", True)
    if status == 401:
        raise Failure(3, "auth_required", "OLX rejected the session token.", "Open olx.ro once in the owner Chrome, signed in, then retry.")
    if status == 0 or status >= 500:
        raise upstream("upstream", f"OLX returned HTTP {status or 'no response'}.")
    try:
        return status, json.loads(text) if text.strip() else None
    except ValueError:
        raise upstream("shape_changed", f"OLX returned a non-JSON body (HTTP {status}).") from None


def check(status, body, what):
    if not 200 <= status < 300:
        detail = json.dumps(body, ensure_ascii=False)[:300] if body else ""
        raise upstream("rejected" if status >= 400 else "unexpected_status", f"OLX refused {what} (HTTP {status}) {detail}".strip())
    return body


def write(client, method, url, headers, body, what):
    """The one call that changes the account. If it fails after the request may have left, flag it so nobody retries blindly."""
    try:
        status, reply = call(client, method, url, headers, body)
        check(status, reply, what)
    except Failure as exc:
        if exc.code in ("network", "upstream", "shape_changed", "unexpected_status"):
            exc.write_happened, exc.retryable = True, False
            exc.next_step = f"The {what} may have been applied: read it back before sending again."
        raise
    return status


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
    return {"items": rows, "total": body["metadata"]["total_elements"]}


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
    return {"items": [ad_row(a) for a in data["items"]], "total": data["totalCount"]}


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
    if head[:8] == b"\x89PNG\r\n\x1a\n":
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
    status = write(client, "PUT", put["url"], put["headers"], put["body"], "edit")
    sent.append({"step": "edit", "status": status})
    return {"sent": sent}


def preview(plan):
    return "preview", {"requests": plan, "next_step": "Add --confirm to send; nothing was sent."}


def send_reply(client, plan):
    step = plan[0]
    status = write(client, step["method"], step["url"], step["headers"], step["body"], "message")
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


def send_one(client, plan, what, step):
    """Send a one-request plan through the write path; the reply is returned as the step result."""
    request = plan[0]
    status = write(client, request["method"], request["url"], request["headers"], request["body"], what)
    return {"sent": [{"step": step, "status": status}]}
