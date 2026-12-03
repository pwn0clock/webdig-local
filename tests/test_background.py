"""Long calls a harness may not wait for: background runs, progress notices and reports that exist from the first second."""
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager

from webdig import config, dig, mcp_server, routes, store, workflow
from webdig.document import Block, Doc

Q = "Does holding an expansive stance raise testosterone?"
ENG = ["fx_general", "fx_scholar"]
RUN_ID = re.compile(r"\br[0-9]{4}[0-9a-f]{12}\b")


class Client:
    def __init__(self, proc):
        self.proc, self.n, self.notices = proc, 0, []

    def request(self, method, params=None):
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            message = json.loads(self.proc.stdout.readline())
            if message.get("id") == self.n:
                return message
            self.notices.append(message)

    def call(self, name, arguments, token=None):
        params = {"name": name, "arguments": arguments} | ({"_meta": {"progressToken": token}} if token else {})
        result = self.request("tools/call", params)["result"]
        assert not result["isError"], result["content"][0]["text"]
        return result["content"][0]["text"]


@contextmanager
def server(home):
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "WEBDIG_HOME": str(home)}
    proc = subprocess.Popen([sys.executable, "-m", "webdig.cli", "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    client = Client(proc)
    client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    try:
        yield client
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)


def finished(client, rid, seconds=90):
    until = time.time() + seconds
    while time.time() < until:
        status = json.loads(client.call("status", {"run": rid}))
        if status["status"] in ("stopped", "done"):
            return status
        time.sleep(0.5)
    raise AssertionError(f"run {rid} still {status['status']} after {seconds} s")


def test_research_can_run_in_the_background(home, web):
    with server(home) as client:
        started = time.time()
        said = client.call("research", {"question": Q, "mode": "deep", "budget_seconds": 40, "engines": ENG, "background": True})
        assert time.time() - started < 5 and "brief" in said
        rid = RUN_ID.search(said)[0]
        assert finished(client, rid)["evidence"] > 0
        assert "doi:10.5555/fixture.2010.001" in client.call("brief", {"run": rid})


def test_drive_can_run_in_the_background(home, web):
    (home / "config.toml").write_text((home / "config.toml").read_text() +
                                      f'\n[model]\nkind = "openai_compat"\nmodel = "mock-b"\nbase_url = "{web[1]}/v1"\n')
    with server(home) as client:
        said = client.call("drive", {"question": Q, "steps": 6, "background": True})
        rid = RUN_ID.search(said)[0]
        assert finished(client, rid)["stop_reason"] == "drive: model finished"
        assert "original.pdf" in client.call("brief", {"run": rid})


def test_long_calls_report_progress_when_the_client_asks(home, web):
    with server(home) as client:
        text = client.call("research", {"question": Q, "mode": "deep", "budget_seconds": 40, "engines": ENG}, token="p-1")
        assert "doi:10.5555/fixture.2010.001" in text
        steps = [n["params"] for n in client.notices if n.get("method") == "notifications/progress"]
        assert steps and all(s["progressToken"] == "p-1" and isinstance(s["message"], str) and s["message"] for s in steps)
        assert [s["progress"] for s in steps] == sorted({s["progress"] for s in steps})
        client.notices.clear()
        client.call("research", {"question": Q, "mode": "quick", "budget_seconds": 20, "engines": ENG})
        assert not client.notices                                     # nothing is sent to a client that did not ask


def test_brief_shows_what_a_starting_run_is_doing(home):
    rid = store.new_run("local llm harness", "dig", 180)
    store.update_run(rid, status="running", state={"progress": {"stage": "searching", "topic": "local llm harness",
                                                               "queries": 12, "routes": ["mwmbl", "hn"]}})
    text = mcp_server.call("brief", {"run": rid})
    assert "searching" in text and "local llm harness" in text and "mwmbl, hn" in text and "12 queries" in text
    waiting = store.new_run("how llms work", "guide", 420)
    assert "no report" in mcp_server.call("brief", {"run": waiting})


def test_dig_records_its_plan_before_the_first_search_returns(home, monkeypatch):
    config.load()["android"]["enabled"] = False
    rid = store.new_run("how large language models work", "dig", 120)
    seen = []

    def route(name, query, limit, deadline=None):
        seen.append(store.run(rid))
        hits = [{"url": "https://blog.example/llm", "title": "How LLMs work", "snippet": "large language models"}] if name == "mwmbl" else []
        return {"route": name, "outcome": "ok" if hits else "empty", "hits": hits, "diagnostics": {"requests": []}}

    def opened(url, rid=None, deadline=None, **_):
        seen.append(store.run(rid_holder[0]))
        return Doc(url=url, final_url=url, title="How LLMs work", blocks=[Block(0, "para", "Large language models explained. LLM " * 80)]), "secondary", ""

    rid_holder = [rid]
    monkeypatch.setattr(routes, "run", route)
    monkeypatch.setattr(workflow, "open_url", opened)
    dig.run("how large language models work", budget=120, max_pages=5, max_depth=0, rid=rid)
    first, at_first_page = seen[0], seen[-1]
    assert first["status"] == "running" and first["state"]["progress"]["stage"] == "searching"
    assert first["state"]["progress"]["topic"] and first["state"]["progress"]["routes"]
    assert "dig" in at_first_page["state"] and "coverage" in at_first_page["state"]["dig"]      # the search ledger is saved before reading starts


def test_guide_can_run_in_the_background(home, monkeypatch):
    spawned = []
    monkeypatch.setattr(mcp_server.subprocess, "Popen", lambda cmd, **kwargs: spawned.append(cmd))
    said = mcp_server.call("guide", {"question": "what should I read to learn git", "background": True, "budget_seconds": 60})
    rid = RUN_ID.search(said)[0]
    assert store.run(rid)["mode"] == "guide" and "brief" in said
    command = spawned[0]
    assert command[1:4] == ["-m", "webdig.cli", "guide"] and command[command.index("--run") + 1] == rid
    assert command[command.index("--budget") + 1] == "60"


def test_a_finished_dig_or_guide_says_it_cannot_be_resumed(home):
    rid = store.new_run("anything", "dig", 60)
    said = mcp_server.call("resume", {"run": rid})
    assert "cannot be resumed" in said and "dig" in said
