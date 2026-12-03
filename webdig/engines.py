"""Discovery through public web interfaces. No API keys; every engine is a URL a browser could load.

Each engine is data: a URL template, an optional CSS item selector, and a link pattern. Parsing is
three-tiered so that markup drift degrades instead of breaking:
  1. CSS selectors (item / title / snippet)      2. link_pattern over all anchors
  3. generic: outbound links with real titles.
`webdig doctor --live` reports which engines answer from your network."""
from __future__ import annotations
import base64, json, re, time
from xml.etree import ElementTree
from dataclasses import dataclass, field, asdict
from urllib.parse import quote, quote_plus, urlsplit, parse_qs, unquote
from bs4 import BeautifulSoup
from . import config, fetch as F
from .document import canonical_url

@dataclass
class Engine:
    name: str
    kind: str                       # general | scholarly | technical | government | data | archive | code | reference
    url: str                        # {q} = url-encoded query
    method: str = "GET"
    data: dict = field(default_factory=dict)     # POST form; values may contain {q}
    transport: str = "auto"         # auto | http | browser
    item: str = ""                  # CSS selector for one result
    title: str = "a"                # CSS selector (inside item) for the title link
    heading: str = ""               # optional actual title inside an otherwise noisy result card
    snippet: str = ""
    link_pattern: str = ""          # regex a result URL must match (tier 2)
    topics: list[str] = field(default_factory=list)
    note: str = ""
    special: str = ""               # name of a custom parser
    max_terms: int = 0              # >0: site search that wants a few keywords, not a sentence
    min_delay: float = 0.0          # extra seconds between queries (sites that rate-limit search)

@dataclass
class Hit:
    title: str
    url: str
    snippet: str = ""
    engine: str = ""
    rank: int = 0
    query: str = ""
    intent: str = "support"         # support | counter | origin | forward | backward
    upstream_engines: list[str] = field(default_factory=list)

