"""Dig: a long, deep search for everything relevant to a request. No language model is needed.

Starts like the guide finder, then keeps going: reads the best candidate, follows its relevant links
(a blog to the tool's repository, a write-up to the write-up it cites), learns the topic's vocabulary
from what it has read, writes new queries from that vocabulary, loads several Google result pages
through the phone, and repeats until the time or page budget ends. Every kept page records the trail
that led to it. Progress is saved as it goes, so a stopped run still has a report.
"""
from __future__ import annotations

import math
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from . import config, digest, engines, guide, judge, llm, rank, routes, safety, store, workflow
from .document import canonical_url

TOOL = re.compile(r"^https?://(?:www\.)?(?:github\.com|gitlab\.com|codeberg\.org|huggingface\.co)/(?!topics/|orgs/|features/|collections/|blog/|docs/|learn/|spaces/?$|models/?$)[\w.-]+/[\w.-]+/?$", re.I)
BINARY = re.compile(r"\.(?:zip|gz|tar|exe|dmg|png|jpe?g|gif|svg|webp|mp[34]|avi|mov|css|js|ico|woff2?)(?:$|\?)", re.I)
GENERIC = set("""introduction intro guide guides part chapter using use used model models what how why key best top overview conclusion
conclusions summary example examples table contents related resources references reference more new step steps type types work works
learn learning advanced stage stages application applications basics basic understanding explained complete ultimate simple easy
tutorial tutorials course courses beginner beginners article blog post page home about contact next previous read reading faq
google microsoft amazon university app apps building build company companies world real free online
frequently asked questions final thoughts further getting started tips tricks things need know vs versus""".split())
GROUPS = [("article", "Articles and explainers"), ("tool", "Tools and repositories"), ("course", "Courses"), ("book", "Books"),
          ("list", "Lists and roadmaps"), ("forum", "Discussions"), ("paper", "Research papers")]


WEB_FALLBACKS = ("yahoo_jp", "seznam_browser")
COMPLETED_SEARCH = {"ok", "empty"}


def about(plan: dict, text: str) -> bool:
    return guide.matches_topic(plan, text)

def match_terms(text: str) -> set[str]:
    """Treat hyphens in titles and slugs like spaces when matching a search lead."""
    return set(rank.tokens(re.sub(r"[-–_/]", " ", text))) - guide.FILLER


def lead_strength(topic: set[str], named: tuple[re.Pattern, ...], query: set[str], title: str, snippet: str, url: str,
                  position: int, *, scholarly: bool) -> float:
    label = f"{title} {urlsplit(url).path}"
    heading = match_terms(label)
    matched = heading & topic
    if position <= 3 and any(pattern.search(label) for pattern in named):
        return 2.0
    if len(matched) >= 3 and scholarly:
        return 1.5
    if position <= 3 and matched & query and len((heading | match_terms(snippet)) & topic & query) >= 2:
        return 1.0
    return 0.0


def assess_coverage(ledger: dict, *, finished: str, readable: int, failed: int, queued: int) -> dict:
    unavailable = [name for name, entry in ledger.items() if not (entry["outcomes"].keys() & COMPLETED_SEARCH)]
    incomplete = [name for name, entry in ledger.items()
                  if name not in unavailable and entry["outcomes"].keys() - COMPLETED_SEARCH]
    contributing = [name for name, entry in ledger.items() if entry["accepted"]]
    reasons = []
    if unavailable:
        reasons.append(f"No usable search response from {', '.join(unavailable)}.")
    if incomplete:
        reasons.append(f"Some searches failed or were deferred on {', '.join(incomplete)}.")
    if len(contributing) < 2:
        reasons.append(f"Only {len(contributing)} search routes supplied candidates that passed screening.")
    if not readable:
        reasons.append("No relevant full text was retained.")
    if failed:
        reasons.append(f"{failed} candidate pages could not be read.")
    if queued and finished:
        reasons.append(f"{queued} candidates were still queued when the run ended.")
    level = ("in-progress" if not finished else "weak" if not readable or len(contributing) < 2
             else "partial" if reasons else "no-observed-gaps")
    return {"level": level, "reasons": reasons, "contributing_routes": contributing,
            "unavailable_routes": unavailable, "incomplete_routes": incomplete}


def kind(url: str, title: str, outbound: int = 0, words: int = 0) -> str:
    return "tool" if TOOL.match(url) else guide.kind_of(url, title, outbound, words)


# name: minutes, pages, link hops, Google result pages per phone search
MODES = {"quick": (3, 40, 1, 1), "normal": (12, 250, 2, 2), "deep": (60, 1500, 4, 4), "max": (180, 5000, 6, 5)}


