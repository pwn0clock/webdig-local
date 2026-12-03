"""Direct retrieval of public pages and documents: polite HTTP, on-disk cache, block detection,
local-browser fallback for blocked / JS-only pages, Wayback fallback for dead ones."""
from __future__ import annotations
import hashlib, html, json, os, re, tempfile, time, urllib.robotparser
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from urllib.parse import urlsplit, urljoin
import requests
from . import config, safety, browser, public_proxy, search_health

@dataclass
class Fetched:
    url: str
    final_url: str = ""
    status: int = 0
    content_type: str = ""
    body: bytes = b""
    via: str = "http"            # http | browser | cache | wayback
    error: str = ""
    blocked: bool = False
    elapsed: float = 0.0
    notes: list[str] = field(default_factory=list)
    retrieved_at: str = ""
    original_transport: str = ""
    retry_after_seconds: int = 0
    rate_remaining: int | None = None

    @property
    def ok(self) -> bool:
        return not self.error and 200 <= self.status < 300 and bool(self.body)

    @property
    def is_pdf(self) -> bool:
        return self.body[:5] == b"%PDF-" or "application/pdf" in self.content_type

    def text(self) -> str:
        m = re.search(r"charset=([\w-]+)", self.content_type or "")
        encs = ([m.group(1)] if m else []) + ["utf-8", "latin-1"]
        for e in encs:
            try:
                return self.body.decode(e)
            except (UnicodeDecodeError, LookupError):
                continue
        return self.body.decode("utf-8", "replace")

_BLOCK_MARKS = re.compile(
    r"(captcha|unusual traffic|anomaly-modal|are you a robot|cf-chl|just a moment\.\.\.|access denied"
    r"|enable javascript and cookies|verify you are (a )?human|bots? detected|pardon our interruption)", re.I)
_last_hit: dict[str, float] = {}
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
_session: requests.Session | None = None

def _sess() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.trust_env = False
        _session.headers.update({
            "User-Agent": config.load()["fetch"]["user_agent"],
            "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.8"})
    return _session

def _cache_path(key: str):
    d = config.home() / "cache"
    d.mkdir(exist_ok=True)
    return d / hashlib.sha256(key.encode()).hexdigest()[:32]

def _throttle(host: str) -> None:
    delay = config.load()["fetch"]["min_delay_per_host"]
    wait = _last_hit.get(host, 0) + delay - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_hit[host] = time.time()

def _timeout(deadline: float | None) -> float:
    limit = config.load()["fetch"]["timeout"]
    return limit if deadline is None else max(0.25, min(limit, deadline - time.time()))


class ScheduledRedirect(Exception):
    def __init__(self, target, reason, delay):
        self.target, self.reason, self.delay = target, reason, delay


def _request(url: str, method: str, data: dict | None, deadline: float | None, loopback: bool = False, headers=None, tor_port=None, redirect_spacing=None):
    fixture = config.load()["fetch"]["allow_private_hosts"]
    for _ in range(7):
        if deadline is not None and time.time() >= deadline:
            raise requests.Timeout("Research deadline reached")
        private = fixture or loopback
        safety.check_url(url, private)
        proxies = {} if private else dict.fromkeys(("http", "https"), public_proxy.endpoint(tor_port) if tor_port else public_proxy.endpoint())
        response = _sess().request(method, url, data=data, timeout=_timeout(deadline), stream=True,
                                   allow_redirects=False, headers=headers, proxies=proxies, verify=public_proxy.ca_bundle() or True)
        if not response.is_redirect:
            return response
        with response:
            new_url = urljoin(response.url, response.headers["Location"])
            if urlsplit(new_url).netloc != urlsplit(url).netloc:
                headers = None
                if redirect_spacing is not None:
                    target_host = urlsplit(new_url).netloc
                    reason, delay = search_health.acquire(target_host, redirect_spacing, deadline)
                    if reason:
                        raise ScheduledRedirect(new_url, reason, delay)
            url = new_url
            if response.status_code in (301, 302, 303) and method == "POST":
                method, data = "GET", None
        loopback = False
    raise requests.TooManyRedirects("Too many document redirects")


