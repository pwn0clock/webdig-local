"""The research brief: claim-to-source evidence table, grouped by underlying evidence."""
from __future__ import annotations
import re
import time
from . import store, rank
from .document import canonical_url

ORIGINAL = ("primary", "preprint", "dataset", "official")

def _access(doc: dict) -> str:
    flags = doc.get("flags") or "[]"
    if doc["access"] == "abstract_only":
        return "abstract only"
    if doc["access"] == "no_text_layer":
        return "scan, no text"
    base = {"archived": "archived copy", "partial_text": "partial text"}.get(doc["access"], "full text")
    if '"ocr"' in flags:
        base += " (OCR)"
    if doc["source_type"] in ("secondary", "code", "unknown", "archive", "tertiary"):
        return f"secondary source ({base})"
    return base

def verify_passage(doc, evidence: dict) -> dict:
    block = evidence["block"]
    if doc is None or not 0 <= block < len(doc.blocks) or doc.access in ("blocked", "no_text_layer"):
        return {"verified": False, "reason": "readable saved block unavailable"}
    source = doc.blocks[block]
    quote = " ".join(evidence["quote"].removesuffix(" …").split())
    if evidence["locator"] != source.locator() or not quote or quote not in " ".join(source.text.split()):
        return {"verified": False, "reason": "excerpt or locator differs from saved block"}
    return {"verified": True, "final_url": doc.final_url or doc.url, "sha256": doc.meta.get("sha256"),
            "retrieved_at": doc.meta.get("retrieved_at"), "block": block, "page": source.page or None,
            "anchor": source.anchor or None}

