"""Same-origin, robots-gated HTTP GETs with a shared request clock."""
import email.utils
import fcntl
import hashlib
import http.client
import json
import math
import os
import random
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from cli_session import require_installed
from cli_session.pacing import Count
from protego import Protego

ORIGIN = "https://www.olx.ro"
ROBOTS = ORIGIN + "/robots.txt"
PRODUCT = "olx-cli"
AGENT = PRODUCT + "/0.1"
MAX_BODY = 16 * 1024 * 1024
CHALLENGE = re.compile(r"<title[^>]*>\s*(?:just a moment|access denied|robot check|captcha)|"
                       r"captcha-delivery\.com/captcha|id=['\"](?:challenge-form|px-captcha)['\"]", re.I)


class Failure(Exception):
    write_happened = False  # "unknown" when the failing call was a write that may have been applied

    def __init__(self, exit_code, code, message, next_step, retryable=False):
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code
        self.next_step = next_step
        self.retryable = retryable


def usage(message):
    return Failure(2, "usage", message, "Run olx --help or the command's --help.")


def upstream(code, message):
    return Failure(4, code, message, "Check the OLX response and retry once the cause is resolved.")


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def json_write(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        name = stream.name
        try:
            json.dump(value, stream, ensure_ascii=False)
            stream.close()
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)


def eligible(url):
    # Limit both direct and redirected reads to public real estate pages.
    try:
        parts = urlsplit(url)
        return (
            url.startswith(ORIGIN + "/")
            and parts.netloc == "www.olx.ro"
            and not parts.fragment
            and not re.search(r"[\x00-\x20\\]", url)
            and (
                re.fullmatch(r"/imobiliare/(?:[a-z0-9_-]+/)*", parts.path)
                or re.fullmatch(r"/oferte/user/[A-Za-z0-9_-]{3,40}/", parts.path)
                or re.fullmatch(r"/d/oferta/[A-Za-z0-9_-]+-ID[A-Za-z0-9]+\.html", parts.path)
                or parts.path == "/robots.txt" and not parts.query
            )
        )
    except ValueError:
        return False


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Settings:
    config: Path
    cache: Path
    state: Path
    data: Path
    max_age: int
    chrome_profile: Path

    @classmethod
    def load(cls, max_age=None):
        def home(key, fallback):
            root = Path(os.environ.get(key, ""))
            return root if root.is_absolute() else Path.home() / fallback

        config = home("XDG_CONFIG_HOME", ".config") / PRODUCT / "config"
        value, profile = "3600", "~/.config/google-chrome"
        if config.is_file():
            for line in config.read_text().splitlines():
                key, sep, item = line.split("#", 1)[0].partition("=")
                if sep and key.strip() == "OLX_MAX_AGE":
                    value = item.strip().strip("'\"")
                elif sep and key.strip() == "OLX_CHROME_PROFILE":
                    profile = item.strip().strip("'\"")
        if max_age is None:
            try:
                max_age = int(os.environ.get("OLX_MAX_AGE", value))
            except ValueError:
                raise usage("OLX_MAX_AGE must be a nonnegative integer.") from None
        if max_age < 0:
            raise usage("Cache max age must be nonnegative.")
        return cls(config, home("XDG_CACHE_HOME", ".cache") / PRODUCT,
                   home("XDG_STATE_HOME", ".local/state") / PRODUCT,
                   home("XDG_DATA_HOME", ".local/share") / PRODUCT, max_age,
                   Path(os.environ.get("OLX_CHROME_PROFILE", profile)).expanduser())


@dataclass(frozen=True)
class Page:
    body: str
    source_url: str
    retrieved_utc: str