def _atomic_write(path, data: bytes):
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            name = temp.name
            temp.write(data)
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def _robots_ok(url: str, deadline=None) -> bool:
    u = urlsplit(url)
    base = f"{u.scheme}://{u.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            with _request(base + "/robots.txt", "GET", None, deadline) as r:
                rp.parse(r.text[:100_000].splitlines() if r.status_code == 200 else [])
            _robots[base] = rp
        except Exception:
            _robots[base] = None
    rp = _robots[base]
    return True if rp is None else rp.can_fetch(config.load()["fetch"]["user_agent"], url)

def looks_blocked(status: int, body: bytes) -> bool:
    if status in (401, 403, 429, 503):
        return True
    head = body[:6000].decode("utf-8", "ignore")
    title = re.search(r"<title[^>]*>\s*([^<]+)", head, re.I)
    if title and html.unescape(title[1]).strip().casefold() in ("client challenge", "making sure you're not a bot!"):
        return True
    if status == 203 and re.search(r"cookies must be enabled|enable cookies\b", head, re.I):
        return True
    return len(body) < 60_000 and bool(_BLOCK_MARKS.search(head)) and len(re.sub(r"<[^>]+>", "", head)) < 3000

def search_rate_notice(body: bytes) -> bool:
    signals = rb"too many requests|rate limit exceeded|secondary rate limit"
    if not re.search(signals, body, re.I):
        return False
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(body, "lxml")
    notice = " ".join(el.get_text(" ", strip=True) for el in soup.select("title, h1, [role=alert], .flash-error"))
    return bool(re.search(signals.decode(), notice, re.I))


def looks_js_shell(body: bytes) -> bool:
    """HTML that carries almost no text until scripts run."""
    if body[:5] == b"%PDF-" or b"<script" not in body[:200_000].lower():
        return False
    html = body[:400_000].decode("utf-8", "ignore")
    text = re.sub(r"(?is)<(script|style|noscript|svg|template)\b.*?</\1>", " ", html)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
    return len(text) < 400

_scheduled_reads = ContextVar("scheduled_reads", default=False)


@contextmanager
def scheduled_reads():
    token = _scheduled_reads.set(True)
    try:
        yield
    finally:
        _scheduled_reads.reset(token)


def _serialize_search(fn):
    @wraps(fn)
    def guarded(url, **options):
        if _scheduled_reads.get():
            options.setdefault("search_spacing", 0)
        if options.get("search_spacing") is None:
            return fn(url, **options)
        with search_health.host_lock(urlsplit(url).netloc, options.get("deadline")) as held:
            if held:
                return fn(url, **options)
            return Fetched(url=url, via="scheduler", error="deadline")
    return guarded


