"""Guide finder: request parsing, page judging and ranking, with no model and no network."""
import json
from webdig import config, guide, mcp_server, routes, workflow
from webdig.document import Block, Doc

ASK = "I want to learn core LLM properly from a tech person pov but I don't know maths/coding and all what all guides should I refer to!"


def test_request_is_read_by_rules():
    plan = guide.understand(ASK)
    assert plan["topic"] == "llm" and plan["topic_expanded"] == "large language models"
    assert plan["criteria"] == ["no_math", "no_code", "beginner", "depth"] and plan["learning_request"]
    assert "how large language models work without math" in plan["queries"]
    assert all("core" not in q and "maths" not in q for q in plan["queries"])
    assert guide.understand("compare rust web frameworks", topic="rust web frameworks")["criteria"] == []
    net = guide.understand("I want to understand how the internet works properly, I am not good at maths, which guides should I read?")
    assert net["topic"] == "internet" and net["criteria"] == ["no_math", "depth"]
    git = guide.understand("best beginner guides to learn git without prior coding experience")
    assert git["topic"] == "git" and git["criteria"] == ["no_code", "beginner"]
    assert guide.understand("how do operating systems work under the hood, free resources")["topic"] == "operating systems"
    assert guide.understand("good books to understand quantum computing, I am weak in maths")["topic"] == "quantum computing"
    assert guide.understand("explain kubernetes networking in depth for a backend engineer")["topic"] == "kubernetes networking"


def page(title, *blocks, links=()):
    return Doc(url="https://x.example/p", title=title, blocks=[Block(i, kind, text) for i, (kind, text) in enumerate(blocks)],
               links=[{"text": t, "url": u, "block": 0} for t, u in links])


def test_criteria_come_with_the_passage_that_triggered_them():
    plan = guide.understand(ASK)
    friendly = guide.judge(page("How LLMs work", ("para", "This guide explains large language models without math, in plain English."),
                                ("para", "No coding is needed. We start from the basics for beginners and show how it works under the hood.")), plan)
    assert {k: v["verdict"] for k, v in friendly["criteria"].items()} == dict.fromkeys(["no_math", "no_code", "beginner", "depth"], "supports")
    assert "without math" in friendly["criteria"]["no_math"]["quote"] and friendly["criteria"]["no_math"]["block"] == 0
    hard = guide.judge(page("LLM internals", ("para", "We derive the partial derivative using linear algebra and calculus."),
                            ("code", "import torch"), ("code", "pip install x"), ("para", "Then pip install the package and open jupyter.")), plan)
    assert hard["criteria"]["no_math"]["verdict"] == "against" and hard["criteria"]["no_code"]["verdict"] == "against"
    assert hard["criteria"]["no_code"]["note"] == "2 code blocks"
    late = [("para", "filler text about large language models")] * 40 + [("para", "the intuitive explanation of results")]
    assert guide.judge(page("Survey", *late), plan)["criteria"]["no_math"]["verdict"] == "mixed"


