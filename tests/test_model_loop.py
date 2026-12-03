"""A weak or reasoning local model driving Webdig: replies are cleaned, failures are survived, earlier results stay visible."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from webdig import config, llm, protocol, store, synthesis

Q = "Does an expansive stance raise testosterone?"


@pytest.fixture
def endpoint(home):
    """A local chat-completions endpoint that answers from a queue and records each request."""
    replies, requests = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            status, message = replies.pop(0)
            body = json.dumps({"choices": [{"message": message}]} if status == 200 else {"error": message}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config.load()["model"].update(kind="openai_compat", model="local", base_url=f"http://127.0.0.1:{server.server_port}/v1")
    yield replies, requests
    server.shutdown()


def test_reasoning_is_removed_from_a_reply(endpoint):
    replies, _ = endpoint
    replies += [(200, {"content": "<think>Maybe OPEN: 3, or SEARCH: something else.</think>\nSEARCH: expansive stance"}),
                (200, {"content": "</think>\n\nOPEN: 2"})]
    assert llm.complete("next action") == "SEARCH: expansive stance"
    assert llm.complete("next action") == "OPEN: 2"


def test_a_reply_that_is_only_reasoning_is_an_explained_failure(endpoint):
    replies, _ = endpoint
    replies += [(200, {"content": "", "reasoning_content": "Let me think about which action to take"}),
                (200, {"content": "<think>I should search first, so the action would be"})]
    for _ in range(2):
        with pytest.raises(llm.ModelError, match="enable_thinking|max_tokens"):
            llm.complete("next action")


def test_reply_length_and_temperature_come_from_the_config(endpoint):
    replies, requests = endpoint
    replies += [(200, {"content": "FINISH"})] * 2
    llm.complete("next action")
    assert requests[0]["max_tokens"] == 768 and requests[0]["temperature"] == 0.2 and "response_format" not in requests[0]
    config.load()["model"].update(max_tokens=2048, temperature=0)
    llm.complete("next action")
    assert requests[1]["max_tokens"] == 2048 and requests[1]["temperature"] == 0


def test_json_replies_are_constrained_when_the_server_supports_it(endpoint):
    replies, requests = endpoint
    schema = {"type": "object", "properties": {"statements": {"type": "array"}}, "required": ["statements"]}
    replies += [(200, {"content": '{"statements": []}'})] * 3
    llm.complete("draft", schema=schema)
    assert "response_format" not in requests[0]                  # off unless the owner turns it on
    config.load()["model"]["json_mode"] = "json_schema"
    llm.complete("draft", schema=schema)
    assert requests[1]["response_format"] == {"type": "json_schema", "json_schema": {"name": "webdig_reply", "strict": True, "schema": schema}}
    config.load()["model"]["json_mode"] = "json_object"
    llm.complete("draft", schema=schema)
    assert requests[2]["response_format"] == {"type": "json_object"}


def test_a_server_that_rejects_the_constraint_is_asked_again_without_it(endpoint):
    replies, requests = endpoint
    config.load()["model"]["json_mode"] = "json_schema"
    replies += [(400, "response_format is not supported"), (200, {"content": '{"statements": []}'}), (200, {"content": "{}"})]
    assert llm.complete("draft", schema={"type": "object"}) == '{"statements": []}'
    assert "response_format" in requests[0] and "response_format" not in requests[1]
    llm.complete("draft", schema={"type": "object"})
    assert len(requests) == 3 and "response_format" not in requests[2]      # remembered for this server


def test_action_parser_ignores_reasoning():
    assert protocol.parse_action("<think>\nOPEN: 3\nNo, the second result is the study.\n</think>\nOPEN: 2") == ("OPEN", "2")
    assert protocol.parse_action("<think>\nOPEN: 3\nlooks right, but the reply was cut") is None


@pytest.mark.parametrize("reply,accepted", [("SUPPORTED", True), ("Supported.", True), ("**SUPPORTED**", True),
                                            ("<think>checking</think>SUPPORTED\nThe passage states it.", True),
                                            ("UNSUPPORTED", False), ("NOT SUPPORTED", False), ("Unsupported: scope differs", False),
                                            ("", False), ("The statement is partly supported", False)])
def test_support_verdict_is_read_from_its_first_word(reply, accepted):
    assert synthesis.supported(reply) is accepted


def scripted(monkeypatch, replies):
    """A model that says the next line of a script. An exception in the script is raised as a failed call."""
    prompts, queue = [], list(replies)

    def complete(prompt, *args, **kwargs):
        prompts.append(prompt)
        reply = queue.pop(0) if queue else "FINISH"
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(protocol.llm, "complete", complete)
    return prompts


def new_run():
    rid = store.new_run(Q, "agent", 60)
    store.add_claim(rid, Q)
    return rid


def test_earlier_search_results_stay_in_view(home, web, monkeypatch):
    prompts = scripted(monkeypatch, ["SEARCH@fx_general: expansive stance testosterone", "OPEN: 1", "FINISH"])
    rid = new_run()
    assert protocol.drive(rid, max_steps=6, budget=60) == "model finished"
    after_open = prompts[2]
    assert "LAST OBSERVATION:\n" in after_open and "DOC d" in after_open.split("LAST OBSERVATION:")[1]
    listed = after_open.split("LAST OBSERVATION:")[0]
    assert "2. News: expansive stance raises testosterone" in listed and "/news/stance" in listed
    assert "SEARCH@FX_GENERAL: expansive stance testosterone -> 3 results" in listed
    assert "OPEN: 1 -> opened as d" in listed


def test_one_failed_model_call_does_not_end_the_run(home, web, monkeypatch):
    prompts = scripted(monkeypatch, [llm.ModelError("The local model endpoint timed out."),
                                     "SEARCH@fx_general: expansive stance testosterone", "FINISH"])
    rid = new_run()
    assert protocol.drive(rid, max_steps=6, budget=60).startswith("model finished")     # it searched after the failed call
    assert len(prompts) == 3 and [e["kind"] for e in store.events(rid)].count("model_error") == 1


def test_two_failed_model_calls_in_a_row_end_the_run_with_the_reason(home, web, monkeypatch):
    prompts = scripted(monkeypatch, [llm.ModelError("The local model endpoint timed out.")] * 5)
    rid = new_run()
    assert protocol.drive(rid, max_steps=6, budget=60) == "model error: The local model endpoint timed out."
    assert len(prompts) == 2


def test_a_model_that_never_writes_an_action_is_stopped_early(home, web, monkeypatch):
    prompts = scripted(monkeypatch, ["I think we should look around first."] * 20)
    rid = new_run()
    stop = protocol.drive(rid, max_steps=20, budget=60)
    assert "not an action" in stop and len(prompts) == 3
    assert "ERROR: no action recognised" in prompts[1]              # it was shown the action list before giving up