G, S, T, GOV, D, A = "general", "scholarly", "technical", "government", "data", "archive"
BUILTIN: list[Engine] = [
    # ---- general web (selectors cross-checked against ddgs 9.x and SearXNG sources, Nov 2026)
    Engine("ddg_browser", G, "https://html.duckduckgo.com/html/?q={q}", transport="browser",
           item="div.result, div.web-result", title="a.result__a", snippet=".result__snippet", min_delay=3),
    Engine("ddg_html", G, "https://html.duckduckgo.com/html/", "POST", {"q": "{q}", "b": ""},
           item="div.result, div.web-result", title="a.result__a, h2 a", snippet=".result__snippet"),
    Engine("ddg_lite", G, "https://lite.duckduckgo.com/lite/", "POST", {"q": "{q}"},
           item="", title="a.result-link", link_pattern=r"^https?://(?!([\w-]+\.)?duckduckgo\.com)"),
    Engine("mojeek", G, "https://www.mojeek.com/search?q={q}", item="ul.results-standard > li",
           title="h2 a", snippet="p.s", note="independent index"),
    Engine("bing", G, "https://www.bing.com/search?q={q}", item="li.b_algo", title="h2 a", snippet="p"),
    Engine("brave", G, "https://search.brave.com/search?q={q}", transport="browser", min_delay=3, item="div.snippet[data-type=web], div.snippet",
           title="a[href^='http']", snippet=".snippet-description, .snippet-content, div.content"),
    Engine("google_browser", G, "https://www.google.com/search?hl=en&q={q}", transport="browser", min_delay=4,
           title="a:has(h3)", note="public Google results in isolated Chrome"),
    Engine("seznam_browser", G, "https://search.seznam.cz/?q={q}", transport="browser", min_delay=3,
           title="h3 a[data-e-a=heading], a[data-e-a=heading]:has(h3)", note="independent web index; useful fallback"),
    Engine("yahoo_jp", G, "https://search.yahoo.co.jp/search?p={q}", transport="http", min_delay=2,
           item="div.sw-Card.Algo", title="a.sw-Card__titleInner:has(h3)", heading="h3",
           snippet=".sw-Card__summary", note="public Yahoo Japan web results, including English sources"),
    Engine("marginalia", G, "https://marginalia-search.com/search?query={q}", note="small-web index; good for obscure pages"),
    Engine("mwmbl", G, "https://mwmbl.org/?q={q}", transport="http",
           item="main > a[href^=http]:has([data-slot=card])", heading=".text-lg", snippet="p",
           note="independent, open-source web index"),
    Engine("wiby", G, "https://wiby.me/?q={q}", transport="http", item="blockquote",
           title="a.tlink", snippet="p:not(.url)", note="small-web index"),
    Engine("usenix", S, "https://www.usenix.org/search/site/{q}", transport="http",
           item="li:has(> h3.title)", title="h3.title a[href*='/presentation/'], h3.title a[href*='/legacy/events/']", snippet=".search-snippet",
           topics=["cs"], note="USENIX public proceedings index"),
    # ---- scholarly web interfaces
    Engine("arxiv", S, "https://arxiv.org/search/?query={q}&searchtype=all&abstracts=show&order=-announced_date_first&size=50",
           item="li.arxiv-result", title="p.list-title a", snippet="span.abstract-full, p.abstract",
           min_delay=3, topics=["cs", "physics", "math", "stats"], special="arxiv"),
    Engine("pubmed", S, "https://pubmed.ncbi.nlm.nih.gov/?term={q}", item="article.full-docsum",
           title="a.docsum-title", snippet=".full-view-snippet, .docsum-journal-citation", topics=["biomed"]),
    Engine("pmc", S, "https://pmc.ncbi.nlm.nih.gov/search/?term={q}", link_pattern=r"/articles/PMC\d+", topics=["biomed"],
           note="open full text"),
    Engine("europepmc", S, "https://europepmc.org/search?query={q}", transport="browser",
           link_pattern=r"europepmc\.org/(article|abstract)/", topics=["biomed"]),
    Engine("biorxiv", S, "https://www.biorxiv.org/search/{q}", link_pattern=r"/content/10\.\d{4}/", topics=["biomed"]),
    Engine("crossref", S, "https://search.crossref.org/search/works?q={q}&from_ui=yes", item="td.item-data",
           title="a[href*='doi.org']", snippet="p.lead, p.extra", link_pattern=r"doi\.org/10\.", topics=["scholarly"],
           note="DOI registry search page"),
    Engine("semantic_scholar", S, "https://www.semanticscholar.org/search?q={q}", transport="browser",
           link_pattern=r"semanticscholar\.org/paper/", topics=["scholarly", "cs"]),
    Engine("dblp", S, "https://dblp.org/search/publ?q={q}", max_terms=4, item="li.entry", title="a[href*='/rec/'], nav.publ div.head a", heading="cite .title",
           snippet="cite", topics=["cs"]),
    Engine("google_scholar", S, "https://scholar.google.com/scholar?q={q}&hl=en", transport="browser",
           item="div.gs_ri", title="h3 a", snippet="div.gs_rs", topics=["scholarly"],
           note="disabled by default: blocks automation quickly"),
    Engine("osti", S, "https://www.osti.gov/search/semantic:{q}", link_pattern=r"osti\.gov/(biblio|servlets/purl)/\d+",
           topics=["energy", "physics"], note="US DOE technical reports"),
    Engine("hal", S, "https://hal.science/search/index?q={q}", link_pattern=r"hal\.science/[a-z]+-\d{6,}", topics=["scholarly"]),
    Engine("nature_search", S, "https://www.nature.com/search?q={q}", transport="http",
           item="article.c-card", title="h3.c-card__title a", snippet=".c-card__body", topics=["ecology", "biomed"],
           note="Nature Portfolio's public article search"),
    Engine("nerc_archive", S, "https://nora.nerc.ac.uk/cgi/search/simple?q={q}", transport="http",
           item="div.ep_search_result", title="p a[href*='/id/eprint/']", snippet="p", topics=["ecology", "earth"],
           note="NERC Open Research Archive, including submitted papers and reports"),
    # ---- standards, official technical documentation, code
    Engine("sqlite_docs", T, "https://www.sqlite.org/search?s=d&q={q}", max_terms=6,
           item="td > div.nounderline, div.searchresult", title="a[href]",
           topics=["sqlite"], note="SQLite's own documentation index"),
    Engine("ietf", T, "https://datatracker.ietf.org/doc/search?name={q}&rfcs=on&activedrafts=on&sort=", max_terms=4,
           link_pattern=r"/doc/(html/)?(rfc\d+|draft-[\w-]+)/?$", topics=["standards", "network"]),
    Engine("nist", T, "https://csrc.nist.gov/publications/search?keywords-lg={q}&sortBy-lg=relevance", max_terms=4,
           link_pattern=r"csrc\.nist\.gov/(pubs|publications/detail)/", topics=["standards", "security"]),
    Engine("mdn", T, "https://developer.mozilla.org/en-US/search?q={q}", transport="browser",
           link_pattern=r"developer\.mozilla\.org/en-US/docs/", topics=["web"]),
    Engine("github", "code", "https://github.com/search?q={q}&type=repositories", special="github",
           max_terms=3, min_delay=8.0, topics=["software"], note="repository search; rate-limits after ~8 queries/min"),
    # ---- government, data, archives
    Engine("federal_register", GOV, "https://www.federalregister.gov/documents/search?conditions%5Bterm%5D={q}",
           link_pattern=r"/documents/\d{4}/\d{2}/\d{2}/", topics=["policy", "law"]),
    Engine("govinfo", GOV, "https://www.govinfo.gov/app/search/%7B%22query%22%3A%22{q}%22%7D", transport="browser",
           link_pattern=r"govinfo\.gov/(app/details|content/pkg)/", topics=["policy", "law"]),
    Engine("data_gov", D, "https://catalog.data.gov/dataset?q={q}", max_terms=4, item="div.dataset-content, li.dataset-item",
           title="h3 a", snippet="div.notes, p", link_pattern=r"catalog\.data\.gov/dataset/", topics=["data"]),
    Engine("zenodo", D, "https://zenodo.org/search?q={q}", transport="browser", link_pattern=r"zenodo\.org/records?/\d+",
           topics=["data", "scholarly"]),
    Engine("archive_org", A, "https://archive.org/search?query={q}", transport="browser",
           link_pattern=r"archive\.org/details/", topics=["history"]),
    Engine("hathitrust", A, "https://babel.hathitrust.org/cgi/ls?q1={q}&anyall1=phrase&lmt=ft", transport="auto",
           link_pattern=r"hathitrust\.org/(cgi/pt\?id=|Record/)", topics=["history"], note="full-text search of scanned books"),
    Engine("wikipedia", "reference", "https://en.wikipedia.org/w/index.php?search={q}&fulltext=1&ns0=1",
           item="li.mw-search-result", title=".mw-search-result-heading a", snippet=".searchresult",
           note="leads and terminology only; never cited as evidence"),
]

