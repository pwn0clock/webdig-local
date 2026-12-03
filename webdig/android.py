"""Search in the Google app on a USB-connected Android phone. Results are leads, never evidence.

The app renders results in a WebView whose accessibility tree `uiautomator dump` can read. A result
card shows only the site origin; tapping the title starts a browser activity whose launch intent
carries the exact destination URL. A failure is never reported as an empty search.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from . import config, safety, search_health

PKG = "com.google.android.googlequicksearchbox"
X_PKG = "com.twitter.android"
HOST = "google-app.phone"          # scheduling key shared by CLI, MCP and discovery
DUMP_PATH = "/sdcard/webdig-ui.xml"
# Outcomes that are neither a result list nor a confirmed empty search.
FAILURES = ("disabled", "adb-missing", "device-unavailable", "device-unauthorized", "multiple-devices",
            "device-locked", "app-missing", "challenge", "unrecognized-screen", "timeout", "quota",
            "cooldown", "deferred", "error")
CHALLENGE = re.compile(r"unusual traffic|not a robot|i'm not a robot|captcha|automated queries|verify (?:that )?you(?:'re| are) (?:a )?human", re.I)
EMPTY = re.compile(r"did not match any (?:documents|results)|no results found for|it looks like there aren't (?:many )?(?:great )?matches"
                   r"|image of a yeti fishing", re.I)   # alt text of the app's no-results illustration
BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_sleep = time.sleep


def cfg() -> dict:
    return config.load()["android"]


def _adb(*args: str, timeout: float = 20, serial: str = "") -> subprocess.CompletedProcess:
    """The only place that runs adb. Arguments are a list; nothing passes through a local shell."""
    cmd = [cfg()["adb"], *(("-s", serial) if serial else ()), *args]
    return subprocess.run(cmd, capture_output=True, timeout=timeout, text=True, errors="replace")


def _shell(serial: str, command: str, timeout: float = 20) -> str:
    return _adb("shell", command, timeout=timeout, serial=serial).stdout


def status(package: str = PKG) -> dict:
    """Readiness of the phone route, without touching the screen."""
    c = cfg()
    out = {"state": "ready", "detail": "", "device": "", "enabled": bool(c["enabled"]),
           "searches_today": search_health.count(HOST), "max_per_day": c["max_per_day"]}

    def fail(state, detail):
        out.update(state=state, detail=detail)
        return out

    if not shutil.which(c["adb"]):
        return fail("adb-missing", "adb is not installed or not on PATH")
    try:
        listing = _adb("devices").stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        return fail("adb-missing", f"adb did not respond: {exc}")
    rows = [line.split("\t") for line in listing.splitlines()[1:] if "\t" in line]
    if c["serial"]:
        rows = [r for r in rows if r[0] == c["serial"]]
    if not rows:
        return fail("device-unavailable", "No phone attached. Plug it in and enable USB debugging.")
    unauthorized = [r for r in rows if r[1].strip() != "device"]
    ready = [r for r in rows if r[1].strip() == "device"]
    if not ready:
        return fail("device-unauthorized", f"Phone state is {unauthorized[0][1].strip()!r}. Accept the USB debugging prompt on the phone.")
    if len(ready) > 1:
        return fail("multiple-devices", "Several phones attached. Set [android].serial.")
    serial = out["device"] = ready[0][0]
    try:
        if not _shell(serial, f"pm path {package}").strip():
            app = "X" if package == X_PKG else "Google"
            return fail("app-missing", f"The {app} app is not installed on the phone.")
        if "Awake" not in _shell(serial, "dumpsys power | grep mWakefulness="):
            _shell(serial, "input keyevent KEYCODE_WAKEUP")
            _sleep(0.8)
        window = _shell(serial, "dumpsys window | grep -E 'isKeyguardShowing|mDreamingLockscreen'")
        if re.search(r"isKeyguardShowing=true|mDreamingLockscreen=true", window):
            return fail("device-locked", "Phone is locked. Unlock it; Webdig never unlocks a phone.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return fail("device-unavailable", f"Phone stopped responding: {exc}")
    return out


def open_x_search(query: str) -> dict:
    """Hand one query to the installed X app and return control to the owner."""
    if not isinstance(query, str) or not query.strip() or not query.isprintable() or len(query) > 250:
        raise ValueError("Enter printable X search terms up to 250 characters.")
    if not cfg()["enabled"]:
        return {"outcome": "disabled", "detail": "The USB phone route is disabled."}
    with search_health.host_lock(HOST, time.time() + 3) as locked:
        if not locked:
            return {"outcome": "phone-busy", "detail": "The Google app is being used for another search."}
        state = status(X_PKG)
        if state["state"] != "ready":
            return {"outcome": state["state"], "detail": state["detail"]}
        url = "twitter://search?" + urlencode({"query": query.strip()})
        try:
            command = f"am start -W -a android.intent.action.VIEW -p {X_PKG} -d {shlex.quote(url)}"
            started = _adb("shell", command, serial=state["device"], timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return {"outcome": "error", "detail": "The phone did not start the X app in time."}
        if started.returncode or "Status: ok" not in started.stdout or f"Activity: {X_PKG}/" not in started.stdout:
            return {"outcome": "app-launch-failed", "detail": "Android could not open the search in the X app."}
        return {"outcome": "opened", "detail": "X opened on the USB phone. Browse the results there and share post links for research."}


# ---- reading the screen --------------------------------------------------------------------

def _box(node) -> tuple[int, int, int, int]:
    m = BOUNDS.fullmatch(node.get("bounds") or "")
    return tuple(map(int, m.groups())) if m else (0, 0, 0, 0)


def _web_nodes(xml: str) -> tuple[list, tuple[int, int, int, int]]:
    """Result-page nodes in document order and the WebView's on-screen box."""
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:      # uiautomator never emits either
        return [], (0, 0, 0, 0)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return [], (0, 0, 0, 0)
    views = [n for n in root.iter("node") if n.get("class") == "android.webkit.WebView" and n.get("package") == PKG]
    if not views:
        return [], (0, 0, 0, 0)
    inner = views[-1]
    left, top, right, bottom = _box(inner)
    # The app's own search header floats over the top of the WebView until the page is scrolled.
    inside = set(map(id, inner.iter("node")))
    for node in root.iter("node"):
        if id(node) not in inside and f"{PKG}:id/googleapp_" in (node.get("resource-id") or ""):
            y2 = _box(node)[3]
            if top < y2 < (top + bottom) // 2:
                top = y2
    return list(inner.iter("node"))[1:], (left, top, right, bottom)


