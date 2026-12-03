import json
import os
import subprocess
import sys
import time

from webdig import citations, config, engines, fetch, ops, search_health, store
from webdig.document import Doc, Ref


def test_shared_backoff_survives_a_fresh_process(home):
    search_health.defer("example.org", "rate-limited", 32)
    code = "from webdig.search_health import acquire; import json; print(json.dumps(acquire('example.org', 0, None)))"
    child = subprocess.check_output([sys.executable, "-c", code], text=True, env=os.environ.copy())
    state, delay = json.loads(child)
    assert state == "rate-limited" and 0 < delay <= 32
    assert search_health.acquire("another.example", 8, None) == ("", 0)
    state, delay = search_health.acquire("another.example", 8, time.time() + 0.1)
    assert state == "scheduled" and delay > 0
    assert search_health.delay_seconds("Thu, 01 Jan 1970 00:01:45 GMT", 100) == 5


def test_provider_challenge_and_retry_header(home, monkeypatch):
    assert fetch.looks_blocked(202, b"<title>Making sure you&#39;re not a bot!</title>")
    from requests import Response
    def limited(url, *args, **kwargs):
        result = Response()
        result.url = url
        result.status_code = 429
        result.headers["Retry-After"] = "45"
        result._content_consumed = True
        result._content = b"slow down"
        return result
    monkeypatch.setattr(fetch, "_request", limited)
    route = ops.search("abc", ["fx_general"])
    outcome = route["engines"][0]
    assert route["coverage_gaps"] == ["fx_general"]
    assert outcome["outcome"] == "rate-limited" and outcome["retry_after_seconds"] == 45
    assert "retry after 45s" in ops.search_text(route)
    deferred = engines.search("fx_scholar", "def")
    assert deferred["via"] == "scheduler" and deferred["status"] == 0


def test_unrecognized_and_explicit_empty_have_distinct_coverage(home, monkeypatch):
    monkeypatch.setattr(fetch, "fetch", lambda url, **kw: fetch.Fetched(url, status=200, body=b"<html><main>Redesigned page</main></html>"))
    route = ops.search("abc", ["fx_general"])
    assert route["engines"][0]["outcome"] == "unrecognized-response"
    assert route["coverage_gaps"] and "switch routes" in ops.search_text(route)


def test_html_and_optional_metadata_parsers(home):
    reg = engines.registry()
    assert "crossref_metadata" not in reg and "size=50" in reg["arxiv"].url
    config.load()["discovery"]["metadata_routes"] = True
    meta = engines.registry()["crossref_metadata"]
    assert engines.parse(meta, '{"message":{"items":[]}}', meta.url)[1] == "explicit-empty"
    assert engines.parse(meta, '{"error":"bad query"}', meta.url)[1] == "unrecognized"
    markup = '<li class="entry"><nav><a href="https://dblp.org/rec/foo">record</a></nav><cite><span class="title">Raft consensus</span></cite></li>'
    hits, _ = engines.parse(reg["dblp"], markup, "https://dblp.org", "Raft")
    assert [(h.title, h.url) for h in hits] == [("Raft consensus", "https://dblp.org/rec/foo")]


def test_cited_by_only_returns_observed_reference(home, monkeypatch):
    target = Doc("https://example.org/original", title="A study of consensus in practice", meta={"doi":"10.5555/first"})
    citing = Doc("https://example.org/later", title="Testing consensus", meta={"doi":"10.5555/second"},
                 refs=[Ref("A study of consensus in practice. 10.5555/first", doi="10.5555/first")])
    self_copy = Doc("https://example.org/copy", title=target.title, refs=citing.refs)
    venue = Doc("https://example.org/venue", title="Conference proceedings", refs=citing.refs)
    for doc in (target,citing,self_copy,venue):
        store.save_doc(doc)
    monkeypatch.setattr(ops, "search", lambda *a, **kw: {"engines": [], "results": []})
    rid = store.new_run("test", "agent", 0)
    out = ops.cited_by(target.id, rid=rid)
    assert [r["url"] for r in out["results"]] == [citing.url]
    assert out["results"][0]["proof"]["reference"] == 1
    assert store.run(rid)["state"]["last_hits"] == [citing.url]
    citing.refs = [Ref(target.title, doi="10.5555/different")]
    assert citations.reference_match(target, citing) is None


def test_atom_limits_results_to_paper_records(home):
    config.load()["discovery"]["metadata_routes"] = True
    engine = engines.registry()["arxiv_feed"]
    xml = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/1234.5678</id><title>Consensus</title></entry></feed>'
    hits, tier = engines.parse(engine, xml, engine.url)
    assert tier == "atom" and hits[0].url == "https://arxiv.org/abs/1234.5678"
    assert engines.parse(engine, xml.replace("arxiv.org/abs", "example.org"), engine.url) == ([], "unrecognized")


def test_opt_in_graph_uses_only_citing_papers(home, monkeypatch):
    target = Doc("https://arxiv.org/abs/1706.03762", title="Attention Is All You Need")
    data = {"data":[{"citingPaper":{"paperId":"p2", "title":"Later paper", "url":"https://example.org/later",
                                    "externalIds":{"DOI":"10.5555/later"}}},
                    {"citingPaper":{"paperId":"p1","title":target.title,"url":target.url}}]}
    monkeypatch.setattr(fetch, "fetch", lambda url, **kw: fetch.Fetched(url,status=200,body=json.dumps(data).encode()))
    rows, report = citations._graph(target, 5, time.time()+2)
    assert report["hits"] == 1 and rows[0][0].title == "Later paper"
    assert "ARXIV:1706.03762/citations?" in rows[0][1]["query_url"]


def test_in_page_rate_notice_only_matches_provider_notice(home):
    assert fetch.search_rate_notice(b"<html><h1>Too many requests</h1></html>")
    assert not fetch.search_rate_notice(b"<html><article><a>How to handle too many requests</a></article></html>")


def test_cross_host_redirect_cooldown_belongs_to_the_responder(home, monkeypatch):
    from requests import Response
    resolver = "http://127.0.0.1:30101"
    publisher = "http://127.0.0.1:30102"
    calls = []

    def respond(method, url, **kwargs):
        calls.append(url)
        response = Response()
        response.url = url
        response._content_consumed = True
        response._content = b"body"
        if url == resolver + "/other":
            response.status_code = 200
        elif url.startswith(resolver):
            response.status_code = 302
            response.headers["Location"] = publisher + "/book"
        else:
            response.status_code = 403
        return response

    monkeypatch.setattr(fetch._sess(), "request", respond)
    config.load()["fetch"]["respect_robots"] = False
    with fetch.scheduled_reads():
        first = fetch.fetch(resolver + "/first", wayback=False)
        other = fetch.fetch(resolver + "/other", wayback=False)
        repeated = fetch.fetch(resolver + "/repeat", wayback=False)
    assert first.status == 403 and first.final_url == publisher + "/book"
    assert other.ok
    assert repeated.via == "scheduler" and repeated.error == "access-blocked"
    assert repeated.final_url == publisher + "/book" and repeated.retry_after_seconds > 0
    assert calls.count(publisher + "/book") == 1