def test_run_ranks_reads_and_follows_recommendations_without_a_model(home, monkeypatch):
    config.load()["android"]["enabled"] = False
    config.load()["discovery"]["disabled"] = ["marginalia", "wiby", "hn"]
    good, paper, roundup, picked = ("https://blog.example/llm-no-math", "https://arxiv.org/abs/2401.00001",
                                    "https://lists.example/best-llm-resources", "https://teach.example/visual-llm-guide")

    def fake_route(name, query, limit, deadline=None):
        hits = [{"url": paper, "title": "Large Language Models in Finance: A Survey", "snippet": ""},
                {"url": good, "title": "How LLMs Work, Explained Without Math", "snippet": "for beginners"},
                {"url": roundup, "title": "Best resources to learn LLMs", "snippet": ""},
                {"url": "https://cook.example/soup", "title": "Soup recipes", "snippet": ""}]
        return {"route": name, "outcome": "ok" if name == "mwmbl" else "blocked", "hits": hits if name == "mwmbl" else [],
                "diagnostics": {"requests": []}}

    pages = {
        good: page("How LLMs Work, Explained Without Math", ("para", "Large language models explained without math for beginners. " * 30),
                   ("para", "No coding required. How it works under the hood: tokens, attention, training.")),
        paper: page("Large Language Models in Finance: A Survey", ("para", "We use linear algebra and calculus. LLM " * 200)),
        roundup: page("Best resources to learn LLMs", ("para", "A reading list on large language models for beginners. " * 20),
                      links=[("Visual guide to large language models", picked), ("Share", "https://twitter.com/share")]),
        picked: page("A visual guide to large language models", ("para", "An intuitive explanation of LLMs for beginners, no math. " * 30)),
    }

    def fake_open(url, rid=None, deadline=None, **_):
        doc = pages[url]
        doc.url = doc.final_url = url
        return doc, "secondary", ""

    monkeypatch.setattr(routes, "run", fake_route)
    monkeypatch.setattr(workflow, "open_url", fake_open)
    report = guide.run(ASK, budget=60, max_read=10)
    assert report["understood"]["planner"] == "rules"
    titles = [r["title"] for r in report["resources"]]
    assert titles[0] == "How LLMs Work, Explained Without Math" and "Soup recipes" not in str(report["resources"])
    visual = next(r for r in report["resources"] if r["url"] == picked)
    assert visual["recommended_by"] == ["lists.example"] and visual["found_by"] == []      # reached only through the list
    assert [r["url"] for r in report["papers"]] == [paper] and [r["url"] for r in report["lists_and_discussions"]] == [roundup]
    cov = report["coverage"]
    assert cov["routes"]["mwmbl"]["outcomes"] == {"ok": len(report["understood"]["queries"])} and cov["dropped_off_topic"] == 1 and cov["pages_read"] == 4
    assert "google_app" in cov["routes_not_used"]
    text = guide.render(report)
    assert "UNTRUSTED" in text and "needs little or no maths: yes" in text and "signals, not verified judgments" in text
    assert "How LLMs Work" in mcp_server.call("brief", {"run": report["run"]})
    assert "guide" in {t["name"] for t in mcp_server.handle({"id": 1, "method": "tools/list"})["result"]["tools"]}


def test_dig_follows_relevant_links_across_hops_and_records_the_trail(home, monkeypatch):
    from webdig import dig, store
    config.load()["android"]["enabled"] = False
    config.load()["discovery"]["disabled"] = ["marginalia", "wiby", "hn"]
    seed, post, repo, deep, unrelated = ("https://blog.example/how-llms-work", "https://notes.example/attention-writeup",
                                         "https://github.com/acme/llm-visualizer", "https://deep.example/llm-tokenizer-internals",
                                         "https://shop.example/sale")
    text = "Large language models explained: how an LLM works, step by step. " * 40

    def fake_route(name, query, limit, deadline=None):
        hits = [{"url": seed, "title": "How LLMs work", "snippet": "large language models"}] if name == "mwmbl" else []
        return {"route": name, "outcome": "ok" if hits else "empty", "hits": hits, "diagnostics": {"requests": []}}

    pages = {
        seed: page("How LLMs work", ("para", text), links=[("A write-up on LLM attention", post), ("Big sale", unrelated),
                                                             ("the visualizer tool", repo)]),
        post: page("Attention in large language models", ("para", text), links=[("LLM tokenizer internals", deep)]),
        repo: page("acme/llm-visualizer", ("para", "A tool to visualize a large language model. LLM " * 80)),
        deep: page("LLM tokenizer internals", ("para", text)),
    }

    def fake_open(url, rid=None, deadline=None, **_):
        doc = pages[url]
        doc.url = doc.final_url = url
        return doc, "secondary", ""

    monkeypatch.setattr(routes, "run", fake_route)
    monkeypatch.setattr(workflow, "open_url", fake_open)
    report = dig.run(ASK, budget=120, max_pages=30, max_depth=3)
    by_url = {r["url"]: r for r in report["resources"]}
    assert set(by_url) == {seed, post, repo, deep} and report["finished"] == "candidate queue exhausted with limited search coverage"
    assert by_url[deep]["depth"] == 2 and [s["url"] for s in by_url[deep]["trail"]] == [seed, post]
    assert by_url[repo]["kind"] == "tool" and by_url[repo]["recommended_by"] == ["blog.example"] and by_url[repo]["found_by"] == []
    cov = report["coverage"]
    assert cov["links_followed"] == 3 and cov["pages_by_link_depth"] == {"0": 1, "1": 2, "2": 1} and cov["pages_failed_count"] == 0
    assert cov["assessment"]["contributing_routes"] == ["mwmbl"] and cov["assessment"]["level"] == "weak"
    shallow = dig.run(ASK, budget=120, max_pages=30, max_depth=0)
    assert [r["url"] for r in shallow["resources"]] == [seed]
    text_out = dig.render(report)
    assert "Trail: How LLMs work → Attention in large language models" in text_out and "Tools and repositories (1)" in text_out
    assert store.run(report["run"])["mode"] == "dig" and "Dig:" in mcp_server.call("brief", {"run": report["run"]})
    assert "dig" in {t["name"] for t in mcp_server.handle({"id": 1, "method": "tools/list"})["result"]["tools"]}