class Client:
    def __init__(self, settings, fresh=False, command="read", interval=0):
        self.settings = settings
        self.fresh = fresh
        self.command = command
        self.warnings = []
        self.interval = interval
        self.profile = None
        self.snapshot_page_limit = None
        self.requests = 0
        self.cache_hits = 0
        self.policy = None
        self.wrote = None  # (what, where to read it back) once a write left; whatever fails after that is unconfirmed
        self.clock = settings.state / "http.json"

    def cache_path(self, url):
        return self.settings.cache / (hashlib.sha256(url.encode()).hexdigest() + ".json")

    def cached(self, url):
        return json_read(self.cache_path(url))

    @contextmanager
    def gate(self):
        """One request at a time across processes: take the lock, refuse during a cooldown, yield the clock state."""
        self.settings.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.settings.state / "http.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json_read(self.clock) or {}
            if time.time() < state.get("cooldown_until", 0):
                until = datetime.fromtimestamp(state["cooldown_until"], timezone.utc).isoformat()
                raise Failure(state["exit_code"], "cooldown", f"OLX cooldown is active until {until}.",
                              "Wait for the cooldown to expire.", True)
            yield state

    def pause(self, state, delay):
        require_installed()  # the one step before every network request (public read and curl call): refuses outside a mise install
        if state.get("last"):
            time.sleep(max(0, state["last"] + delay - time.time()))
        Count("olx", self.profile or "").take()  # the account's count that every program shares

    def stamp(self, state, **cooldown):
        state.update(last=time.time(), **cooldown)
        json_write(self.clock, state)

    def request(self, url, rules=None, force=False):
        with self.gate() as state:
            if rules is not None and not rules.can_fetch(url, PRODUCT):
                raise Failure(5, "robots_disallowed", "OLX robots.txt disallows this URL.",
                              "Use an allowed public OLX page.")
            cached = self.cached(url)
            max_age = 86400 if url == ROBOTS and self.settings.max_age else self.settings.max_age  # robots.txt: one read a day (RFC 9309 allows a day), not one per cache window
            if cached and not force and max_age and time.time() - cached["fetched"] < max_age:
                self.cache_hits += 1
                return cached["status"], cached["body"], cached["retrieved_utc"], None

            delay = max(0, rules.crawl_delay(PRODUCT) or 0) if rules else 0
            self.pause(state, max(delay, self.interval, random.uniform(1, 2)))
            self.requests += 1
            try:
                try:
                    response = build_opener(ProxyHandler({}), NoRedirect()).open(
                        Request(url, headers={"User-Agent": AGENT, "Accept": "text/html,text/plain"},
                                method="GET"),
                        timeout=25,
                    )
                except HTTPError as error:
                    response = error
                with response:
                    status, headers = response.status, response.headers
                    raw = response.read(4096 if status >= 400 else MAX_BODY + 1)
                body = raw.decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException) as error:  # a body cut half-way is an HTTPException
                raise Failure(4, "network", f"OLX request failed ({type(error).__name__}).",
                              "Check connectivity before trying again.", True) from None
            finally:
                self.stamp(state)

            challenge = headers.get("cf-mitigated", "").lower() == "challenge" or bool(CHALLENGE.search(body[:100000]))
            if status in (403, 429) or challenge or status >= 500:
                code = 5 if status in (403, 429) or challenge else 4
                default = 3600 if status == 429 else (21600 if code == 5 else 60)
                wait = max(60 if code == 5 else 1, retry_after(headers.get("Retry-After"), default))
                self.stamp(state, cooldown_until=time.time() + wait, exit_code=code)
                raise Failure(code, "blocked" if code == 5 else "upstream",
                              f"OLX returned HTTP {status}" + (" with a challenge." if challenge else "."),
                              "Wait for the cooldown to expire.", True)
            if status == 401:
                raise Failure(3, "auth_required", "OLX requires a session for this URL.",
                              "Use a public OLX page.")
            if len(raw) > MAX_BODY:
                raise upstream("oversize", "The response exceeds the size limit.")
            stamp = utc()
            if status == 200 or (url == ROBOTS and status in (404, 410)):
                json_write(self.cache_path(url), {
                    "fetched": time.time(), "status": status, "body": body, "retrieved_utc": stamp,
                })
            return status, body, stamp, headers.get("Location")

    def robots(self, live=False):
        status, body, stamp, _ = self.request(ROBOTS, force=live)
        if status not in (200, 404, 410):
            raise upstream("robots_unavailable", "Could not verify OLX robots.txt.")
        if status == 200 and body.lstrip().startswith("<"):
            raise upstream("robots_unavailable", "OLX robots.txt returned HTML.")
        return Protego.parse(body if status == 200 else ""), stamp

    def get(self, url):
        if not eligible(url):
            raise usage("Use a public www.olx.ro real estate or listing URL.")
        if url == ROBOTS:
            status, body, stamp, _ = self.request(ROBOTS, force=self.fresh)
            return Page(body, url, stamp) if status == 200 else None
        if self.policy is None:
            self.policy, _ = self.robots()
        for _ in range(4):
            status, body, stamp, redirect = self.request(url, self.policy, self.fresh)
            if status == 200:
                return Page(body, url, stamp)
            if status in (404, 410):
                return None
            if status in (301, 302, 303, 307, 308) and redirect:
                url = urljoin(url, redirect)
                if eligible(url) and url != ROBOTS:
                    continue
            raise upstream("upstream", f"OLX returned HTTP {status} or an unsupported redirect.")
        raise upstream("redirect_loop", "Too many OLX redirects.")


def retry_after(value, default):
    if value:
        try:
            seconds = float(value)
            if math.isfinite(seconds):
                return max(1, seconds)
        except ValueError:
            pass
        try:
            return max(1, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
    return default
