"""HTTP fixtures for the coverage-first discovery entry point."""
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from webdig import config, discovery, engines, routes, store
from webdig.document import Doc


@pytest.fixture()
def api(home, monkeypatch):
    replies, calls = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path)
            calls.append((path.path, parse_qs(path.query), dict(self.headers)))
            response = replies.get(path.path, (404, {"message": "Not Found"}, {}))
            code, data, headers = response(parse_qs(path.query)) if callable(response) else response
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            body = data if isinstance(data, str) else json.dumps(data)
            self.send_header("Content-Type", "text/html" if body.startswith("<") else "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    config.load()["discovery"].update(searxng_url=base, contact_email="fixture@example.invalid")
    for name, route in routes.ROUTES.items():
        suffix = "/" if name in ("pypi", "commoncrawl", "archive_today") else ""
        monkeypatch.setitem(routes.ROUTES, name, replace(route, base=base + "/" + name + suffix, spacing=0))
    try:
        yield base, replies, calls
    finally:
        server.shutdown()
        server.server_close()


URL = "https://example.org/widget"
R = {"title": "Widget Project", "url": URL}
CASES = {
    "github": ({"items": [{"full_name": "Widget Project", "html_url": URL}]}, "q"),
    "hn": ({"hits": [R]}, "query"),
    "stackexchange": ({"items": [{"title": "Widget Project", "link": URL}], "quota_remaining": 297}, "q"),
    "npm": ({"objects": [{"package": {"name": "Widget Project", "links": {"npm": URL}}}]}, "text"),
    "pypi": ({"info": {"name": "Widget Project", "package_url": URL}}, None),
    "mwmbl": ({"results": [R], "number_of_results": 1}, "q"),
    "marginalia": ({"results": [R], "license": "CC-BY-NC-SA 4.0"}, "query"),
    "wiby": ([{"URL": URL, "Title": "Widget Project", "Snippet": "small site"}], "q"),
    "archive_today": ('<div class="TEXT-BLOCK"><a href="https://archive.ph/aB123">Saved capture</a><a href="https://example.org/widget">original</a></div>', None),
    "commoncrawl": ({"url": URL, "timestamp": "20260104", "filename": "a.warc.gz", "offset": "10", "length": "3"}, "url"),
    "wayback": ([["timestamp", "original"], ["20261101010000", URL]], "url"),
    "crossref": ({"message": {"items": [{"title": ["Widget Project"], "URL": URL}]}}, "query.bibliographic"),
    "openalex": ({"results": [{"display_name": "Widget Project", "id": URL}]}, "search"),
    "semantic_scholar": ({"data": [R]}, "query"),
    "searxng": ({"results": [dict(R, engines=["one", "two"])], "unresponsive_engines": [["three", "CAPTCHA"]]}, "q"),
}


@pytest.mark.parametrize("name", list(CASES))
def test_adapter_uses_documented_request_and_maps_hit(api, name):
    base, replies, calls = api
    assert CASES.keys() == routes.ROUTES.keys() - {"google_app"}      # the phone route has no HTTP request
    path = {"searxng": "/search", "pypi": "/pypi/widget/json", "archive_today": "/archive_today/" + URL,
            "commoncrawl": "/commoncrawl/CC-MAIN-2026-43-index"}.get(name, "/" + name)
    payload, parameter = CASES[name]
    replies["/commoncrawl/collinfo.json"] = 200, [{"id": "CC-MAIN-2026-43"}], {}
    replies[path] = 200, payload, {}
    query = URL if routes.ROUTES[name].group == "url" else "widget"
    result = routes.run(name, query, 2)
    assert result["outcome"] == "ok", result
    assert result["hits"][0]["url"] == URL
    _, params, headers = calls[-1]
    if parameter:
        assert params[parameter] == [query]
    if name == "marginalia":
        assert headers["API-Key"] == "public"
    if name == "crossref":
        assert params["mailto"] == ["fixture@example.invalid"]
    if name == "searxng":
        assert params["format"] == ["json"]
        legacy = engines.search(name, query, 2)
        assert legacy["hits"][0].upstream_engines == ["one", "two"]
        assert legacy["unresponsive_engines"] == [["three", "CAPTCHA"]]
    if name == "archive_today":
        assert result["hits"][0]["captures"] == ["https://archive.ph/aB123"]
    if name == "commoncrawl":
        assert result["hits"][0]["crawl_records"][0]["offset"] == "10"


@pytest.mark.parametrize("status,payload,outcome", [
    (200, {"results": []}, "empty"), (200, {"unknown": []}, "error"),
    (200, {"results": ["bad"]}, "error"), (500, {}, "error"),
    (200, {"results": [], "unresponsive_engines": [["one", "CAPTCHA"]]}, "blocked"),
    (200, "<title>Verify you are human</title>", "blocked"), (429, {}, "blocked"),
])
def test_empty_error_and_block_are_distinct(api, status, payload, outcome):
    _, replies, _ = api
    replies["/search"] = status, payload, {"Retry-After": "12"} if status == 429 else {}
    result = routes.run("searxng", "widget", 1)
    assert result["outcome"] == outcome
    if status == 429:
        assert result["diagnostics"]["retry_after_seconds"] == 12
        assert routes.run("searxng", "another", 1)["diagnostics"]["requests"][0]["via"] == "scheduler"


def only(*names):
    config.load()["discovery"]["disabled"] = [n for n in routes.ROUTES if n not in names]


def test_convergence_and_route_credit_from_clean_home(api):
    base, replies, calls = api
    only("hn", "mwmbl")
    url = base + "/paper"
    replies["/hn"] = 200, {"hits": [{"title": "Widget replication", "url": url}]}, {}
    replies["/mwmbl"] = 200, {"results": [{"title": "Related research", "url": url + "#page"}]}, {}
    replies["/paper"] = 200, "<html><title>Widget replication</title><article><p>Widget replication implements the “Maple Widget” algorithm to replicate records.</p></article></html>", {}
    report = discovery.discover("Widget replication", alt=["distributed widget copies"])
    assert report["stop_reason"] == "convergence"
    assert [r["new_sources"] for r in report["rounds"]] == [1, 0]
    assert report["sources"][0]["routes"] == ["hn", "mwmbl"]
    assert report["dedupe"]["route_overlap"] == [{"routes": ["hn", "mwmbl"], "sources": 1}]
    assert store.run(report["run"])["state"]["coverage"] == report
    for name in ("hn", "mwmbl"):
        queries = [r["query"] for r in report["routes"][name]["attempts"]]
        assert "distributed widget copies" in queries and "Maple Widget" in queries
    assert "NOT covered" in discovery.render(report)


def test_cutoff_and_all_blocked(api):
    _, replies, _ = api
    only("hn", "mwmbl")
    replies["/hn"] = 200, {"hits": []}, {}
    cutoff = discovery.discover("paper widget", max_actions=1)
    assert cutoff["stop_reason"] == "budget-cutoff"
    assert {"route": "mwmbl", "query": "paper widget"} in cutoff["not_covered"]["untried"]
    replies["/hn"] = 429, {}, {"Retry-After": "9"}
    replies["/mwmbl"] = 429, {}, {"Retry-After": "9"}
    blocked = discovery.discover("other widget")
    assert blocked["stop_reason"] == "all-routes-blocked-this-round"
    assert all(blocked["not_covered"]["routes"][name] == "blocked" for name in ("hn", "mwmbl"))


def test_title_then_hash_bridge_preserves_every_alias():
    sources = discovery.Sources()
    a, b, c = [f"https://example.org/{p}" for p in "abc"]
    sources.add({"title": "One project", "url": a}, "hn", 1)
    sources.add({"title": "ONE project", "url": b}, "github", 1)
    sources.add({"title": "Mirror", "url": c}, "mwmbl", 1)
    for url, title in ((c, "Mirror"), (a, "One project")):
        doc = Doc(url=url, final_url=url, title=title, meta={"sha256": "same"})
        sources.add({"title": title, "url": url}, None, 1, document=doc)
    sources.add({"title": "Another alias", "url": b}, "npm", 2)
    rows, stats = sources.report()
    assert len(rows) == 1 and stats["merged_hits"] == 3
    assert set(rows[0]["routes"]) == {"hn", "github", "mwmbl", "npm"}


def test_discovered_link_package_and_archive_queries(api):
    base, replies, calls = api
    only("hn", "pypi", "wayback")
    url = base + "/primary"
    replies["/hn"] = 200, {"hits": [{"title": "Widget replication", "url": url}]}, {}
    replies["/primary"] = 200, (
        '<html><article><p>Widget replication uses pip install widgetkit and follows the '
        '<a href="/mirror">implementation notes</a>.</p></article></html>'), {}
    replies["/mirror"] = 200, '<html><article><p>Implementation notes for the widget.</p></article></html>', {}
    replies["/wayback"] = 200, [["timestamp", "original"]], {}
    report = discovery.discover("widget replication", max_actions=30)
    assert report["stop_reason"] == "convergence"
    assert any(p["url"] == base + "/mirror" for p in report["pages"])
    assert {"route": "pypi", "query": "widgetkit"} not in report["not_covered"]["untried"]
    assert report["routes"]["pypi"]["attempts"][0]["query"] == "widgetkit"
    assert {q["query"] for q in report["routes"]["wayback"]["attempts"]} == {url, base + "/mirror"}


def test_case_sensitive_paths_and_query_values_are_distinct():
    sources = discovery.Sources()
    for i, suffix in enumerate(("Foo?id=A", "foo?id=A", "foo?id=a", "Foo?utm_source=one&id=A#section")):
        sources.add({"title": str(i), "url": "https://example.org/" + suffix}, "hn", 1)
    assert sources.report()[1]["unique_sources"] == 3


def test_errors_only_cannot_converge(api):
    _, replies, _ = api
    only("hn")
    replies["/hn"] = 200, {"bad": "schema"}, {}
    report = discovery.discover("widget", max_actions=8)
    assert report["stop_reason"] == "budget-cutoff"
    assert report["routes"]["hn"]["outcomes"] == {"error": 8}


def test_tor_is_per_route_and_never_falls_back(api):
    base, replies, calls = api
    config.load()["discovery"]["tor_routes"] = ["mwmbl", "commoncrawl"]
    replies["/hn"] = 200, {"hits": []}, {}
    assert routes.run("hn", "term", 2)["outcome"] == "empty"
    for name in ("mwmbl", "commoncrawl"):
        result = routes.run(name, "term", 2)
        assert result["outcome"] == "error" and not result["diagnostics"]["requests"]
    assert len(calls) == 1


def test_mcp_coverage_and_cli_replay(api, capsys):
    from webdig import cli, mcp_server
    _, replies, _ = api
    only("hn")
    replies["/hn"] = 200, {"hits": []}, {}
    message = mcp_server.call("discover", {"query": "widget lookup", "max_actions": 8})
    assert "<<<UNTRUSTED" in message and "NOT covered" in message
    rid = store.runs()[0]["id"]
    cli.main(["brief", rid, "--json"])
    assert json.loads(capsys.readouterr().out)["stop_reason"] == "convergence"
    assert "<<<UNTRUSTED" in mcp_server.call("brief", {"run": rid, "format": "json"})


def test_local_tor_proxy_uses_only_pinned_public_addresses(home, monkeypatch):
    import socket
    import sys
    from types import SimpleNamespace
    from webdig import public_proxy
    calls = []
    def connect(target, **kwargs):
        calls.append((target, kwargs))
        return "fixture tunnel"
    monkeypatch.setitem(sys.modules, "socks", SimpleNamespace(create_connection=connect, SOCKS5=2))
    monkeypatch.setattr(public_proxy, "public_addresses", lambda *_: [(socket.AF_INET, ("93.184.215.14", 443))])
    assert public_proxy._connect("example.org", 443, "https", 9050) == "fixture tunnel"
    target, options = calls[0]
    assert target == ("93.184.215.14", 443)
    assert (options["proxy_addr"], options["proxy_port"], options["proxy_rdns"]) == ("127.0.0.1", 9050, False)


def test_normative_query_recovers_unseen_standard_before_truncation(api):
    _, replies, _ = api
    only("searxng")
    seed = "Orchard MXP read authorization"

    def reply(params):
        hits = [{"title": "Discussion", "url": "https://example.net/forum"}]
        if params.get("q") == ["MXP read permissions specification"]:
            hits.append({"title": "MXP specification", "url": "https://standards.example/part-c"})
        return 200, {"results": hits}, {}

    replies["/search"] = reply
    report = discovery.discover(seed, limit=1)
    assert report["stop_reason"] == "convergence"
    assert any(r["url"] == "https://standards.example/part-c" for r in report["sources"])
    queries = {a["query"] for a in report["routes"]["searxng"]["attempts"]}
    assert "MXP read permissions specification" in queries
    assert all("standards.example" not in q for q in queries)


def test_relevant_paragraph_does_not_admit_every_link():
    facets = [{"orchard", "replication"}]
    context = "For orchard replication please consult the standard."
    assert discovery.follow_link(facets, "Protocol standard", "https://example.org/p", context)
    assert not discovery.follow_link(facets, "Sponsor profile", "https://example.net/profile", context)


def test_formal_reference_uses_dependency_sentence_and_publisher():
    facets = [{"mxp", "read"}]
    parent = {"parent_title": "MXP specification", "parent_url": "https://example.org/a"}
    target = "https://example.org/b"
    context = "The MXP profile requires the encoding defined in [Vol 2] Part C."
    assert discovery.follow_link(facets, "[Vol 2] Part C", target, context, **parent)
    assert not discovery.follow_link(facets, "Prev", target, context, **parent)
    assert not discovery.follow_link(facets, "Part C", "https://unrelated.net/b", context, **parent)
    assert not discovery.follow_link(facets, "Part C", target, "Contents of this volume", **parent)


def test_archived_relative_reference_restores_origin():
    archive = "https://archive.example"
    replay = archive + "/web/20261212000000id_/"
    direct = "https://standards.example/v2/part-c?format=html#section-4"
    for prefix in ("https://", "https:/"):
        assert discovery.publication_url(replay + direct.replace("https://", prefix), archive) == direct
    assert discovery.publication_url(direct, archive) == direct
    assert not discovery.publication_url(archive + "/about", archive)
    assert not discovery.publication_url(replay + "file:///tmp/example", archive)


def test_guidance_connects_a_named_technology_to_shared_concern():
    queries = discovery.reference_queries("orchard durability", [
        "Orchid replication and durability", "dataset durability guidance"])
    assert "Orchid durability best practices" in queries
    assert "dataset durability best practices" in queries
    assert "Orchid durability best practices" not in discovery.reference_queries("orchard durability", [])


def test_document_lane_keeps_top_results_and_selects_relevant_new_hosts():
    hits = [{"title": "Post", "url": f"https://forum.example/{i}"} for i in range(8)]
    hits.extend([
        {"title": "Unrelated handbook", "url": "https://other.example/doc"},
        {"title": "Storage documentation", "url": "https://vendor.example/guide/a"},
        {"title": "Guide to storage", "url": "https://vendor.example/b"},
        {"title": "Replication manual", "url": "https://standards.example/book"},
    ])
    assert routes.diversify_guides(hits, "storage and replication", 6) == hits[:4] + [hits[9], hits[11]]
    assert routes.diversify_guides(hits, "storage", 6) == hits[:6]


def test_pdf_citations_keep_exact_identifier_and_separate_adjacent_entries():
    from webdig.document import Block
    paragraph = ("[1] Doe (2024) Orchard storage methods (Press), doi:10.1234/orchard-draft "
                 "[2] Poe (2023) Garden paths (Press), doi:10.1234/paths")
    doc = Doc(url="https://example.org/research", kind="pdf", blocks=[Block(0, "para", paragraph)])
    refs = list(discovery.cited_works(doc, [{"orchard", "storage"}]))
    assert refs == [("https://doi.org/10.1234/orchard-draft", "Orchard storage methods")]


def test_same_title_distinct_doi_editions_are_both_visited(api, monkeypatch):
    _, replies, _ = api
    only("crossref")
    urls = ["https://doi.org/10.1234/orchard-draft", "https://doi.org/10.1234/orchard"]
    items = [{"title": ["Orchard storage"], "URL": url} for url in urls]
    replies["/crossref"] = 200, {"message": {"items": items}}, {}
    monkeypatch.setattr(discovery.workflow, "open_url", lambda *args: (None, "", "fixture"))
    report = discovery.discover("orchard storage", academic=True)
    assert report["stop_reason"] == "convergence"
    assert [p["url"] for p in report["pages"]] == urls


def test_mirrored_and_reissued_works_do_not_independently_corroborate_mentions():
    original = {("press.example", "10.1234/fruit", "digest")}
    assert not discovery.independent_mention(original, ("mirror.example", "", "digest"))
    assert not discovery.independent_mention(original, ("library.example", "10.1234/fruit", "new-digest"))
    assert not discovery.independent_mention(original, ("press.example", "", "different"))
    assert discovery.independent_mention(original, ("other.example", "10.1234/soil", "different"))


def test_retained_guide_is_read_even_when_only_one_facet_matches(api, monkeypatch):
    _, replies, _ = api
    only("searxng")
    guide = "https://press.example/guide/orchid/chapter"
    ad = "https://press.example/advert"
    replies["/search"] = 200, {"results": [
        {"title": "Durability for Orchid", "url": guide},
        {"title": "Durability offer", "url": ad}]}, {}
    calls = []
    def read(url, *args, **kwargs):
        calls.append((url, kwargs))
        return None, "", "fixture"
    monkeypatch.setattr(discovery.workflow, "open_url", read)
    result = discovery.discover("orchard storage replication durability", limit=3)
    assert result["stop_reason"] == "convergence"
    assert calls == [(guide, {"recover": True})]


@pytest.mark.parametrize("matches", [True, False])
def test_publisher_download_requires_matching_publication_body(home, monkeypatch, matches):
    from webdig import fetch, workflow
    from webdig.document import Block
    landing_url = "https://press.example/resources/fruit"
    pdf_url = "https://press.example/download/guide-to-cold-storage-of-orchard-fruit"
    title = "Guide to Cold Storage of Orchard Fruit"
    landing = Doc(url=landing_url, final_url=landing_url, title=title + " | Press",
                  blocks=[Block(0, "para", "A publication description.")],
                  links=[{"text":"Download Now", "url":pdf_url, "block":0}])
    body_title = title if matches else "A Different Work"
    child = Doc(url=pdf_url, final_url=pdf_url, kind="pdf", title=body_title,
                blocks=[Block(0, "para", body_title + " " + "sample content " * 90, page=1)])
    monkeypatch.setattr(fetch, "fetch", lambda u, **kw: fetch.Fetched(url=u, status=200, body=b"data"))
    monkeypatch.setattr(workflow, "parse_any", lambda response, deadline: landing if response.url == landing_url else child)
    document, _, error = workflow.open_url(landing_url)
    assert not error
    assert (document.url, document.access) == ((pdf_url, "fulltext") if matches else (landing_url, "abstract_only"))


def test_publication_lookup_uses_observed_title_before_page_date(home, monkeypatch):
    from webdig import engines, fetch, workflow
    from webdig.document import Block
    title = "Orchard Storage Engineering Guide for Growers"
    landing = Doc(url="https://press.example/book", title=title, meta={"date": "2024"})
    good = "https://library.example/download/guide"
    related = "https://library.example/related.pdf"
    calls = []
    queries = []
    def search(engine, query, limit, deadline):
        queries.append(query)
        return {"hits": [engines.Hit("Storage Guide for Orchard Growers", related),
                         engines.Hit(title, good)]}
    def fetch_doc(url, **kwargs):
        calls.append(url)
        return fetch.Fetched(url=url, status=200, body=b"data")
    config.load()["discovery"].update(copy_engines=["fx_scholar"], searxng_url="")
    monkeypatch.setattr(engines, "search", search)
    monkeypatch.setattr(fetch, "fetch", fetch_doc)
    child = Doc(url=good, final_url=good, title=title, kind="pdf",
                blocks=[Block(0, "para", title + " " + "body " * 150, page=1)])
    monkeypatch.setattr(workflow, "parse_any", lambda *args: child)
    result = workflow._public_copy(landing, None, None, set(), publication_pdf=True)
    assert result[0].url == good and calls == [good]
    assert queries == [title + " PDF"]


@pytest.mark.parametrize("outcome,expected_calls", [
    ("timeout", 2), ("persistent-timeout", 2), ("body-timeout", 1),
    ("too-little-time", 1), ("http-403", 1), ("access-notice", 1)])
def test_linked_download_retry_and_access_decisions(home, monkeypatch, outcome, expected_calls):
    from time import time
    from webdig import fetch, workflow
    from webdig.document import Block
    title = "Orchard Storage Guide for Growers"
    url = "https://press.example/resources/fruit"
    target = "https://press.example/download/orchard-storage-guide-for-growers"
    landing = Doc(url=url, final_url=url, title=title, blocks=[Block(0, "para", "Description.")],
                  links=[{"text": "Download Now", "url": target, "block": 0}])
    pdf = Doc(url=target, final_url=target, title=title, kind="pdf",
              blocks=[Block(0, "para", title + " " + "body " * 160, page=1)])
    attempts = []
    def request(address, **kwargs):
        if address == url:
            return fetch.Fetched(url=url, final_url=url, status=200, body=b"page")
        assert address == target
        attempts.append(address)
        if outcome == "access-notice":
            return fetch.Fetched(url=target, final_url="https://press.example/access-denied/book",
                                 status=200, body=b"<html>Restricted</html>", content_type="text/html")
        if outcome == "http-403":
            return fetch.Fetched(url=target, status=403, error="http-403", blocked=True)
        if outcome == "timeout" and len(attempts) == 2:
            return fetch.Fetched(url=target, final_url=target, status=200, body=b"%PDF-")
        return fetch.Fetched(url=target, status=200 if outcome == "body-timeout" else 0, error="timeout")
    monkeypatch.setattr(fetch, "fetch", request)
    monkeypatch.setattr(workflow, "parse_any", lambda response, deadline: landing if response.url == url else pdf)
    monkeypatch.setattr(workflow, "_public_copy", lambda *a, **kw: pytest.fail("unexpected recovery"))
    denied = outcome in ("access-notice", "http-403")
    config.load()["fetch"]["timeout"] = 20
    deadline = time() + (5 if outcome == "too-little-time" else 60)
    doc, _, error = workflow.open_url(url, deadline=deadline, recover=denied)
    assert len(attempts) == expected_calls and not error
    assert doc.access == ("fulltext" if outcome == "timeout" else "abstract_only")


def test_distinct_chapter_dois_sharing_a_title_are_not_one_source():
    sources = discovery.Sources()
    title = "Collected field notes"
    for url in ("https://doi.org/10.5555/chapter.1", "https://doi.org/10.5555/chapter.2"):
        sources.add({"title": title, "url": url}, "crossref", 1)
    rows, counts = sources.report()
    assert counts["unique_sources"] == 2
    assert all(len(row["urls"]) == 1 for row in rows)


def test_doi_resolver_aliases_with_different_citation_titles_are_one_source():
    sources = discovery.Sources()
    sources.add({"title": "Book title: field notes", "url": "https://doi.org/10.5555/Ch.1"}, "crossref", 1)
    sources.add({"title": "Chapter one", "url": "http://dx.doi.org/10.5555/ch.1"}, "openalex", 2)
    rows, counts = sources.report()
    assert counts["unique_sources"] == 1
    assert len(rows[0]["observations"]) == 2


def test_exact_cdx_scheme_and_www_alias_stays_with_its_lookup():
    sources = discovery.Sources()
    requested = "https://orchard.example/report"
    captured = "http://www.orchard.example:80/report"
    sources.add({"title": "Orchard report", "url": requested}, "searxng", 1)
    sources.add({"title": "", "url": captured}, "wayback", 2, query=requested)
    sources.add({"title": "", "url": captured + "2"}, "wayback", 2, query=requested)
    rows, counts = sources.report()
    assert counts["unique_sources"] == 2
    assert set(rows[0]["urls"]) == {requested, captured}
    assert rows[1]["urls"] == [captured + "2"]


def phone_stub(monkeypatch, outcomes):
    """Replace the phone with scripted outcomes; record the queries it was asked."""
    from webdig import android
    asked = []
    config.load()["android"].update(enabled=True, max_per_run=2)

    def search(query, limit=10, deadline=None, taps=None, pages=1):
        asked.append(query)
        outcome = outcomes[min(len(asked) - 1, len(outcomes) - 1)]
        hits = [{"url": URL + "/google", "title": "Widget replication from Google", "snippet": "", "url_source": "tap"}] if outcome == "ok" else []
        return {"outcome": outcome, "hits": hits, "overview": "generated text", "unresolved": [{"title": "Seen only", "site": "", "origin": "https://x.example", "snippet": ""}],
                "diagnostics": {"query": query, "retry_after_seconds": 0, "detail": "", "limit_note": ""}}
    monkeypatch.setattr(android, "search", search)
    return asked


def test_phone_route_adds_leads_is_capped_and_never_reverifies(api, monkeypatch):
    base, replies, calls = api
    only("hn", "google_app")
    replies["/hn"] = 200, {"hits": []}, {}
    asked = phone_stub(monkeypatch, ["ok"])
    report = discovery.discover("widget replication", budget=20, max_actions=30, alt=["gadget replication", "widget copy"])
    entry = report["routes"]["google_app"]
    assert asked[0] == "widget replication" and len(asked) == 2 == entry["queries_attempted"]      # max_per_run
    assert entry["outcomes"] == {"ok": 2} and entry["attempts"][0]["unresolved"] == [{"title": "Seen only", "site": "https://x.example"}]
    assert any(row["routes"] == ["google_app"] for row in report["sources"])
    assert any(u["route"] == "google_app" for u in report["not_covered"]["untried"])
    assert "generated text" not in json.dumps(report)                 # an AI Overview never enters the ledger


def test_unavailable_phone_is_reported_and_other_routes_still_converge(api, monkeypatch):
    base, replies, calls = api
    only("hn", "google_app")
    replies["/hn"] = 200, {"hits": []}, {}
    asked = phone_stub(monkeypatch, ["device-unavailable"])
    report = discovery.discover("widget replication", budget=20, max_actions=30, alt=["gadget replication"])
    assert len(asked) == 1                                            # no further phone queries after a failure
    assert report["stop_reason"] == "convergence"
    assert report["not_covered"]["routes"]["google_app"] == "device-unavailable"
    assert {"route": "google_app", "query": "gadget replication"} in report["not_covered"]["untried"]


def test_phone_route_is_off_unless_enabled(api, monkeypatch):
    base, replies, calls = api
    only("hn", "google_app")
    replies["/hn"] = 200, {"hits": []}, {}
    asked = phone_stub(monkeypatch, ["ok"])
    config.load()["android"]["enabled"] = False
    report = discovery.discover("widget replication", budget=20, max_actions=30)
    assert not asked and "Phone route disabled" in report["routes"]["google_app"]["skipped"]
    config.load()["android"]["enabled"] = True
    discovery.discover("widget replication", budget=20, max_actions=30)
    assert asked[0] == "widget replication" and len(asked) <= 2


def test_read_order_alternates_hosts():
    urls = ["https://a.example/1", "https://a.example/2", "https://a.example/3", "https://b.example/1", "https://c.example/1"]
    assert discovery.interleave_hosts(urls) == ["https://a.example/1", "https://b.example/1", "https://c.example/1",
                                                "https://a.example/2", "https://a.example/3"]