def preset(mode: str, minutes=None, pages=None, depth=None, phone_pages=None) -> dict:
    """A mode's settings, with any value the caller gave taking its place."""
    base = MODES[mode]
    given = (minutes, pages, depth, phone_pages)
    return dict(zip(("minutes", "pages", "depth", "phone_pages"), (b if g is None else g for b, g in zip(base, given))))


def same_page(url: str) -> str:
    """One identity for link variants of a page: fragments, tracking parameters and an English locale segment."""
    key = re.sub(r"/(?:en|en[-_](?:us|gb))(?=/|$)", "", canonical_url(url))
    paper = re.match(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?$", key)
    return f"arxiv.org/abs/{paper.group(1)}" if paper else key


def relevance(judged: dict, plan: dict, title: str) -> float:
    """How much the page is about the request. A request naming many things needs most of them, not one repeated often."""
    spread = judged.get("topic_coverage", 1.0) if len(plan["topic"].split()) >= guide.COMPOUND else 1.0
    return round(0.7 * min(1.0, judged["topic_density"] / 6) * spread + 0.3 * about(plan, title), 2)


def score(*, verdicts, queries, routes, recommenders, site_recommenders, title_fit, relevance, words, access) -> int:
    """0-100. Independent recommendations count most; a title that repeats the query counts least.

    Criteria verdicts are keyword signals, so a page that fails one is marked down, not removed."""
    fit = sum({"supports": 1.0, "mixed": 0.5, "unclear": 0.3, "against": -0.3}[v] for v in verdicts) / max(1, len(verdicts))
    weight = 0.25 if verdicts else 0.0
    endorsed = max(1 - 0.6 ** recommenders, 0.45 * (1 - 0.85 ** site_recommenders))  # a big site is not a recommendation of each page
    searched = min(1.0, (sum(guide.ROUTE_WEIGHT.get(r, 1) for r in routes) + min(3.0, 0.5 * queries)) / 6)
    substance = min(1.0, words / 1500) * (1.0 if access == "fulltext" else 0.6)
    rest = 0.35 * endorsed + 0.15 * searched + 0.05 * title_fit + 0.25 * relevance + 0.20 * substance
    return round(100 * max(0.0, weight * fit + (1 - weight) * rest))


def run(question: str, *, budget: float = 3600, max_pages: int = 400, max_depth: int = 4, limit: int = 10, topic: str = "",
        phone: bool = True, phone_pages: int = 4, per_site: int = 12, use_model: bool = False, model: dict | None = None,
        extra_queries: tuple = (), rid: str | None = None, progress=None, use_judge: bool | None = None) -> dict:
    if not math.isfinite(budget) or budget < 60 or not 1 <= max_pages <= 5000 or not 0 <= max_depth <= 8:
        raise ValueError("Use at least 60 seconds, 1-5000 pages and a link depth of 0-8")
    say = progress or (lambda *_: None)
    start = time.time()
    deadline = start + budget
    plan = guide.understand(question, topic)
    plan["planner"] = "rules"
    if use_model and llm.available(model):
        added = guide.model_queries(plan, model)
        plan["queries"] += [q for q in added if q not in plan["queries"]]
        plan["planner"] = "rules + model" if added else "rules (model gave no usable queries)"
    plan["queries"] = list(dict.fromkeys([*extra_queries, *plan["queries"]]))
    plan["asked"] = list(extra_queries)
    quick_academic = budget <= MODES["quick"][0] * 60 and "academic" in plan["intents"]
    topic_terms = match_terms(plan["topic_expanded"])
    named_terms = tuple(re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.I) for name in plan["named_terms"])
    rid = rid or store.new_run(question, "dig", budget)
    cfg = config.load()
    usable = [r for r in guide.SEARCH_ROUTES if r not in cfg["discovery"]["disabled"]
              and (r != "searxng" or cfg["discovery"]["searxng_url"]) and (r != "google_app" or (phone and cfg["android"]["enabled"]))]
    extra = [r for name in plan["intents"] for r in guide.EXTRA_ROUTES[name]
             if r in routes.ROUTES and r not in cfg["discovery"]["disabled"]]
    usable += extra
    keyless = [r for r in usable if r != "google_app"]
    frontier, done, failed, attempts = {}, {}, [], []
    rescued_leads = set()
    ledger = {}
    per_host, vocab, phrases, used_terms, queries_run = Counter(), Counter(), Counter(), set(), list(plan["queries"])
    refusals, resting, refusal_lock = Counter(), {}, threading.Lock()
    cited, site_cited, finals = {}, {}, {}                       # who links to a page, who links to a site, final URL -> first row
    phone_cap = max(cfg["android"]["deep_max_per_run"], int(budget / 3600 * cfg["android"]["deep_per_hour"]))
    stats = {"irrelevant_pages": 0, "links_followed": 0, "links_seen": 0, "expansions": 0, "by_depth": Counter()}
    judging = llm.available(model) if use_judge is None else bool(use_judge and llm.available(model))
    judge_pool, judge_jobs, awaiting = ThreadPoolExecutor(max_workers=1), [], []
    tally = {"by": llm.settings(model).get("model") or "local model command", "yes": 0, "partly": 0, "no": 0, "stopped": ""} if judging else None
    judge_failures = 0

    def offer(url, title, *, depth, via=None, route="", query="", position=99, strength=1.0, snippet="", lead=0.0,
              copy_urls=()):
        """Queue a candidate, or strengthen one already known."""
        if not url.startswith("http") or BINARY.search(url):
            return False
        host = guide.site(url)
        if not host or guide.SKIP_HOSTS.search(host):
            return False
        key = canonical_url(url)
        row = done.get(key) or frontier.get(key)
        if row is None:
            try:
                safety.check_url(url, cfg["fetch"]["allow_private_hosts"], resolve=False)
            except ValueError:
                return False
            row = frontier[key] = {"url": url, "title": " ".join((title or "").split())[:200], "snippet": snippet, "routes": set(),
                                   "queries": set(), "best_rank": 99, "recommended_by": set(cited.get(key, ())) - {host},
                                   "depth": depth, "via": via, "strength": strength, "lead_strength": 0.0, "copy_urls": ()}
        if route:
            row["routes"].add(route)
            row["queries"].add(query)
            row["best_rank"] = min(row["best_rank"], position)
        if via and via in done and guide.site(done[via]["url"]) != host:
            row["recommended_by"].add(guide.site(done[via]["url"]))
        if depth < row["depth"]:
            row.update(depth=depth, via=via)
        row["strength"] = max(row["strength"], strength)
        row["lead_strength"] = max(row["lead_strength"], lead)
        if copy_urls:
            row["copy_urls"] = tuple(dict.fromkeys([*row["copy_urls"], *copy_urls]))[:4]
        return True

    def absorb(task, result):
        route, query = task
        entry = ledger.setdefault(route, {"queries": 0, "hits": 0, "accepted": set(), "outcomes": Counter()})
        entry["queries"] += 1
        entry["hits"] += len(result["hits"])
        entry["outcomes"][result["outcome"]] += 1
        diag = result["diagnostics"]
        last_request = (diag.get("requests") or [{}])[-1]
        attempts.append({"route": route, "query": query, "outcome": result["outcome"], "hits": len(result["hits"]),
                         "detail": diag.get("detail") or diag.get("error") or last_request.get("error", "") or "",
                         **({"pages": diag.get("pages", 0)} if route == "google_app" else {})})
        query_terms = match_terms(query)
        named_for_query = tuple(pattern for pattern in named_terms if pattern.search(query))
        scholarly = route in guide.EXTRA_ROUTES["academic"]
        for position, item in enumerate(result["hits"], 1):
            topic_match = about(plan, f"{item['title']} {item['snippet']} {item['url']}")
            strength = lead_strength(topic_terms, named_for_query, query_terms, item["title"], item["snippet"], item["url"],
                                     position, scholarly=scholarly)
            if (topic_match or strength) and offer(item["url"], item["title"], depth=0, route=route, query=query,
                                                   position=position, snippet=item["snippet"], lead=strength,
                                                   copy_urls=item.get("copy_urls", ())):
                key = canonical_url(item["url"])
                entry["accepted"].add(key)
                if not topic_match:
                    rescued_leads.add(key)

    def one(task):
        try:
            if resting.get(task[0], 0) > time.time():            # it refused three times running; leave it alone for ten minutes
                return task, {"outcome": "skipped", "hits": [], "diagnostics": {"detail": "route kept refusing in this run", "requests": []}}
            if task[0] == "google_app":
                return task, routes.phone(task[1], 10 * phone_pages, deadline - 20, pages=phone_pages)
            result = routes.run(*task, limit, deadline)
            with refusal_lock:                                   # decided here, so the next query to this route already knows
                refusals[task[0]] = refusals[task[0]] + 1 if result["outcome"] == "blocked" else 0
                if refusals[task[0]] >= 3:
                    resting[task[0]], refusals[task[0]] = time.time() + 600, 0
            return task, result
        except Exception as exc:                                   # a route bug must not sink a long run
            return task, {"outcome": "error", "hits": [], "diagnostics": {"error": str(exc), "requests": []}}

    def search(queries):
        with ThreadPoolExecutor(max_workers=4) as pool:
            for task, result in pool.map(one, [(r, q) for q in queries for r in keyless]):
                absorb(task, result)

    def search_web_fallbacks():
        enabled = set(cfg["discovery"]["general"]) - set(cfg["discovery"]["disabled"])
        # Academic results already have document locations to try. Reserve the
        # quick run's remaining time for reading those rather than more queries.
        has_indexed_copies = quick_academic and any(row["copy_urls"] for row in frontier.values())
        fallback_deadline = min(deadline - 15, time.time() + (8 if has_indexed_copies else 30))
        # Playwright's synchronous driver must stay on the same thread as document reads and CLI shutdown.
        for query in plan["queries"][:3]:
            for name in WEB_FALLBACKS:
                if name not in enabled or time.time() >= fallback_deadline:
                    continue
                try:
                    result = engines.search(name, query, limit, fallback_deadline)
                    outcome = {"explicit-empty": "empty", "access-blocked": "blocked", "rate-limited": "blocked"}.get(
                        result["outcome"], result["outcome"])
                    hits = [vars(hit) for hit in result["hits"]]
                    error = result["error"]
                except Exception as exc:
                    outcome, hits, error = "error", [], str(exc)
                absorb((name, query), {"outcome": outcome, "hits": hits, "diagnostics": {"error": error}})

    phone_pool = ThreadPoolExecutor(max_workers=1)
    phone_jobs, phone_sent, phone_stopped = [], 0, ""

    def ask_phone(queries):
        nonlocal phone_sent
        for q in queries:
            if "google_app" in usable and not phone_stopped and phone_sent < phone_cap:
                phone_sent += 1
                phone_jobs.append(phone_pool.submit(one, ("google_app", q)))

    def collect_phone(wait=False):
        nonlocal phone_stopped
        for job in list(phone_jobs):
            if job.cancelled():
                phone_jobs.remove(job)
            elif job.done() or wait:
                phone_jobs.remove(job)
                task, result = job.result()
                absorb(task, result)
                stats["phone_done"] = stats.get("phone_done", 0) + 1
                if result["outcome"] not in ("ok", "empty", "unresolved-only"):
                    phone_stopped = result["outcome"]

    def priority(row):
        k = kind(row["url"], row["title"])
        searched = sum(guide.ROUTE_WEIGHT.get(r, 1) for r in row["routes"]) + 0.5 * len(row["queries"]) + 1.0 / row["best_rank"]
        return (searched + row["lead_strength"] + 4.0 * bool(row["copy_urls"])
                + 3.0 * row["strength"] * (1 if row["via"] else 0) + 2.5 * len(row["recommended_by"])
                + 2.0 * guide.title_fit(row["title"], plan) - 0.7 * row["depth"] + rank.url_prior(row["url"])
                + (1.5 if k in ("list", "forum") else 0) - (3.0 if k == "paper" and plan["learning_request"] else 0)
                - 0.4 * per_host[guide.site(row["url"])])

    def link_strength(link, block_text, parent):
        """How strongly a link belongs to the topic: by its own words, by learned vocabulary, or by what it is."""
        text = f"{link.get('text') or ''} {link['url']}"
        if about(plan, text):
            return 1.0
        shared = sum(1 for term in rank.tokens(link.get("text") or "") if vocab[term] >= 3)
        if shared >= 2:
            return 0.6
        if parent["relevance"] >= 0.5 and len((link.get("text") or "").strip()) >= 4 and (
                kind(link["url"], "") in ("tool", "paper", "video", "course", "book")) and about(plan, block_text):
            return 0.4                                          # e.g. a write-up naming the tool's repository
        return 0.0

    def read(key):
        row = frontier.pop(key)
        host = guide.site(row["url"])
        if per_host[host] >= per_site:
            row["skipped"] = "site limit"
            return
        per_host[host] += 1
        try:
            options = {"copy_urls": row["copy_urls"]} if row["copy_urls"] else {}
            seconds = 10 if quick_academic else 25
            doc, _, err = workflow.open_url(row["url"], rid, min(deadline, time.time() + seconds), recover=True,
                                            title_hint=row["title"], **options)
        except Exception as exc:
            doc, err = None, str(exc)
        if not doc or doc.access == "blocked" or doc.chars() < 400:
            failed.append({"url": row["url"], "title": row["title"], "reason": err or (doc.access if doc else "") or "too little readable text"})
            return
        final = same_page(doc.final_url or row["url"])
        first = finals.setdefault(final, row)
        if first is not row:                                     # a link variant of a page already read
            first["routes"] |= row["routes"]
            first["queries"] |= row["queries"]
            first["recommended_by"] |= row["recommended_by"] - {guide.site(first["url"])}
            first["best_rank"] = min(first["best_rank"], row["best_rank"])
            stats["duplicates"] = stats.get("duplicates", 0) + 1
            return
        judged = guide.judge(doc, plan)
        row["passages"] = digest.passages(doc, plan)
        row["closest"] = digest.closest(doc, plan)
        row["links_to"] = {same_page(l["url"]) for l in doc.links if l.get("url", "").startswith("http")}
        title = doc.title or row["title"]
        relevance = globals()["relevance"](judged, plan, title)
        if relevance < 0.25 and row["lead_strength"]:
            title_terms = match_terms(title)
            excerpt = " ".join(b.text for b in doc.blocks)[:12000]
            body_terms = match_terms(excerpt)
            corroborated = title_terms & body_terms & topic_terms
            if len(corroborated) >= 3 or any(pattern.search(title) and pattern.search(excerpt) for pattern in named_terms):
                relevance = 0.3
        blocks = {b.i: b.text for b in doc.blocks}
        outbound = [l for l in doc.links if l.get("url", "").startswith("http")]
        row.update(doc=doc.id, final_url=doc.final_url or row["url"], title=title, access=doc.access, judged=judged, relevance=relevance,
                   open_access_copy=doc.meta.get("open_access_copy"),
                   kind=kind(doc.final_url or row["url"], title, sum(guide.site(l["url"]) != host for l in outbound), judged["words"]))
        done[key] = row
        stats["by_depth"][row["depth"]] += 1
        if relevance < 0.25:
            stats["irrelevant_pages"] += 1                       # kept in the count, never expanded
            return
        row["sample"] = judge.sample(doc, row["closest"])
        row["_grow"] = ([title, *(b.text for b in doc.blocks if b.kind == "heading")], outbound, blocks)
        if judging and row["sample"]:                            # a model decides before this page may recommend anything
            awaiting.append(key)
            if len(awaiting) >= 6:
                send()
        else:
            grow(key)

    def send():
        if awaiting:
            batch = list(awaiting)
            awaiting.clear()
            items = [{"title": done[k]["title"], "url": done[k]["final_url"], "text": done[k]["sample"]} for k in batch]
            judge_jobs.append((batch, judge_pool.submit(judge.ask, plan["question"], items, model)))

    def settle(wait=False):
        nonlocal judging, judge_failures
        for job in list(judge_jobs):
            batch, future = job
            if not (wait or future.done()):
                continue
            judge_jobs.remove(job)
            try:
                verdicts, judge_failures = future.result(), 0
            except Exception as exc:                             # the model is optional: fall back to wording
                verdicts, judge_failures = {}, judge_failures + 1
                if judge_failures >= 3 and judging:
                    judging, tally["stopped"] = False, str(exc)[:160]
                    say(f"model judging stopped: {exc}")
            for n, k in enumerate(batch):
                row, verdict = done[k], verdicts.get(n, "")
                row["verdict"] = verdict
                if verdict:
                    tally[verdict] += 1
                if verdict == "no":
                    row.pop("_grow", None)                       # off-topic: recommends nothing, is followed nowhere
                    continue
                row["relevance"] = max(row["relevance"], 0.8) if verdict == "yes" else round(row["relevance"] * 0.7, 2) if verdict == "partly" else row["relevance"]
                grow(k)

    def grow(key):
        """Learn from a relevant page: its vocabulary, what it recommends, and which of its links to follow."""
        row = done[key]
        headings, outbound, blocks = row.pop("_grow")
        host, relevance = guide.site(row["url"]), row["relevance"]
        singles, pairs = set(), set()
        for text in headings:
            words = [t for t in rank.tokens(text) if t not in rank.STOP and t not in GENERIC and not t.isdigit() and len(t) > 2]
            singles.update(w for w in words if w not in plan["terms"])
            pairs.update(f"{a} {b}" for a, b in zip(words, words[1:]) if not {a, b} & set(plan["terms"]))
        if row["kind"] != "tool":                                # a repository page's headings are the host's, not the topic's
            vocab.update(singles)                                # once per page: a term counts by how many pages use it
            phrases.update(pairs)
        for link in outbound:                                    # every link from a relevant page is a recommendation
            other = guide.site(link["url"])
            if other and other != host and not guide.SKIP_HOSTS.search(other):
                target = canonical_url(link["url"])
                cited.setdefault(target, set()).add(host)
                site_cited.setdefault(other, set()).add(host)
                known = done.get(target) or frontier.get(target)
                if known:
                    known["recommended_by"].add(host)
        if row["depth"] >= max_depth:
            return
        kept = 0
        for link in outbound:
            stats["links_seen"] += 1
            strength = link_strength(link, blocks.get(link.get("block"), ""), row)
            if not strength and len(cited.get(canonical_url(link["url"]), ())) >= 2 and urlsplit(link["url"]).path.strip("/"):
                strength = 0.5                                   # several relevant sites point here, whatever its words
            if strength and kept < 60:
                kept += 1
                known = canonical_url(link["url"]) in frontier or canonical_url(link["url"]) in done
                offer(link["url"], link.get("text") or "", depth=row["depth"] + 1, via=key, strength=strength * max(relevance, 0.3))
                stats["links_followed"] += not known

    def expand():
        """New queries from words that keep appearing in the headings of relevant pages."""
        terms = [t for t, n in phrases.most_common(80) if n >= 2 and t not in used_terms][:3]
        terms += [t for t, n in vocab.most_common(60) if n >= 4 and t not in used_terms and len(t) > 3
                  and not any(t in phrase for phrase in used_terms | set(terms))][:4 - len(terms)]
        if not terms:
            return False
        used_terms.update(terms)
        fresh = [f"{plan.get('search_topic') or plan['topic_expanded']} {t}" for t in terms]
        queries_run.extend(fresh)
        stats["expansions"] += 1
        say(f"expanding with: {', '.join(terms)}")
        search(fresh)
        ask_phone(fresh[:1])
        return True

    def trail(row):
        steps, seen = [], set()
        while row.get("via") and row["via"] in done and row["via"] not in seen:
            seen.add(row["via"])
            row = done[row["via"]]
            steps.append({"title": row["title"][:90], "url": row.get("final_url") or row["url"]})
        return steps[::-1]

    def report(finished):
        def sites_for(row):
            host = guide.site(row["final_url"])
            return site_cited.get(host, set()) - {host}

        def points(row):
            return score(verdicts=[c["verdict"] for c in row["judged"]["criteria"].values()], queries=len(row["queries"]),
                         routes=row["routes"], recommenders=len(row["recommended_by"]), site_recommenders=len(sites_for(row)),
                         title_fit=guide.title_fit(row["title"], plan), relevance=row["relevance"], words=row["judged"]["words"],
                         access=row["access"])
        kept = [r for r in done.values() if r["relevance"] >= 0.25 and r.get("verdict") != "no"]
        assessment = assess_coverage(ledger, finished=finished, readable=sum(r["access"] in ("fulltext", "archived") for r in kept),
                                     failed=len(failed), queued=len(frontier))
        if finished == "candidate queue exhausted" and assessment["level"] != "no-observed-gaps":
            finished += " with limited search coverage"
        out = [{"score": points(r), "kind": r["kind"], "title": r["title"], "url": r["final_url"], "doc": r["doc"], "access": r["access"],
                "verdict": r.get("verdict", ""), "sample": r.get("sample", "")[:400],
                "depth": r["depth"], "trail": trail(r), "found_by": sorted(r["routes"]), "queries_matched": len(r["queries"]),
                "recommended_by": sorted(r["recommended_by"]), "site_recommended_by": len(sites_for(r)), "relevance": r["relevance"],
                "words": r["judged"]["words"], "code_blocks": r["judged"]["code_blocks"],
                "criteria": r["judged"]["criteria"],
                **({"open_access_copy": r["open_access_copy"]} if r["open_access_copy"] else {})} for r in kept]
        out.sort(key=lambda r: r["score"], reverse=True)
        waiting = sorted(frontier.values(), key=priority, reverse=True)
        refused = [f"{n} ({bad} of {e['queries']} queries)" for n, e in ledger.items()
                   for bad in [sum(c for o, c in e["outcomes"].items() if o not in ("ok", "empty"))] if bad]
        lost = sorted({f["url"]: {"title": f["title"], "url": f["url"], "recommended": len(cited.get(canonical_url(f["url"]), ()))}
                       for f in failed}.values(), key=lambda f: -f["recommended"])
        brief = digest.build([{"key": same_page(r["final_url"]), "title": r["title"], "url": r["final_url"], "kind": r["kind"], "score": points(r),
                               "doc": r["doc"], "passages": r["passages"], "closest": r["closest"], "verdict": r.get("verdict", ""), "recommended_by": r["recommended_by"], "links_to": r["links_to"]}
                              for r in kept], plan, blocked_routes=refused, unreadable=[f for f in lost if f["recommended"] >= 2],
                             unread=[{"title": r["title"], "url": r["url"], "kind": kind(r["url"], r["title"])} for r in waiting
                                     if len(r["recommended_by"]) >= 2])
        return {"run": rid, "question": plan["question"], "finished": finished, "understood": plan | {"queries": queries_run},
                "brief": brief, "resources": out,
                "videos_and_unread": [{"title": r["title"], "url": r["url"], "kind": kind(r["url"], r["title"]), "recommended_by": sorted(r["recommended_by"]),
                                       "found_by": sorted(r["routes"])} for r in waiting
                                      if kind(r["url"], r["title"]) == "video" or len(r["recommended_by"]) >= 2][:60],
                "coverage": {"routes": {n: {"queries": e["queries"], "hits": e["hits"], "accepted_urls": len(e["accepted"]),
                                          "outcomes": dict(e["outcomes"])} for n, e in ledger.items()},
                             "assessment": assessment, "strong_matches_admitted": len(rescued_leads),
                             "routes_not_used": [r for r in guide.SEARCH_ROUTES if r not in usable], "attempts": attempts[-400:],
                             "phone_searches": stats.get("phone_done", 0), "phone_searches_unfinished": phone_sent - stats.get("phone_done", 0), "phone_stopped": phone_stopped, "pages_read": len(done), "pages_kept": len(kept),
                             "pages_irrelevant": stats["irrelevant_pages"], "duplicates_merged": stats.get("duplicates", 0), "phone_search_cap": phone_cap, "pages_failed": failed[-200:], "pages_failed_count": len(failed),
                             "links_seen": stats["links_seen"], "links_followed": stats["links_followed"], "query_expansions": stats["expansions"],
                             "pages_by_link_depth": {str(k): v for k, v in sorted(stats["by_depth"].items())},
                             "still_queued": len(frontier), "seconds": round(time.time() - start), **({"judge": dict(tally)} if tally else {}),
                             "stop": finished, "note": "Criteria verdicts come from wording on each page, shown with the passage that triggered "
                             "them. They are signals, not verified judgments. Videos are listed, not watched. A page counts as relevant by how "
                             "often it uses the topic's words; relevant pages that avoid those words can be missed."}}

    def save(finished=""):
        data = report(finished)
        for attempt in range(3):                                 # a storage hiccup must not end an hours-long run
            try:
                store.update_run(rid, status="done" if finished else "running", stop_reason=data["finished"], spent=time.time() - start, state={"dig": data})
                break
            except Exception as exc:
                say(f"could not save progress ({exc}); {'retrying' if attempt < 2 else 'continuing without this checkpoint'}")
                time.sleep(1 + attempt)
        return data

    say(f"searching: {len(plan['queries'])} queries on {', '.join(usable)}")
    store.update_run(rid, status="running", state={"progress": {"stage": "searching", "topic": plan["topic_expanded"],
                                                               "queries": len(plan["queries"]), "routes": usable}})
    ask_phone([plan["question"], *plan["queries"][:3]])
    search(plan["queries"])
    collect_phone()
    broad_routes = ("searxng", "google_app")
    if not any(ledger[name]["accepted"] for name in broad_routes if name in ledger) and deadline - time.time() > 25:
        search_web_fallbacks()
    save()                                                       # which routes answered is known now; show it before reading starts
    stop, since_expand = "", 0
    while not stop:
        collect_phone()
        settle()
        handled = len(done) + len(failed)
        if time.time() >= deadline - 5:
            stop = "time budget reached"
        elif handled >= max_pages:
            stop = "page budget reached"
        elif not frontier and (awaiting or judge_jobs):          # verdicts decide which links come next
            send()
            settle(wait=True)
        elif not frontier or since_expand >= 20:
            since_expand = 0
            if not expand() and not frontier:
                if phone_jobs:
                    collect_phone(wait=True)
                if not frontier:
                    stop = "candidate queue exhausted"
        else:
            read(max(frontier, key=lambda k: priority(frontier[k])))
            since_expand += 1
            if handled % 10 == 9:
                say(f"{len(done)} read, {len(failed)} unreadable, {len(frontier)} queued, {stats['links_followed']} links followed")
                save()
    phone_pool.shutdown(wait=False, cancel_futures=True)
    if phone_jobs and stop != "time budget reached":
        # Google results arrive slowly. Do not throw away the search already on the phone's screen.
        say("waiting for the phone search in progress")
        collect_phone(wait=True)
        mine = sorted((k for k, row in frontier.items() if "google_app" in row["routes"]), key=lambda k: priority(frontier[k]), reverse=True)
        for key in mine[:20]:
            if time.time() >= deadline - 5:
                break
            read(key)
    collect_phone()
    send()
    settle(wait=True)
    judge_pool.shutdown(wait=False)
    for key in [k for k, row in done.items() if "_grow" in row]:
        done[key].pop("_grow")
    return save(stop)


