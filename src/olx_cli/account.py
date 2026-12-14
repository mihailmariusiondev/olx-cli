"""Own-account commands: chat inbox, own ads and ad edits.

The bearer token comes from a signed-in Chrome tab (`auth login`). Every write
previews unless --confirm. Requests go through curl over HTTP/2 because
www.olx.ro refuses other TLS clients; the token reaches curl on stdin, never argv.
"""
import fcntl
import json
import os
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


def auth_file(settings):
    return settings.data / "auth.json"


def auth_login(settings, port):
    """Copy the access token that OLX's own page keeps in localStorage; it lives about 20 minutes."""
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
        token, expires = entry["body"]["access_token"], entry["expiresAt"]
    except (TypeError, KeyError, ValueError):
        raise Failure(3, "auth_required", "The OLX tab holds no signed-in session.", "Sign in to olx.ro and retry.") from None
    if expires < time.time() + 60:
        raise Failure(3, "auth_required", "The token in the tab is about to expire.", "Reload the OLX tab and retry.")
    json_write(auth_file(settings), {"access_token": token, "expires_at": expires, "saved_utc": utc()})
    return auth_status(settings)


def auth_status(settings):
    saved = json_read(auth_file(settings)) or {}
    left = int(saved.get("expires_at", 0) - time.time())
    return {"logged_in": left > 0, "seconds_left": max(left, 0), "saved_utc": saved.get("saved_utc"),
            "file": str(auth_file(settings))}


def token(settings):
    saved = json_read(auth_file(settings)) or {}
    if saved.get("expires_at", 0) < time.time() + 5:
        raise Failure(3, "auth_required", "No valid OLX session token.", "Run: olx auth login --cdp-port PORT")
    return saved["access_token"]


def quote(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def call(client, method, url, headers=None, body=None, bearer=True, raw=None):
    """One paced request. Returns (status, parsed JSON or None). 401 -> exit 3, 403/429 -> cooldown and exit 5."""
    settings = client.settings
    head = {"User-Agent": AGENT, "Accept": "application/json", **(headers or {})}
    if bearer:
        head["Authorization"] = "Bearer " + token(settings)
    if body is not None:
        head["Content-Type"] = "application/json"
    config = "".join(f"header = {quote(f'{k}: {v}')}\n" for k, v in head.items())
    config += f"url = {quote(url)}\nrequest = {method}\nsilent\nshow-error\nhttp2\nmax-time = 60\n"
    if body is not None:
        config += f"data-raw = {quote(json.dumps(body, ensure_ascii=False))}\n"
    if raw is not None:
        config += f"data-binary = {quote('@' + str(raw))}\n"
    config += 'write-out = "\\n%{http_code}"\n'
    settings.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (settings.state / "http.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json_read(client.clock) or {}
        if time.time() < state.get("cooldown_until", 0):
            until = datetime.fromtimestamp(state["cooldown_until"], timezone.utc).isoformat()
            raise Failure(state["exit_code"], "cooldown", f"OLX cooldown is active until {until}.",
                          "Wait for the cooldown to expire.", True)
        if state.get("last"):
            time.sleep(max(0, state["last"] + max(client.interval, 2) - time.time()))
        try:
            done = subprocess.run(["curl", "-K", "-"], input=config.encode(), capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            raise Failure(4, "network", "OLX request failed.", "Check connectivity and that curl is installed.", True) from None
        finally:
            state["last"] = time.time()
            json_write(client.clock, state)
        client.requests += 1
        text, _, code = done.stdout.rpartition(b"\n")
        status = int(code or 0)
        if status in (403, 429):
            state.update(cooldown_until=time.time() + (3600 if status == 429 else 21600), exit_code=5)
            json_write(client.clock, state)
            raise Failure(5, "blocked", f"OLX returned HTTP {status}.", "Wait for the cooldown to expire.", True)
    if status == 401:
        raise Failure(3, "auth_required", "OLX rejected the session token.", "Run: olx auth login --cdp-port PORT")
    if status == 0 or status >= 500:
        raise upstream("upstream", f"OLX returned HTTP {status or 'no response'}.")
    try:
        return status, json.loads(text) if text.strip() else None
    except ValueError:
        raise upstream("shape_changed", f"OLX returned a non-JSON body (HTTP {status}).") from None


def check(status, body, what):
    if status >= 400:
        detail = json.dumps(body, ensure_ascii=False)[:300] if body else ""
        raise upstream("rejected", f"OLX refused {what} (HTTP {status}) {detail}".strip())
    return body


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
                return struct.unpack(">HH", head[i + 7:i + 9])[::-1]
            i += 2 + size
    raise usage("--photo-1 takes a JPEG or PNG file.")


def image_entry(filename, width, height):
    return {"filename": filename, "rotation": 0, "width": width, "height": height,
            "url": f"https://frankfurt.apollo.olxcdn.com:443/v1/files/{filename}/image"}


def edit_plan(client, ad_id, price, description, order, photo):
    """Build the exact edit request (reads only). Returns (plan, photo file or None), or (None, None) for an unknown ad."""
    view = posting_view(client, ad_id)
    if view is None:
        return None, None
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
        images[0] = image_entry("<filename from the upload>", width, height)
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
    return plan, photo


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
        put["body"]["images"][0]["filename"] = filename
        put["body"]["images"][0]["url"] = image_entry(filename, 0, 0)["url"]
    status, body = call(client, "PUT", put["url"], put["headers"], put["body"])
    check(status, body, "the edit")
    sent.append({"step": "edit", "status": status})
    return {"sent": sent}


def preview(plan):
    return "preview", {"requests": plan, "next_step": "Add --confirm to send; nothing was sent."}


def send_reply(client, plan):
    step = plan[0]
    status, body = call(client, step["method"], step["url"], step["headers"], step["body"])
    check(status, body, "the message")
    return {"sent": [{"step": "reply", "status": status, "message_id": step["body"]["message"]["message_id"]}]}
