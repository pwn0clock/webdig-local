"""Quick scan and deep investigation. Deterministic and model-free by default; every step is logged
to the store so a run can be stopped and resumed."""
from __future__ import annotations
import hashlib, re, time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
from . import config, copies, engines, fetch as F, store, rank, planner, extract_html, extract_pdf, llm, x_posts
from .document import Doc, canonical_url
from .engines import Hit

MIN_COV = 0.4          # minimum share of a claim's key terms in a candidate passage
QUICK_SCOPE_FILLER = set(rank.tokens(" ".join(sorted(planner.QUERY_FILLER)) +
    " behavior behaviour affect effect impact under-documented undocumented under-researched"))
SKIP_HOSTS = re.compile(r"(youtube\.com|youtu\.be|facebook\.com|instagram\.com|tiktok\.com|x\.com|twitter\.com|pinterest\.|linkedin\.com"
                        r"|amazon\.|play\.google\.com|apps\.apple\.com|citation-needed\.springer\.com/"
                        r"|scholar\.google\.[^/]+/scholar_lookup|/action/downloadCitation)", re.I)

def rewrite(url: str) -> str:
    """Point at the document itself rather than a viewer page."""
    legacy = re.fullmatch(r"https://([a-z0-9.-]+):80(/[^?#]+\.pdf(?:[?#].*)?)", url, re.I)
    if legacy:
        return f"http://{legacy[1]}{legacy[2]}"
    m = re.match(r"https?://github\.com/([^/]+/[^/]+)/blob/(.+)$", url)
    if m and re.search(r"\.(pdf|txt|md|html?|csv|tsv|json)$", m.group(2), re.I):
        return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}"
    return url

