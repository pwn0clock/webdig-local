"""Regression for quick research rejecting passages over vocabulary length."""
from webdig import brief, engines, store, workflow
from webdig.document import Block, Doc
from webdig.engines import Hit


def test_quick_cites_matching_passage_without_question_filler(home, monkeypatch):
    question = "What under-documented boundary affects Aurora orchard irrigation?"
    sources = [
        (Doc("https://example.org/manual", title="Aurora orchard irrigation manual", blocks=[
            Block(0, "para", "Aurora orchard irrigation stops when the reservoir reaches its lower boundary.", page=7),
            Block(1, "para", "A separate Aurora irrigation setting only affects the dashboard colors.", page=8),
        ]), "official"),
        (Doc("https://example.org/guide", title="Library irrigation plan", blocks=[
            Block(0, "para", "The library irrigation plan defines a boundary near the garden.", page=3),
        ]), "official"),
        (Doc("https://example.org/forum", title="Aurora orchard irrigation forum", blocks=[
            Block(0, "para", "Aurora orchard irrigation reaches a boundary when the tank empties.", page=5),
        ]), "tertiary"),
    ]
    docs = {doc.url: (doc, source_type) for doc, source_type in sources}

    def search(engine, query, **kwargs):
        return {"hits": [Hit(doc.title, doc.url, doc.blocks[0].text, engine, i, query, "support")
                         for i, (doc, _) in enumerate(sources, 1)],
                "engine": engine, "error": "", "sent": query, "status": 200}

    def open_saved(url, rid, *args, **kwargs):
        doc, source_type = docs[url]
        store.save_doc(doc, rid, source_type)
        return doc, source_type, ""

    monkeypatch.setattr(engines, "search", search)
    monkeypatch.setattr(workflow, "open_url", open_saved)
    rid = workflow.start(question, "quick", 30, only_engines=["fx_general"])
    assert workflow.advance(rid) == "quick scan complete"
    data = brief.build(rid)
    rows = [row for claim in data["claims"] for group in claim["groups"] for row in group["rows"]]
    assert data["stats"]["documents_opened"] == 3
    assert [r["url"] for r in rows] == [sources[0][0].url]
    assert rows[0]["provenance"]["verified"] and rows[0]["locator"] == "p. 7"
    assert rows[0]["quote"] == sources[0][0].blocks[0].text


def test_quick_brief_flags_opposite_blocking_wording_for_the_same_mode(home):
    from webdig import ops

    rid = store.new_run("How does Aurora irrigation affect operators?", "quick", 30)
    store.add_claim(rid, "How does Aurora irrigation affect operators?")
    guide = Doc("https://example.org/guide", title="Aurora guide", blocks=[
        Block(0, "para", "During AURORA_FLUSH and AURORA_REFILL, operators might block until the cycle ends.", page=7),
    ])
    reference = Doc("https://example.org/reference", title="Aurora reference", blocks=[
        Block(0, "para", "AURORA_FLUSH"),
        Block(1, "para", "This mode works like AURORA_HOLD. It waits for scheduled cycles but does not impede operators."),
        Block(2, "para", "AURORA_IDLE"),
        Block(3, "para", "This mode does not impede operators."),
        Block(4, "para", "AURORA_REFILL"),
        Block(5, "para", "This mode does not impede maintainers."),
    ])
    for doc, indices in ((guide, (0,)), (reference, (1, 3, 5))):
        store.save_doc(doc, rid, "official")
        for i in indices:
            ops.evidence_add(rid, 1, doc.id, i)
    data = brief.build(rid)
    notes = data["passage_disagreements"]
    assert [(n["operation"], n["actor"]) for n in notes] == [("AURORA_FLUSH", "operators")]
    assert notes[0]["may_block"]["url"] == guide.url
    assert notes[0]["unimpeded"]["url"] == reference.url
    assert notes[0]["unimpeded"]["provenance"]["block"] == 1
    assert "Possible discrepancy" in brief.render_md(data)
    assert "AURORA_FLUSH" in brief.render_text(data)