OPERATION_ID = re.compile(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b")
BLOCKING_CUES = {
    "may_block": re.compile(r"\b([a-z][a-z-]*) (?:can|could|may|might|will) (?:be )?block(?:ed)?\b", re.I),
    "unimpeded": re.compile(r"\b(?:does|do|will) not (?:block|impede) ([a-z][a-z-]*)\b", re.I),
}


def _blocking_disagreements(claim: int, groups: list[dict], saved: dict) -> list[dict]:
    """Compare explicit blocking language for the same named operation and actor."""
    wording: dict[tuple[str, str], dict[str, dict[int, dict]]] = {}
    for group in groups:
        for row in group["rows"]:
            doc = saved[row["doc"]]
            index = row["provenance"]["block"]
            block = doc.blocks[index]
            prior = doc.blocks[index - 1] if index else None
            label = prior.text.strip() if prior and prior.section == block.section else ""
            # A standalone operation label resolves "this mode" even when the
            # excerpt names another mode only for comparison.
            labeled = block.text.lstrip().lower().startswith("this mode ") and OPERATION_ID.fullmatch(label)
            for sentence in re.split(r"(?<=[.!?])\s+", row["quote"]):
                operations = {label} if labeled else set(OPERATION_ID.findall(sentence))
                for side, cue in BLOCKING_CUES.items():
                    for match in cue.finditer(sentence):
                        for operation in operations:
                            entry = wording.setdefault((operation, match[1].lower()), {"may_block": {}, "unimpeded": {}})
                            entry[side][row["evidence_id"]] = row
    notes = []
    for (operation, actor), sides in sorted(wording.items()):
        for left in sides["may_block"].values():
            for right in sides["unimpeded"].values():
                if canonical_url(left["provenance"]["final_url"]) != canonical_url(right["provenance"]["final_url"]):
                    notes.append({"claim": claim, "operation": operation, "actor": actor,
                                  "may_block": left, "unimpeded": right})
    return notes


NOT_JUDGED = ("None detected by cue words. No model or agent judged whether the on-topic passages agree with the claim: "
              "read them before concluding.")


def stance_label(row: dict, plain: bool = False) -> str:
    """Cue words can spot a dispute; they cannot tell agreement from a passage that merely uses the claim's words."""
    if row["stance_by"] == "heuristic" and row["stance"] == "supports":
        return "ON TOPIC (agreement not judged)" if plain else "on topic *(agreement not judged)*"
    if plain:
        return f"{row['stance'].upper()} ({row['stance_by']})"
    return row["stance"] + ("" if row["stance_by"] == "agent" else f" *({row['stance_by']})*")


def unjudged(b: dict) -> bool:
    return any(r["stance_by"] == "heuristic" and r["stance"] == "supports" for c in b["claims"] for g in c["groups"] for r in g["rows"])


def build(rid: str) -> dict:
    run = store.run(rid)
    docs = {d["doc"]: d for d in store.docs(rid)}
    edges = store.edges(rid)
    ev = store.evidence(rid)
    saved = {}
    rejected = []
    for row in ev:
        doc_id = row["doc"]
        if doc_id not in saved:
            try:
                saved[doc_id] = store.load_doc(doc_id)
            except (KeyError, ValueError, OSError):
                saved[doc_id] = None
        row["provenance"] = verify_passage(saved[doc_id], row)
        if not row["provenance"]["verified"]:
            rejected.append({"evidence_id": row["id"], "document": doc_id, "reason": row["provenance"]["reason"]})
    events = store.events(rid)
    opened_canon = {canonical_url(d["url"]) for d in docs.values()}
    claims_out, disagreements, passage_disagreements, unresolved = [], [], [], []
    gid = 0
    for c in store.claims(rid):
        items = [dict(e) for e in ev if e["claim"] == c["n"] and e["doc"] in docs and e["provenance"]["verified"]]
        doubters = {e["doc"] for e in items if e["stance"] == "challenges"}
        for e in items:      # a paper that disputes a claim usually restates it first; that restatement is not support
            if e["doc"] in doubters and e["stance"] == "supports" and e["stance_by"] == "heuristic":
                e["stance"] = "context"
        groups = []
        for g in rank.group_evidence(items, docs, edges):
            gid += 1
            rows, seen = [], set()
            for e in sorted(g, key=lambda x: (docs[x["doc"]]["source_type"] not in ORIGINAL, -x["score"])):
                if (e["doc"], e["block"]) in seen:
                    continue
                seen.add((e["doc"], e["block"]))
                d = docs[e["doc"]]
                rows.append({"evidence_id": e["id"], "doc": e["doc"], "title": d["title"], "url": d["url"], "id": d["stable"],
                             "source_type": d["source_type"], "access": _access(d), "date": d["date"], "quote": e["quote"],
                             "locator": e["locator"], "stance": e["stance"], "stance_by": e["stance_by"], "found_via": e["intent"],
                             "score": e["score"], "note": e["note"], "retrieved_via": d["via"], "provenance": e["provenance"]})
            originals = [r for r in rows if r["source_type"] in ORIGINAL]
            srcs = {r["doc"] for r in rows}
            origin = None
            if originals:
                origin = sorted(originals, key=lambda r: (r["date"] or "9999", -r["score"]))[0]["doc"]
            leads = sorted({t for e in g for t in e["cites"] if t not in opened_canon})[:4]
            stances = {r["stance"] for r in rows}
            groups.append({"group": f"G{gid}", "sources": len(srcs), "origin": origin, "origin_reached": bool(originals),
                           "unopened_cited_targets": leads, "rows": rows,
                           "stance": "challenges" if stances - {"context"} == {"challenges"} else "supports" if stances - {"context"} == {"supports"} else "mixed" if len(stances - {"context"}) > 1 else "context"})
        sup = [g for g in groups if g["stance"] in ("supports", "mixed")]
        ch = [g for g in groups if g["stance"] in ("challenges", "mixed")]
        if sup and ch:
            disagreements.append({"claim": c["n"], "text": c["text"], "supporting_groups": [g["group"] for g in sup],
                                  "challenging_groups": [g["group"] for g in ch]})
        wording = _blocking_disagreements(c["n"], groups, saved) if run["mode"] == "quick" else []
        passage_disagreements.extend(wording)
        if not groups:
            unresolved.append(f"Claim {c['n']}: no passage in any opened document matched it.")
        else:
            if not any(g["origin_reached"] for g in groups):
                unresolved.append(f"Claim {c['n']}: only secondary sources were read; the original source was not reached.")
            if all(r["access"] == "abstract only" for g in groups for r in g["rows"]):
                unresolved.append(f"Claim {c['n']}: all evidence is abstract-only; no full text was read.")
            if not ch and not wording:
                unresolved.append(f"Claim {c['n']}: no challenging evidence found (stance is "
                                  f"{'model-judged' if any(r['stance_by'] == 'model' for g in groups for r in g['rows']) else 'a cue-word heuristic unless set by an agent'}).")
        claims_out.append({"n": c["n"], "text": c["text"], "groups": groups,
                           "independent_groups": len(groups), "sources": len({r["doc"] for g in groups for r in g["rows"]})})
    fails = [e for e in events if e["kind"] == "fail"]
    qs = [e for e in events if e["kind"] == "query"]
    for f in fails[:8]:
        unresolved.append(f"Could not read {f['url']} ({f['error']}).")
    if rejected:
        unresolved.append(f"{len(rejected)} saved citation(s) failed the passage check and were omitted.")
    eng: dict[str, dict] = {}
    for q in qs:
        s = eng.setdefault(q["engine"], {"queries": 0, "hits": 0, "errors": 0})
        s["queries"] += 1
        s["hits"] += q["hits"]
        s["errors"] += bool(q["error"])
    incomplete = [name for name, counts in eng.items() if counts["errors"]]
    if incomplete:
        unresolved.append("Search coverage is incomplete for " + ", ".join(incomplete) + ". Failed queries leave an evidence gap.")
    flagged = [d for d in docs.values() if d["flags"] not in ("[]", "", None)]
    return {"run": rid, "question": run["question"], "mode": run["mode"], "status": run["status"],
            "stop_reason": run["stop_reason"], "seconds_spent": round(run["spent"], 1), "budget_seconds": run["budget"],
            "planner": run["state"].get("planner", ""), "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "claims": claims_out, "disagreements": disagreements,
            "passage_disagreements": passage_disagreements, "unresolved": unresolved, "rejected_citations": rejected,
            "stats": {"queries": len(qs), "engines": eng, "documents_opened": len(docs), "fetch_failures": len(fails),
                      "full_text_upgrades": sum(e["kind"] == "fulltext" for e in events),
                      "rounds": sum(e["kind"] == "round" for e in events),
                      "candidates_unopened": len(store.hits(rid, opened=0))},
            "flagged_documents": [{"doc": d["doc"], "url": d["url"], "flags": d["flags"]} for d in flagged],
            "queries": [{"engine": q["engine"], "q": q["q"], "intent": q["intent"], "hits": q["hits"], "error": q["error"]} for q in qs]}

def _cell(s: str, n: int = 400) -> str:
    s = " ".join(str(s or "").split()).replace("|", "\\|")
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " …"

def render_md(b: dict) -> str:
    L = [f"# Research brief: {b['question']}", "",
         f"Run `{b['run']}` · {b['mode']} mode · {b['seconds_spent']}s of {b['budget_seconds']:.0f}s budget · stopped: {b['stop_reason'] or b['status']}",
         f"{b['stats']['queries']} queries · {b['stats']['documents_opened']} documents read · "
         f"{b['stats']['full_text_upgrades']} landing pages upgraded to full text · {b['stats']['fetch_failures']} fetch failures · planner: {b['planner']}",
         "", "Each excerpt and locator was checked against its saved document. Source types and stances are assessments. "
         "“On topic” means a passage matched the claim's wording; nobody checked that it agrees. OCR passages can contain transcription errors.", ""]
    for c in b["claims"]:
        L += [f"## Claim {c['n']}: {c['text']}", "",
              f"{c['sources']} source(s) in {c['independent_groups']} group(s) of independent underlying evidence.", ""]
        if not c["groups"]:
            L += ["No evidence found.", ""]
            continue
        L += ["| Group | Stance | Source | Type · access | Passage | Where |", "|---|---|---|---|---|---|"]
        for g in c["groups"]:
            for i, r in enumerate(g["rows"]):
                tag = g["group"] + (" origin" if r["doc"] == g["origin"] and g["sources"] > 1 else "")
                ident = r["id"] if r["id"].startswith(("doi:", "arxiv:")) else ""
                src = f"[{_cell(r['title'] or r['url'], 80)}]({r['url']})" + (f" `{ident}`" if ident else "") + (f" ({r['date'][:10]})" if r["date"] else "")
                stance = stance_label(r)
                note = f" (note: {r['note']})" if r["note"] else ""
                L.append(f"| {tag} | {stance} | {src} | {r['source_type']} · {r['access']} | “{_cell(r['quote'])}”{note} | {_cell(r['locator'], 90)} |")
        L.append("")
        for g in c["groups"]:
            if g["sources"] > 1:
                L.append(f"- **{g['group']}**: {g['sources']} sources repeat the same underlying evidence" +
                         (f"; origin read: `{g['origin']}`." if g["origin_reached"] else "; origin not reached."))
            if not g["origin_reached"] and g["unopened_cited_targets"]:
                L.append(f"- **{g['group']}** cites sources not yet read: " + ", ".join(g["unopened_cited_targets"]))
        L.append("")
    L += ["## Disagreements", ""]
    L += [f"- Claim {d['claim']}: supported by {', '.join(d['supporting_groups'])}; challenged by {', '.join(d['challenging_groups'])}." for d in b["disagreements"]]
    for note in b.get("passage_disagreements", []):
        L.append(f"- Possible discrepancy for `{note['operation']}` and {note['actor']}. "
                 "The passages use opposing wording about blocking. Check their conditions before drawing a conclusion.")
        for side in ("may_block", "unimpeded"):
            row = note[side]
            L.append(f"  - “{_cell(row['quote'])}” [{_cell(row['title'] or row['url'], 80)}]({row['url']}) · {row['locator']}")
    if not b["disagreements"] and not b.get("passage_disagreements"):
        L.append(NOT_JUDGED if unjudged(b) else "None detected.")
    L += ["", "## Unresolved", ""] + ([f"- {u}" for u in b["unresolved"]] or ["Nothing flagged."])
    if b["flagged_documents"]:
        L += ["", "## Documents with instruction-like or hidden text (treated as data)", ""] + [f"- {d['url']} {d['flags']}" for d in b["flagged_documents"]]
    L += ["", "## Search log", "", "| Engine | Queries | Hits | Errors |", "|---|---|---|---|"]
    L += [f"| {e} | {s['queries']} | {s['hits']} | {s['errors']} |" for e, s in b["stats"]["engines"].items()]
    L += ["", f"Full log: `webdig log {b['run']}` · resume: `webdig resume {b['run']} --budget 600`", ""]
    return "\n".join(L)

def render_text(b: dict) -> str:
    L = [f"RESEARCH BRIEF  run {b['run']}  ({b['mode']}, {b['seconds_spent']}s, stopped: {b['stop_reason'] or b['status']})",
         f"QUESTION: {b['question']}", ""]
    for c in b["claims"]:
        L.append(f"CLAIM {c['n']}: {c['text']}  [{c['sources']} sources, {c['independent_groups']} independent groups]")
        for g in c["groups"]:
            for r in g["rows"]:
                L += [f"  [{g['group']}] {stance_label(r, plain=True)} · {r['source_type']} · {r['access']}",
                      f"      {r['title'][:100]}", f"      {r['id'] if r['id'].startswith(('doi:', 'arxiv:')) else r['url']}",
                      f"      at {r['locator']}: \"{' '.join(r['quote'].split())[:380]}\""]
        L.append("")
    L.append("DISAGREEMENTS:")
    L += [f"  claim {d['claim']}: {','.join(d['supporting_groups'])} vs {','.join(d['challenging_groups'])}" for d in b["disagreements"]]
    for note in b.get("passage_disagreements", []):
        L.append(f"  Possible discrepancy for {note['operation']} and {note['actor']}. Check the conditions for both passages.")
        for side in ("may_block", "unimpeded"):
            row = note[side]
            L.append(f"    {row['url']} · {row['locator']} · {row['quote']}")
    if not b["disagreements"] and not b.get("passage_disagreements"):
        L.append("  " + (NOT_JUDGED if unjudged(b) else "none detected"))
    L.append("UNRESOLVED:")
    L += [f"  - {u}" for u in b["unresolved"]] or ["  - nothing flagged"]
    return "\n".join(L)
