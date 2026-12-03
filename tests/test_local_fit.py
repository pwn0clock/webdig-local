"""What a small local model's harness sends and receives: argument repair, a short tool list and bounded output."""
import json
import re

import pytest

from webdig import config, mcp_server, ops, safety, store
from webdig.document import Block, Doc


def tool(name, args):
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    result = mcp_server.handle(message)["result"]
    return result["isError"], result["content"][0]["text"]


def listed():
    return mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]


# ------------------------------------------------------------------ arguments

def test_missing_argument_is_named_with_the_accepted_ones(home):
    failed, text = tool("search", {})
    assert failed and "KeyError" not in text
    assert "search needs query" in text and "engines" in text and "limit" in text


def test_common_argument_aliases_are_accepted(home):
    failed, text = tool("search", {"q": "expansive stance", "engines": ["fx_scholar"], "max_results": 1})
    assert not failed and "/journal/original" in text and "/journal/replication" not in text


def test_unknown_argument_is_rejected_with_the_accepted_names(home):
    failed, text = tool("search", {"query": "expansive stance", "site": "example.org"})
    assert failed and "site" in text and "query" in text and "engines" in text


def test_text_values_are_read_as_the_declared_type(home):
    failed, text = tool("search", {"query": "expansive stance", "engines": "fx_scholar", "limit": "1"})
    assert not failed and "fx_scholar:" in text and "unknown-engine" not in text
    assert "/journal/original" in text and "/journal/replication" not in text
    failed, text = tool("search", {"query": "expansive stance", "engines": '["fx_scholar"]'})
    assert not failed and "fx_scholar:" in text
    failed, text = tool("x_search", {"query": "expansive stance", "phone": "false", "indexes": "false"})
    assert not failed and "0 post links" in text


def test_value_outside_the_listed_choices_names_the_choices(home):
    failed, text = tool("research", {"question": "expansive stance", "mode": "thorough"})
    assert failed and "quick" in text and "deep" in text and "thorough" in text


def test_value_of_the_wrong_kind_is_explained(home):
    failed, text = tool("search", {"query": "expansive stance", "limit": "several"})
    assert failed and "limit" in text and "whole number" in text


def test_unknown_run_and_document_point_to_tools_not_shell_commands(home):
    failed, text = tool("brief", {"run": "nope"})
    assert failed and "nope" in text and "webdig runs" not in text and "dig" in text
    failed, text = tool("find", {"doc": "d00000000", "query": "x"})
    assert failed and "webdig open" not in text and "open" in text


# ------------------------------------------------------------------ tool list

def test_core_profile_lists_a_short_tool_set(home, monkeypatch):
    full = listed()
    monkeypatch.setenv("WEBDIG_MCP_PROFILE", "core")
    core = listed()
    assert [t["name"] for t in core] == ["search", "open", "find", "read", "research", "dig", "brief", "x_search"]
    assert len(json.dumps(core)) < 0.4 * len(json.dumps(full))
    assert all(t["inputSchema"]["type"] == "object" and t["description"] for t in core)


def test_profile_can_be_set_in_the_config_file(home):
    config.load()["mcp"]["profile"] = "core"
    assert len(listed()) == 8


def test_unknown_profile_is_reported(home, monkeypatch):
    monkeypatch.setenv("WEBDIG_MCP_PROFILE", "tiny")
    with pytest.raises(ValueError, match="core"):
        listed()


# ------------------------------------------------------------------ output size

def long_report(home):
    """A stored discovery report whose rendering is long and contains web text."""
    rid = store.new_run("widget lookup", "agent", 0)
    doc = Doc(url="https://example.org/widgets", title="Widget handbook")
    doc.blocks = [Block(i, "para", f"Widget fact {i}: " + "the gearbox ratio is documented here. " * 6) for i in range(60)]
    store.save_doc(doc, rid, "primary")
    store.add_claim(rid, "widget gearbox ratio")
    for i in range(60):
        ops.evidence_add(rid, 1, doc.id, i)
    return rid


