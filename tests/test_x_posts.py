"""Public X posts: read one by its link, and find posts without a phone."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from webdig import android, engines, fetch, mcp_server, ops, x_posts, x_search

POST = {
    "__typename": "Tweet", "id_str": "2125409472508231893", "lang": "en", "created_at": "2026-11-25T02:01:21.000Z",
    "text": "Wide beams, lower tail latency.\n\nAt beam width 256 the P99 was lowest. https://t.co/abc https://t.co/img",
    "favorite_count": 10, "conversation_count": 2, "user": {"name": "vLLM", "screen_name": "vllm_project"},
    "entities": {"urls": [{"url": "https://t.co/abc", "expanded_url": "https://docs.vllm.ai/bench", "display_url": "docs.vllm.ai/bench"}],
                 "media": [{"url": "https://t.co/img"}]},
    "mediaDetails": [{"type": "photo", "ext_alt_text": "P99 latency chart"}],
    "parent": {"text": "We benchmarked beam search across backends.", "user": {"name": "vLLM", "screen_name": "vllm_project"}},
}


@pytest.fixture
def embed(home, monkeypatch):
    """The embed endpoint, answered from a table: post id -> (HTTP status, JSON body)."""
    table, asked = {}, []

    def fake(url, **kwargs):
        if urlsplit(url).hostname != "cdn.syndication.twimg.com":
            asked.append("page:" + urlsplit(url).hostname)
            return fetch.Fetched(url, final_url=url, status=403, error="http-403")
        ident = parse_qs(urlsplit(url).query)["id"][0]
        asked.append(ident)
        status, body = table.get(ident, (404, {}))
        return fetch.Fetched(url, final_url=url, status=status, content_type="application/json",
                             body=json.dumps(body).encode(), error="" if status == 200 else f"http-{status}")

    monkeypatch.setattr(fetch, "fetch", fake)
    table["asked"] = asked
    return table


def test_post_links_are_recognized_in_every_public_form():
    for url in ("https://x.com/vllm_project/status/2125409472508231893?s=20", "https://twitter.com/a_b/status/20/photo/1",
                "https://mobile.twitter.com/i/web/status/20", "http://www.x.com/i/status/20"):
        assert x_posts.post_id(url) in ("2125409472508231893", "20")
    for url in ("https://x.com/vllm_project", "https://example.org/x.com/a/status/20", "https://x.com/search?q=status/20", "not a url"):
        assert x_posts.post_id(url) is None


def test_open_reads_a_public_post_by_its_link(embed):
    embed["2125409472508231893"] = (200, POST)
    opened = ops.open_("https://twitter.com/vllm_project/status/2125409472508231893?s=20", query="beam width")
    assert opened["final_url"] == "https://x.com/vllm_project/status/2125409472508231893" and opened["via"] == "x-embed"
    assert opened["access"] == "fulltext" and "vLLM (@vllm_project)" in opened["title"]
    assert opened["meta"]["date"] == "2026-11-25" and opened["meta"]["authors"] == ["vLLM (@vllm_project)"]
    text = ops.read_text(ops.read(opened["doc"]))
    assert "Wide beams, lower tail latency." in text and "https://docs.vllm.ai/bench" in text and "t.co" not in text
    assert "10 likes" in text and "2 replies" in text and "P99 latency chart" in text
    assert "In reply to @vllm_project: We benchmarked beam search across backends." in text
    shown = ops.open_text(opened)
    assert "NO READABLE TEXT" not in shown and "beam width 256" in shown


def test_a_short_document_is_shown_whole_when_no_query_was_given(embed):
    embed["2125409472508231893"] = (200, POST)
    shown = ops.open_text(ops.open_("https://x.com/vllm_project/status/2125409472508231893"))
    assert "Wide beams, lower tail latency." in shown and "10 likes" in shown and shown.count("<<<UNTRUSTED") == 1


def test_long_post_is_marked_as_an_opening_only(embed):
    embed["20"] = (200, POST | {"id_str": "20", "note_tweet": {"id": "x"}})
    opened = ops.open_("https://x.com/vllm_project/status/20")
    assert opened["access"] == "partial_text" and any("opening" in note for note in opened["notes"])


def test_removed_post_is_reported_as_unavailable_not_as_a_blank_page(embed):
    embed["21"] = (200, {"__typename": "TweetTombstone", "tombstone": {"text": {"text": "This Post is from a suspended account."}}})
    gone = ops.open_text(ops.open_("https://x.com/someone/status/21"))
    assert gone.startswith("OPEN FAILED") and "x-post-unavailable" in gone and "suspended account" in gone
    missing = ops.open_text(ops.open_("https://x.com/someone/status/22"))
    assert missing.startswith("OPEN FAILED") and "x-post-not-found" in missing


def test_post_reading_can_be_switched_off(embed):
    from webdig import config
    config.load()["x"]["read_posts"] = False
    assert x_posts.post_id("https://x.com/a/status/20") == "20"
    ops.open_("https://x.com/vllm_project/status/2125409472508231893")
    assert embed["asked"] and set(embed["asked"]) == {"page:x.com"}


def index_stub(monkeypatch, pages):
    """Web indexes answered from a table: (engine, query) -> list of (title, url, snippet), or an outcome name."""
    asked = []

    def search(name, query, limit=None, deadline=None):
        asked.append((name, query))
        found = pages.get((name, query), [])
        hits = [engines.Hit(*row, engine=name, rank=n) for n, row in enumerate(found, 1)] if isinstance(found, list) else []
        outcome = found if isinstance(found, str) else "ok" if hits else "explicit-empty"
        return {"engine": name, "query": query, "hits": hits, "outcome": outcome, "error": "" if outcome in ("ok", "explicit-empty") else outcome}

    monkeypatch.setattr(engines, "search", search)
    return asked


def test_search_without_a_phone_finds_posts_in_web_indexes_and_reads_them(embed, monkeypatch):
    embed["2125409472508231893"] = (200, POST)
    asked = index_stub(monkeypatch, {
        ("yahoo_jp", "site:x.com vLLM benchmark"): [
            ("vLLM on X: Wide beams", "https://x.com/vllm_project/status/2125409472508231893", "Wide beams, lower"),
            ("vLLM (@vllm_project) / X", "https://x.com/vllm_project", "profile page"),
            ("Someone on X", "https://twitter.com/someone/status/77?lang=en", "a second post")],
        ("ddg_html", "site:x.com vLLM benchmark"): "access-blocked",
    })
    monkeypatch.setattr(android, "search", lambda *a, **k: pytest.fail("the phone must not be used"))
    failed_reply = mcp_server.handle({"id": 1, "method": "tools/call", "params": {
        "name": "x_search", "arguments": {"query": "vLLM benchmark"}}})["result"]
    text = failed_reply["content"][0]["text"]
    assert not failed_reply["isError"] and "2 post links" in text and "1 read in full" in text
    assert ("yahoo_jp", "site:x.com vLLM benchmark") in asked and ("ddg_html", "site:x.com vLLM benchmark") in asked
    assert "vLLM (@vllm_project) · 2026-11-25" in text and "beam width 256" in text and "10 likes" in text
    assert "https://x.com/vllm_project/status/2125409472508231893" in text and "https://x.com/i/web/status/77" in text
    assert "ddg_html" in text and "access-blocked" in text                    # a refused index is a gap, not an empty result
    assert "profile page" not in text and "Search X / Twitter" not in text
    assert text.count("<<<UNTRUSTED") == 1


def test_every_phrase_is_searched_on_the_phone_before_any_is_repeated(home, monkeypatch):
    calls = []

    def search(query, limit, deadline, *, pages, inspect_only):
        calls.append(query)
        return {"outcome": "empty", "diagnostics": {"pages": 1}, "unresolved": []}

    monkeypatch.setattr(android, "search", search)
    monkeypatch.setattr(android, "cfg", lambda: {"max_per_run": 4})
    report = x_search.search("alpha", variants=["beta", "gamma", "delta", "epsilon"], phone=True, indexes=False, read=0)
    assert calls == [f"site:x.com inurl:status {term}" for term in ("alpha", "beta", "gamma", "delta")]
    assert report["outcome"] == "phone query limit" and report["not_searched"] == ["epsilon"]
    assert "Not searched on the phone: epsilon" in x_search.render(report)


def test_nothing_to_search_is_said_plainly(home):
    report = x_search.search("alpha", indexes=False)
    assert report["outcome"] == "phone required" and "indexes" in x_search.render(report)


def test_native_app_reply_says_what_comes_back(home, monkeypatch):
    monkeypatch.setattr(android, "cfg", lambda: {"enabled": False})
    said = mcp_server.call("x_open", {"query": "vLLM"})
    assert said.startswith("disabled") and "x_search" in said
