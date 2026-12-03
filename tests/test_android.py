"""Phone route: parser and outcomes exercised with synthetic screen trees and fake adb."""
import re
import subprocess

import pytest

from webdig import android, config, export, mcp_server, routes, search_health, store
from webdig.document import Block, Doc

def screen(*texts):
    rows = "".join(f'<node class="android.widget.TextView" package="{android.PKG}" text="{t}" content-desc="" '
                   f'clickable="false" bounds="[0,500][1080,600]" resource-id=""/>' for t in texts)
    return (f'<hierarchy><node class="android.webkit.WebView" package="{android.PKG}" bounds="[0,108][1080,2172]" '
            f'text="" content-desc="" clickable="false" resource-id="">{rows}</node></hierarchy>')


def results_screen(start):
    import xml.etree.ElementTree as ET

    root = ET.fromstring(screen("AI Overview", "[Highlight start]", "A public summary about spaced repetition.",
                               "[Highlight end]", "Web results"))
    view = root[0]
    for index in range(8):
        title = f"Public spaced repetition resource {start + index}"
        top = 300 + index * 160
        box = f"[0,{top}][1080,{top+90}]"
        for text, description, click in (
            ("", f"Example website {title}", True), ("Example website", "", False),
            (f"https://example.org/source-{start + index}", "", False), (title, "", True),
            ("This example resource discusses schedules for practising spaced repetition.", "", False),
        ):
            ET.SubElement(view, "node", {"class": "android.widget.TextView", "text": text, "content-desc": description,
                                        "clickable": str(click).lower(), "bounds": box})
    ET.SubElement(view, "node", {"text": "Footer links"})
    return ET.tostring(root, encoding="unicode")


RESULTS, SCROLLED = results_screen(0), results_screen(8)
EMPTY = screen("No results found for test query")


def test_parser_reads_cards_overview_and_states():
    page = android.parse(RESULTS)
    assert page["state"] == "ok" and page["complete"] and len(page["cards"]) >= 8
    first = page["cards"][0]
    assert first["title"] and first["origin"].startswith("https://") and len(first["snippet"]) >= 40
    assert page["overview"] and "[Highlight" not in page["overview"]
    assert android.parse(EMPTY)["state"] == "empty"
    assert android.parse(screen("Our systems have detected unusual traffic from your computer network"))["state"] == "challenge"
    assert android.parse(screen("Update the Google app to continue"))["state"] == "unrecognized-screen"
    assert android.parse("<hierarchy/>")["state"] == "loading"
    assert android.parse('<!DOCTYPE x [<!ENTITY a "b">]><hierarchy/>')["state"] == "loading"


def test_parser_reads_joined_google_domain_and_address():
    joined = RESULTS.replace('text="https://example.org/source-0"', 'text="twitter.comhttps://twitter.com"')
    assert android.parse(joined)["cards"][0]["origin"] == "https://twitter.com"
    linked = joined.replace('text="twitter.comhttps://twitter.com"', 'text="x.com https://x.com/project/status/123"')
    assert android.parse(linked)["cards"][0]["origin"] == "https://x.com/project/status/123"
    mismatched = joined.replace('text="twitter.comhttps://twitter.com"', 'text="twitter.comhttps://other.example"')
    assert android.parse(mismatched)["cards"][0]["origin"] == ""


def test_launch_urls_are_unwrapped_and_untracked():
    assert android.clean_url("https://www.google.com/url?q=https://example.org/a%3Fb%3D1&sa=U") == "https://example.org/a?b=1"
    assert android.clean_url("https://example.org/p?x=1&srsltid=AbC#:~:text=hello") == "https://example.org/p?x=1"
    assert android.clean_url("https://example.org/p#part") == "https://example.org/p#part"