@_serialize_search
def fetch(url: str, *, method: str = "GET", data: dict | None = None, transport: str = "auto",
          use_cache: bool = True, deadline: float | None = None, wayback: bool = True, local_search: bool = False,
          search_spacing: float | None = None, headers: dict | None = None,
          tor_port: int | None = None, structured: bool = False) -> Fetched:
    """transport: auto (HTTP, then browser if blocked or JS-only) | http | browser."""
    cfg = config.load()["fetch"]
    t0 = time.time()
    out = Fetched(url=url)
    if deadline is not None and time.time() >= deadline:
        return Fetched(url=url, error="deadline")
    local_search = bool(local_search and _configured_search(url))
    try:
        safety.check_url(url, cfg["allow_private_hosts"] or local_search)
    except safety.UnsafeURL as e:
        if "cannot resolve" not in str(e):
            out.error = f"unsafe-url: {e}"
            return out
        out.error = "dns-failure"      # dead domain: fall through to the Wayback fallback
    key = f"{method} {url} {json.dumps(data, sort_keys=True) if data else ''} {transport}"
    if tor_port or headers:
        key += json.dumps([tor_port, headers], sort_keys=True)
    cp = _cache_path(key)
    if use_cache:
        try:
            meta = json.loads(cp.with_suffix(".json").read_bytes())
            if time.time() - meta["t"] < cfg["cache_ttl"]:
                body = cp.with_suffix(".bin").read_bytes()
                if meta.get("sha256") == hashlib.sha256(body).hexdigest():
                    json_body = structured and body.lstrip().startswith((b"{", b"["))
                    if search_spacing is not None and not json_body and (looks_blocked(meta["f"]["status"], body) or search_rate_notice(body)):
                        raise ValueError("cached search challenge")
                    out = Fetched(**meta["f"], body=body)
                    out.notes.append(f"cached {out.via} response")
                    out.original_transport = out.via
                    out.via, out.elapsed = "cache", 0.0
                    return out
        except (OSError, ValueError, KeyError, TypeError):
            pass
    host = urlsplit(url).netloc
    if search_spacing is not None:
        reason, delay = search_health.acquire(host, max(search_spacing, cfg["min_delay_per_host"]), deadline)
        if reason:
            return Fetched(url=url, via="scheduler", error=reason, retry_after_seconds=delay)
    if cfg["respect_robots"] and not local_search and not _robots_ok(url, deadline):
        out.error = "robots-disallowed"
        return out

    def by_http() -> None:
        _throttle(host)
        try:
            extra = {"headers": headers, "tor_port": tor_port} if headers or tor_port else {}
            if search_spacing is not None:
                extra["redirect_spacing"] = cfg["min_delay_per_host"]
            with _request(url, method, data, deadline, local_search, **extra) as response:
                out.status, out.final_url = response.status_code, response.url
                out.content_type = response.headers.get("content-type", "")
                if response.headers.get("Retry-After"):
                    out.retry_after_seconds = search_health.delay_seconds(response.headers["Retry-After"][:60], time.time())
                    out.notes.append(f'Retry-After: {response.headers["Retry-After"][:60]}')
                remaining = response.headers.get("X-RateLimit-Remaining", "")
                if remaining.isdigit() and len(remaining) < 16:
                    out.rate_remaining = int(remaining)
                    reset = response.headers.get("X-RateLimit-Reset", "")
                    if out.rate_remaining == 0 and reset.isdigit() and len(reset) < 13:
                        out.retry_after_seconds = max(out.retry_after_seconds, int(reset) - int(time.time()))
                body = bytearray()
                for chunk in response.iter_content(65536):
                    if deadline is not None and time.time() >= deadline:
                        raise requests.Timeout("Research deadline reached during download")
                    if len(body) + len(chunk) > cfg["max_bytes"]:
                        out.error = "document-too-large"
                        return
                    body.extend(chunk)
                out.body = bytes(body)
                out.blocked = looks_blocked(out.status, out.body)
                if structured and out.status == 200 and out.body.lstrip().startswith((b"{", b"[")):
                    out.blocked = False
                out.error = "" if 200 <= out.status < 300 else f"http-{out.status}"
        except ScheduledRedirect as e:
            out.final_url, out.error, out.retry_after_seconds = e.target, e.reason, e.delay
            out.via = "scheduler"
        except (requests.RequestException, safety.UnsafeURL) as e:
            if isinstance(e, safety.UnsafeURL):
                out.error = f"unsafe-url: {e}"
            elif isinstance(e, requests.Timeout):
                out.error = "timeout"
                if isinstance(e, requests.ConnectTimeout):
                    phase = "connecting"
                elif out.status:
                    phase = "reading the response body"
                else:
                    phase = "waiting for response headers"
                out.notes.append(f"HTTP timeout while {phase}")
                if getattr(e, "request", None) is not None:
                    out.final_url = e.request.url
            else:
                out.error = type(e).__name__
        except OSError:
            out.error = "Could not load the configured certificate bundle"

    def by_browser(reason: str) -> None:
        if not browser.available():
            out.notes.append(f"browser unavailable ({reason})")
            return
        _throttle(host)
        try:
            status, final, html = browser.render(url, timeout=_timeout(deadline), post=data if method == "POST" else None)
            body = html.encode("utf-8")
            out.notes.append(f"browser: {reason}")
            out.status, out.final_url, out.body = status, final, body
            out.content_type, out.via = "text/html; charset=utf-8", "browser"
            out.blocked = looks_blocked(status, body)
            out.error = "" if 200 <= status < 400 else f"http-{status}"
            if len(body) > cfg["max_bytes"]:
                out.body, out.error = b"", "document-too-large"
        except Exception as e:
            out.notes.append(f"browser failed: {type(e).__name__}: {str(e)[:100]}")

    if out.error == "dns-failure":
        pass
    elif transport == "browser":
        by_browser("engine requires a browser")
        if not out.body and not out.error:
            out.error = "browser-unavailable" if not browser.available() else "browser-failed: " + (out.notes[-1][:90] if out.notes else "")
    else:
        by_http()
        if out.via == "scheduler":
            return out
        if transport == "auto" and cfg["browser_fallback"] and not out.is_pdf:
            if out.ok and "html" in out.content_type and looks_js_shell(out.body):
                by_browser("page has no text without JavaScript")
    if out.blocked and not out.error:
        out.error = "blocked"
    if search_spacing is not None:
        if out.status == 200 and not out.error and not structured and search_rate_notice(out.body):
            out.error = "rate-limited"
        response_host = urlsplit(out.final_url).netloc or host
        if out.status == 429 or out.rate_remaining == 0 or out.error == "rate-limited" or (out.retry_after_seconds and out.status >= 400):
            out.retry_after_seconds = out.retry_after_seconds or 60
            search_health.defer(response_host, "rate-limited", out.retry_after_seconds)
        elif out.blocked or 500 <= out.status < 600:
            reason = "upstream-error" if out.status >= 500 else "access-blocked"
            out.retry_after_seconds = out.retry_after_seconds or (20 if out.status >= 500 else 300)
            search_health.defer(response_host, reason, out.retry_after_seconds)
    # dead page: try the most recent Wayback capture (a plain page request, not an API)
    wb = cfg["wayback_base"].rstrip("/")
    if (wayback and cfg["wayback_fallback"] and (not _scheduled_reads.get() or urlsplit(wb).netloc != host) and method == "GET" and not url.startswith(wb + "/web/")
            and not local_search and not out.error.startswith("unsafe-url")
            and out.error not in ("SSLError", "Could not load the configured certificate bundle")
            and (out.status in (404, 410, 451) or not out.status)):
        first_error = out.error
        arch = fetch(f"{wb}/web/2id_/{url}", transport="http", use_cache=use_cache, deadline=deadline)
        if arch.ok:
            arch.url, arch.via = url, "wayback"
            arch.notes.append(f"live page failed ({first_error}); using Wayback capture {arch.final_url}")
            out = arch
    out.final_url = out.final_url or url
    out.elapsed = round(time.time() - t0, 2)
    if out.ok and not out.retrieved_at:
        out.retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if out.ok and use_cache:
        meta = asdict(out)
        meta.pop("body")
        _atomic_write(cp.with_suffix(".bin"), out.body)
        _atomic_write(cp.with_suffix(".json"), json.dumps({"t": time.time(), "f": meta,
                                                         "sha256": hashlib.sha256(out.body).hexdigest()}).encode())
    return out

def absolutize(base: str, href: str) -> str:
    try:
        return urljoin(base, href)
    except ValueError:
        return href


def _configured_search(url: str) -> bool:
    endpoint = config.load()["discovery"]["searxng_url"]
    if not endpoint:
        return False
    try:
        safety.check_local_service(endpoint)
        expected = urlsplit(endpoint.rstrip("/") + "/search")
        actual = urlsplit(url)
        return (expected.scheme, expected.netloc, expected.path) == (actual.scheme, actual.netloc, actual.path)
    except ValueError:
        return False