def registry() -> dict[str, Engine]:
    cfg = config.load()
    reg = {e.name: e for e in BUILTIN}
    for name, spec in cfg.get("engines", {}).items():
        base = asdict(reg[name]) if name in reg else {"name": name, "kind": "general", "url": ""}
        base.update(spec)
        base["name"] = name
        reg[name] = Engine(**base)
    if cfg["discovery"]["metadata_routes"]:
        reg["arxiv_feed"] = Engine("arxiv_feed", S,
            "https://export.arxiv.org/api/query?search_query={q}&max_results=15",
            transport="http", special="arxiv_atom", min_delay=3,
            note="optional keyless arXiv Atom export")
        reg["crossref_metadata"] = Engine("crossref_metadata", S,
            "https://api.crossref.org/works?query.bibliographic={q}&rows=15",
            transport="http", special="crossref_json", min_delay=2,
            note="optional keyless Crossref metadata search")
    if cfg["discovery"].get("searxng_url"):
        reg["searxng"] = Engine("searxng", G, cfg["discovery"]["searxng_url"].rstrip("/") + "/search?q={q}&format=json",
                                transport="http", special="searxng_json", note="your local SearXNG")
    if cfg["android"]["enabled"]:
        reg["google_app"] = Engine("google_app", G, "android-app://com.google.android.googlequicksearchbox", transport="phone",
                                   special="phone", note="Google app on your USB phone; request it by name; paced and capped")
    for name in cfg["discovery"].get("disabled", []):
        reg.pop(name, None)
    return reg

# ---------------------------------------------------------------- parsing
_REDIR_KEYS = ("uddg", "u", "url", "q", "target", "RU")
_JUNK = re.compile(r"(^$|^(sign in|log ?in|next|previous|more|images|videos|news|maps|settings|privacy|terms|help|about"
                   r"|feedback|cached|similar|translate|share|menu|home|skip to .*)$)", re.I)

