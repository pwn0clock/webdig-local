"""Benchmark: a first-page baseline against the quick and deep workflows, same time budget each.
Gold sources are withheld from the workflows and read only by the scorer."""
from __future__ import annotations
import json, time
from dataclasses import asdict
from pathlib import Path
from . import config, engines, store, workflow, planner, brief, rank
from .brief import ORIGINAL

DATA = Path(__file__).parent / "bench_data"

def first_page(question: str, budget: float, only: list[str] | None) -> list[dict]:
    deadline = time.time() + min(budget, 35)
    rt = planner.route(question, "quick", only)
    attempts = []
    for e in rt["general"] or rt["specialist"]:
        res = engines.search(e, question, 10, deadline)
        attempts.append(res)
        if res["hits"] or time.time() >= deadline:
            break
    return attempts


def seed(rid: str, question: str, first: list[dict]) -> list:
    for res in first:
        store.log(rid, "query", engine=res["engine"], q=question, intent="shared-first-page", hits=len(res["hits"]),
                  new=len(res["hits"]), tier=res["tier"], via=res["via"], error=res["error"], elapsed=res["elapsed"])
    hits = first[-1]["hits"] if first else []
    for h in hits:
        store.add_hit(rid, h, 1 / (10 + h.rank), 1)
    return hits


def baseline(question: str, budget: float, only: list[str] | None, *, first=None) -> str:
    """Read the results of the captured first page, without follow-up discovery."""
    if first is None:
        first = first_page(question, budget, only)
    rid = store.new_run(question, "baseline", budget)
    store.set_claims(rid, planner.plan(question, "quick")["claims"])
    deadline = time.time() + budget
    for h in seed(rid, question, first):
        if deadline - time.time() < 3:
            continue
        doc, st, _ = workflow.open_url(h.url, rid, deadline, want_fulltext=False)
        store.mark_opened(rid, h.url, 1 if doc else 2)
        if doc:
            workflow.harvest(rid, doc, st, "support", False, False, None)
    store.update_run(rid, status="stopped", stop_reason="baseline: first page read", spent=budget - (deadline - time.time()))
    return rid

def score(rid: str, gold: list[dict]) -> dict:
    b = brief.build(rid)
    docs = {d["doc"]: d for d in store.docs(rid)}
    rows = [r for c in b["claims"] for g in c["groups"] for r in g["rows"]]
    ev_docs = {r["doc"] for r in rows}
    hay = lambda d: f"{d['url']} {d.get('stable', '')} {d['title']}".lower()
    found = [f"{h['url']} {h['title']}".lower() for h in store.hits(rid) if not h["src_doc"]]
    chased = [f"{h['url']} {h['title']}".lower() for h in store.hits(rid) if h["src_doc"]]
    g_out = []
    for g in gold:
        m = lambda texts: any(any(s in t for s in g["match"]) for t in texts)
        matching_rows = [row for row in rows if m([hay(docs[row["doc"]])])]
        full_rows = [row for row in matching_rows if docs[row["doc"]]["access"] in ("fulltext", "archived")]
        g_out.append({"label": g["label"], "role": g["role"], "in_search_results": m(found), "via_citation": m(chased),
                      "read": m([hay(d) for d in docs.values()]), "cited_with_passage": bool(matching_rows),
                      "full_text_cited": bool(full_rows),
                      "locators": [{"url": row["url"], "locator": row["locator"], "access": row["access"],
                                    "excerpt": row["quote"]} for row in matching_rows]})
    ev = [docs[d] for d in ev_docs]
    full = [d for d in ev if d["access"] in ("fulltext", "archived")]
    return {"run": rid, "seconds": b["seconds_spent"], "queries": b["stats"]["queries"], "documents_read": len(docs),
            "fetch_failures": b["stats"]["fetch_failures"], "engine_errors": sum(e["errors"] for e in b["stats"]["engines"].values()),
            "evidence_sources": len(ev), "original_sources_cited": sorted(d["stable"] for d in ev if d["source_type"] in ORIGINAL),
            "independent_groups": sum(c["independent_groups"] for c in b["claims"]),
            "challenging_groups": sum(g["stance"] in ("challenges", "mixed") for c in b["claims"] for g in c["groups"]),
            "full_text_rate": round(len(full) / len(ev), 2) if ev else None, "gold": g_out,
            "gold_cited": sum(g["cited_with_passage"] for g in g_out),
            "gold_full_text_cited": sum(g["full_text_cited"] for g in g_out),
            "gold_total": len(g_out), "stop": b["stop_reason"],
            "opened_sources": [{"url": d["url"], "title": d["title"], "access": d["access"], "via": d["via"]} for d in docs.values()]}