def test_untrusted_page_keeps_markers_balanced():
    text = "head\n" + safety.wrap_untrusted("\n".join(f"line {i}" for i in range(200))) + "\ntail"
    offset, pages = 0, []
    while offset is not None:
        piece, offset = safety.page(text, offset, 400)
        assert len(re.findall(r"<<<UNTRUSTED \w+>>>", piece)) == len(re.findall(r"<<<END UNTRUSTED \w+>>>", piece))
        pages.append(piece)
    assert len(pages) > 3
    joined = "\n".join(pages)
    assert all(f"line {i}\n" in joined + "\n" for i in range(200)) and "tail" in pages[-1]


def test_brief_is_paged_on_request(home):
    rid = long_report(home)
    _, whole = tool("brief", {"run": rid, "format": "text"})
    assert len(whole) > 6000
    failed, first = tool("brief", {"run": rid, "format": "text", "max_chars": 2000})
    assert not failed and len(first) < 2400
    follow = re.search(r"offset=(\d+)", first.splitlines()[-1])
    assert follow and "max_chars" in first.splitlines()[-1]
    seen, offset = first, int(follow[1])
    while offset is not None:
        _, piece = tool("brief", {"run": rid, "format": "text", "max_chars": 2000, "offset": offset})
        seen += piece
        follow = re.search(r"offset=(\d+)", piece.splitlines()[-1])
        offset = int(follow[1]) if follow else None
    assert all(f"Widget fact {i}:" in seen for i in range(60))


def test_configured_ceiling_applies_to_every_tool(home):
    rid = long_report(home)
    config.load()["mcp"]["max_output_chars"] = 1500
    failed, text = tool("brief", {"run": rid, "format": "text"})
    assert not failed and len(text) < 1900 and "offset=" in text
    failed, text = tool("list_engines", {})
    assert not failed and len(text) < 1900


def test_core_profile_has_a_default_ceiling(home, monkeypatch):
    rid = long_report(home)
    monkeypatch.setenv("WEBDIG_MCP_PROFILE", "core")
    _, text = tool("brief", {"run": rid, "format": "text"})
    assert len(text) < 12_500 and "offset=" in text


def test_search_results_share_one_untrusted_block(home):
    failed, text = tool("search", {"query": "expansive stance", "engines": ["fx_scholar"]})
    assert not failed and "/journal/original" in text and "/journal/replication" in text
    assert text.count("<<<UNTRUSTED") == 1 and text.count(safety.NOTICE) == 1


# ------------------------------------------------------------------ reading

@pytest.fixture
def article(home):
    doc = Doc(url="https://example.org/wal", title="Write-ahead logging")
    menu = ["Small. Fast. Reliable.", "Table Of Contents", "1. Overview", "2. How it works", "3. Checkpointing", "4. Limits"]
    doc.blocks = [Block(i, "para", text, anchor="toc") for i, text in enumerate(menu)]
    doc.blocks.append(Block(6, "heading", "1. Overview", section="1. Overview"))
    doc.blocks.append(Block(7, "para", "The default method by which the database implements atomic commit is a rollback journal. "
                            "A write-ahead log is the alternative, and it has advantages and disadvantages described on this page. " * 2,
                            section="1. Overview"))
    doc.blocks.append(Block(8, "para", "Writers append to the log. " * 12, section="1. Overview"))
    store.save_doc(doc)
    return doc


def test_default_read_starts_at_the_text_and_says_what_it_skipped(article):
    failed, text = tool("read", {"doc": article.id})
    assert not failed and "[block 6;" in text and "rollback journal" in text
    assert "Table Of Contents" not in text and "start=0" in text


def test_explicit_start_still_returns_the_opening_blocks(article):
    failed, text = tool("read", {"doc": article.id, "start": 0})
    assert not failed and "[block 0;" in text and "Table Of Contents" in text


