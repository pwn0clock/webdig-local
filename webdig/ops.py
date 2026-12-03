"""The retrieval verbs shared by the CLI, the text protocol and the MCP server.
Each returns a plain dict (for --json / structured output) and has a text renderer."""
from __future__ import annotations
import json
import time
from collections import deque
from . import engines, store, rank, workflow, safety, config, planner
from .document import canonical_url

def search(query: str, engine_names: list[str] | None = None, limit: int = 10, rid: str | None = None,
           intent: str = "support", claim: int = 1, *, deadline=None) -> dict:
    route = planner.route(query, "quick")
    primary = [e for e in route["specialist"] if e in ("sqlite_docs", "nature_search", "nerc_archive")]
    if not primary and route["topics"]:
        primary = route["specialist"][:1]
    if "cs" in route["topics"] and "usenix" in route["specialist"]:
        primary = list(dict.fromkeys(primary + ["usenix"]))
    names = engine_names or list(dict.fromkeys(primary + route["general"] + route["specialist"]))
    minimum_yielding = 1 if primary == ["sqlite_docs"] else min(2, len(names))
    minimum_routes = len(primary)
    if primary and primary != ["sqlite_docs"] and route["general"]:
        minimum_routes += 1
    if not engine_names and "crossref_metadata" in engines.registry():
        names = list(dict.fromkeys(primary + route["general"][:1] + ["crossref_metadata"] + names))
    deadline = deadline if deadline is not None else time.time() + config.load()["budget"]["quick_seconds"]
    merged: dict[str, dict] = {}
    runs = []
    pending = deque(names)
    while pending:
        n = pending.popleft()
        res = engines.search(n, query, limit, deadline)
        runs.append(engines.diagnostics(res) | {"sources": [{"rank": h.rank, "title": h.title, "url": h.url} for h in res["hits"]]})
        if (not engine_names and n == "arxiv" and res.get("outcome") in ("upstream-error", "unrecognized-response")
                and "arxiv_feed" in engines.registry() and "arxiv_feed" not in names):
            pending.appendleft("arxiv_feed")
        for h in res["hits"]:
            k = canonical_url(h.url)
            m = merged.setdefault(k, {"title": h.title, "url": h.url, "snippet": h.snippet, "engines": [], "score": 0.0,
                                      "type_guess": rank.source_type(h.url)})
            m["engines"].append(n)
            if h.upstream_engines:
                m["upstream_engines"] = sorted(set(m.get("upstream_engines", [])) | set(h.upstream_engines))
            m["score"] += 1 / (10 + h.rank)
            if rid:
                h.intent = intent
                store.add_hit(rid, h, 5 / (10 + h.rank) + rank.url_prior(h.url), claim)
        if rid:
            store.log(rid, "query", q=query, intent=intent, new=0, **runs[-1])
        yielding = sum(bool(run["hits"]) for run in runs)
        if not engine_names and len(runs) >= minimum_routes and yielding >= minimum_yielding and len(merged) >= min(4, limit):
            break
    results = sorted(merged.values(), key=lambda m: -m["score"])[:limit]
    for i, r in enumerate(results, 1):
        r["n"] = i
        r["score"] = round(r["score"], 3)
    if rid:
        run = store.run(rid)
        run["state"]["last_hits"] = [r["url"] for r in results]
        run["state"]["last_results"] = [{"n": r["n"], "title": r["title"][:90], "url": r["url"]} for r in results]
        store.update_run(rid, state=run["state"])
    gaps = [r["engine"] for r in runs if r["error"]]
    return {"query": query, "results": results, "engines": runs, "coverage_gaps": gaps}