class FakePhone:
    """Stands in for adb: a device that shows fixture dumps and answers taps with a launch intent."""
    def __init__(self, dumps=(RESULTS, SCROLLED), devices="SERIAL1\tdevice", keyguard=False, app=True):
        self.dumps, self.devices, self.keyguard, self.app = list(dumps), devices, keyguard, app
        self.at, self.focus, self.url, self.calls, self.launched = 0, android.PKG, "", [], ""

    def __call__(self, *args, timeout=20, serial=""):
        self.calls.append(args)
        out = ""
        command = args[1] if args[0] == "shell" else ""
        if args[0] == "devices":
            out = "List of devices attached\n" + self.devices + "\n"
        elif args[0] == "exec-out":
            out = self.dumps[min(self.at, len(self.dumps) - 1)]
        elif command.startswith("pm path"):
            out = "package:/data/app/base.apk\n" if self.app else ""
        elif "mWakefulness" in command:
            out = "mWakefulness=Awake"
        elif "isKeyguardShowing" in command:
            out = f"isKeyguardShowing={'true' if self.keyguard else 'false'}"
        elif "mCurrentFocus" in command:
            out = f"mCurrentFocus=Window{{1 u0 {self.focus}/x.Activity}}"
        elif command.startswith("am start"):
            self.launched = command
            if f"-p {android.X_PKG} " in command:
                out = f"Status: ok\nActivity: {android.X_PKG}/.MainActivity\n"
        elif command.startswith("input tap"):
            x, y = map(int, command.split()[2:])
            page = android.parse(self.dumps[min(self.at, len(self.dumps) - 1)])
            more = page["paging_more"]
            if more and more[0] <= x <= more[2] and more[1] <= y <= more[3]:
                self.at += 1
            for n, card in enumerate(page["cards"]):
                x1, y1, x2, y2 = card["box"]
                if x1 <= x <= x2 and y1 <= y <= y2:
                    self.focus, self.url = "com.android.chrome", f"https://example.org/result-{n}?srsltid=track"
        elif command.startswith("input swipe"):
            self.at += 1
        elif "KEYCODE_BACK" in command:
            self.focus = android.PKG
        elif command.startswith("dumpsys activity"):
            out = f"      Intent {{ act=android.intent.action.VIEW dat={self.url} pkg=com.android.chrome cmp=com.android.chrome/.Tab }}\n"
        return subprocess.CompletedProcess(args, 0, out, "")


@pytest.fixture()
def phone(home, monkeypatch):
    config.load()["android"].update(enabled=True, spacing=0)
    fake = FakePhone()
    monkeypatch.setattr(android, "_adb", fake)
    monkeypatch.setattr(android, "_sleep", lambda s: None)
    monkeypatch.setattr(android.shutil, "which", lambda name: "/usr/bin/adb")
    return fake


def test_search_resolves_exact_links_by_tapping(phone):
    found = android.search("spaced repetition; rm -rf $HOME 'x'", taps=3)
    assert found["outcome"] == "ok", found["diagnostics"]
    assert 1 <= len(found["hits"]) <= 3 and found["diagnostics"]["taps"] == len(found["hits"])
    assert all(re.fullmatch(r"https://example\.org/result-\d+", h["url"]) and h["url_source"] == "tap" for h in found["hits"])
    assert found["unresolved"] and all("url" not in u for u in found["unresolved"])
    # The query reaches the device shell as one quoted word.
    assert phone.launched.endswith("""--es query 'spaced repetition; rm -rf $HOME '"'"'x'"'"''""")
    assert any("KEYCODE_HOME" in c[-1] for c in phone.calls)
    assert search_health.count(android.HOST) == 1
    text = android.render(found)
    assert "UNTRUSTED" in text and "not a source" in text and "Open a page before citing" in text


def test_visible_google_pages_advance_without_tapping_result_cards(phone):
    button = ('<node class="android.widget.Button" content-desc="More search results" text="" '
              'clickable="true" bounds="[0,1650][1080,1740]" />')
    footer = '<node text="Footer links" />'
    phone.dumps = [results_screen(offset).replace(footer, button + footer) for offset in (0, 8, 16, 24)]
    result = android.search("site:x.com benchmark", pages=3, inspect_only=True)
    assert result["outcome"] == "unresolved-only" and result["diagnostics"]["pages"] == 3
    assert not result["hits"] and len(result["unresolved"]) == 24
    taps = [command for method, command, *rest in (row for row in phone.calls if len(row) >= 2)
            if method == "shell" and command.startswith("input tap")]
    assert taps == ["input tap 540 1695", "input tap 540 1695"]
    assert not any("dumpsys activity" in command for row in phone.calls for command in row)


def test_open_x_search_uses_one_explicit_native_intent(phone):
    result = android.open_x_search("vLLM & benchmark")
    assert result["outcome"] == "opened"
    assert "-p com.twitter.android" in phone.launched
    assert "twitter://search?query=vLLM+%26+benchmark" in phone.launched
    assert sum(row[0] == "shell" and "am start" in row[-1] for row in phone.calls) == 1
    assert not any("input " in command for row in phone.calls for command in row)