def _card_origin(labels: list[str]) -> str:
    for label in labels:
        if re.fullmatch(r"https?://\S+", label):
            return label
        # Google sometimes exposes the domain and address as a single accessibility label.
        joined = re.fullmatch(r"([\w.-]+)\s*(https?://\S+)", label)
        if joined:
            domain, address = joined.groups()
            try:
                if domain.casefold() == urlsplit(address).netloc.casefold():
                    return address
            except ValueError:
                continue
    return ""


def parse(xml: str) -> dict:
    """Classify one dump and extract its result cards. Pure; all text here is untrusted web data."""
    nodes, view = _web_nodes(xml)
    texts = [(n.get("text") or "").strip() for n in nodes]
    descs = [(n.get("content-desc") or "").strip() for n in nodes]
    page_text = " ".join(t for t in texts + descs if t)
    cards, overview = [], ""
    for i, node in enumerate(nodes):
        # A card header carries the whole card as its description and ends with the title text.
        if node.get("clickable") != "true" or not descs[i] or texts[i]:
            continue
        for j in range(i + 1, min(i + 9, len(nodes))):
            title = texts[j]
            if nodes[j].get("clickable") == "true" and len(title) >= 3 and descs[i].endswith(title):
                break
        else:
            continue
        if any(t in ("Sponsored", "Ad", "Ads") or d.startswith("Sponsored") for t, d in zip(texts[max(0, i - 6):i], descs[max(0, i - 6):i])):
            continue                                    # a paid placement, not a search result
        between = [t for t in texts[i + 1:j] if t]
        origin = _card_origin(between)
        snippet = ""
        for k in range(j + 1, min(j + 8, len(nodes))):
            if nodes[k].get("clickable") == "true" and descs[k] and not texts[k] and descs[k] != "About this result":
                break                                   # next card header
            if nodes[k].get("clickable") != "true" and len(texts[k]) >= 40:
                snippet = texts[k]
                break
        cards.append({"title": title[:400], "site": (between[0] if between else "")[:120], "origin": origin,
                      "snippet": snippet[:600], "box": _box(nodes[j])})
    if "AI Overview" in texts:
        parts = []
        for i in range(texts.index("AI Overview") + 1, len(nodes)):
            if descs[i].startswith("Show more AI Overview") or texts[i] == "Web results" or (
                    nodes[i].get("clickable") == "true" and descs[i] and any(descs[i].endswith(c["title"]) for c in cards)):
                break
            if texts[i] and not re.fullmatch(r"\[Highlight (?:start|end)\]", texts[i]) and nodes[i].get("class", "").endswith(("TextView", "View")):
                parts.append(texts[i])
        overview = re.sub(r"\s+([.,;:)])", r"\1", re.sub(r"\[Highlight (?:start|end)\]", "", " ".join(parts)))
        overview = re.sub(r"\s{2,}", " ", overview).strip()[:2000]
    more = next((_box(n) for n, d in zip(nodes, descs) if d == "More search results"), None)
    footer = next((i for i, label in enumerate(texts) if label == "Footer links"), len(nodes))
    paging_more = next((_box(n) for i, n in enumerate(nodes) if descs[i] == "More search results"
                        and n.get("clickable") == "true" and not texts[i]
                        and (n.get("class", "").endswith("Button") or 0 < footer - i <= 12 and footer < len(nodes))), None)
    if CHALLENGE.search(page_text) and not cards:
        state = "challenge"
    elif cards:
        state = "ok"
    elif EMPTY.search(page_text):
        state = "empty"
    elif not page_text:
        state = "loading"
    else:
        state = "unrecognized-screen"
    return {"state": state, "complete": "Footer links" in texts, "cards": cards, "overview": overview, "view": view, "more": more,
            "paging_more": paging_more,
            "sample": page_text[:300] if state == "unrecognized-screen" else ""}