def search_text(d: dict) -> str:
    L = [f"SEARCH «{d['query']}»"]
    for e in d["engines"]:
        state = e.get("outcome") or e.get("error") or "ok"
        detail = e.get("error", "")
        suffix = f" ({detail})" if detail and detail != state else ""
        retry = e.get("retry_after_seconds")
        prefix = "deferred" if e["via"] == "scheduler" else e["via"]
        advice = {"unrecognized-response": "response format unrecognized; switch routes",
                  "access-blocked": "provider denied automated access; use another index",
                  "browser-error": "check the local browser with webdig doctor",
                  "off-topic-results": "retrieved candidates failed the relevance check",
                  "upstream-error": "provider error; try another route",
                  "local-service-down": "a local service on this machine, not a provider refusal; other routes are unaffected",
                  "connection-error": "check connectivity or use another route"}.get(state, "")
        if advice:
            suffix += " · " + advice
        if e.get("rate_remaining") is not None:
            suffix += f" · {e['rate_remaining']} requests remaining"
        L.append(f"  {e['engine']}:{e['hits']} hits · {prefix} {e['status'] or ''} · {state}{suffix}"
                 + (f" · retry after {retry}s" if retry else ""))
    if d.get("coverage_gaps"):
        L.append("Coverage unknown for " + ", ".join(d["coverage_gaps"]) + ".")
    if d.get("verification"):
        L.append(d["verification"])
    rows = [f"{r['n']:2d}. {r['title'][:110]}\n    {r['url']}\n    [{r['type_guess']}; {','.join(r['engines'])}] {r['snippet'][:220]}"
            for r in d["results"]]
    if rows:
        L.append(safety.wrap_untrusted("\n".join(rows)))
    if not d["results"]:
        L.append("No verified citing works returned." if d.get("doc") else "No usable leads returned for this query.")
    return "\n".join(L)

def open_(url: str, rid: str | None = None, query: str = "", k: int = 4, record: bool = False, *, transport="auto", deadline=None) -> dict:
    hint = next((h["title"] for h in store.hits(rid) if h["url"] == url), "") if rid else ""
    doc, st, err = workflow.open_url(url, rid, deadline, transport=transport, recover=True, title_hint=hint)
    if rid:
        store.mark_opened(rid, url, 1 if doc else 2)
    if not doc:
        return {"url": url, "error": err}
    queries = [query] if query else ([" ".join(c["terms"]) or c["text"] for c in store.claims(rid)] if rid else [])
    ps = []
    for q in queries:
        ps += [p | {"for": q} for p in rank.passages(doc, q, k=k if query else 2)]
    if rid and record:
        workflow.harvest(rid, doc, st, "support", False, False, None, deadline=deadline, focus=query)
    heads = [f"{b.i}: {b.text[:90]}" for b in doc.blocks if b.kind == "heading"][:25]
    if not ps and 0 < doc.chars() <= SHORT_DOCUMENT:          # a post or a note: show it, do not make the caller ask again
        ps = [{"block": b.i, "locator": b.locator(), "quote": b.text, "cov": 1.0, "whole": True} for b in doc.blocks]
    return {"doc": doc.id, "url": doc.url, "final_url": doc.final_url, "title": doc.title, "kind": doc.kind, "source_type": st,
            "access": doc.access, "via": doc.via, "id": doc.stable_id(), "meta": {k: v for k, v in doc.meta.items() if k != "abstract"},
            "blocks": len(doc.blocks), "chars": doc.chars(), "references": len(doc.refs), "outline": heads,
            "passages": ps, "notes": doc.notes, "flags": doc.flags}

def open_text(d: dict) -> str:
    if d.get("error"):
        return f"OPEN FAILED {d['url']}: {d['error']}"
    L = [f"DOC {d['doc']}  {d['title'][:110]}", f"  {d['final_url']}",
         f"  type={d['source_type']} access={d['access']} kind={d['kind']} via={d['via']} blocks={d['blocks']} chars={d['chars']} refs={d['references']}"
         + (f" pages={d['meta']['pages']}" if d["meta"].get("pages") else "")]
    L += [f"  note: {n}" for n in d["notes"][:4]] + ([f"  FLAGS: {d['flags']}"] if d["flags"] else [])
    if d["access"] in ("blocked", "no_text_layer") or not d["chars"]:
        L.append("  NO READABLE TEXT: the site refused the request or returned a page without text. "
                 "Do not cite this document. Search for another copy or source.")
    if d["outline"]:
        L.append("  outline: " + " | ".join(h.split(": ", 1)[1][:40] for h in d["outline"][:12]))
    if d["passages"] and all(p.get("whole") for p in d["passages"]):
        L += ["  full text (short document):", safety.wrap_untrusted("\n".join(f"[block {p['block']}] {p['quote']}" for p in d["passages"]))]
    elif d["passages"]:
        body = "\n".join(f"[block {p['block']}; {p['locator']}; match {p['cov']:.0%}] {p['quote']}" for p in d["passages"])
        L += ["  best passages:", safety.wrap_untrusted(body)]
    return "\n".join(L)