def unwrap(href: str, base: str) -> str:
    """Undo result-link redirects (DDG uddg=, Bing ck/a base64, Yahoo RU=, generic ?url=)."""
    href = F.absolutize(base, href)
    u = urlsplit(href)
    host = u.netloc.lower()
    if "bing.com" in host and u.path.startswith("/ck/a"):
        v = parse_qs(u.query).get("u", [""])[0]
        if v.startswith("a1"):
            try:
                return base64.urlsafe_b64decode(v[2:] + "=" * (-len(v[2:]) % 4)).decode()
            except Exception:
                return href
    if "/RU=" in href:
        m = re.search(r"/RU=([^/]+)/", href)
        if m:
            return unquote(m.group(1))
    if host == urlsplit(base).netloc.lower() or "duckduckgo.com" in host:
        qs = parse_qs(u.query)
        for k in _REDIR_KEYS:
            v = qs.get(k, [""])[0]
            if v.startswith("http"):
                return v
    return href

def _words(s: str) -> list[str]:
    return [w for w in re.findall(r"[^\W_]{3,}", (s or "").lower()) if w not in ("the", "and", "for", "with", "from", "that", "this", "what", "does", "are", "was")]



def shape_query(e: Engine, query: str) -> str:
    """Keyword-style site searches get the few most specific words: proper nouns first."""
    if not e.max_terms or query.startswith('"'):
        return query
    words = re.findall(r"[^\W_]+(?:[-.][^\W_]+)*", query)
    from .rank import STOP
    keep = [w for w in words if w.lower() not in STOP and len(w) > 2]
    proper = [w for i, w in enumerate(keep) if w[:1].isupper() and (i > 0 or len(keep) == 1 or w.isupper())]
    rest = [w for w in keep if w not in proper]
    out = list(dict.fromkeys(proper + rest))[: e.max_terms]
    return " ".join(out) or query

def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()

def parse(engine: Engine, html: str, base: str, query: str = "") -> tuple[list[Hit], str]:
    """Returns (hits, tier used). Tiers 2 and 3 only keep links that share a word with the query,
    so an empty result page cannot turn into a list of navigation links."""
    if engine.special == "arxiv_atom":
        try:
            root = ElementTree.fromstring(html)
        except ElementTree.ParseError:
            return [], "unrecognized"
        atom = "{http://www.w3.org/2005/Atom}"
        if root.tag != atom + "feed":
            return [], "unrecognized"
        hits = []
        for entry in root.findall(atom + "entry"):
            url = entry.findtext(atom + "id", "")
            title = _clean(entry.findtext(atom + "title", ""))
            if title and re.fullmatch(r"https?://arxiv\.org/abs/[A-Za-z0-9./-]+", url):
                hits.append(Hit(title, "https://" + url.split("://", 1)[1],
                                _clean(entry.findtext(atom + "summary", ""))[:500], engine.name, len(hits) + 1))
        empty = root.findtext("{http://a9.com/-/spec/opensearch/1.1/}totalResults") == "0"
        return hits, ("atom" if hits else "explicit-empty" if empty and not root.findall(atom + "entry") else "unrecognized")
    if engine.special == "crossref_json":
        try:
            rows = json.loads(html)["message"]["items"]
            if not isinstance(rows, list):
                return [], "unrecognized"
            hits = [Hit(row["title"][0], row["URL"], engine=engine.name, rank=i)
                    for i, row in enumerate(rows, 1)
                    if isinstance(row, dict) and isinstance(row.get("title"), list) and row["title"]
                    and isinstance(row["title"][0], str) and str(row.get("URL", "")).startswith("https://")]
            return hits, ("metadata" if hits else "unrecognized" if rows else "explicit-empty")
        except (ValueError, TypeError, KeyError):
            return [], "unrecognized"
    if engine.special == "github":
        hits = _parse_github(html)
        return hits, ("embedded-json" if hits else "none")
    soup = BeautifulSoup(html, "lxml")
    own = urlsplit(base).netloc.lower().removeprefix("www.")
    pat = re.compile(engine.link_pattern) if engine.link_pattern else None
    hits: list[Hit] = []
    seen: set[str] = set()
    qtok = set(_words(query))

    def add(title: str, href: str, snippet: str = "", strict: bool = False) -> None:
        url = unwrap(href, base)
        if not url.startswith("http") or _JUNK.match(_clean(title)):
            return
        if strict and qtok and not (qtok & set(_words(f"{title} {snippet} {url}"))):
            return
        if "duckduckgo.com/y.js" in url or "bing.com/aclick" in url:
            return
        c = canonical_url(url)
        if c in seen:
            return
        seen.add(c)
        hits.append(Hit(_clean(title)[:300], url, _clean(snippet)[:500], engine.name, len(hits) + 1))

    if engine.item:                                        # tier 1
        for it in soup.select(engine.item):
            a = it if it.name == "a" else it.select_one(engine.title) if engine.title else it.find("a", href=True)
            if not a or not a.get("href"):
                continue
            heading = engine.heading or ("p.title" if engine.special == "arxiv" else "")
            title = ((it.select_one(heading) or a) if heading else a).get_text(" ")
            sn = it.select_one(engine.snippet) if engine.snippet else None
            add(title, a["href"], sn.get_text(" ") if sn else "")
        if hits:
            return hits, "selectors"
    if engine.title and engine.title != "a" and not engine.item:
        for a in soup.select(engine.title):
            if a.get("href"):
                add(a.get_text(" "), a["href"])
        if hits:
            return hits, "selectors"
    if pat:                                                # tier 2
        for a in soup.find_all("a", href=True):
            href = unwrap(a["href"], base)
            t = _clean(a.get_text(" "))
            if pat.search(href) and len(t) >= 8:
                par = a.find_parent(["li", "article", "tr", "div"])
                add(t, href, par.get_text(" ")[:400] if par else "", strict=True)
        if hits:
            return hits, "link-pattern"
    if engine.name in ("usenix", "arxiv", "mwmbl", "wiby", "dblp"):
        return [], "none"
    for a in soup.find_all("a", href=True):                # tier 3
        href = unwrap(a["href"], base)
        t = _clean(a.get_text(" "))
        h = urlsplit(href).netloc.lower().removeprefix("www.")
        if href.startswith("http") and h and not (h == own or h.endswith("." + own) or own.endswith("." + h)) \
                and len(t) >= 15 and len(t.split()) >= 3:
            par = a.find_parent(["li", "article", "div", "td"])
            add(t, href, par.get_text(" ")[:400] if par else "", strict=True)
    return hits, ("generic" if hits else "none")