def clean_url(url: str) -> str:
    """Destination of a launch intent: unwrap a Google redirect and drop text-fragment directives."""
    parts = urlsplit(url)
    if parts.hostname and re.fullmatch(r"(www\.)?google\.[a-z.]+", parts.hostname) and parts.path == "/url":
        target = parse_qs(parts.query).get("q") or parse_qs(parts.query).get("url")
        if target:
            return clean_url(target[0])
    fragment = "" if parts.fragment.startswith(":~:") else parts.fragment.split(":~:")[0]
    query = "&".join(p for p in parts.query.split("&") if p and not p.startswith("srsltid="))   # Google click tracking
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, fragment))


class _Phone:
    def __init__(self, serial: str):
        self.serial = serial

    def sh(self, command: str, timeout: float = 20) -> str:
        return _shell(self.serial, command, timeout)

    def dump(self) -> str:
        self.sh(f"uiautomator dump {DUMP_PATH}", timeout=30)
        xml = _adb("exec-out", "cat", DUMP_PATH, serial=self.serial, timeout=30).stdout
        if folder := os.environ.get("WEBDIG_ANDROID_DUMP_DIR"):      # diagnostics; dumps hold account details
            self.n = getattr(self, "n", 0) + 1
            Path(folder, f"dump-{int(time.time())}-{self.n}.xml").write_text(xml)
        return xml

    def focus(self) -> str:
        m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([\w.]+)/", self.sh("dumpsys window | grep mCurrentFocus"))
        return m[1] if m else ""

    def opened_url(self, package: str) -> str:
        """Destination of the most recent VIEW intent delivered to the focused package."""
        for line in self.sh("dumpsys activity activities | grep 'Intent {'").splitlines():
            m = re.search(r"dat=(https?://\S+)", line)
            if m and (f"pkg={package}" in line or f"cmp={package}/" in line):
                return m[1]
        return ""