def find(doc_id: str, query: str, k: int = 5) -> dict:
    doc = store.load_doc(doc_id)
    return {"doc": doc_id, "title": doc.title, "query": query, "passages": rank.passages(doc, query, k=k)}

def find_text(d: dict) -> str:
    if not d["passages"]:
        return f"FIND in {d['doc']}: no passage matches «{d['query']}»"
    body = "\n".join(f"[block {p['block']}; {p['locator']}; match {p['cov']:.0%}] {p['quote']}" for p in d["passages"])
    return f"FIND in {d['doc']} ({d['title'][:70]}) «{d['query']}»\n" + safety.wrap_untrusted(body)

READ_TEXT_BUDGET = 30_000
SHORT_DOCUMENT = 1_500


def text_start(doc) -> int:
    """Where running text begins when a web page opens with a menu or a table of contents."""
    if doc.kind != "html":
        return 0
    lead = next((n for n, b in enumerate(doc.blocks[:80]) if b.kind == "para" and len(b.text) >= 200), 0)
    if lead < 3 or any(len(b.text) >= 100 for b in doc.blocks[:lead]):
        return 0
    while lead and doc.blocks[lead - 1].kind == "heading":
        lead -= 1
    return lead


def read(doc_id: str, start: int | None = None, count: int = 12, page: int = 0, section: str = "",
         start_char: int = 0, budget: int = READ_TEXT_BUDGET) -> dict:
    """start=None begins at the running text; an explicit start is honoured exactly."""
    for name, value, minimum in (("start", 0 if start is None else start, 0), ("count", count, 1),
                                 ("page", page, 0), ("start_char", start_char, 0)):
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    doc = store.load_doc(doc_id)
    skipped = text_start(doc) if start is None and not (page or section or start_char) else 0
    start = skipped if start is None else start
    blocks = []
    remaining = max(1, budget)
    cursor = None
    heading = section.casefold()
    eligible = (b for b in doc.blocks if b.i >= start and
                (b.page == page if page else heading in b.section.casefold()))
    for b in eligible:
        if len(blocks) == count or remaining == 0:
            cursor = (b.i, 0)
            break
        offset = start_char if b.i == start else 0
        if start_char and not blocks and (b.i != start or offset > len(b.text)):
            raise ValueError("start_char must point inside the selected starting block")
        text = b.text[offset:offset + remaining]
        blocks.append({"block": b.i, "kind": b.kind, "locator": b.locator(), "text": text})
        remaining -= len(text)
        if offset + len(text) < len(b.text):
            cursor = (b.i, offset + len(text))
            break

    next_read = None
    if cursor is not None:
        block, char = cursor
        next_read = {"doc": doc_id, "start": block, "count": count}
        if char:
            next_read["start_char"] = char
        if page:
            next_read["page"] = page
        elif section:
            next_read["section"] = section
    return {"doc": doc_id, "title": doc.title, "blocks": blocks, "next_read": next_read, "skipped": skipped}


def read_text(d: dict) -> str:
    body = "\n\n".join(f"[block {b['block']}; {b['kind']}; {b['locator']}]\n{b['text']}" for b in d["blocks"]) or "(no blocks in that range)"
    header = f"READ {d['doc']} ({d['title'][:70]})"
    if d.get("skipped"):
        header += f"\nSkipped {d['skipped']} opening menu or contents blocks; read them with start=0."
    if d["next_read"] is not None:
        header += "\nNext read: " + json.dumps(d["next_read"], ensure_ascii=False)
    else:
        header += "\nEnd of selected range."
    return header + "\n" + safety.wrap_untrusted(body)

