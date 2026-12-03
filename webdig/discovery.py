"""Coverage-first discovery. The unit of work is a typed input to a specific route."""
from __future__ import annotations

import json
import math
import re
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from .document import DOI_RE
from . import android, browser, config, fetch, planner, rank, routes, safety, store, workflow


def canonical_url(url):
    """Host names are insensitive to case; paths and query values can identify distinct documents."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    if parts.port and parts.port != (443 if parts.scheme == "https" else 80):
        host += f":{parts.port}"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid")]
    return urlunsplit((parts.scheme.lower(), host, parts.path or "/", urlencode(query), ""))


def _cdx_identity(url):
    """CDX exact lookups can return scheme, default-port and www variants."""
    address = urlsplit(canonical_url(url))
    return address.netloc.removeprefix("www."), address.path, address.query


class Sources:
    """All aliases remain indexed after a later observation bridges two source rows."""
    def __init__(self):
        self.rows = {}
        self.index = defaultdict(set)
        self.sequence = 0
        self.raw = 0

    def add(self, item, route, round_no, *, document=None, query=""):
        if document is None:
            self.raw += 1
        url = item["url"]
        title = item["title"].strip()
        keys = [("url", canonical_url(url))]
        if (route == "wayback" and urlsplit(query).scheme in ("http", "https")
                and _cdx_identity(url) == _cdx_identity(query)):
            lookup = ("url", canonical_url(query))
            if lookup != keys[0]:
                keys.append(lookup)
        if title and title.casefold() not in {"untitled", "home", "index", "readme", "documentation"}:
            keys.append(("title", " ".join(title.casefold().split())))
        if document:
            keys.append(("url", canonical_url(document.final_url or url)))
            if digest := document.meta.get("sha256"):
                keys.append(("hash", digest))
        dois = set()
        for kind, value in keys:
            if kind == "url":
                address = urlsplit(value)
                if address.hostname in ("doi.org", "dx.doi.org", "www.doi.org"):
                    doi = unquote(address.path.lstrip("/")).casefold()
                    if re.fullmatch(r"10\.\d{4,9}/\S+", doi):
                        dois.add(("doi", doi))
        keys.extend(sorted(dois))
        matched_keys = [key for key in keys if key[0] != "title" and key in self.index]
        matched = {i for key in matched_keys for i in self.index[key]}
        known_dois = dois | {k for i in matched for k in self.rows[i]["keys"] if k[0] == "doi"}
        for key in keys:
            if key[0] != "title":
                continue
            candidates = self.index.get(key, set())
            # A title can belong to several chapters. A title-only observation
            # cannot disambiguate them, or override a different observed DOI.
            if len(candidates) == 1:
                candidate = next(iter(candidates))
                candidate_dois = {k for k in self.rows[candidate]["keys"] if k[0] == "doi"}
                if not known_dois or not candidate_dois or known_dois & candidate_dois:
                    matched.add(candidate)
                    matched_keys.append(key)
        matches = sorted(matched)
        if matches:
            row_id = matches[0]
        else:
            self.sequence += 1
            row_id = self.sequence
            self.rows[row_id] = dict(url=url, title=title, snippet=item.get("snippet", ""), first_round=round_no,
                                     routes=[], engines=[], urls=[], keys=[], captures=[], crawl_records=[], documents=[], observations=[])
        row = self.rows[row_id]
        for old_id in matches[1:]:
            old = self.rows.pop(old_id)
            for old_key in old["keys"]:
                self.index[old_key].discard(old_id)
            for k in ("routes", "engines", "urls", "keys", "captures", "crawl_records", "documents", "observations"):
                row[k].extend(v for v in old[k] if v not in row[k])
            row["first_round"] = min(row["first_round"], old["first_round"])
        for k, values in (("keys", keys), ("urls", [url]), ("routes", [route] if route else []),
                          ("engines", item.get("engines", [])), ("captures", item.get("captures", [])),
                          ("crawl_records", item.get("crawl_records", [])), ("documents", [document.id] if document else [])):
            row[k].extend(v for v in values if v not in row[k])
        for key in row["keys"]:
            self.index[key].add(row_id)
        row["observations"].append({"route": route or "opened-document", "input": query, "round": round_no,
                                    "url": url, "title": title, "matched_by": [k for k, _ in matched_keys],
                                    **({"sha256": document.meta.get("sha256")} if document else {})})
        row["title"] = row["title"] or title
        row["snippet"] = row["snippet"] or item.get("snippet", "")
        return row

    def report(self):
        rows = [{k: v for k, v in r.items() if k != "keys"} for r in self.rows.values()]
        overlaps = Counter(pair for r in rows for pair in combinations(sorted(r["routes"]), 2))
        return rows, {"raw_hits": self.raw, "unique_sources": len(rows), "merged_hits": self.raw - len(rows),
                      "route_overlap": [{"routes": list(p), "sources": n} for p, n in sorted(overlaps.items())]}


MENTIONS = re.compile(r'github\.com/([\w.-]+/[\w.-]+)|[“"]([^”"\n]{6,80})[”"]|'
                      r'\b([A-Z][a-zA-Z-]+(?: [A-Z][a-zA-Z-]+){1,3}|[A-Z]{2,}[a-zA-Z0-9]*|[A-Z][a-z]+[A-Z]\w+)\b')
SYNONYMS = (("prior art", "related work"), ("deduplication", "duplicate detection"),
            ("search", "retrieval"), ("package", "library"), ("consensus", "agreement"),
            ("snapshot", "archive"), ("replication", "replica synchronization"))


# Normative sources often omit the application or incident that motivated a question.
# Use the user's terminology for the subject and general document genres for the intent.
def reference_queries(seed, alt):
    wording = " ".join([seed, *alt])
    permission_intent = re.search(r"\b(permission|authoriz|authenticat|access control)", wording, re.I)
    queries = []
    for match in re.finditer(r"\b([A-Z][A-Z0-9-]{1,12})\b(?:\s+([a-z][\w-]+))?", seed):
        topic, modifier = match.groups()
        if modifier and modifier not in rank.STOP:
            focus = topic + " " + modifier
            queries.append(f"{focus} permissions specification" if permission_intent else f"{focus} specification")
        queries.append(f"{topic} technical specification")
    for text in (seed, *alt):
        if re.search(r"\b(guidance|guidelines|best practices)\b", text, re.I):
            topic = re.sub(r"\b(guidance|guidelines|best practices)\b", "", text, flags=re.I).strip()
            if topic:
                queries.append(f"{topic} technical report")
                queries.append(f"{topic} best practices")
                # Connect an application's named technology to a separate guidance facet.
                # Keep only concerns shared across facets, omitting application-specific modifiers.
                other = [q for q in (seed, *alt) if q != text]
                common = set(rank.tokens(" ".join(other)))
                concerns = [w for w in rank.key_terms(topic) if set(rank.tokens(w)) & common]
                for q in other:
                    for name in re.findall(r"\b[A-Z][a-z]+[A-Za-z0-9-]*\b", q):
                        if name.lower() not in rank.STOP and concerns and name.lower() not in concerns:
                            queries.append(" ".join([name, *concerns, "best practices"]))
    return queries


def vocabularies(seed, alt):
    terms = list(alt) + reference_queries(seed, alt)
    for a, b in SYNONYMS:
        for original, substitute in ((a, b), (b, a)):
            if re.search(r"\b" + original + r"\b", seed, re.I):
                terms.append(re.sub(r"\b" + original + r"\b", substitute, seed, flags=re.I))
    short = " ".join(rank.key_terms(seed))
    if short:
        terms.append(short)
    terms.extend([f"{short or seed} implementation", f"{short or seed} related work"])
    return list(dict.fromkeys(q for q in terms if q.strip() and q.casefold() != seed.casefold()))


def topical(facets, text):
    words = set(rank.tokens(text))
    return any(len(words & facet) >= max(1, math.ceil(0.7 * len(facet))) for facet in facets if facet)


_REFERENCE_LABEL = re.compile(
    r"\b(specification|standard|protocol|guidelines?|manual|white ?paper|technical report|"
    r"implementation notes|documentation)\b", re.I)


_FORMAL_REFERENCE = re.compile(r"^\s*(?:\[?vol(?:ume)?\.?\s+\w+\]?[, ]+)?(?:part|section|clause|annex|appendix|table)\s+[A-Z0-9]+\b|^\s*§\s*\d", re.I)
_DEPENDENCY = re.compile(r"\b(?:requires?|defined (?:in|by)|specified (?:in|by)|conform(?:s|ance)? to|normative reference)\b", re.I)


def publication_url(url, archive_base):
    """Recover the embedded publisher URL from timestamped Wayback replay links.

    Resolving a relative href on a replay path can collapse the embedded scheme's
    double slash. Leave ordinary URLs alone and ignore archive interface links.
    The caller still validates the recovered URL before enqueueing it.
    """
    parsed = urlsplit(url)
    archive = urlsplit(archive_base)
    if parsed.netloc.lower() != archive.netloc.lower():
        return url
    match = re.fullmatch(r"/web/\d{1,14}(?:[a-z]+_)?/(https?):/{1,2}([^/].*)", parsed.path, re.I)
    if not match:
        return ""
    target = urlsplit(match[1] + "://" + match[2])
    return urlunsplit((target.scheme, target.netloc, target.path, parsed.query, parsed.fragment))


def follow_link(facets, label, url, context, *, parent_url="", parent_title=""):
    path = urlsplit(url).path.replace("-", " ").replace("_", " ")
    if topical(facets, label + " " + path):
        return True
    if (_FORMAL_REFERENCE.search(label) and _DEPENDENCY.search(context)
            and urlsplit(url).hostname == urlsplit(parent_url).hostname
            and _REFERENCE_LABEL.search(parent_title + " " + urlsplit(parent_url).path.replace("-", " "))
            and any(facet.intersection(rank.tokens(context)) for facet in facets)):
        return True
    # A citation may use a different vocabulary than its surrounding passage.
    return bool(_REFERENCE_LABEL.search(label) and topical(facets, context))


def retained_reference(item, query, anchors):
    """A retained guide may answer one facet without repeating the whole question."""
    title = item["title"]
    path = urlsplit(item["url"]).path
    if not (re.search(r"\b(guides?|handbook|manual|best practices|guidelines?)\b", title, re.I)
            or re.search(r"/(?:guides?|manuals?|handbooks?)/", path, re.I)):
        return False
    return bool(anchors & set(rank.tokens(query)) & set(rank.tokens(title)))


def independent_mention(previous, source):
    """A second host corroborates a mention only when it carries a distinct work."""
    host, doi, checksum = source
    if not host:
        return False
    return any(other_host and other_host != host
               and not (doi and doi == other_doi)
               and not (checksum and checksum == other_checksum)
               for other_host, other_doi, other_checksum in previous)


def cited_works(doc, facets):
    """Yield explicit DOI citations with topical evidence in the same bibliography entry."""
    entries = [ref.raw for ref in doc.refs if ref.doi]
    if doc.kind == "pdf":
        for block in doc.blocks:
            # PDF extraction sometimes flattens a numbered bibliography onto a single line.
            entries.extend(re.split(r"\[\d+\]\s*", block.text)[1:])
    seen = set()
    for entry in entries:
        doi = DOI_RE.search(entry)
        if not doi:
            continue
        words = set(rank.tokens(entry[:doi.start()]))
        if not any(len(words & f) >= max(2, math.ceil(len(f) / 2)) for f in facets):
            continue
        identifier = doi[1].lower()
        if identifier in seen:
            continue
        seen.add(identifier)
        title = re.search(r"\(\d{4}[a-z]?\)\s+([^()\[\]\n]{12,180}?)(?=\s*\(|\.\s|https?://)", entry)
        yield "https://doi.org/" + identifier, title[1].strip(" .,") if title else ""


def enabled(name, scholarly, optional):
    if name == "searxng" and not config.load()["discovery"]["searxng_url"]:
        return "No loopback instance configured"
    if name == "archive_today" and name not in optional:
        return "Best-effort route disabled"
    if name == "google_app" and not config.load()["android"]["enabled"]:
        return "Phone route disabled; set [android].enabled = true to allow it"
    if routes.ROUTES[name].group == "academic" and not scholarly:
        return "Academic module disabled for this query"
    if name in config.load()["discovery"]["disabled"]:
        return "Disabled in configuration"
    return ""


def interleave_hosts(urls):
    """Read order only: one page per host in turn, so a large site cannot spend the budget first."""
    queues = {}
    for url in urls:
        queues.setdefault(urlsplit(url).hostname or "", deque()).append(url)
    ordered = []
    while any(queues.values()):
        for queue in queues.values():
            if queue:
                ordered.append(queue.popleft())
    return ordered


def interleave_inputs(pending):
    queues = {}
    for task in pending:
        kind = routes.ROUTES[task[0]].group
        queues.setdefault(kind, deque()).append(task)
    ordered = {}
    while any(queues.values()):
        for queue in queues.values():
            if queue:
                ordered[queue.popleft()] = None
    return ordered


def discover(seed, *, budget=90, max_actions=120, limit=4, alt=(), packages=(), academic=False, optional=()):
    seed = seed.strip()
    if not seed or not math.isfinite(budget) or budget <= 0 or max_actions < 1 or not 1 <= limit <= 100:
        raise ValueError("Provide a query, a positive time and action budget, and a result limit from 1 to 100")
    if any(not routes.PACKAGE.fullmatch(p) for p in packages):
        raise ValueError("Use exact project names for --package")
    start = time.time()
    deadline = start + budget
    ledger = {name: {"attempts": [], "skipped": enabled(name, academic, optional), "limit": route.limit_note}
              for name, route in routes.ROUTES.items()}
    active = [name for name, entry in ledger.items() if not entry["skipped"]]
    if not any(routes.ROUTES[name].group in ("text", "academic") for name in active):
        raise ValueError("Enable at least one text search route for discovery")
    rid = store.new_run(seed, "discover", budget)
    store.set_claims(rid, planner.heuristic_plan(seed, "quick", [], [], [])["claims"])
    sources = Sources()
    facets = [set(rank.tokens(q)) for q in (seed, *alt)]
    # An acronym and its immediate qualifier form a separate technical subquestion.
    for match in re.finditer(r"\b([A-Z][A-Z0-9-]{1,12})\s+([a-z][\w-]+)", seed):
        if match[2] not in rank.STOP:
            facets.append(set(rank.tokens(match[0])))
    anchors = set.union(*facets)
    mention_sources = defaultdict(set)
    filtered = Counter()
    url_inputs = set()
    rounds, pages = [], []
    actions = 0
    seen = set()
    opened = set()
    pending = {}
    waiting = {}
    unvisited_pages = {}
    indexed_copies = {}
    reference_reads = {}
    stop = "budget-cutoff"
    phone = {"sent": 0, "stopped": "", "deferred": []}

    def phone_allows(task):
        """Cap phone searches per run and stop after the first phone failure."""
        if task[0] != "google_app":
            return True
        if phone["stopped"] or phone["sent"] >= config.load()["android"]["max_per_run"]:
            phone["deferred"].append(task[1])
            return False
        phone["sent"] += 1
        return True

    def enqueue(group, value, target):
        if group == "url":
            key = canonical_url(value)
            if key in url_inputs:
                return
            url_inputs.add(key)
        for name in active:
            kind = routes.ROUTES[name].group
            if kind == group or (group == "text" and kind == "academic"):
                task = name, value
                if task not in seen:
                    target[task] = None

    enqueue("text", seed, pending)
    for p in packages:
        enqueue("package", p, pending)
    if routes.PACKAGE.fullmatch(seed):
        enqueue("package", seed, pending)
    for q in vocabularies(seed, alt):
        enqueue("text", q, waiting)

    def record(result, n):
        name, diag = result["route"], result["diagnostics"]
        attempt = dict(diag, outcome=result["outcome"], hits=len(result["hits"]), round=n)
        ledger[name]["attempts"].append(attempt)
        if name == "google_app" and result["outcome"] not in ("ok", "empty", "unresolved-only"):
            phone["stopped"] = result["outcome"]
        for item in result["hits"]:
            row = sources.add(item, name, n, query=diag["query"])
            if routes.ROUTES[name].group == "url":
                continue  # Capture observations credit the original, which is already queued.
            if topical(facets, " ".join([item["url"], item["title"], item["snippet"]])):
                enqueue("url", item["url"], waiting)
                # Same-title scholarly editions can have different bibliographies.
                address = urlsplit(item["url"])
                direct = address.hostname in ("doi.org", "dx.doi.org") or address.path.lower().endswith(".pdf")
                page_url = item["url"] if direct else row["url"]
                if canonical_url(page_url) not in opened:
                    unvisited_pages[page_url] = None
                    if item.get("copy_urls"):
                        key = canonical_url(page_url)
                        previous = indexed_copies.get(key, {}).get("copy_urls", ())
                        indexed_copies[key] = {"recover": True, "title_hint": item["title"],
                                               "copy_urls": tuple(dict.fromkeys([*previous, *item["copy_urls"]]))[:4]}
            elif name == "searxng" and retained_reference(item, diag["query"], anchors):
                reference_reads.setdefault(canonical_url(item["url"]), item["url"])

    def read(url, n, *, expand=True):
        key = canonical_url(url)
        if key in opened:
            return
        opened.add(key)
        try:
            with browser.scroll_pages(), fetch.scheduled_reads():
                options = {} if expand else {"recover": True}
                options.update(indexed_copies.get(key, {}))
                doc, source_type, error = workflow.open_url(url, rid, deadline, **options)
        except (OSError, ValueError, RuntimeError) as exc:
            pages.append({"url": url, "error": str(exc)})
            return
        if not doc:
            pages.append({"url": url, "error": error})
            return
        pages.append({"url": url, "doc": doc.id, "access": doc.access, "transport": doc.via,
                      "document_url": doc.url, "final_url": doc.final_url, "kind": doc.kind,
                      "characters": doc.chars(), "sha256": doc.meta.get("sha256", ""),
                      **({"open_access_copy": doc.meta["open_access_copy"]} if "open_access_copy" in doc.meta else {}),
                      "read_reason": "topic or citation" if expand else "retained reference"})
        sources.add({"url": url, "title": doc.title}, None, n, document=doc)
        workflow.harvest(rid, doc, source_type, "support", False, False, None, deadline=deadline)
        if not expand:
            return
        parent_url = doc.final_url or url
        links = doc.links
        if doc.via == "wayback":
            archive = config.load()["fetch"]["wayback_base"]
            parent_url = publication_url(parent_url, archive) or doc.url
            links = []
            for original in doc.links:
                try:
                    target = publication_url(original["url"], archive)
                    if target:
                        safety.check_url(target, config.load()["fetch"]["allow_private_hosts"], resolve=False)
                        links.append(dict(original, url=target, replay_href=original["url"]))
                except ValueError:
                    filtered["invalid_archive_link"] += 1
        for cited_url, title in cited_works(doc, facets):
            if canonical_url(cited_url) == key:
                continue
            sources.add({"url": cited_url, "title": title}, "bibliography", n, query=url)
            enqueue("url", cited_url, waiting)
            if canonical_url(cited_url) not in opened:
                unvisited_pages[cited_url] = None
            if title:
                enqueue("text", title, waiting)
        for link in links:
            block = link.get("block", -1)
            context = doc.blocks[block].text if 0 <= block < len(doc.blocks) else ""
            if not follow_link(facets, link["text"], link["url"], context,
                               parent_url=parent_url, parent_title=doc.title):
                filtered["links_without_topic_or_citation_evidence"] += 1
                continue
            try:
                safety.check_url(link["url"], config.load()["fetch"]["allow_private_hosts"], resolve=False)
            except ValueError:
                continue
            if canonical_url(link["url"]) == key:
                continue
            item = {"url": link["url"], "title": link["text"], "snippet": ""}
            row = sources.add(item, "outbound-link", n, query=url)
            if "replay_href" in link:
                row["observations"][-1]["replay_href"] = link["replay_href"]
            enqueue("url", item["url"], waiting)
            if canonical_url(row["url"]) not in opened:
                unvisited_pages[row["url"]] = None
            parsed = urlsplit(item["url"])
            if parsed.hostname == "pypi.org" and (m := re.match(r"/project/([\w.-]+)", parsed.path)):
                enqueue("package", m[1], waiting)
        mention_source = ((urlsplit(parent_url).hostname or "").removeprefix("www."),
                          (doc.meta.get("doi") or "").casefold(), doc.meta.get("sha256") or "")
        for block in doc.blocks:
            if topical(facets, block.text):
                for pkg in re.findall(r"\b(?:pip3? install|pypi package)\s+([a-zA-Z0-9][\w.-]*)", block.text, re.I):
                    enqueue("package", pkg.strip("."), waiting)
                for match in MENTIONS.finditer(block.text):
                    mention = next(v for v in match.groups() if v).strip(" .")
                    words = set(rank.tokens(mention))
                    if not words or words <= anchors:
                        continue
                    previous = mention_sources[mention.casefold()]
                    corroborated = independent_mention(previous, mention_source)
                    previous.add(mention_source)
                    explicit = bool(match[1] or (match[2] and words & anchors))
                    if explicit or corroborated:
                        enqueue("text", mention, waiting)
                    else:
                        filtered["uncorroborated_mention_observations"] += 1
        for link in links:
            if urlsplit(link["url"]).hostname == "github.com" and topical(facets, link["text"] + " " + link["url"]):
                repo = urlsplit(link["url"]).path.strip("/").split("/")
                if len(repo) >= 2:
                    enqueue("text", "/".join(repo[:2]), waiting)

    with ThreadPoolExecutor(max_workers=3) as pool:
        while pending or unvisited_pages:
            n = len(rounds) + 1
            states = []
            interrupted = False
            # Keep queued work unsubmitted until capacity is available so a cutoff is auditable.
            while pending and actions < max_actions and time.time() < deadline:
                batch = list(pending)[:min(3, max_actions - actions)]
                for task in [t for t in batch if not phone_allows(t)]:
                    batch.remove(task)
                    del pending[task]
                    seen.add(task)
                jobs = {task: pool.submit(routes.run, *task, limit, deadline) for task in batch if task[0] != "archive_today"}
                for task in batch:
                    del pending[task]
                    seen.add(task)
                    actions += 1
                    # Playwright's synchronous browser is bound to the main thread.
                    if task in jobs:
                        result = jobs[task].result()
                    else:
                        result = routes.run(*task, limit, deadline)
                    record(result, n)
                    states.append(result["outcome"])
                    if any(r["error"] in ("deadline", "scheduled") for r in result["diagnostics"]["requests"]):
                        interrupted = True
            # Links found while reading belong to the next wave.
            reads_due = interleave_hosts(unvisited_pages)
            for url in reads_due:
                if actions >= max_actions or time.time() >= deadline:
                    break
                del unvisited_pages[url]
                actions += 1
                read(url, n)
            # Service supplementary reads after recursive discovery has drained. A guide
            # that later qualifies for normal expansion takes that path first.
            if not waiting and not pending and not unvisited_pages:
                for key, url in list(reference_reads.items()):
                    if key not in opened:
                        if actions >= max_actions or time.time() >= deadline:
                            interrupted = True
                            break
                        actions += 1
                        read(url, n, expand=False)
                    del reference_reads[key]
            new = sum(r["first_round"] == n for r in sources.rows.values())
            full = not pending and not interrupted and time.time() < deadline and not any(url in unvisited_pages for url in reads_due if canonical_url(url) not in opened)
            rounds.append({"round": n, "new_sources": new, "complete": full, "route_attempts": len(states)})
            if not full:
                break
            # A phone that could not search is unavailable, like a blocked provider.
            if states and "blocked" in states and set(states) <= {"blocked", *android.FAILURES} and not new:
                stop = "all-routes-blocked-this-round"
                break
            if not new and not waiting and not unvisited_pages and any(s in ("ok", "empty") for s in states):
                stop = "convergence"
                break
            if actions >= max_actions:
                break
            pending, waiting = interleave_inputs(waiting), {}
            if not pending and not unvisited_pages:
                # Verify an exhausted frontier; failures alone never establish convergence.
                pending = {(name, seed): None for name in active
                           if routes.ROUTES[name].group in ("text", "academic") and name != "google_app"}
                if not pending:
                    break
    rows, dedupe = sources.report()
    gaps = dict(routes.OMITTED)
    for name, entry in ledger.items():
        attempts = entry["attempts"]
        entry["queries_attempted"] = len(attempts)
        entry["http_responses"] = sum(r["via"] not in ("scheduler", "cache") and r["status"] != 0
                                        for a in attempts for r in a["requests"])
        entry["valid_hits_returned"] = sum(a.get("returned", 0) for a in attempts)
        entry["retained_hits"] = sum(a["hits"] for a in attempts)
        entry["unique_sources"] = sum(name in row["routes"] for row in rows)
        entry["outcomes"] = dict(Counter(a["outcome"] for a in attempts))
        if not attempts and not entry["skipped"]:
            entry["skipped"] = "No eligible input reached this route before stopping"
        problems = sorted({a["outcome"] for a in attempts if a["outcome"] not in ("ok", "empty")})
        if any(a.get("unresponsive_engines") for a in attempts):
            problems.append("upstream engine failures (see attempts)")
        if any(a.get("invalid_rows") for a in attempts):
            problems.append("unusable provider rows")
        if any(a.get("incomplete_results") for a in attempts):
            problems.append("provider marked results incomplete")
        if entry["skipped"] or problems:
            gaps[name] = entry["skipped"] or ", ".join(problems)
    deferred = [(name, a["query"]) for name, entry in ledger.items() for a in entry["attempts"]
                if a["requests"] and a["requests"][-1]["via"] == "scheduler"]
    deferred += [("google_app", q) for q in phone["deferred"]]
    remaining = [dict(route=name, query=q) for name, q in dict.fromkeys([*pending, *waiting, *deferred])]
    report = {"query": seed, "run": rid, "stop_reason": stop, "rounds": rounds, "routes": ledger,
              "sources": rows, "dedupe": dedupe, "pages": pages, "actions": actions,
              "not_covered": {"routes": gaps, "untried": remaining, "unopened_pages": list(dict.fromkeys([*unvisited_pages, *(u for k, u in reference_reads.items() if k not in opened)])),
                              "failed_pages": [p for p in pages if p.get("error")],
                              "scope": "Only the first result page, up to the configured hit limit, was followed per query. "
                                       "The unindexed, private, and dead long tail is never fully reachable."},
              "expansion_filter_counts": dict(filtered), "result_limit": limit}
    store.update_run(rid, status="done", stop_reason=stop, spent=time.time() - start, state={"coverage": report})
    return report


def render(report):
    lines = [f"Coverage for {report['query']}", f"Run {report['run']}   Stop: {report['stop_reason']}",
             "Rounds: " + ", ".join(f"{r['round']} (+{r['new_sources']}{'' if r['complete'] else ', partial'})" for r in report["rounds"])]
    for name, entry in report["routes"].items():
        lines.append(f"\n{name}  {entry['unique_sources']} sources, {entry['queries_attempted']} queries. {entry['skipped'] or entry['limit']}")
        if entry["limit"] and entry["skipped"]:
            lines.append("  " + entry["limit"])
        for a in entry["attempts"]:
            lines.append(f"  {a['query']} — {a['outcome']}, {a['hits']} hits; " + json.dumps(
                {k: v for k, v in a.items() if k not in ('query', 'hits', 'outcome', 'limit_note')}, ensure_ascii=False))
    lines += ["\nSources"]
    for row in report["sources"]:
        lines.append(f"  {row['title'] or row['url']}  {row['url']}  [{', '.join(row['routes'] + row['engines'])}]")
    lines += ["Dedupe " + json.dumps(report["dedupe"]), "\nNOT covered", json.dumps(report["not_covered"], indent=2, ensure_ascii=False)]
    return "\n".join(lines)