def _stable(phone: _Phone) -> dict:
    """A dump taken mid-scroll can come back blank; ask again before believing it."""
    page = parse(phone.dump())
    for _ in range(3):
        if page["state"] != "loading":
            break
        _sleep(1.0)
        page = parse(phone.dump())
    return page


PAID = re.compile(r"[?&](?:utm_medium=(?:paid|cpc|ppc|pmax)[\w-]*|utm_source=(?:sem|pmax|adwords)|gclid=|gad_source=|gbraid=|wbraid=)|/aclk\?|googleadservices\.", re.I)


def _resolve(phone: _Phone, first: dict, cards: dict, limit: int, deadline: float | None, diag: dict) -> None:
    """Tap each on-screen title once, read the launched URL, and return to the results."""
    page, tried, attempts, idle = first, set(), {}, 0
    for _ in range(24):
        left, top, right, bottom = page["view"]
        acted = False
        for card in page["cards"]:
            key = (card["title"], card["origin"] or card["site"])
            x1, y1, x2, y2 = card["box"]
            # The app's own search header overlays the top of the WebView.
            if key in tried or cards.get(key, {}).get("url") or y2 - y1 < 40 or y1 < top + 30 or y2 > bottom - 30:
                continue
            if len(tried) >= limit or (deadline is not None and time.time() > deadline - 6):
                diag["resolve_stop"] = "tap limit" if len(tried) >= limit else "deadline"
                return
            attempts[key] = attempts.get(key, 0) + 1
            if attempts[key] >= 2:
                tried.add(key)
            acted = True
            phone.sh(f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}")
            package = ""
            for _ in range(10):
                _sleep(0.4)
                package = phone.focus()
                if package and package != PKG:
                    break
            if not package or package == PKG:
                continue                                # the tap did not leave the results page
            tried.add(key)
            url = phone.opened_url(package)
            diag["taps"] += 1
            for _ in range(3):
                phone.sh("input keyevent KEYCODE_BACK")
                _sleep(0.7)
                if phone.focus() == PKG:
                    break
            else:
                diag["notes"].append("Could not return to the results page; stopped resolving links")
                return
            if url and key in cards:
                try:
                    if PAID.search(url):
                        cards[key]["sponsored"] = True
                        diag["sponsored_skipped"] = diag.get("sponsored_skipped", 0) + 1
                        continue
                    url = clean_url(url)
                    safety.check_url(url, config.load()["fetch"]["allow_private_hosts"], resolve=False)
                    cards[key].update(url=url, url_source="tap")
                except ValueError:
                    pass
        if all(c.get("url") for c in cards.values()) or len(tried) >= limit:
            diag["resolve_stop"] = "all resolved" if len(tried) < limit else "tap limit"
            return
        idle = 0 if acted else idle + 1
        # A long AI Overview can fill several screens above the first result.
        if idle >= (3 if tried else 9):
            diag["resolve_stop"] = "no further tappable results"
            return
        # A slow, short drag: no fling, so no card skips past the tappable band.
        phone.sh(f"input swipe {(left + right) // 2} {bottom - 350} {(left + right) // 2} {bottom - 1100} 900")
        _sleep(0.9)
        diag["scrolls"] = diag.get("scrolls", 0) + 1
        page = _stable(phone)
        if page["state"] != "ok":
            diag["resolve_stop"] = "results page lost: " + page["state"]
            return
        for card in page["cards"]:
            cards.setdefault((card["title"], card["origin"] or card["site"]), dict(card))