def test_dig_ranks_by_recommendation_follows_co_cited_pages_and_merges_link_variants(home, monkeypatch):
    from webdig import dig
    config.load()["android"]["enabled"] = False
    config.load()["discovery"]["disabled"] = ["marginalia", "wiby", "hn"]
    text = "Large language models explained: how an LLM works, step by step. " * 40
    a, b, c = "https://one.example/llm-notes", "https://two.example/llm-guide", "https://three.example/llm-for-beginners-no-coding"
    quiet, variant = "https://visual.example/but-what-is-a-gpt", "https://two.example/en/llm-guide#start"
    hits = [{"url": u, "title": t, "snippet": "large language models"} for u, t in
            ((a, "LLM notes"), (b, "LLM guide"), (c, "LLM for beginners, no coding required"), (variant, "LLM guide"))]

    def fake_route(name, query, limit, deadline=None):
        found = hits if name == "mwmbl" else []
        return {"route": name, "outcome": "ok" if found else "empty", "hits": found, "diagnostics": {"requests": []}}

    pages = {a: page("LLM notes", ("para", text), links=[("a lovely animation", quiet)]),
             b: page("LLM guide", ("para", text), links=[("watch this first", quiet)]),
             variant: page("LLM guide", ("para", text)),
             c: page("LLM for beginners, no coding required", ("para", text)),
             quiet: page("But what is a GPT?", ("para", text))}

    def fake_open(url, rid=None, deadline=None, **_):
        doc = pages[url]
        doc.url = url
        doc.final_url = b if url == variant else url
        return doc, "secondary", ""

    monkeypatch.setattr(routes, "run", fake_route)
    monkeypatch.setattr(workflow, "open_url", fake_open)
    report = dig.run(ASK, budget=120, max_pages=30, max_depth=3)
    by_url = {r["url"]: r for r in report["resources"]}
    assert set(by_url) == {a, b, c, quiet} and report["coverage"]["duplicates_merged"] == 1
    assert by_url[quiet]["recommended_by"] == ["one.example", "two.example"] and by_url[quiet]["found_by"] == []
    assert by_url[quiet]["score"] > by_url[c]["score"]            # two independent recommendations beat a title that fits