def refs(doc_id: str, query: str = "", limit: int = 40) -> dict:
    doc = store.load_doc(doc_id)
    out = []
    qt = set(rank.tokens(query))
    for i, r in enumerate(doc.refs):
        cov = len(qt & set(rank.tokens(r.raw))) / len(qt) if qt else 0
        out.append({"n": i + 1, "title": r.title, "target": r.target(), "raw": r.raw[:240], "match": round(cov, 2)})
    if qt:
        out = sorted([o for o in out if o["match"] > 0], key=lambda o: -o["match"])
    links = [l for l in doc.links if l["url"].startswith("http")]
    return {"doc": doc_id, "references": out[:limit], "total_references": len(doc.refs), "outbound_links": len(links),
            "links": [l for l in links if workflow._offsite(doc, l["url"])][:limit] if not out else []}

def refs_text(d: dict) -> str:
    L = [f"REFS {d['doc']}: {d['total_references']} references, {d['outbound_links']} links"]
    L += [f"{r['n']:3d}. {r['title'] or r['raw'][:110]}\n     {r['target'] or '(no link: search the title)'}" for r in d["references"]]
    L += [f"  link: {l['text'][:60]} -> {l['url']}" for l in d["links"]]
    return "\n".join(L)

def cited_by(doc_id: str, limit: int = 10, *, rid=None, deadline=None) -> dict:
    from . import citations
    return citations.lookup(store.load_doc(doc_id), limit, rid, deadline, search)

def evidence_add(rid: str, claim: int, doc_id: str, block: int, stance: str = "supports", note: str = "") -> dict:
    """An agent can only cite a passage that exists in a document that was actually opened."""
    doc = store.load_doc(doc_id)
    if doc.access in ("blocked", "no_text_layer"):
        raise ValueError("the opened document has no citable text")
    if not 0 <= block < len(doc.blocks):
        raise ValueError(f"{doc_id} has blocks 0..{len(doc.blocks) - 1}")
    if stance not in ("supports", "challenges", "context"):
        raise ValueError("stance must be supports, challenges or context")
    if doc_id not in {d["doc"] for d in store.docs(rid)}:
        store.save_doc(doc, rid, rank.source_type(doc.final_url, doc))
    b = doc.blocks[block]
    c = next((c for c in store.claims(rid) if c["n"] == claim), None)
    if not c:
        raise ValueError(f"run {rid} has no claim {claim}")
    quote = rank.best_quote(b, rank.tokens(c["text"]))
    store.add_evidence(rid, claim, doc_id, block, quote, b.locator(), stance, "agent", 99.0, "support", [], note)
    store.log(rid, "evidence", by="agent", claim=claim, doc=doc_id, block=block, stance=stance)
    return {"ok": True, "claim": claim, "doc": doc_id, "locator": b.locator(), "quote": quote, "stance": stance}

def status(rid: str) -> dict:
    run = store.run(rid)
    return {"run": rid, "question": run["question"], "mode": run["mode"], "status": run["status"], "stop_reason": run["stop_reason"],
            "seconds_spent": round(run["spent"], 1), "budget": run["budget"], "round": run["state"].get("round", 0),
            "claims": [{"n": c["n"], "text": c["text"]} for c in store.claims(rid)], "documents": len(store.docs(rid)),
            "evidence": len(store.evidence(rid)), "queued_queries": len(run["state"].get("queue", [])),
            "unopened_candidates": len(store.hits(rid, opened=0))}


def phone_search(query: str, limit: int = 10, rid: str | None = None) -> dict:
    """One Google-app search on the USB phone. Leads only; the caller opens pages before citing them."""
    from . import android
    found = android.search(query, limit, time.time() + 150)
    if rid:
        store.log(rid, "phone_search", query=query, outcome=found["outcome"], urls=[h["url"] for h in found["hits"]],
                  unresolved=len(found["unresolved"]))
    return found