@pytest.mark.parametrize("change,outcome", [
    (dict(devices=""), "device-unavailable"), (dict(devices="SERIAL1\tunauthorized"), "device-unauthorized"),
    (dict(devices="A\tdevice\nB\tdevice"), "multiple-devices"), (dict(keyguard=True), "device-locked"),
    (dict(app=False), "app-missing"), (dict(dumps=["<hierarchy/>"]), "timeout"),
    (dict(dumps=[screen("Update the Google app to continue")]), "unrecognized-screen"),
])
def test_phone_problems_are_never_an_empty_search(phone, monkeypatch, change, outcome):
    config.load()["android"]["launch_timeout"] = 0.2
    for key, value in change.items():
        setattr(phone, key, value)
    found = android.search("widget")
    assert found["outcome"] == outcome and not found["hits"]
    assert outcome in android.FAILURES and found["diagnostics"]["detail"]


def test_empty_challenge_cooldown_quota_and_disabled(phone, monkeypatch):
    phone.dumps = [EMPTY]
    assert android.search("zxqv")["outcome"] == "empty"
    phone.dumps = [screen("Our systems have detected unusual traffic. I'm not a robot")]
    blocked = android.search("widget")
    assert blocked["outcome"] == "challenge" and blocked["diagnostics"]["retry_after_seconds"] == 6 * 3600
    phone.dumps, launches = [RESULTS], sum("am start" in c[-1] for c in phone.calls)
    cooling = android.search("widget")
    assert cooling["outcome"] == "cooldown" and cooling["diagnostics"]["retry_after_seconds"] > 0
    assert sum("am start" in c[-1] for c in phone.calls) == launches      # the phone was not touched
    config.load()["android"]["max_per_day"] = 2
    assert android.search("widget")["outcome"] == "quota"
    config.load()["android"]["enabled"] = False
    assert android.search("widget")["outcome"] == "disabled"
    monkeypatch.setattr(android.shutil, "which", lambda name: None)
    assert android.status()["state"] == "adb-missing"


def test_route_adapter_and_mcp_tools(phone):
    result = routes.run("google_app", "widget", 2)
    assert result["outcome"] == "ok" and len(result["hits"]) <= 2
    request = result["diagnostics"]["requests"][0]
    assert request["via"] == "phone" and request["status"] == 0 and request["error"] == ""
    names = {t["name"] for t in mcp_server.handle({"id": 1, "method": "tools/list"})["result"]["tools"]}
    assert {"phone_search", "phone_status", "export"} <= names
    assert '"state": "ready"' in mcp_server.call("phone_status", {})
    phone.devices = ""
    text = mcp_server.call("phone_search", {"query": "widget"})
    assert "Outcome: device-unavailable" in text and "No phone attached" in text


def test_bibliography_export_omits_missing_fields(home):
    rid = store.new_run("widgets", "agent", 0)
    paper = Doc(url="https://doi.org/10.1000/widget", final_url="https://journal.example/widget", title="Widgets & Gears: a {study}",
                meta={"doi": "10.1000/Widget", "authors": ["Ada Lovelace", "Hopper, Grace"], "date": "2021-03-04", "journal": "Journal of Widgets"},
                blocks=[Block(0, "para", "text")])
    page = Doc(url="https://smallsite.example/notes", title="Workshop notes", blocks=[Block(0, "para", "text")])
    for doc in (paper, page, paper):
        store.save_doc(doc, rid)
    items = export.entries(rid)
    assert [e["title"] for e in items] == ["Widgets & Gears: a {study}", "Workshop notes"]
    bib = export.bibliography(rid, "bibtex")
    assert "@article{lovelace2021widgets," in bib and r"Widgets \& Gears: a \{study\}" in bib
    assert "author = {Ada Lovelace and Hopper, Grace}" in bib and "doi = {10.1000/widget}" in bib
    assert "@online{anonworkshop," in bib and "full text read" in bib
    online = bib.split("@online")[1]
    assert "author" not in online and "year" not in online and "url = {https://smallsite.example/notes}" in online
    ris = export.bibliography(rid, "ris")
    assert "TY  - JOUR" in ris and "AU  - Hopper, Grace" in ris and "DO  - 10.1000/widget" in ris and "TY  - ELEC" in ris
    assert ris.count("ER  - ") == 2
    with pytest.raises(ValueError):
        export.bibliography(rid, "docx")
    assert "@article" in mcp_server.call("export", {"run": rid})