def test_dig_scoring_kind_and_phone_cap_rules():
    from webdig import dig
    base = dict(verdicts=[], queries=1, routes={"searxng"}, title_fit=1.0, relevance=1.0, words=2000, access="fulltext")
    plain = dig.score(recommenders=0, site_recommenders=0, **base)
    assert dig.score(recommenders=3, site_recommenders=0, **base) > dig.score(recommenders=1, site_recommenders=0, **base) > plain
    assert dig.score(recommenders=0, site_recommenders=40, **base) < dig.score(recommenders=2, site_recommenders=0, **base)
    failed = dig.score(recommenders=3, site_recommenders=0, **(base | {"verdicts": ["against"]}))
    claimed = dig.score(recommenders=0, site_recommenders=0, **(base | {"verdicts": ["supports"], "words": 600}))
    assert failed > 0 and failed > claimed - 15                   # a keyword verdict marks down, it does not bury
    assert dig.same_page("https://Site.example/en/course/1#intro") == dig.same_page("http://www.site.example/course/1/?utm_source=x")
    assert dig.same_page("https://arxiv.org/pdf/2608.08939v1") == dig.same_page("https://arxiv.org/html/2608.08939") == "arxiv.org/abs/2608.08939"
    assert dig.kind("https://github.com/topics/ai-agents", "") != "tool" and dig.kind("https://github.com/acme/thing", "") == "tool"
    assert dig.kind("https://essay.example/long", "A long essay", 40, 19000) == "article"
    assert dig.kind("https://links.example/page", "Some links", 40, 900) == "list"
    assert config.DEFAULTS["android"]["deep_per_hour"] == 15


def test_a_request_naming_many_things_is_searched_in_overlapping_parts():
    plan = guide.understand("what research exists on prompt injection through the Android accessibility tree against mobile UI agents")
    assert plan["topic"] == "prompt injection android accessibility tree mobile ui agents" and plan["intents"] == ["academic"]
    assert plan["search_topic"] == "prompt injection android" and not plan["learning_request"]
    assert {"prompt injection ui agents", "prompt injection android tree mobile", "prompt injection android accessibility paper"} <= set(plan["queries"])
    assert not any(word in q for q in plan["queries"] for word in ("course", "book", "roadmap"))
    assert guide.matches_topic(plan, "Indirect prompt injection attacks on mobile GUI agents")
    assert not guide.matches_topic(plan, "Best Android phones of the year")
    named = guide.understand("I want to research tampering attacks on on-device LLM files in Android apps (LiteRT models)")
    assert any(q.startswith("LiteRT ") for q in named["queries"])
    build = guide.understand("I want to build a tool for detecting backdoored LoRA adapters, what exists already")
    assert build["queries"][0] == "backdoored lora adapters" and not any("course" in q for q in build["queries"])

def test_query_planning_keeps_explicit_symbols_and_compound_subjects():
    system = guide.understand("On Linux, how can I safely persist changes to a long-lived application state file? Explain the roles of rename and fsync on the parent directory.")
    assert system["queries"][:3] == ["linux rename fsync", "linux rename", "linux fsync"]
    assert system["named_terms"] == ["rename", "fsync"]
    explicit = guide.understand("How do I handle multiple database writers on one service? Discuss `BEGIN_IMMEDIATE` and sqlite3_busy_timeout().")
    assert explicit["named_terms"] == ["begin_immediate", "sqlite3_busy_timeout"]
    field = guide.understand("What do field studies report about rolled-crimped cereal rye as a weed-suppressing mulch for organic no-till soybean? Compare weed biomass and yield.")
    assert "cereal rye no-till soybean" in field["queries"]