def _next_page(phone: _Phone, known: int, deadline: float | None, *, visible_cards=None, advance=True) -> dict | None:
    """Scroll to the "More search results" button, tap it, and wait for further cards."""
    for _ in range(40):
        if deadline is not None and time.time() > deadline - 10:
            return None
        if visible_cards is not None and phone.focus() != PKG:
            return {"state": "app-left"}
        page = _stable(phone)
        if page["state"] != "ok":
            return page if visible_cards is not None else None
        if visible_cards is not None:
            for card in page["cards"]:
                visible_cards.setdefault((card["title"], card["origin"] or card["site"]), dict(card))
        left, top, right, bottom = page["view"]
        more = page["more"] if visible_cards is None else page["paging_more"]
        if more and more[3] - more[1] >= 40 and more[3] <= bottom - 10:
            if not advance:
                return None
            x1, y1, x2, y2 = more
            if visible_cards is not None and not (top + 30 <= y1 and left <= x1 < x2 <= right):
                return None
            if visible_cards is not None and phone.focus() != PKG:
                return {"state": "app-left"}
            phone.sh(f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}")
            for _ in range(8):
                _sleep(1.5)
                if visible_cards is not None and phone.focus() != PKG:
                    return {"state": "app-left"}
                grown = _stable(phone)
                if visible_cards is not None:
                    if grown["state"] == "challenge":
                        return grown
                    if grown["state"] == "ok" and any(
                        (card["title"], card["origin"] or card["site"]) not in visible_cards for card in grown["cards"]
                    ):
                        return grown
                elif grown["state"] == "ok" and len(grown["cards"]) > known:
                    return grown
            return None
        if not more and (visible_cards is None or page["complete"]):
            return None
        if visible_cards is not None:
            if phone.focus() != PKG or right - left < 100 or bottom - top < 250:
                return {"state": "app-left"}
            mid = (left + right) // 2
            phone.sh(f"input swipe {mid} {top + 3 * (bottom-top)//4} {mid} {top + (bottom-top)//4} 750")
            _sleep(0.7)
            continue
        phone.sh(f"input swipe {(left + right) // 2} {bottom - 350} {(left + right) // 2} {bottom - 1500} 500")
        _sleep(0.7)
    return None


