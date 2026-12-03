"""Public-source navigation through a fresh Google Chrome or Chromium context."""
from __future__ import annotations

import atexit
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from . import config, public_proxy, safety

_state = {}
_scroll = ContextVar("scroll_research_page", default=False)


@contextmanager
def scroll_pages():
    token = _scroll.set(True)
    try:
        yield
    finally:
        _scroll.reset(token)


def available() -> bool:
    if str(config.load()["browser"]["enabled"]).lower() == "false":
        return False
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return False
    return True


def executable() -> str:
    configured = config.load()["browser"]["executable_path"]
    return configured or next((p for p in ("/opt/google/chrome/chrome", "/usr/bin/google-chrome", "/usr/bin/chromium")
                               if Path(p).is_file()), "")


def _browser(local_fixture: bool):
    if "browser" in _state and _state["local_fixture"] == local_fixture:
        return _state["browser"]
    close()
    from playwright.sync_api import sync_playwright

    cfg = config.load()["browser"]
    path = executable()
    headless = cfg["headless"]
    if headless == "auto":
        headless = not bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    settings = {"headless": bool(headless), "args": ["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", *cfg["args"]],
                "chromium_sandbox": cfg["sandbox"], "timeout": cfg["startup_timeout_ms"]}
    if path:
        settings["executable_path"] = path
    if not local_fixture:
        settings["proxy"] = {"server": public_proxy.endpoint(), "bypass": "<-loopback>"}
    driver = sync_playwright().start()
    try:
        instance = driver.chromium.launch(**settings)
    except Exception:
        driver.stop()
        raise
    _state.update(browser=instance, driver=driver, local_fixture=local_fixture)
    return instance


def close() -> None:
    instance = _state.pop("browser", None)
    driver = _state.pop("driver", None)
    try:
        if instance:
            instance.close()
    finally:
        if driver:
            driver.stop()


atexit.register(close)


def render(url: str, timeout: float = 20, post: dict | None = None) -> tuple[int, str, str]:
    end = time.monotonic() + timeout
    cfg = config.load()
    local_fixture = bool(cfg["fetch"]["allow_private_hosts"])
    if url != "about:blank" and not url.startswith("data:text/html,"):
        safety.check_url(url, local_fixture)
    context = _browser(local_fixture).new_context(
        locale="en-US", accept_downloads=False, service_workers="block")
    page = context.new_page()
    page.set_default_timeout(max(250, int(timeout * 1000)))
    target = urlsplit(url)

    def guard(route):
        request = route.request
        next_url = urlsplit(request.url)
        if request.resource_type in ("image", "media", "font") or next_url.scheme not in ("http", "https"):
            return route.abort()
        if request.method not in ("GET", "HEAD") and not (
            post is not None and request.method == "POST" and next_url.netloc == target.netloc
            and next_url.path == target.path and request.is_navigation_request()
        ):
            return route.abort()
        return route.continue_()

    context.route("**/*", guard)
    try:
        if post:
            fields = "".join(f'<input name="{escape(k, quote=True)}" value="{escape(v, quote=True)}">' for k,v in post.items())
            page.set_content(f'<form id="f" method="post" action="{escape(url, quote=True)}">{fields}</form>')
            with page.expect_navigation(wait_until="domcontentloaded") as navigation:
                page.evaluate("document.getElementById('f').submit()")
            response = navigation.value
        else:
            response = page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(min(cfg["browser"]["settle_ms"], int(timeout * 1000 / 5)))
        if _scroll.get():
            # Give lazy content a bounded part of the page budget.
            scroll_end = min(end, time.monotonic() + 2)
            while time.monotonic() + .25 < scroll_end:
                before = page.evaluate("document.documentElement.scrollHeight")
                page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                page.wait_for_timeout(200)
                if page.evaluate("document.documentElement.scrollHeight") <= before:
                    break
        if page.url.startswith(("http://", "https://")):
            safety.check_url(page.url, local_fixture)
        return response.status if response else 0, page.url, page.content()
    finally:
        context.close()