def test_document_without_text_says_it_cannot_be_cited(home):
    empty = {"doc": "d1", "url": "https://example.org/x", "final_url": "https://example.org/x", "title": "Shell", "kind": "html",
             "source_type": "secondary", "access": "blocked", "via": "http", "id": "x", "meta": {}, "blocks": 0, "chars": 0,
             "references": 0, "outline": [], "passages": [], "notes": [], "flags": []}
    assert "NO READABLE TEXT" in ops.open_text(empty)
    assert "NO READABLE TEXT" not in ops.open_text(empty | {"access": "fulltext", "chars": 900, "blocks": 4})


# ------------------------------------------------------------------ honest diagnoses

def closed_port() -> str:
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def test_unreachable_local_searxng_is_named_as_a_local_problem(home):
    dead = closed_port()
    config.load()["discovery"]["searxng_url"] = dead
    failed, text = tool("search", {"query": "expansive stance", "engines": ["searxng"]})
    assert not failed and "local-service-down" in text and dead in text and "discovery.searxng_url" in text
    assert "provider error" not in text


def test_doctor_checks_the_local_services_it_depends_on(home, web):
    from webdig import llm, routes
    assert "not configured" in routes.local_search_status()
    assert "none configured" in llm.probe()
    dead = closed_port()
    config.load()["discovery"]["searxng_url"] = dead
    config.load()["model"].update(kind="openai_compat", model="mock-b", base_url=dead + "/v1")
    assert "unreachable" in routes.local_search_status() and dead in routes.local_search_status()
    assert "unreachable" in llm.probe() and dead in llm.probe()
    config.load()["model"]["base_url"] = web[1] + "/v1"           # the fixture answers chat completions
    assert llm.probe().startswith("ok")


def test_doctor_report_includes_both_checks(home, capsys, monkeypatch):
    from webdig import browser, cli
    monkeypatch.setattr(browser, "available", lambda: False)
    cli.main(["doctor", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert "none configured" in report["model_endpoint"] and "not configured" in report["searxng"]


def test_arxiv_no_results_page_is_an_empty_result(home, monkeypatch):
    from webdig import engines, fetch
    body = (b'<html><body><p class="is-size-4 has-text-warning">Sorry, your query for '
            b'<span class="is-warning">all: zzzq vs qqqz</span> produced no results.</p></body></html>')
    monkeypatch.setattr(engines.F, "fetch", lambda url, **kw: fetch.Fetched(url, final_url=url, status=200, content_type="text/html", body=body))
    result = engines.search("arxiv", "zzzq vs qqqz")
    assert result["outcome"] == "explicit-empty" and not result["error"]


def stance_run(by):
    from webdig import brief
    rid = store.new_run("Does WAL mode allow more than one writer?", "quick", 30)
    store.add_claim(rid, "WAL mode allow more than one writer")
    doc = Doc(url="https://example.org/wal", title="WAL", blocks=[Block(0, "para", "Since there is only one WAL file, there can only be one writer at a time.")])
    store.save_doc(doc, rid, "official")
    store.add_evidence(rid, 1, doc.id, 0, doc.blocks[0].text, doc.blocks[0].locator(), "supports", by, 1.0, "support", [], "")
    built = brief.build(rid)
    return brief.render_md(built), brief.render_text(built)


def test_a_passage_nobody_judged_is_not_called_support(home):
    md, text = stance_run("heuristic")
    row = next(line for line in md.splitlines() if "one writer at a time" in line)
    assert "supports" not in row and "on topic" in row and "not judged" in row
    assert "None detected." not in md and "judged whether" in md
    assert "SUPPORTS" not in text and "ON TOPIC" in text


def test_a_judged_passage_keeps_its_stance(home):
    md, text = stance_run("model")
    row = next(line for line in md.splitlines() if "one writer at a time" in line)
    assert "supports" in row and "on topic" not in row and "SUPPORTS" in text