def render(report: dict, top: int = 12) -> str:
    plan, cov = report["understood"], report["coverage"]
    labels = {c[0]: c[1] for c in guide.CRITERIA}
    lines = [f"# Dig: {plan['topic_expanded']}", f"Run {report['run']} · {cov['seconds']} s · " + (report["finished"] or "still running; this is a partial report"), "",
             f"Read as topic “{plan['topic']}”; criteria: " + (", ".join(labels[c] for c in plan["criteria"]) or "none stated") + f"; {len(plan['queries'])} queries.",
             f"{cov['pages_read']} pages read, {cov['pages_kept']} relevant, {cov['pages_irrelevant']} set aside as off-topic, {cov['pages_failed_count']} unreadable, "
             f"{cov['links_followed']} links followed of {cov['links_seen']} seen, {cov['still_queued']} still queued. Pages by link depth: {cov['pages_by_link_depth']}", ""]
    assessment = cov.get("assessment")
    if assessment and assessment["level"] in ("weak", "partial"):
        lines += [f"**{assessment['level'].capitalize()} search coverage.** " + " ".join(assessment["reasons"]),
                  "Treat gaps as unresolved when judging novelty or drawing conclusions.", ""]
    j = cov.get("judge")
    lines += [(f"Judged by {j['by']}: {j['yes']} on-topic, {j['partly']} partly, {j['no']} dropped as off-topic."
               + (f" Judging stopped early ({j['stopped']}); the rest is by wording only." if j["stopped"] else "")) if j else
              "No model judged these pages: relevance is by wording only, so some will be off-topic. An assistant can sort them with "
              "the review and judge tools.", ""]
    body = digest.render(report["brief"]) + ["## Everything kept, by kind"] if report.get("brief") else []
    for key, heading in GROUPS:
        rows = [r for r in report["resources"] if r["kind"] == key]
        if not rows:
            continue
        body += [f"## {heading} ({len(rows)})"]
        for n, r in enumerate(rows[:top], 1):
            body += [f"{n}. **{r['title'][:120]}** (score {r['score']}" + (f"; judged {r['verdict']}" if r.get("verdict") else "") + ")", f"   {r['url']}",
                     "   " + (f"Found by {', '.join(r['found_by'])}" if r["found_by"] else "Reached by following links")
                     + (f"; recommended by {', '.join(r['recommended_by'][:6])}" if r["recommended_by"] else "") + f"; {r['words']} words"
                     + (f"; {r['code_blocks']} code blocks" if r["code_blocks"] else "") + f" [doc {r['doc']}]"]
            if r["trail"]:
                body.append("   Trail: " + " → ".join(step["title"] or step["url"] for step in r["trail"]))
            if copy := r.get("open_access_copy"):
                body.append(f"   Full text from an indexed open-access copy ({copy['identity']}). Original: {copy['original_url']}")
            marks = [f"{c['label']}: {guide.MARK[c['verdict']]}" for c in r["criteria"].values()]
            if marks:
                body.append("   " + "; ".join(marks))
        if len(rows) > top:
            body.append(f"   … and {len(rows) - top} more in the JSON report")
        body.append("")
    if report["videos_and_unread"]:
        body += ["## Videos and recommended pages not read"]
        body += [f"- {r['title'][:100]} ({r['kind']}) {r['url']}" + (f" — recommended by {', '.join(r['recommended_by'][:5])}" if r["recommended_by"] else "")
                 for r in report["videos_and_unread"][:25]]
    lines.append(safety.wrap_untrusted("\n".join(body) or "Nothing relevant read yet."))
    lines += ["", "## Coverage"] + [f"- {name}: {e['queries']} queries, {e['hits']} hits, {dict(e['outcomes'])}" for name, e in cov["routes"].items()]
    lines += [f"- Phone searches finished: {cov['phone_searches']}, unfinished when the run ended: {cov.get('phone_searches_unfinished', 0)}" + (f" (stopped: {cov['phone_stopped']})" if cov["phone_stopped"] else ""),
              f"- Query expansions from what was read: {cov['query_expansions']}", "- " + cov["note"]]
    return "\n".join(lines)