def run(questions: list[dict], gold: dict, paths: list[str], budget: float, only: list[str] | None, say=print, *, plan_model=False) -> dict:
    fetch_cfg = config.load()["fetch"]
    ttl = fetch_cfg["cache_ttl"]
    fetch_cfg["cache_ttl"] = 0
    try:
        return _run(questions, gold, paths, budget, only, say, plan_model)
    finally:
        fetch_cfg["cache_ttl"] = ttl


def _run(questions: list[dict], gold: dict, paths: list[str], budget: float, only: list[str] | None, say, plan_model: bool) -> dict:
    out = {"date": time.strftime("%Y-%m-%d %H:%M"), "budget_seconds": budget, "engines": only or "routed", "questions": []}
    for q in questions:
        say(f"== {q['id']}: {q['question']}")
        first = first_page(q["question"], budget, only)
        first_export = [{**a, "hits": [asdict(h) for h in a["hits"]]} for a in first]
        res = {}
        for p in paths:
            t = time.time()
            if p == "baseline":
                rid = baseline(q["question"], budget, only, first=first)
            else:
                rid = workflow.start(q["question"], p, budget, only_engines=only, use_model=plan_model, plan_only=True)
                seed(rid, q["question"], first)
                workflow.advance(rid, budget=max(0.25, budget - (time.time() - t)))
            res[p] = score(rid, gold.get(q["id"], []))
            res[p]["planner"] = store.run(rid)["state"].get("planner", "first page")
            res[p]["wall_seconds"] = round(time.time() - t, 1)
            say(f"   {p:9s} gold cited {res[p]['gold_cited']}/{res[p]['gold_total']}  originals {len(res[p]['original_sources_cited'])}  "
                f"groups {res[p]['independent_groups']}  challenging {res[p]['challenging_groups']}  docs {res[p]['documents_read']}  "
                f"fail {res[p]['fetch_failures']}  {res[p]['wall_seconds']}s")
        base = set(res.get("baseline", {}).get("original_sources_cited", []))
        for p in paths:
            res[p]["originals_baseline_missed"] = sorted(set(res[p]["original_sources_cited"]) - base) if p != "baseline" else []
        out["questions"].append({"id": q["id"], "question": q["question"], "shared_first_page": first_export, "paths": res})
    return out

def render(out: dict) -> str:
    L = [f"# webdig benchmark · {out['date']} · budget {out['budget_seconds']:.0f}s per path · engines: {out['engines']}", "",
         "| Question | Path | Gold cited | Gold full-text cited | Original sources cited | Missed by baseline | Independent groups | Challenging | Full-text rate | Docs read | Failures | Seconds |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for q in out["questions"]:
        for p, r in q["paths"].items():
            L.append(f"| {q['id']} | {p} | {r['gold_cited']}/{r['gold_total']} | {r['gold_full_text_cited']}/{r['gold_total']} | {len(r['original_sources_cited'])} | {len(r['originals_baseline_missed'])} | "
                     f"{r['independent_groups']} | {r['challenging_groups']} | {r['full_text_rate']} | {r['documents_read']} | "
                     f"{r['fetch_failures']}+{r['engine_errors']} | {r['wall_seconds']} |")
    L.append("")
    for q in out["questions"]:
        L.append(f"## {q['id']}: {q['question']}")
        for p, r in q["paths"].items():
            L.append(f"- **{p}** (run `{r['run']}`, stopped: {r['stop']})")
            for g in r["gold"]:
                L.append(f"  - {g['role']}: {g['label']}: in results {g['in_search_results']}, via citation {g['via_citation']}, read {g['read']}, cited with passage {g['cited_with_passage']}")
            if r["originals_baseline_missed"]:
                L.append("  - original sources the baseline did not cite: " + ", ".join(r["originals_baseline_missed"]))
        L.append("")
    return "\n".join(L)

def main(args) -> None:
    qfile = Path(args.questions) if args.questions else DATA / "questions.json"
    questions = json.loads(qfile.read_text())
    gfile = qfile.with_name("gold.json")
    gold = json.loads(gfile.read_text()) if gfile.exists() else {}
    out = run(questions, gold, args.paths.split(","), args.budget, args.engines.split(",") if args.engines else None,
              plan_model=args.plan_model)
    d = Path(args.out)
    d.mkdir(parents=True, exist_ok=True)
    (d / "results.json").write_text(json.dumps(out, indent=2))
    (d / "results.md").write_text(render(out))
    print(render(out) if not args.json else json.dumps(out, indent=2))
