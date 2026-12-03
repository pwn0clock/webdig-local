from webdig import android, mcp_server, x_search


def test_google_app_leads_keep_exact_urls_only_and_deduplicate(monkeypatch):
    calls = []

    def search(query, limit, deadline, *, pages, inspect_only):
        calls.append(query)
        assert inspect_only and pages == 6
        return {"outcome": "unresolved-only", "diagnostics": {"pages": 4}, "unresolved": [
            {"origin": "https://x.com/project/status/123?s=20", "site": "X", "title": "A project", "snippet": "first result"},
            {"origin": "https://twitter.com/project/status/123", "site": "X", "title": "A project mirror", "snippet": "duplicate"},
            {"origin": "", "site": "X · someone", "title": "A second project", "snippet": "seen on Google"},
            {"origin": "", "site": "twitter.com", "title": "A third project", "snippet": "domain-only label"},
            {"origin": "https://example.org/source", "site": "Example", "title": "Noise", "snippet": "irrelevant"},
        ]}

    monkeypatch.setattr(android, "search", search)
    monkeypatch.setattr(android, "cfg", lambda: {"max_per_run": 4})
    reply = mcp_server.handle({"id": 1, "method": "tools/call", "params": {
        "name": "x_search", "arguments": {"query": "SQLite WAL", "phone": True, "indexes": False, "read": 0}}})["result"]
    assert not reply["isError"]
    text = reply["content"][0]["text"]
    assert text.count("https://x.com/i/web/status/123") == 1
    assert "1 post links · 2 indexed leads" in text and "Indexed lead with no post link" in text
    assert "4 page(s)" in text and "Noise" not in text
    assert calls == ["site:x.com inurl:status SQLite WAL", "site:twitter.com inurl:status SQLite WAL"]


def test_google_challenge_and_missing_phone_permission_stop_the_run(monkeypatch):
    calls = []

    def blocked(query, *args, **kwargs):
        calls.append(query)
        return {"outcome": "cooldown", "diagnostics": {"detail": "challenge cooldown"}, "unresolved": []}

    monkeypatch.setattr(android, "search", blocked)
    monkeypatch.setattr(android, "cfg", lambda: {"max_per_run": 4})
    assert x_search.search("SQLite WAL", indexes=False)["outcome"] == "phone required" and not calls
    result = x_search.search("SQLite WAL", variants=["SQL checkpointing"], phone=True, indexes=False, read=0)
    assert len(calls) == 1 and result["outcome"] == "cooldown"
    assert "Automatic Google searching is paused" in x_search.render(result)