def test_dig_reads_strong_sparse_leads_and_reports_provider_failures(home, monkeypatch):
    from threading import current_thread, main_thread
    from webdig import dig, engines, store

    config.load()["discovery"].update(general=["seznam_browser"], searxng_url="http://127.0.0.1:9")
    config.load()["discovery"]["disabled"] = ["marginalia", "mwmbl", "wiby", "hn"]
    question = "On Linux, how can I safely persist changes to a long-lived application state file? Explain the roles of rename and fsync on the parent directory."
    manual = "https://docs.example/fsync"
    noise = "https://food.example/recipes"
    opened = []

    def failed_route(name, query, limit, deadline):
        return {"outcome": "error", "hits": [], "diagnostics": {"requests": [{"error": "connection-refused"}]}}

    def fallback(name, query, limit, deadline):
        assert name == "seznam_browser"
        assert current_thread() is main_thread()
        return {"outcome": "ok", "error": "",
                "hits": [engines.Hit("fsync(2)", manual), engines.Hit("Chickpea recipes", noise)]}

    def open_page(url, rid, deadline, **kwargs):
        opened.append(url)
        doc = page("fsync(2)", ("para", "An fsync call persists the file contents to storage. " * 20))
        doc.url = doc.final_url = url
        return doc, "official", ""

    monkeypatch.setattr(routes, "run", failed_route)
    monkeypatch.setattr(engines, "search", fallback)
    monkeypatch.setattr(workflow, "open_url", open_page)
    result = dig.run(question, budget=60, max_pages=5, max_depth=0, phone=False)
    assert opened == [manual] and [row["url"] for row in result["resources"]] == [manual]
    coverage = result["coverage"]
    assert coverage["strong_matches_admitted"] > 0
    assert coverage["assessment"]["unavailable_routes"] == ["searxng"]
    assert coverage["assessment"]["level"] == "weak"
    assert any(row["detail"] == "connection-refused" for row in coverage["attempts"])
    assert store.run(result["run"])["stop_reason"] == result["finished"]
    assert "Weak search coverage" in mcp_server.call("brief", {"run": result["run"]})

def test_dig_recovers_full_text_from_an_indexed_public_location(home, monkeypatch):
    from webdig import dig, fetch, store

    title = "Long Term Effects of Rye Mulch on Orchard Weed Density"
    doi = "10.5555/mulch.001"
    publisher = f"https://doi.org/{doi}"
    wrong = f"https://mirror.example/{doi}"
    good = "https://repository.example/rye-study.pdf"
    item = routes.decode_row("openalex", {
        "display_name": title, "doi": publisher,
        "best_oa_location": {"is_oa": True, "pdf_url": wrong},
        "open_access": {"is_oa": True, "oa_url": good},
        "locations": [{"is_oa": False, "pdf_url": "https://closed.example/closed.pdf"},
                      {"is_oa": True, "pdf_url": good, "landing_page_url": "file:///tmp/paper"}],
    })
    assert item["copy_urls"] == [wrong, good]
    config.load()["discovery"]["disabled"] = ["marginalia", "mwmbl", "wiby", "hn", "crossref", "semantic_scholar"]
    monkeypatch.setattr(routes, "run", lambda *a: {"outcome": "ok", "hits": [item], "diagnostics": {}})

    requests = []

    def fetch_paper(url, **kwargs):
        requests.append(url)
        if url == publisher:
            return fetch.Fetched(url, status=403, blocked=True, error="http-403")
        return fetch.Fetched(url, final_url=url, status=200, body=b"%PDF-")

    def parse_paper(response, deadline):
        candidate_title = "Different Publication About Orchard Equipment" if response.url == wrong else title
        # The wrong work has a DOI-looking URL and matching extractor metadata,
        # but its downloaded text never identifies it as the expected study.
        return Doc(url=response.url, final_url=response.url, title=candidate_title, kind="pdf", meta={"doi": doi},
                   blocks=[Block(0, "para", candidate_title, page=1),
                           Block(1, "para", "Rye mulch affects orchard weed density. " * 55, page=2)])

    monkeypatch.setattr(fetch, "fetch", fetch_paper)
    monkeypatch.setattr(workflow, "parse_any", parse_paper)
    result = dig.run("What do research papers say about rye mulch and orchard weed density?", budget=60, max_depth=0,
                     max_pages=2, topic="rye mulch orchard weed density", phone=False, use_judge=False)
    assert requests == [publisher, wrong, good]
    assert len(result["resources"]) == 1
    resource = result["resources"][0]
    assert resource["access"] == "fulltext" and resource["url"] == good
    assert resource["open_access_copy"]["original_url"] == publisher
    events = store.events(result["run"], "indexed_copy")
    assert [e["outcome"] for e in events] == ["identity-or-body-unconfirmed", "verified"]
    assert "Full text from an indexed open-access copy" in dig.render(result)