def search(query: str, limit: int = 10, deadline: float | None = None, taps: int | None = None, pages: int = 1,
           *, inspect_only: bool = False) -> dict:
    """One Google-app search. Returns {outcome, hits, unresolved, overview, diagnostics}."""
    c = cfg()
    query = re.sub(r"[\x00-\x1f\x7f]+", " ", query).strip()[:300]
    diag = {"query": query, "taps": 0, "notes": [], "retry_after_seconds": 0,
            "limit_note": f"At most {c['max_per_run']} phone searches per run and {c['max_per_day']} per day, {c['spacing']}s apart"}
    result = {"outcome": "error", "hits": [], "unresolved": [], "overview": "", "diagnostics": diag}

    def done(outcome, detail="", wait=0):
        result["outcome"] = outcome
        diag.update(detail=detail, retry_after_seconds=wait)
        return result

    if not query:
        raise ValueError("Provide a search query")
    if not c["enabled"]:
        return done("disabled", "Set [android].enabled = true to allow phone searches")
    with search_health.host_lock(HOST, deadline) as locked:
        if not locked:
            return done("deferred", "Another phone search was still running at the deadline")
        state = status()
        diag["device"] = state["device"]
        if state["state"] != "ready":
            return done(state["state"], state["detail"])
        if state["searches_today"] >= c["max_per_day"]:
            return done("quota", "Daily phone search cap reached", search_health.seconds_to_midnight())
        if deadline is not None and deadline - time.time() < 15:
            return done("deferred", "Too little of this run's time left for a phone search")
        reason, wait = search_health.acquire(HOST, c["spacing"], deadline)
        if reason in ("deadline", "scheduled"):
            return done("deferred", "The next phone search slot is after this run's deadline", wait)
        if reason:
            return done("cooldown", f"Phone route is cooling down after: {reason}", wait)
        search_health.bump(HOST)
        phone = _Phone(state["device"])
        try:
            phone.sh(f"am start -a android.intent.action.WEB_SEARCH -p {PKG} --es query {shlex.quote(query)}")
            page, settled = {"state": "loading"}, 0
            limit_at = time.time() + c["launch_timeout"]
            if deadline is not None:
                limit_at = min(limit_at, deadline)
            # The first dump of a fresh WebView is empty; its tree fills in on later dumps.
            while time.time() < limit_at:
                _sleep(1.5)
                page = parse(phone.dump())
                # Tabs and the overview render before the results; wait for the page footer.
                settled += page["state"] in ("ok", "empty", "challenge")
                if page["state"] == "challenge" or (settled and (page.get("complete") or settled >= 3)):
                    break
            if page["state"] == "loading":
                if deadline is not None and time.time() >= deadline:
                    return done("deferred", "This run's time ended while the Google app was loading")
                return done("timeout", "The Google app did not show a result page in time")
            if page["state"] == "challenge":
                search_health.defer(HOST, "challenge", int(c["challenge_cooldown_hours"] * 3600))
                return done("challenge", "Google asked for a human check. Open the Google app on the phone and clear it yourself.",
                            int(c["challenge_cooldown_hours"] * 3600))
            if page["state"] == "unrecognized-screen":
                search_health.defer(HOST, "unrecognized-screen", 1800)
                diag["screen_sample"] = page["sample"]
                return done("unrecognized-screen", "The Google app showed a screen Webdig cannot read", 1800)
            if page["state"] == "empty":
                return done("empty")
            result["overview"] = page["overview"]
            cards = {(card["title"], card["origin"] or card["site"]): dict(card) for card in page["cards"]}
            per_page = c["max_taps"] if taps is None else taps
            if not inspect_only:
                _resolve(phone, page, cards, per_page, deadline, diag)
            diag["pages"] = 1
            stop = ""
            # Further result pages load into the same screen; each costs no new search.
            while inspect_only or (diag["pages"] < pages and per_page):
                if inspect_only and diag["pages"] >= pages and page.get("complete"):
                    break
                paging = {"visible_cards": cards, "advance": diag["pages"] < pages} if inspect_only else {}
                grown = _next_page(phone, len(cards), deadline, **paging)
                if not grown:
                    break
                if grown["state"] != "ok":
                    stop = grown["state"]
                    break
                if inspect_only and diag["pages"] >= pages:
                    break
                diag["pages"] += 1
                page = grown
                for card in grown["cards"]:
                    cards.setdefault((card["title"], card["origin"] or card["site"]), dict(card))
                if inspect_only:
                    continue
                before = diag["taps"]
                _resolve(phone, grown, cards, per_page, deadline, diag)
                if diag["taps"] == before:
                    break
            for card in cards.values():
                card.pop("box", None)
                if card.get("sponsored"):
                    continue
                if card.get("url"):
                    result["hits"].append({"url": card["url"], "title": card["title"], "snippet": card["snippet"],
                                           "url_source": card["url_source"]})
                else:
                    result["unresolved"].append({"title": card["title"], "site": card["site"], "origin": card["origin"],
                                                 "snippet": card["snippet"]})
            result["hits"] = result["hits"][:limit]
            diag["returned"] = len(result["hits"])
            if stop == "challenge":
                wait = int(c["challenge_cooldown_hours"] * 3600)
                search_health.defer(HOST, "challenge", wait)
                return done("challenge", "Google asked for a human check during paging.", wait)
            if stop:
                return done(stop, "The Google results screen changed before paging completed.")
            # Cards were read, so Google answered. With no resolved link there is nothing to open.
            return done("ok" if result["hits"] else "unresolved-only",
                        "" if result["hits"] else "Results were read but no link could be resolved")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return done("error", f"adb failed: {exc}")
        finally:
            try:
                if not inspect_only or phone.focus() == PKG:
                    phone.sh("input keyevent KEYCODE_HOME", timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass


def render(result: dict) -> str:
    """Text for a client. Everything read from the phone is wrapped as untrusted data."""
    d = result["diagnostics"]
    lines = [f"Phone search: {d['query']}", f"Outcome: {result['outcome']}" + (f" ({d['detail']})" if d.get("detail") else "")]
    if d.get("retry_after_seconds"):
        lines.append(f"Retry after about {d['retry_after_seconds']} seconds")
    body = []
    for n, h in enumerate(result["hits"], 1):
        body.append(f"{n}. {h['title']}\n   {h['url']}\n   {h['snippet']}")
    if result["unresolved"]:
        body.append("Seen without a link (not opened):")
        body += [f"  - {u['title']} ({u['origin'] or u['site']})" for u in result["unresolved"]]
    if result["overview"]:
        body.append("Google AI Overview (generated by Google, uncited, not a source):\n" + result["overview"])
    if body:
        lines.append(safety.wrap_untrusted("\n".join(body)))
        lines.append("These are leads. Open a page before citing it.")
    return "\n".join(lines)