def _parse_github(html: str) -> list[Hit]:
    hits = []
    for m in re.finditer(r'<script type="application/json"[^>]*>(.*?)</script>', html, re.S):
        if '"hl_name"' not in m.group(1):
            continue
        try:
            payload = json.loads(m.group(1))
        except ValueError:
            continue
        stack = [payload]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                if "hl_name" in o and isinstance(o.get("repo"), dict):
                    r = o["repo"].get("repository", {})
                    name = f"{r.get('owner_login', '')}/{r.get('name', '')}"
                    desc = re.sub(r"<[^>]+>", "", o.get("hl_trunc_description") or "")
                    if "/" in name.strip("/"):
                        hits.append(Hit(name, "https://github.com/" + name, desc, "github", len(hits) + 1))
                else:
                    stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(reversed(o))
    return hits

def outcome(response: F.Fetched) -> str:
    error = response.error
    if response.via == "scheduler":
        return error
    if error == "rate-limited" or response.status == 429 or (response.status == 403 and response.rate_remaining == 0):
        return "rate-limited"
    if response.status >= 500:
        return "upstream-error"
    if response.blocked or error == "robots-disallowed":
        return "access-blocked"
    if error.startswith("browser-"):
        return "browser-error"
    if error in ("deadline", "timeout"):
        return error
    if error:
        return "http-error" if response.status else "connection-error"
    return "ok"