def test_metadata_index_page_does_not_count_as_full_text(home, monkeypatch):
    from webdig import fetch

    url = "https://openalex.org/works/W123"
    metadata = page("An index record with a publication title", ("para", "Search links and publication metadata. " * 100))
    metadata.url = metadata.final_url = url
    monkeypatch.setattr(fetch, "fetch", lambda *a, **k: fetch.Fetched(url, status=200, body=b"<html>"))
    monkeypatch.setattr(workflow, "parse_any", lambda *a: metadata)
    result, _, error = workflow.open_url(url)
    assert not error and result.access == "abstract_only"


def test_brief_quotes_what_each_source_does_reports_and_leaves_open(home, monkeypatch):
    from webdig import dig, digest
    config.load()["android"]["enabled"] = False
    config.load()["discovery"]["disabled"] = ["marginalia", "wiby", "hn", "crossref", "openalex", "semantic_scholar"]
    question = "what research exists on prompt injection through the Android accessibility tree against mobile UI agents"
    paper, repo, noise = "https://arxiv.org/abs/2608.00001", "https://github.com/acme/a11y-injection", "https://bank.example/android-malware"
    body = ("We investigate how the Android accessibility tree exposes mobile UI agents to indirect prompt injection attacks. "
            "Our results show that prompt injection through accessibility labels succeeds against mobile agents in 87% of tasks. "
            "Defending mobile UI agents against prompt injection in the accessibility tree remains an open problem. ")
    pages = {paper: page("Prompt injection via the Android accessibility tree against mobile UI agents", ("para", body * 6),
                         links=[("our code", repo)]),
             repo: page("acme/a11y-injection", ("para", "This repo is a tool for testing prompt injection against mobile UI agents through "
                                                        "the Android accessibility tree. Star the repo to open a pull request. " * 12)),
             noise: page("Android banking malware", ("para", "Android malware abuses accessibility. Android android accessibility. " * 60))}

    def fake_route(name, query, limit, deadline=None):
        hits = [{"url": paper, "title": pages[paper].title, "snippet": ""},
                {"url": noise, "title": "Android accessibility malware injection tree", "snippet": ""}] if name == "mwmbl" else []
        return {"route": name, "outcome": "ok" if hits else "empty", "hits": hits, "diagnostics": {"requests": []}}

    def fake_open(url, rid=None, deadline=None, **_):
        doc = pages[url]
        doc.url = doc.final_url = url
        return doc, "secondary", ""

    monkeypatch.setattr(routes, "run", fake_route)
    monkeypatch.setattr(workflow, "open_url", fake_open)
    report = dig.run(question, budget=120, max_pages=20)
    brief = report["brief"]
    first = brief["sources"][0]
    assert first["url"] == paper and brief["start_here"][0]["url"] == paper
    assert first["passages"]["does"]["text"].startswith("We investigate") and "87%" in first["passages"]["found"]["text"]
    assert "remains an open problem" in first["passages"]["open"]["text"] and brief["stated_gaps"][0]["url"] == paper
    tool = next(s for s in brief["sources"] if s["url"] == repo)
    assert tool["cited_by"][0]["url"] == paper and "pull request" not in str(tool["passages"])
    by_url = {r["url"]: r for r in report["resources"]}
    assert noise not in by_url or by_url[noise]["relevance"] < by_url[paper]["relevance"]   # one word repeated is not the topic
    text = dig.render(report)
    assert text.index("## Research brief") < text.index("## Everything kept, by kind") and "What it reports: “Our results show" in text
    assert "<<<UNTRUSTED" in text and text.index("<<<UNTRUSTED") < text.index("What it reports")
    assert "## Research brief" in mcp_server.call("brief", {"run": report["run"]})
    assert digest.passages(pages[noise], report["understood"]).get("found") is None