def parse_any(r: F.Fetched, deadline=None) -> Doc:
    if r.is_pdf:
        doc = extract_pdf.extract(r.body, r.url, deadline=deadline)
    elif "html" in r.content_type or b"<html" in r.body[:2000].lower() or b"<!doctype html" in r.body[:200].lower():
        doc = extract_html.extract(r.text(), r.final_url or r.url)
        doc.url = r.url
    else:                                            # plain text, markdown, csv
        from .document import Block
        doc = Doc(url=r.url, kind="text", title=r.url.rsplit("/", 1)[-1])
        sec = ""
        for para in re.split(r"\n\s*\n", r.text()):
            para = para.strip()
            if not para:
                continue
            h = re.match(r"^#{1,6}\s+(.+)$", para)
            if h:
                sec = h.group(1)[:100]
            doc.blocks.append(Block(i=len(doc.blocks), kind="heading" if h else "para", text=para[:3000], section=sec))
        for i, b in enumerate(doc.blocks):
            for m in re.finditer(r"https?://[^\s<>\")\]]+", b.text):
                doc.links.append({"text": "", "url": m.group(0).rstrip(".,;"), "block": i})
    doc.final_url, doc.via = r.final_url or r.url, r.original_transport or r.via
    doc.notes += r.notes
    doc.meta.setdefault("sha256", hashlib.sha256(r.body).hexdigest())
    doc.meta.setdefault("retrieved_at", r.retrieved_at or datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if doc.via == "wayback":
        doc.access = "archived" if doc.access == "fulltext" else doc.access
    return doc

def publication_download(doc: Doc) -> str:
    """Identify a title-matched publisher download on a short resource landing page."""
    if doc.kind != "html" or doc.chars() > 3500:
        return ""
    title = set(rank.tokens(re.split(r"\s+[|–—]\s+", doc.title, maxsplit=1)[0]))
    if len(title) < 3:
        return ""
    for link in doc.links:
        if not re.fullmatch(r"(?:download|view|read)(?: (?:now|pdf|guide|report|document|publication))?", link["text"].strip(), re.I):
            continue
        url = urlsplit(link["url"])
        path = set(rank.tokens(re.sub(r"[-_/]", " ", url.path)))
        if url.hostname == urlsplit(doc.final_url).hostname and len(title & path) / len(title) >= 0.7:
            return link["url"]
    return ""


def fulltext_candidates(doc: Doc) -> list[str]:
    download = publication_download(doc)
    out = [download] if download else []
    if doc.meta.get("pdf_url"):
        out.append(F.absolutize(doc.final_url, doc.meta["pdf_url"]))
    if doc.meta.get("arxiv") and "arxiv.org/pdf" not in doc.final_url:
        out.append(f"https://arxiv.org/pdf/{doc.meta['arxiv']}")
    for l in doc.links:
        if re.match(r"^\s*(download |view |full[- ]text )?(pdf|full text|full article)( \(.*\))?\s*$", l["text"], re.I) or \
                (l["url"].lower().split("?")[0].endswith(".pdf") and urlsplit(l["url"]).netloc == urlsplit(doc.final_url).netloc
                 and doc.access == "abstract_only"):
            out.append(l["url"])
    seen, uniq = set(), []
    for u in out:
        if canonical_url(u) not in seen and canonical_url(u) != canonical_url(doc.final_url):
            seen.add(canonical_url(u))
            uniq.append(u)
    return uniq[:3]

def _save_fulltext(landing: Doc, child: Doc, rid: str | None, *, method: str, identity: str) -> tuple[Doc, str, str]:
    for key in ("doi", "arxiv", "date", "authors", "journal", "article_type"):
        if landing.meta.get(key) and not child.meta.get(key):
            child.meta[key] = landing.meta[key]
    if landing.title and child.kind == "pdf":
        child.title = landing.title
    child.notes.append(f"full text reached from {landing.url} via {method}")
    source_type = rank.source_type(landing.final_url or landing.url, child)
    if source_type not in ("primary", "preprint", "official", "dataset"):
        source_type = rank.source_type(child.final_url, child)
    store.save_doc(child, rid, source_type, parent=landing.id)
    if rid:
        store.add_edge(rid, landing.id, child.url, "fulltext")
        store.log(rid, "fulltext", landing=landing.url, url=child.url, doc=child.id, method=method, identity=identity,
                  chars=child.chars(), pages=child.meta.get("pages"))
    return child, source_type, ""


def _indexed_copy(landing: Doc, urls: tuple[str, ...], rid: str | None, deadline: float | None,
                  tried: set[str]) -> tuple[Doc, str, str] | None:
    end = min(deadline if deadline is not None else float("inf"), time.time() + 20)
    for url in urls:
        url = rewrite(url)
        key = canonical_url(url)
        if key in tried or SKIP_HOSTS.search(url) or end - time.time() < 2:
            continue
        tried.add(key)
        attempt_deadline = min(end, time.time() + 7)
        response = F.fetch(url, deadline=attempt_deadline, wayback=False)
        identity, candidate = "", None
        if response.ok:
            candidate = parse_any(response, attempt_deadline)
            identity = copies.indexed_copy_identity(landing, candidate)
            if not identity and candidate.kind == "html":
                linked_urls = [target for target in fulltext_candidates(candidate) if canonical_url(target) not in tried]
                for linked in linked_urls[:1]:
                    tried.add(canonical_url(linked))
                    pdf = F.fetch(rewrite(linked), deadline=attempt_deadline, wayback=False)
                    if pdf.ok:
                        candidate = parse_any(pdf, attempt_deadline)
                        identity = copies.indexed_copy_identity(landing, candidate)
        if rid:
            outcome = "verified" if identity else "identity-or-body-unconfirmed" if response.ok else (response.error or f"http-{response.status}")
            store.log(rid, "indexed_copy", landing=landing.url, url=url, outcome=outcome,
                      final_url=candidate.final_url if candidate else response.final_url)
        if identity:
            candidate.meta["open_access_copy"] = {"original_url": landing.url, "identity": identity}
            return _save_fulltext(landing, candidate, rid, method="indexed open-access location", identity=identity)
    return None


def _public_copy(landing: Doc, rid: str | None, deadline: float | None, tried: set[str], *, publication_pdf=False) -> tuple[Doc, str, str] | None:
    terms = copies.search_terms(landing)
    if publication_pdf and landing.title:
        # A resource page date can describe a revision or a posting. Search the
        # observed publication title first, then try the bibliographic variants.
        terms = list(dict.fromkeys([landing.title + " PDF", *terms]))
    if not terms:
        return None
    end = min(deadline, time.time() + 24) if deadline else time.time() + 24
    attempted = 0
    cfg = config.load()["discovery"]
    providers = list(cfg["copy_engines"])
    if publication_pdf and cfg.get("searxng_url") and "searxng" not in cfg["disabled"]:
        providers.insert(0, "searxng")
    for engine in dict.fromkeys(providers):
        if engine not in engines.registry():
            continue
        for query in terms:
            if end - time.time() < 2 or attempted >= 4:
                return None
            found = engines.search(engine, query, 10, end)
            if rid:
                store.log(rid, "query", q=query, intent="copy", new=0, **engines.diagnostics(found))
            scored = []
            for hit in found["hits"]:
                score = copies.lead_score(landing, hit.title, hit.url, hit.snippet)
                if publication_pdf and copies.words(landing.title) in copies.words(hit.title):
                    score += 3
                scored.append((score, hit))
            ordered = sorted(scored, key=lambda entry: entry[0], reverse=True)
            for score, hit in ordered:
                target = rewrite(hit.url)
                key = canonical_url(target)
                if not score or key in tried or SKIP_HOSTS.search(target) or end - time.time() < 2 or attempted >= 4:
                    continue
                tried.add(key)
                attempted += 1
                response = F.fetch(target, deadline=end, wayback=False)
                if not response.ok:
                    continue
                candidate = parse_any(response, end)
                if (candidate.access == "abstract_only" or publication_download(candidate)) and copies.lead_score(landing, candidate.title, candidate.final_url) > 0:
                    for pdf in fulltext_candidates(candidate)[:1]:
                        linked = F.fetch(rewrite(pdf), deadline=end, wayback=False)
                        if linked.ok:
                            candidate = parse_any(linked, end)
                if publication_pdf and candidate.kind != "pdf":
                    continue
                if identity := copies.same_work(landing, candidate):
                    return _save_fulltext(landing, candidate, rid, method=engine, identity=identity)
                if rid:
                    store.log(rid, "copy_rejected", url=target, landing=landing.url, reason="work identity or full text unconfirmed")
    return None


def open_url(url: str, rid: str | None = None, deadline: float | None = None, want_fulltext: bool = True,
             *, transport="auto", recover: bool = False, title_hint: str = "",
             copy_urls: tuple[str, ...] = ()) -> tuple[Doc | None, str, str]:
    """Fetch + extract one document. Returns (doc, source_type, error). Upgrades landing pages to full text."""
    url = rewrite(url)
    t0 = time.time()
    if config.load()["x"]["read_posts"] and (post := x_posts.post_id(url)):
        doc, error = x_posts.read(post, deadline)          # X pages need a login; the public embed endpoint does not
        if not doc:
            if rid:
                store.log(rid, "fail", url=url, error=error, transport="x-embed")
            return None, "", error
        st = rank.source_type(doc.final_url, doc)
        store.save_doc(doc, rid, st)
        if rid:
            store.log(rid, "open", url=url, doc=doc.id, title=doc.title[:120], type=st, access=doc.access, via=doc.via,
                      cache_hit=False, format=doc.kind, chars=doc.chars(), flags=doc.flags, elapsed=round(time.time() - t0, 2))
        return doc, st, ""
    indexed = want_fulltext and recover and bool(copy_urls)
    # Reserve time for public alternatives when a DOI resolver or publisher is slow or blocked.
    if indexed and transport == "auto":
        primary_deadline = min(deadline if deadline is not None else float("inf"), t0 + 3)
        r = F.fetch(url, deadline=primary_deadline, transport="http", wayback=False)
    else:
        r = F.fetch(url, deadline=deadline, transport=transport)
    if not r.ok:
        if rid:
            store.log(rid, "fail", url=url, error=r.error or f"http-{r.status}", notes=r.notes, elapsed=r.elapsed,
                      transport=r.via, status=r.status, final_url=r.final_url, retry_after_seconds=r.retry_after_seconds)
        doi = copies.doi_from_url(url)
        if want_fulltext and recover and (doi or (indexed and title_hint)):
            missing = Doc(url=url, final_url=url, title=title_hint, meta={"doi": doi})
            tried = {canonical_url(url), canonical_url(r.final_url or url)}
            result = _indexed_copy(missing, copy_urls, rid, deadline, tried) if indexed else None
            if not result:
                result = _public_copy(missing, rid, deadline, tried)
            if result:
                return result
        return None, "", r.error or f"http-{r.status}"
    doc = parse_any(r, deadline)
    if doc.kind == "html" and (urlsplit(doc.final_url).hostname or "").removeprefix("www.") == "openalex.org" and doc.access == "fulltext":
        doc.access = "abstract_only"
        doc.notes.append("OpenAlex record contains metadata rather than the publication body")
    download = publication_download(doc) if want_fulltext else ""
    if download:
        doc.access = "abstract_only"
        doc.notes.append("resource description with a separate publisher download")
    st = rank.source_type(doc.final_url, doc)
    store.save_doc(doc, rid, st)
    if rid:
        store.log(rid, "open", url=url, doc=doc.id, title=doc.title[:120], type=st, access=doc.access, via=doc.via,
                  cache_hit=r.via == "cache", format=doc.kind, chars=doc.chars(), flags=doc.flags, elapsed=round(time.time() - t0, 2))
    tried = {canonical_url(doc.url), canonical_url(doc.final_url)}
    if indexed and doc.access not in ("fulltext", "archived"):
        expected = Doc(url=url, title=title_hint or doc.title,
                       meta=doc.meta | {"doi": copies.doi_from_url(url) or doc.meta.get("doi", "")})
        if result := _indexed_copy(expected, copy_urls, rid, deadline, tried):
            return result
    if want_fulltext and doc.kind == "html" and (doc.access == "abstract_only" or doc.meta.get("pdf_url") or doc.meta.get("arxiv")):
        publisher_denied = False
        for cand in fulltext_candidates(doc):
            if canonical_url(cand) in tried:
                continue
            if deadline and deadline - time.time() < 3:
                break
            tried.add(canonical_url(cand))
            target = rewrite(cand)
            r2 = F.fetch(target, deadline=deadline)
            if (cand == download and r2.error == "timeout" and not r2.status
                    and not r2.retry_after_seconds and r2.via == "http"
                    and (deadline is None or deadline - time.time() >= config.load()["fetch"]["timeout"])):
                if rid:
                    store.log(rid, "retry", url=cand, reason="publisher download timed out before headers",
                              elapsed=r2.elapsed, notes=r2.notes)
                # Retry the identical idempotent request once, under the existing deadline and host scheduler.
                r2 = F.fetch(target, deadline=deadline)
            access_notice = (cand == download and r2.ok and not r2.is_pdf
                             and r2.final_url != target and "html" in r2.content_type
                             and re.search(r"/(?:no-access|access-denied|permission-denied)(?:/|$)",
                                           urlsplit(r2.final_url).path, re.I))
            if not r2.ok or access_notice:
                reason = "publisher-access-notice" if access_notice else (r2.error or str(r2.status))
                if rid:
                    store.log(rid, "fail", url=cand, error="full text: " + reason, elapsed=r2.elapsed,
                              final_url=r2.final_url, status=r2.status, transport=r2.via, notes=r2.notes)
                if cand == download and (access_notice or r2.blocked or r2.status in (401, 403, 429)
                                         or r2.error in ("access-blocked", "robots-disallowed", "rate-limited")):
                    publisher_denied = True
                    doc.notes.append("publisher download unavailable: " + reason)
                    break
                continue
            child = parse_any(r2, deadline)
            identity = copies.same_work(doc, child)
            conflict = doc.meta.get("doi") and child.meta.get("doi") and child.stable_id() != doc.stable_id()
            if download and cand == download:
                # Navigation, consent forms and secondary landing pages are not the work.
                expected = Doc(url=doc.url, title=re.split(r"\s+[|–—]\s+", doc.title, maxsplit=1)[0], meta=doc.meta)
                identity = copies.same_work(expected, child)
                if not identity or child.kind != "pdf":
                    continue
            if identity or (not conflict and child.access in ("fulltext", "archived") and child.chars() > max(600, 1.5 * doc.chars())):
                return _save_fulltext(doc, child, rid, method="linked document", identity=identity or "landing-page link")
        if doc.access == "abstract_only":
            scholarly = doc.meta.get("doi") or doc.meta.get("arxiv") or doc.meta.get("journal")
            if download and recover and not publisher_denied:
                expected = Doc.from_json(doc.to_json())
                expected.title = re.split(r"\s+[|–—]\s+", doc.title, maxsplit=1)[0]
                if result := _public_copy(expected, rid, deadline, tried, publication_pdf=True):
                    return result
            if recover and scholarly and (result := _public_copy(doc, rid, deadline, tried)):
                return result
            doc.notes.append("full text not reached; evidence from this source is abstract-only")
            store.save_doc(doc, rid, st)
    return doc, st, ""

def _offsite(doc: Doc, url: str) -> bool:
    a, b = urlsplit(doc.final_url).netloc.removeprefix("www."), urlsplit(url).netloc.removeprefix("www.")
    return a != b or url.lower().split("?")[0].endswith(".pdf") or "/blob/" in url

def harvest(rid: str, doc: Doc, st: str, intent: str, deep: bool, use_model: bool, model: dict | None, *, deadline=None, focus="", quick_scan: bool = False) -> int:
    """Record evidence passages for each claim and queue the citations around them. Returns new evidence sources."""
    if doc.access in ("blocked", "no_text_layer"):
        return 0
    prior = {e["doc"] for e in store.evidence(rid)}
    stable_seen = {d["stable"] for d in store.docs(rid) if d["doc"] in prior}
    added = 0
    chased = 0
    for c in store.claims(rid):
        query = focus or " ".join(c["terms"]) or c["text"]
        ps = rank.passages(doc, query, k=4, min_cov=0.3 if focus else MIN_COV)
        anc = set(rank.tokens(" ".join(c["anchors"])))
        # Quick mode matches the user's question directly. Long question words can
        # express what the user wants to learn without naming the subject.
        distinctive = set() if quick_scan else {term for term in rank.tokens(query) if len(term) >= 12}
        scope = set(rank.tokens(query)) - anc - QUICK_SCOPE_FILLER if quick_scan else set()
        min_scope = min(2, len(scope))
        quotes: set[str] = set()
        recorded = 0
        for p in ps:
            b = doc.blocks[p["block"]]
            local_terms = set(rank.tokens(f"{doc.title} {b.section} {b.text}"))
            if anc and not anc & local_terms:
                continue                                         # passage is not about the subject of the question
            if p["quote"] in quotes:
                continue
            quotes.add(p["quote"])
            here = canonical_url(doc.final_url)
            near = [l for l in doc.links if not SKIP_HOSTS.search(l["url"]) and canonical_url(l["url"]) != here and
                    ((abs(l["block"] - p["block"]) <= 1 and _offsite(doc, l["url"])) or
                     (l["block"] == p["block"] and b.kind in ("para", "list") and len(l["text"]) > 3))]   # in-text citation, same site
            cites = sorted({canonical_url(l["url"]) for l in near})[:8]
            for l in near[:4]:                                   # backward: follow the citation next to the passage
                if chased < 6:
                    h = Hit(l["text"] or l["url"], l["url"], f"cited by {doc.title[:80]}", "citation", 1, "", "backward")
                    store.add_hit(rid, h, 2.0 + rank.url_prior(l["url"]), c["n"], doc.id)
                    store.add_edge(rid, doc.id, l["url"])
                    chased += 1
            if st == "tertiary":
                continue                                         # encyclopedias and forums are leads, never evidence
            if distinctive and not distinctive & local_terms and not focus:
                continue
            if recorded >= 2:
                continue
            # A subject name or neighboring text can help retrieve a block, but
            # the displayed excerpt must contain enough of what was asked about.
            if scope and len(scope.intersection(rank.tokens(p["quote"]))) < min_scope:
                store.log(rid, "dropped", doc=doc.id, block=p["block"], reason="excerpt lacks question-specific terms")
                continue
            stance, by = rank.stance_cue(p["quote"], intent), "heuristic"
            if use_model and (deadline is None or time.time() + 2 < deadline):
                ms = planner.model_stance(c["text"], p["quote"], model, timeout=None if deadline is None else deadline - time.time())
                if ms == "irrelevant":
                    store.log(rid, "dropped", doc=doc.id, block=p["block"], reason="model judged irrelevant")
                    continue
                if ms:
                    stance, by = ms, "model"
            note = "passage contains instruction-like text; treated as data" if p["flags"] else ""
            if store.add_evidence(rid, c["n"], doc.id, p["block"], p["quote"], p["locator"], stance, by, p["score"], intent, cites, note):
                recorded += 1
                if doc.id not in prior and doc.stable_id() not in stable_seen:
                    added += 1
                    prior.add(doc.id)
        if deep and st in ("secondary", "tertiary", "code", "unknown", "archive"):
            terms = set(rank.tokens(" ".join(c["terms"]) or c["text"]))
            pdfs = []
            for link in doc.links:
                if not urlsplit(link["url"]).path.lower().endswith(".pdf") or not 0 <= link["block"] < len(doc.blocks):
                    continue
                context = doc.blocks[link["block"]].text
                overlap = len(terms & set(rank.tokens(context + " " + link["text"])))
                if overlap >= 2:
                    pdfs.append((overlap, link, context))
            for overlap, link, context in sorted(pdfs, key=lambda item: -item[0])[:min(3, 8 - chased)]:
                target = rewrite(link["url"])
                h = Hit(context[:140], target, f"PDF cited by {doc.title[:80]}", "citation", 1, "", "backward")
                store.add_hit(rid, h, 2.4 + overlap * 0.15, c["n"], doc.id)
                store.add_edge(rid, doc.id, target)
                chased += 1
            for ref in doc.refs:
                if chased >= 8:
                    break
                cov = len(terms & set(rank.tokens(ref.raw))) / max(1, len(terms))
                if cov >= 0.4 and ref.target():
                    h = Hit(ref.title or ref.raw[:120], ref.target(), f"reference in {doc.title[:80]}", "citation", 1, "", "backward")
                    store.add_hit(rid, h, 2.0 + cov, c["n"], doc.id)
                    store.add_edge(rid, doc.id, ref.target())
                    chased += 1
    if chased:
        store.log(rid, "chase", direction="backward", src=doc.id, queued=chased)
    return added

def wiki_terms(question: str, langs: list[str], deadline: float) -> list[dict]:
    """Model-free terminology: aliases and other-language titles from the matching Wikipedia article."""
    out: list[dict] = []
    res = engines.search("wikipedia", " ".join(rank.key_terms(question, 5)), 3, deadline)
    if not res["hits"]:
        return out
    r = F.fetch(res["hits"][0].url, deadline=deadline)
    if not r.ok:
        return out
    soup = BeautifulSoup(r.text(), "lxml")
    for a in soup.select("a.interlanguage-link-target"):
        lang = a.get("lang") or a.get("hreflang") or ""
        title = (a.get("title") or "").split(" – ")[0].split(" — ")[0].strip()
        if lang in langs and title:
            out.append({"q": title, "intent": "support", "claim": 1, "lang": lang})
    p = soup.select_one("div.mw-parser-output > p:not(.mw-empty-elt)")
    if p:
        for b in p.find_all("b")[1:3]:
            t = b.get_text(" ").strip()
            if 3 < len(t) < 60:
                out.append({"q": t, "intent": "support", "claim": 1})
    return out

def start(question: str, mode: str = "quick", budget: float | None = None, alt: list[str] | None = None,
          langs: list[str] | None = None, claims: list[str] | None = None, only_engines: list[str] | None = None,
          use_model: bool = False, model: dict | None = None, queries: list[str] | None = None, *, plan_only: bool = False) -> str:
    cfg = config.load()
    budget = budget or cfg["budget"][f"{mode}_seconds"]
    rid = store.new_run(question, mode, budget)
    plan = planner.plan(question, mode, alt, langs, queries, use_model, model, claims)
    store.set_claims(rid, plan["claims"])
    rt = planner.route(question, mode, only_engines)
    state = {"queue": plan["queries"], "round": 0, "low": 0, "route": rt, "fail": {}, "fwd": [], "use_model": use_model and not plan_only,
             "model": model or {}, "langs": langs or cfg["languages"], "wiki_done": False, "planner": plan["planner"], "only": bool(only_engines)}
    store.update_run(rid, state=state)
    store.log(rid, "plan", planner=plan["planner"], claims=[c["text"] for c in plan["claims"]], queries=len(plan["queries"]),
              topics=rt["topics"], general=rt["general"], specialist=rt["specialist"])
    return rid

def _engines_for(state: dict, q: dict, rnd: int, idx: int) -> list[str]:
    cfg = config.load()["discovery"]
    alive = lambda e: state["fail"].get(e, 0) < 2
    gen = [e for e in state["route"]["general"] if alive(e)][: cfg["general_per_round"]]
    spec = [e for e in state["route"]["specialist"] if alive(e)]
    if q.get("lang") or not spec:
        return gen
    k = (rnd * 2 + idx) % len(spec)
    pick = [spec[k]] + ([spec[(k + 1) % len(spec)]] if len(spec) > 1 else [])
    if q["intent"] == "forward" and not state.get("only"):
        reg = engines.registry()
        pick = [e for e in ("google_scholar", "semantic_scholar") if e in reg and alive(e)][:1] or pick[:1]
    return pick + gen

def advance(rid: str, budget: float | None = None, progress=None) -> str:
    """Run (or resume) the loop until the budget is spent or new evidence dries up."""
    cfg = config.load()["budget"]
    run = store.run(rid)
    state, mode = run["state"], run["mode"]
    deep = mode == "deep"
    if budget:
        run["budget"] = run["spent"] + budget
    t0 = time.time()
    deadline = t0 + max(0.0, run["budget"] - run["spent"])
    left = lambda: deadline - time.time()
    say = progress or (lambda s: None)
    store.update_run(rid, status="running", budget=run["budget"], stop_reason="")
    claims = {c["n"]: c for c in store.claims(rid)}
    stop = ""
    try:
        while not stop:
            if left() < 3:
                stop = "time budget exhausted"
                break
            if state["round"] >= (1 if not deep else cfg["max_rounds"]):
                stop = "quick scan complete" if not deep else "maximum rounds reached"
                break
            rnd = state["round"]
            if deep and state["langs"] and not state["wiki_done"] and not state["use_model"]:
                extra = wiki_terms(run["question"], state["langs"], deadline)
                state["queue"] = extra + state["queue"]
                state["wiki_done"] = True
                store.log(rid, "terminology", source="wikipedia interlanguage links", added=[x["q"] for x in extra])
            # ---- 1. search
            search_errors = 0
            per_round = 3 if not deep else 4
            batch, rest = [], []
            want_counter = deep
            for q in state["queue"]:
                if len(batch) < per_round - (1 if want_counter and not any(b["intent"] == "counter" for b in batch) else 0) \
                        or (want_counter and q["intent"] == "counter" and not any(b["intent"] == "counter" for b in batch) and len(batch) < per_round):
                    batch.append(q)
                else:
                    rest.append(q)
            state["queue"] = rest
            for i, q in enumerate(batch):
                for e in _engines_for(state, q, rnd, i):
                    if left() < 3:
                        break
                    key = f"{e}|{engines.shape_query(engines.registry()[e], q['q'])}".lower()
                    if key in state.setdefault("asked", []):
                        continue                                 # this source already answered the same words
                    state["asked"].append(key)
                    res = engines.search(e, q["q"], deadline=deadline)
                    search_errors += bool(res["error"])
                    new = 0
                    ctoks = set(rank.tokens(" ".join(claims.get(q["claim"], {}).get("terms") or rank.key_terms(run["question"]))))
                    for h in res["hits"]:
                        if SKIP_HOSTS.search(h.url) or (q["intent"] == "forward" and canonical_url(h.url) in state["fwd"]):
                            continue
                        h.intent = q["intent"]
                        cov = len(ctoks & set(rank.tokens(h.title + " " + h.snippet))) / max(1, len(ctoks))
                        score = 5 / (10 + h.rank) + rank.url_prior(h.url) + 2.2 * cov + {"counter": 0.2, "origin": 0.2}.get(h.intent, 0)
                        new += store.add_hit(rid, h, score, q["claim"])
                    if res.get("outcome") in ("unrecognized-response", "browser-error", "access-blocked") or (res["error"] and "outcome" not in res):
                        state["fail"][e] = state["fail"].get(e, 0) + 1
                    store.log(rid, "query", q=q["q"], intent=q["intent"], new=new, **engines.diagnostics(res))
                    say(f"  search {e:16s} {len(res['hits']):2d} hits ({new} new) {res['error'] or ''}  « {res.get('sent', q['q'])[:60]} »")
            # ---- 2. open the best unopened candidates, keeping room for counter-evidence
            cands = [h for h in store.hits(rid, opened=0) if not SKIP_HOSTS.search(h["url"])]
            k = cfg["quick_docs"] if not deep else cfg["docs_per_round"]
            chosen = [h for h in cands if h["intent"] == "counter"][:2] if deep else []
            chosen += [h for h in cands if h not in chosen][: k - len(chosen)]
            new_sources = 0
            for h in sorted(chosen, key=lambda x: -x["score"]):
                if left() < 3:
                    break
                doc, st, err = open_url(h["url"], rid, deadline, recover=deep and not state.get("only"), title_hint=h["title"])
                retries = state.setdefault("retries", [])
                transient = err in ("timeout", "ConnectionError", "ProxyError", "http-502", "http-503")
                if deep and not doc and transient and h["canon"] not in retries:
                    retries.append(h["canon"])
                else:
                    store.mark_opened(rid, h["url"], 1 if doc else 2)
                if not doc:
                    say(f"  open   FAILED {err}  {h['url'][:80]}")
                    continue
                n = harvest(rid, doc, st, h["intent"], deep, state["use_model"], state["model"],
                            deadline=deadline, quick_scan=not deep)
                new_sources += n
                say(f"  open   {st:9s} {doc.access:13s} {'+' + str(n) if n else ' 0'} ev  {doc.title[:60] or h['url'][:60]}")
            # ---- 3. forward: who discusses the primary sources we now rely on
            if deep:
                docs = {d["doc"]: d for d in store.docs(rid)}
                for ev in store.evidence(rid):
                    d = docs.get(ev["doc"])
                    if d and d["source_type"] in ("primary", "preprint", "dataset", "official") and d["title"] and \
                            canonical_url(d["url"]) not in state["fwd"] and len(state["fwd"]) < 6 and len(d["title"].split()) >= 4:
                        state["fwd"].append(canonical_url(d["url"]))
                        t = d["title"][:90]
                        state["queue"][:0] = [{"q": f'"{t}"', "intent": "forward", "claim": ev["claim"]},
                                              {"q": f'"{t}" replication OR criticism OR comment', "intent": "counter", "claim": ev["claim"]}]
                        store.log(rid, "chase", direction="forward", src=d["doc"], title=t)
            state["round"] = rnd + 1
            state["low_search_errors"] = state.get("low_search_errors", 0) + search_errors if new_sources < cfg["min_new_per_round"] else 0
            state["low"] = state["low"] + 1 if new_sources < cfg["min_new_per_round"] else 0
            store.log(rid, "round", n=rnd + 1, new_evidence_sources=new_sources, queue=len(state["queue"]),
                      unopened=len(store.hits(rid, opened=0)), seconds_left=round(left()))
            say(f"round {rnd + 1}: {new_sources} new evidence source(s); {len(state['queue'])} queries queued; {round(left())}s left")
            store.update_run(rid, state=state, spent=run["spent"] + time.time() - t0)
            if deep and state["low"] >= cfg["novelty_rounds"] and (store.evidence(rid) or rnd + 1 >= 4 or not state["queue"]):
                stop = ("low-yield rounds with search failures; discovery incomplete" if state["low_search_errors"] else
                        f"saturated: {cfg['novelty_rounds']} consecutive rounds added fewer than {cfg['min_new_per_round']} new evidence source(s)")
            elif deep and not state["queue"] and not store.hits(rid, opened=0):
                stop = "nothing left to search or open"
    except KeyboardInterrupt:
        stop = "interrupted (resume with `webdig resume`)"
    store.update_run(rid, state=state, spent=run["spent"] + time.time() - t0, status="stopped", stop_reason=stop)
    store.log(rid, "stop", reason=stop, spent=round(run["spent"] + time.time() - t0, 1))
    return stop