def search(name: str, query: str, limit: int | None = None, deadline: float | None = None) -> dict:
    e = registry().get(name)
    out = {"engine": name, "query": query, "hits": [], "tier": "none", "via": "", "status": 0,
           "error": "", "elapsed": 0, "retry_after_seconds": 0, "attempts": [], "outcome": "unknown-engine"}
    if not e:
        out["error"] = f"unknown engine {name!r}"
        return out
    if e.special in ("searxng_json", "phone"):
        from . import routes
        started = time.time()
        result = routes.run(name, query, limit or config.load()["discovery"]["max_results"], deadline)
        diag = result["diagnostics"]
        last = (diag["requests"] or [{}])[-1]
        state = {"ok": "ok", "empty": "explicit-empty", "blocked": "access-blocked", "challenge": "access-blocked",
                 "cooldown": "access-blocked", "quota": "access-blocked",
                 "local-service-down": "local-service-down"}.get(result["outcome"], "upstream-error")
        out.update(sent=query, outcome=state, elapsed=round(time.time() - started, 2), via=last.get("via", ""),
                   status=last.get("status", 0), error=diag.get("error") or diag.get("detail") or last.get("error", "") or (state if state in ("access-blocked", "upstream-error", "local-service-down") else ""),
                   retry_after_seconds=diag.get("retry_after_seconds", 0), attempts=diag["requests"],
                   tier="json", unresponsive_engines=diag.get("unresponsive_engines", []))
        out["hits"] = [Hit(h["title"], h["url"], h["snippet"], name, i, query, upstream_engines=h.get("engines", []))
                       for i, h in enumerate(result["hits"], 1)]
        return out
    sent = out["sent"] = shape_query(e, query)
    encoded = quote_plus(sent) if "?" in e.url.split("{q}")[0] else quote(sent, safe="")
    if e.special == "arxiv_atom":
        tokens = re.findall(r'"[^"]+"|[^\W_]+(?:[-.][^\W_]+)*', sent)
        encoded = quote_plus(" AND ".join("all:" + term for term in tokens))
    url = e.url.replace("{q}", encoded)
    data = {k: v.replace("{q}", sent) for k, v in e.data.items()} if e.method == "POST" else None
    t0 = time.time()
    transports = ["http", "browser"] if e.transport == "auto" else [e.transport]
    for transport in transports:
        r = F.fetch(url, method=e.method, data=data, transport=transport, deadline=deadline, wayback=False,
                    local_search=name == "searxng", search_spacing=e.min_delay)
        state = outcome(r)
        hits, tier = [], "none"
        if state == "ok":
            body = r.text()
            hits, tier = parse(e, body, r.final_url or url, sent)
            if hits and name in ("bing", "marginalia", "wiby") and len(_words(sent)) >= 2:
                from .rank import tokens
                terms = set(tokens(sent))
                hits = [h for h in hits if len(terms & set(tokens(f"{h.title} {h.snippet} {h.url}"))) >= min(2, len(terms))]
                if not hits:
                    state = "off-topic-results"
            if not hits and state == "ok":
                # Only a standalone empty-state message or an explicit structured count is conclusive.
                state = "explicit-empty" if tier == "explicit-empty" else "unrecognized-response"
                if not e.special.endswith(("_atom", "_json")):
                    soup = BeautifulSoup(body, "lxml")
                    for hidden in soup.select("script, style, template, [hidden], [aria-hidden=true]"):
                        hidden.decompose()
                    empty = re.compile(r"^(no results(?: found)?|no matches found|your search yielded no results|produced no results)[.!]?$", re.I)
                    if any(empty.fullmatch(t) for t in soup.stripped_strings):
                        state = "explicit-empty"
        attempt = {"url": url, "via": r.via, "status": r.status, "outcome": state, "detail": r.error,
                   "retry_after_seconds": r.retry_after_seconds}
        out["attempts"].append(attempt)
        out.update(outcome=state, via=r.via, status=r.status, notes=r.notes, tier=tier,
                   error="" if state in ("ok", "explicit-empty") else r.error or state,
                   retry_after_seconds=r.retry_after_seconds, rate_remaining=r.rate_remaining)
        if state != "unrecognized-response" or e.special or not config.load()["fetch"]["browser_fallback"]:
            break
    for h in hits:
        h.query = query
    out["hits"] = hits[:limit or config.load()["discovery"]["max_results"]]
    out["elapsed"] = round(time.time() - t0, 2)
    return out


def diagnostics(res: dict) -> dict:
    return {k: res[k] for k in ("engine", "tier", "via", "status", "error", "elapsed", "outcome",
                                "retry_after_seconds", "rate_remaining", "attempts", "sent", "unresponsive_engines") if k in res} | {"hits": len(res["hits"])}

def by_kind(kind: str) -> list[str]:
    return [n for n, e in registry().items() if e.kind == kind]