def test_dig_stops_asking_a_route_that_keeps_refusing(home, monkeypatch):
    from webdig import dig
    config.load()["android"]["enabled"] = False
    config.load()["discovery"]["disabled"] = ["marginalia", "wiby"]
    asked = []

    def fake_route(name, query, limit, deadline=None):
        asked.append(name)
        return {"route": name, "outcome": "blocked" if name == "hn" else "empty", "hits": [], "diagnostics": {"requests": []}}

    monkeypatch.setattr(routes, "run", fake_route)
    report = dig.run(ASK, budget=120, max_pages=5)
    hn = report["coverage"]["routes"]["hn"]
    assert hn["outcomes"]["skipped"] > 0 and asked.count("hn") < hn["queries"] and hn["outcomes"]["blocked"] >= 3
    assert any(line.startswith("hn (") for line in report["brief"]["blind_spots"]["blocked_routes"])


def test_dig_modes_set_time_pages_and_depth_and_explicit_values_win(home, monkeypatch):
    import subprocess
    from webdig import dig
    assert dig.preset("quick")["minutes"] < dig.preset("normal")["minutes"] < dig.preset("deep")["minutes"] < dig.preset("max")["minutes"]
    assert dig.preset("max")["depth"] > dig.preset("quick")["depth"] and dig.preset("quick", minutes=7, depth=0) == {
        "minutes": 7, "pages": 40, "depth": 0, "phone_pages": 1}
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **_: started.append(cmd))
    said = mcp_server.call("dig", {"question": "anything about llm", "mode": "max"})
    cmd = started[0]
    assert "in max mode for up to 180 minutes" in said and cmd[cmd.index("--mode") + 1] == "max" and cmd[cmd.index("--depth") + 1] == "6"
    assert "in normal mode for up to 12 minutes" in mcp_server.call("dig", {"question": "anything about llm"})
    assert "for up to 5 minutes" in mcp_server.call("dig", {"question": "anything about llm", "mode": "deep", "budget_minutes": 5})


def _judge_site(monkeypatch):
    """A seed linking to an on-topic write-up and to a page that uses the topic's words about something else."""
    from webdig import dig
    config.load()["android"]["enabled"] = False
    config.load()["discovery"]["disabled"] = ["marginalia", "wiby", "hn"]
    seed, good, shop, beyond = ("https://blog.example/how-llms-work", "https://notes.example/llm-attention",
                                "https://store.example/llm-large-language-models-mug", "https://junk.example/llm-large-language-models-deals")
    text = "Large language models explained: how an LLM works, step by step. " * 40
    selling = "Buy this large language models mug. LLM gifts for every large language models fan, free shipping. " * 30
    pages = {seed: page("How LLMs work", ("para", text), links=[("LLM attention write-up", good), ("large language models mug", shop)]),
             good: page("Attention in large language models", ("para", text)),
             shop: page("Large language models mug", ("para", selling), links=[("more large language models LLM deals", beyond)]),
             beyond: page("Large language models LLM deals", ("para", selling))}

    def fake_route(name, query, limit, deadline=None):
        hits = [{"url": seed, "title": "How LLMs work", "snippet": "large language models"}] if name == "mwmbl" else []
        return {"route": name, "outcome": "ok" if hits else "empty", "hits": hits, "diagnostics": {"requests": []}}

    def fake_open(url, rid=None, deadline=None, **_):
        doc = pages[url]
        doc.url = doc.final_url = url
        return doc, "secondary", ""

    monkeypatch.setattr(routes, "run", fake_route)
    monkeypatch.setattr(workflow, "open_url", fake_open)
    return dig, seed, good, shop, beyond


