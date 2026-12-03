"""Forward citations from bibliography entries or a provider's explicit citation relation."""
from __future__ import annotations

import json
import time
from urllib.parse import quote

from . import config, copies, engines, fetch, rank, store, workflow
from .document import Doc, canonical_url, ids_in


def _same(target: Doc, candidate: Doc) -> bool:
    return (bool({canonical_url(u) for u in (target.url, target.final_url) if u} &
                 {canonical_url(u) for u in (candidate.url, candidate.final_url) if u})
            or target.stable_id() == candidate.stable_id()
            or bool(target.title and copies.words(target.title) == copies.words(candidate.title)))


def reference_match(target: Doc, candidate: Doc) -> dict | None:
    if _same(target, candidate) or (candidate.kind != "pdf" and
            not any(candidate.meta.get(k) for k in ("authors", "doi", "arxiv", "journal"))):
        return None
    doi = target.meta.get("doi", "").casefold()
    arxiv = target.meta.get("arxiv", "").casefold()
    title = copies.words(target.title)
    for i, ref in enumerate(candidate.refs, 1):
        if doi and ref.doi and doi != ref.doi.casefold():
            continue
        if ((doi and doi == ref.doi.casefold()) or (arxiv and arxiv == ref.arxiv.casefold())
                or (len(title.split()) >= 5 and f" {title} " in f" {copies.words(ref.raw)} ")):
            return {"doc": candidate.id, "reference": i, "entry": ref.raw[:300]}
    return None


def _graph(target: Doc, limit: int, deadline: float) -> tuple[list, dict | None]:
    doi, arxiv = ids_in(target.url)
    if target.kind != "pdf":
        doi = doi or target.meta.get("doi")
        arxiv = arxiv or target.meta.get("arxiv")
    if not (doi or arxiv):
        return [], None
    key = "ARXIV:" + arxiv if arxiv else "DOI:" + doi
    url = ("https://api.semanticscholar.org/graph/v1/paper/" + quote(key, safe=":") +
           f"/citations?fields=title,url,externalIds&limit={min(100, limit + 1)}")
    response = fetch.fetch(url, transport="http", deadline=deadline, wayback=False, search_spacing=3)
    state = engines.outcome(response)
    hits = []
    if state == "ok":
        try:
            rows = json.loads(response.body)["data"]
            if not isinstance(rows, list):
                raise ValueError
            for row in rows:
                work = row.get("citingPaper") or {}
                ext = work.get("externalIds") or {}
                paper = Doc(url=work.get("url") or "", title=work.get("title") or "",
                            meta={"doi": ext.get("DOI") or "", "arxiv": ext.get("ArXiv") or ""})
                if work.get("paperId") and paper.url.startswith("https://") and paper.title and not _same(target, paper):
                    hits.append((paper, {"provider": "semantic_scholar_graph", "query_url": url,
                                         "citing_paper_id": work["paperId"]}))
            if not rows:
                state = "explicit-empty"
        except (ValueError, AttributeError, KeyError, TypeError):
            state, hits = "unrecognized-response", []
    return hits, {"engine": "semantic_scholar_graph", "via": response.via, "status": response.status,
                  "outcome": state, "error": response.error or (state if state == "unrecognized-response" else ""),
                  "hits": len(hits), "retry_after_seconds": response.retry_after_seconds}


def lookup(target: Doc, limit: int, rid: str | None, deadline: float | None, search) -> dict:
    limit = max(1, min(100, limit))
    end = deadline if deadline is not None else time.time() + 45
    results, runs, checked, seen = [], [], [], set()

    def add(work: Doc, proof: dict, source: str):
        if work.stable_id() in seen or len(results) >= limit:
            return
        seen.add(work.stable_id())
        result = {"n": len(results) + 1, "title": work.title, "url": work.final_url or work.url,
                  "type_guess": rank.source_type(work.url, work), "engines": [source], "proof": proof,
                  "snippet": (f"Reference {proof['reference']} in {proof['doc']}: {proof['entry']}"
                              if "reference" in proof else f"Citation edge indexed by Semantic Scholar for {target.stable_id()}")}
        results.append(result)
        if rid:
            hit = engines.Hit(work.title, result["url"], result["snippet"], source, result["n"], target.title, "forward")
            store.add_hit(rid, hit, 1.0, src_doc=target.id)
            store.add_edge(rid, target.id, result["url"], "cited_by")

    saved = sorted((config.home() / "docs").glob("d*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in saved[:100]:
        if time.time() >= end or len(results) >= limit:
            break
        try:
            work = store.load_doc(path.stem)
        except (ValueError, KeyError, OSError):
            continue
        if proof := reference_match(target, work):
            add(work, proof, "saved_bibliography")
    if config.load()["discovery"]["metadata_routes"] and len(results) < limit and time.time() < end:
        papers, report = _graph(target, limit, end)
        if report:
            runs.append(report)
        for paper, proof in papers:
            add(paper, proof, "semantic_scholar_graph")
    if target.title and time.time() < end and len(results) < limit:
        general = [n for n in config.load()["discovery"]["general"] if n in engines.registry()][:2]
        if general:
            leads = search(f'"{target.title[:150]}"', general, limit + 5, deadline=min(end, time.time() + 15))
            runs.extend(leads["engines"])
            for lead in leads["results"]:
                if len(checked) >= 5 or time.time() >= end or len(results) >= limit:
                    break
                if _same(target, Doc(url=lead["url"], title=lead["title"])):
                    continue
                work, _, error = workflow.open_url(lead["url"], rid, end, recover=False)
                proof = reference_match(target, work) if work else None
                checked.append({"url": lead["url"], "status": "matched" if proof else error or "reference unconfirmed"})
                if proof:
                    add(work, proof, "opened_bibliography")
    if rid:
        run = store.run(rid)
        run["state"]["last_hits"] = [r["url"] for r in results]
        store.update_run(rid, state=run["state"])
        store.log(rid, "citation_lookup", target=target.id, checked=checked, routes=runs,
                  results=[{"url": r["url"], "proof": r["proof"]} for r in results])
    return {"doc": target.id, "query": "Citing works for " + target.title, "engines": runs, "results": results,
            "coverage_gaps": [r["engine"] for r in runs if r["error"]], "candidates_checked": checked,
            "verification": f"{len(results)} citing works with a matching reference entry or indexed citation edge. "
                            f"Opened {len(checked)} web candidates. Coverage is limited to the sources checked."}
