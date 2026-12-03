"""Optional model integration. Nothing in retrieval imports this module.

Two adapters, both plain text in / plain text out, so no tool-calling support is needed:
  command        any program that reads a prompt on stdin and prints a completion
  openai_compat  POST {base_url}/chat/completions on a local server (Ollama, llama.cpp, LM Studio, vLLM)"""
from __future__ import annotations
import json, re, shlex, subprocess
import requests
from . import config, safety

class ModelError(RuntimeError):
    """A model transport or response failure with a user-facing explanation."""


_REASONING = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)
_unconstrained: set[str] = set()                      # endpoints that refused response_format in this process


def visible(text: str) -> str:
    """A reply without its reasoning: closed think blocks, a block the token limit cut short, and a stray closing tag."""
    text = _REASONING.sub("", text or "")
    text = re.sub(r"<think(?:ing)?>.*\Z", "", text, flags=re.S | re.I)
    return re.split(r"</think(?:ing)?>", text, flags=re.I)[-1].strip()

ONLY_REASONING = ("The model used its whole reply for reasoning and gave no answer. "
                  "Set enable_thinking = false under [model], or raise max_tokens.")


def settings(override: dict | None = None) -> dict:
    m = dict(config.load()["model"])
    configured_target = (m["model"], m["base_url"])
    env = __import__("os").environ
    if env.get("WEBDIG_MODEL_NAME"):
        m.update(kind="openai_compat", model=env["WEBDIG_MODEL_NAME"])
    if env.get("WEBDIG_MODEL_URL"):
        m["base_url"] = env["WEBDIG_MODEL_URL"]
    m.update({k: v for k, v in (override or {}).items() if v})
    if (override or {}).get("command"):
        m["kind"] = "command"
    if (m["model"], m["base_url"]) != configured_target:
        m.pop("enable_thinking", None)
    return m

def available(override: dict | None = None) -> bool:
    m = settings(override)
    return (m["kind"] == "command" and bool(m["command"])) or (m["kind"] == "openai_compat" and bool(m["model"]))

def probe(override: dict | None = None) -> str:
    """One line for `doctor`: whether the configured model can be reached. Sends no prompt."""
    m = settings(override)
    if m["kind"] == "command" and m["command"]:
        import shutil
        program = shlex.split(m["command"])[0]
        return f"ok: command {program}" if shutil.which(program) else f"missing: {program} is not on PATH"
    if m["kind"] != "openai_compat" or not m["model"]:
        return ("none configured: drive, answer and judging during a dig are unavailable. "
                "An assistant that calls the tools can still search, read, review and judge")
    try:
        base = safety.check_local_service(m["base_url"]).rstrip("/")
    except safety.UnsafeURL as exc:
        return f"misconfigured: {exc}"
    with requests.Session() as session:
        session.trust_env = False
        try:
            r = session.get(base + "/models", timeout=3, allow_redirects=False)
        except requests.RequestException:
            return f"unreachable at {m['base_url']}: no answer in 3 s. Start the model server or correct [model].base_url"
    try:
        names = [row.get("id") for row in r.json().get("data", [])] if r.status_code == 200 else None
    except (ValueError, AttributeError, TypeError):
        names = None
    if names and m["model"] not in names:
        return f"answers at {m['base_url']}, but {m['model']} is not in its model list ({', '.join(map(str, names[:5]))})"
    return f"ok: {m['model']} at {m['base_url']}" + ("" if names else f" (no model list; HTTP {r.status_code} from /models)")


def complete(prompt: str, override: dict | None = None, *, timeout: float | None = None, schema: dict | None = None) -> str:
    """schema: the JSON shape wanted. It is sent to the server only when [model].json_mode asks for constrained replies."""
    m = settings(override)
    timeout = min(m["timeout"], timeout) if timeout is not None else m["timeout"]
    if m["kind"] == "command":
        try:
            r = subprocess.run(shlex.split(m["command"]), input=prompt, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise ModelError("The local model command timed out.") from exc
        except (OSError, ValueError) as exc:
            raise ModelError("Could not start the configured local model command.") from exc
        if r.returncode != 0:
            raise ModelError(f"The local model command exited with status {r.returncode}.")
        if r.stdout.strip() and not visible(r.stdout):
            raise ModelError(ONLY_REASONING)
        return visible(r.stdout)
    if m["kind"] == "openai_compat":
        try:
            endpoint = safety.check_local_service(m["base_url"]).rstrip("/") + "/chat/completions"
        except safety.UnsafeURL as exc:
            raise ModelError(str(exc)) from exc
        request = {"model": m["model"], "messages": [{"role": "user", "content": prompt}],
                   "temperature": m.get("temperature", 0.2), "max_tokens": m.get("max_tokens", 768)}
        if isinstance(m.get("enable_thinking"), bool):
            request["chat_template_kwargs"] = {"enable_thinking": m["enable_thinking"]}
        mode = m.get("json_mode", "off")
        if schema is not None and mode in ("json_object", "json_schema") and endpoint not in _unconstrained:
            request["response_format"] = {"type": "json_object"} if mode == "json_object" else {
                "type": "json_schema", "json_schema": {"name": "webdig_reply", "strict": True, "schema": schema}}
        with requests.Session() as session:
            session.trust_env = False
            try:
                r = session.post(endpoint, timeout=timeout, allow_redirects=False, json=request)
                if r.status_code in (400, 422) and "response_format" in request:
                    _unconstrained.add(endpoint)          # this server does not take the constraint: ask plainly from now on
                    del request["response_format"]
                    r = session.post(endpoint, timeout=timeout, allow_redirects=False, json=request)
            except requests.Timeout as exc:
                raise ModelError("The local model endpoint timed out.") from exc
            except requests.RequestException as exc:
                raise ModelError("Could not reach the local model endpoint. Check that the model server is running and the URL is correct.") from exc
            if r.status_code != 200:
                raise ModelError(f"The local model endpoint returned HTTP {r.status_code}.")
            try:
                message = r.json()["choices"][0]["message"]
                content = message.get("content")
            except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                message, content = {}, None
            if content is None and message.get("reasoning_content"):
                content = ""
            if isinstance(content, str):
                answer = visible(content)
                if not answer and (content.strip() or message.get("reasoning_content")):
                    raise ModelError(ONLY_REASONING)
                return answer
            raise ModelError("The local model endpoint returned an invalid completion.")
    raise ModelError("No local model is configured.")

def json_from(text: str):
    """Pull the first JSON object or array out of a model reply."""
    for open_, close in (("{", "}"), ("[", "]")):
        i, j = text.find(open_), text.rfind(close)
        if 0 <= i < j:
            try:
                return json.loads(text[i:j + 1])
            except ValueError:
                continue
    return None