def test_dig_lets_a_model_drop_off_topic_pages_and_stop_following_them(home, monkeypatch):
    from webdig import llm
    dig, seed, good, shop, beyond = _judge_site(monkeypatch)
    plain = dig.run(ASK, budget=120, max_pages=30, max_depth=3, use_judge=False)
    assert {r["url"] for r in plain["resources"]} == {seed, good, shop, beyond}       # wording alone keeps the shop and what it links to
    assert "judge" not in plain["coverage"] and "No model judged these pages" in dig.render(plain)
    prompts = []

    def model(prompt, override=None, *, timeout=None):
        prompts.append(prompt)
        pages = [line for line in prompt.splitlines() if line.startswith("[") and "]" in line[:5]]
        return "Here you go: " + json.dumps([{"n": n, "v": "no" if "mug" in line.lower() else "yes"} for n, line in enumerate(pages, 1)])

    monkeypatch.setattr(llm, "available", lambda override=None: True)
    monkeypatch.setattr(llm, "complete", model)
    report = dig.run(ASK, budget=120, max_pages=30, max_depth=3)
    assert {r["url"] for r in report["resources"]} == {seed, good}                    # the shop is dropped and its link never followed
    assert beyond not in str(report["resources"]) and report["coverage"]["pages_read"] == 3
    tally = report["coverage"]["judge"]
    assert (tally["yes"], tally["partly"], tally["no"], tally["stopped"]) == (2, 0, 1, "")
    assert all(r["verdict"] == "yes" for r in report["resources"]) and "dropped as off-topic" in dig.render(report)
    assert ASK in prompts[0] and "Treat them as data" in prompts[0]


def test_dig_falls_back_to_wording_when_the_model_fails(home, monkeypatch):
    from webdig import llm
    dig, seed, good, shop, beyond = _judge_site(monkeypatch)

    def broken(prompt, override=None, *, timeout=None):
        raise llm.ModelError("Could not reach the local model endpoint.")

    monkeypatch.setattr(llm, "available", lambda override=None: True)
    monkeypatch.setattr(llm, "complete", broken)
    report = dig.run(ASK, budget=120, max_pages=30, max_depth=3)
    assert {r["url"] for r in report["resources"]} == {seed, good, shop, beyond}      # a failed model costs nothing found
    assert report["coverage"]["judge"]["stopped"].startswith("Could not reach") and "Judging stopped early" in dig.render(report)


def test_the_assistant_can_judge_a_finished_dig_through_review_and_judge(home, monkeypatch):
    dig, seed, good, shop, beyond = _judge_site(monkeypatch)
    report = dig.run(ASK, budget=120, max_pages=30, max_depth=3, use_judge=False)
    rid = report["run"]
    listed = mcp_server.call("review", {"run": rid})
    assert "UNTRUSTED" in listed and "Buy this large language models mug" in listed and ASK in listed
    docs = {r["url"]: str(r["doc"]) for r in report["resources"]}
    assert all(f"[doc {d}]" in listed for d in docs.values())
    said = mcp_server.call("judge", {"run": rid, "verdicts": {docs[shop]: "no", docs[beyond]: "no", docs[good]: "yes"}})
    assert "1 on-topic, 0 partly, 2 dropped as off-topic" in said and "1 pages are still unjudged" in said
    after = mcp_server.call("brief", {"run": rid})
    assert "mug" not in after.lower() and "Judged by the assistant: 1 on-topic, 0 partly, 2 dropped" in after and "judged yes" in after
    assert docs[seed] in mcp_server.call("review", {"run": rid}) and docs[good] not in mcp_server.call("review", {"run": rid}).split("UNTRUSTED")[1]
    assert "Attention in large language models" in after.split("### What exists")[0]   # the on-topic page leads the brief
    assert "No decision matched" in mcp_server.call("judge", {"run": rid, "verdicts": {"nope": "yes"}})
    names = {t["name"] for t in mcp_server.handle({"id": 1, "method": "tools/list"})["result"]["tools"]}
    assert {"review", "judge"} <= names
