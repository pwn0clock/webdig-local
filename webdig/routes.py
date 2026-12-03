"""Keyless discovery adapters. A response without a recognized schema is never an empty search."""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from . import config, fetch, safety, search_health


@dataclass(frozen=True)
class Route:
    base: str
    group: str = "text"
    spacing: float = 1
    limit_note: str = ""


ROUTES = {
    "github": Route("https://api.github.com/search/repositories", spacing=6.1),
    "hn": Route("https://hn.algolia.com/api/v1/search"),
    "stackexchange": Route("https://api.stackexchange.com/2.3/search/advanced",
                           limit_note="Stack Overflow site only"),
    "npm": Route("https://registry.npmjs.org/-/v1/search"),
    "mwmbl": Route("https://api.mwmbl.org/api/v2/search/", limit_note="Anonymous IP quota: 1/s and 1,000/month"),
    "searxng": Route(""),
    "marginalia": Route("https://api2.marginalia-search.com/search", spacing=6,
                        limit_note="Shared public integration key; throughput is not guaranteed"),
    "wiby": Route("https://wiby.me/json/", spacing=3, limit_note="Hand-curated index of small independent sites"),
    "google_app": Route("android-app://com.google.android.googlequicksearchbox", spacing=20,
                        limit_note="Google app on the owner's USB phone; capped per run and per day; leads only"),
    "pypi": Route("https://pypi.org/pypi/", "package"),
    "crossref": Route("https://api.crossref.org/works", "academic", 2),
    "openalex": Route("https://api.openalex.org/works", "academic", 1,
                     "Only the first page is searched; cursor paging past it requires a key"),
    "semantic_scholar": Route("https://api.semanticscholar.org/graph/v1/paper/search", "academic", 3.1,
                             "Anonymous Graph API; local ceiling ~100 requests/5 min; shared upstream capacity varies"),
    "wayback": Route("https://web.archive.org/cdx/search/cdx", "url", 2),
    "commoncrawl": Route("https://index.commoncrawl.org/", "url", 3,
                         "Newest published crawl only; exact URL lookup"),
    "archive_today": Route("https://archive.ph/", "url", 5,
                           "Best-effort public snapshot lookup; upstream quota unpublished"),
}
OMITTED = {"reddit": "Approved developer access required", "mojeek": "Search API requires a key"}
PACKAGE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,198}[A-Za-z0-9])?")


def request_url(name, query, limit, base):
    if name == "pypi":
        if not PACKAGE.fullmatch(query):
            raise ValueError("Expected an exact Python package name")
        return base + quote(query, safe="") + "/json"
    if name in ("archive_today", "wayback", "commoncrawl"):
        safety.check_url(query, config.load()["fetch"]["allow_private_hosts"], resolve=False)
        if name == "archive_today":
            return base + quote(query, safe=":/")
    params = {
        "github": {"q": query, "per_page": min(limit, 100)},
        "hn": {"query": query, "tags": "story", "hitsPerPage": limit},
        "stackexchange": {"q": query, "site": "stackoverflow", "pagesize": min(limit, 100)},
        "npm": {"text": query, "size": limit}, "mwmbl": {"q": query}, "wiby": {"q": query},
        "searxng": {"q": query, "format": "json"}, "marginalia": {"query": query, "count": min(limit, 100)},
        "crossref": {"query.bibliographic": query, "rows": limit},
        "openalex": {"search": query, "per_page": min(limit, 100)},
        "semantic_scholar": {"query": query, "fields": "title,url,externalIds", "limit": min(limit, 100)},
        "wayback": {"url": query, "output": "json", "fl": "timestamp,original", "filter": "statuscode:200", "limit": limit},
        "commoncrawl": {"url": query, "output": "json", "filter": "status:200", "pageSize": 1, "page": 0},
    }[name]
    if name == "searxng" and (upstreams := config.load()["discovery"].get("searxng_engines")):
        params["engines"] = ",".join(upstreams)
    if name == "crossref" and (email := config.load()["discovery"].get("contact_email")):
        params["mailto"] = email
    return base + "?" + urlencode(params)


def hit(title, url, snippet="", **extra):
    if not isinstance(title, str) or not isinstance(url, str):
        raise ValueError("Result missing title or URL")
    safety.check_url(url, config.load()["fetch"]["allow_private_hosts"], resolve=False)
    return {"url": url, "title": html.unescape(title.strip())[:400], "snippet": html.unescape(snippet or "")[:600], **extra}


def openalex_copies(row: dict) -> list[str]:
    locations = [loc for loc in [row.get("best_oa_location"), *(row.get("locations") or [])]
                 if isinstance(loc, dict) and loc.get("is_oa") is True]
    access = row.get("open_access") or {}
    urls = [loc.get("pdf_url") for loc in locations]
    if access.get("is_oa") is True:
        urls.append(access.get("oa_url"))
    urls.extend(loc.get("landing_page_url") for loc in locations)
    copies = []
    for url in urls:
        if isinstance(url, str) and url != row.get("doi") and url not in copies:
            try:
                safety.check_url(url, config.load()["fetch"]["allow_private_hosts"], resolve=False)
            except ValueError:
                continue
            copies.append(url)
            if len(copies) == 4:
                break
    return copies


def decode_row(name, row):
    if name == "github":
        return hit(row["full_name"], row["html_url"], row.get("description"))
    if name == "hn":
        return hit(row["title"], row.get("url") or "https://news.ycombinator.com/item?id=" + row["objectID"])
    if name == "stackexchange":
        return hit(row["title"], row["link"])
    if name == "npm":
        pkg = row["package"]
        return hit(pkg["name"], pkg["links"]["npm"], pkg.get("description"))
    if name == "pypi":
        return hit(row["name"], row["package_url"], row.get("summary"))
    if name == "crossref":
        return hit(row["title"][0], row["URL"])
    if name == "openalex":
        return hit(row["display_name"], row.get("doi") or row["id"], copy_urls=openalex_copies(row))
    if name == "semantic_scholar":
        doi = (row.get("externalIds") or {}).get("DOI")
        return hit(row["title"], "https://doi.org/" + doi if doi else row["url"])
    if name == "wiby":
        return hit(row["Title"], row["URL"], row.get("Snippet"))
    if name == "searxng":
        upstream = row.get("engines") or [row.get("engine")]
        return hit(row["title"], row["url"], row.get("content"), engines=[x for x in upstream if isinstance(x, str)])
    return hit(row["title"], row["url"], row.get("description") or row.get("content"))


def decode(name, response, query, diagnostics):
    if name == "archive_today":
        soup = BeautifulSoup(response.text(), "lxml")
        # An exact-URL lookup can redirect to a capture or list multiple captures.
        # Ignore examples, navigation and unrelated snapshots elsewhere on the page.
        urls = [response.final_url]
        for card in soup.select(".TEXT-BLOCK, .THUMBS-BLOCK"):
            links = card.select("a[href]")
            if any(a.get_text(strip=True).rstrip("/") == query.rstrip("/") or
                   a["href"].rstrip("/") == query.rstrip("/") for a in links):
                urls.extend(urljoin(response.final_url, a["href"]) for a in links)
        captures = [url for url in urls if urlsplit(url).hostname in ("archive.ph", "archive.today", "archive.is")
                    and re.fullmatch(r"/(?:[a-zA-Z0-9]{5}|\d{14}/.+)", urlsplit(url).path)
                    and urlsplit(url).path not in ("/about", "/share")]
        if captures:
            return [hit("", query, captures=list(dict.fromkeys(captures)))]
        if re.search(r"no (?:results|snapshots) (?:found|have been saved)", soup.get_text(" ", strip=True), re.I):
            return []
        raise ValueError("Unrecognized archive lookup page")
    if name in ("commoncrawl", "wayback"):
        if name == "wayback":
            data = json.loads(response.body)
            if not isinstance(data, list) or (data and data[0] != ["timestamp", "original"]):
                raise ValueError("Unexpected CDX fields")
            return [hit("", original, captures=[f"https://web.archive.org/web/{timestamp}/{original}"])
                    for timestamp, original in data[1:]]
        return [hit("", r["url"], crawl_records=[{k: r[k] for k in ("timestamp", "filename", "offset", "length")}])
                for line in response.text().splitlines() if line.strip() for r in [json.loads(line)]]
    data = json.loads(response.body)
    if name == "searxng":
        diagnostics["unresponsive_engines"] = data.get("unresponsive_engines", [])
    if name == "stackexchange":
        diagnostics.update({k: data[k] for k in ("backoff", "quota_remaining", "has_more") if k in data})
    if name in ("marginalia", "mwmbl", "github"):
        diagnostics.update({k: data[k] for k in ("license", "monthly_limit", "monthly_usage", "incomplete_results") if k in data})
    if name == "wiby":
        rows = data
    elif name == "crossref":
        rows = data["message"]["items"]
    elif name == "pypi":
        rows = [data["info"]]
    else:
        key = {"github": "items", "hn": "hits", "stackexchange": "items", "npm": "objects",
               "semantic_scholar": "data"}.get(name, "results")
        rows = data[key]
    if not isinstance(rows, list):
        raise ValueError("Expected a result list")
    hits = []
    for row in rows:
        try:
            hits.append(decode_row(name, row))
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            diagnostics["invalid_rows"] = diagnostics.get("invalid_rows", 0) + 1
    if rows and not hits:
        raise ValueError("No valid rows in nonempty provider response")
    return hits


def diversify_guides(hits, query, limit):
    """Reserve part of a multi-facet result page for relevant reference works on distinct hosts."""
    if len(hits) <= limit or limit < 3 or not re.search(r"\band\b|\bguidance\b|\bbest practices\b", query, re.I):
        return hits[:limit]
    from .rank import tokens
    subject = set(tokens(re.sub(r"\b(guidance|guide|best practices)\b", "", query, flags=re.I)))
    prefix = hits[:limit - limit // 3]
    hosts = {urlsplit(h["url"]).hostname for h in prefix}
    chosen = set(range(len(prefix)))
    for i, hit in enumerate(hits[len(prefix):], len(prefix)):
        parts = urlsplit(hit["url"])
        label = hit["title"] + " " + re.sub(r"[-_/]", " ", parts.path)
        if (parts.hostname not in hosts and re.search(r"\b(guides?|handbook|manual|best practices|guidelines?)\b", label, re.I)
                and subject.intersection(tokens(label))):
            chosen.add(i)
            hosts.add(parts.hostname)
            if len(chosen) == limit:
                break
    for i in range(len(prefix), len(hits)):
        if len(chosen) == limit:
            break
        chosen.add(i)
    return [hits[i] for i in sorted(chosen)]


def phone(query, limit, deadline=None, pages=1):
    """Adapt a Google-app search to the route result shape. A phone failure keeps its own outcome."""
    from . import android
    found = android.search(query, limit, deadline, taps=min(android.cfg()["max_taps"], limit + 2), pages=pages)
    diag, outcome = found["diagnostics"], found["outcome"]
    waiting = outcome in ("deferred", "cooldown", "quota")
    # "phone-deferred" is deliberately not "scheduled": a busy phone must not mark the round interrupted.
    diag["requests"] = [{"url": ROUTES["google_app"].base, "status": 0, "via": "scheduler" if waiting else "phone",
                         "error": "" if outcome in ("ok", "empty") else "phone-deferred" if waiting else outcome,
                         "retry_after_seconds": diag["retry_after_seconds"]}]
    diag["unresolved"] = [{"title": u["title"], "site": u["origin"] or u["site"]} for u in found["unresolved"]]
    diag["ai_overview_seen"] = bool(found["overview"])
    return {"route": "google_app", "outcome": outcome, "hits": found["hits"], "diagnostics": diag}


def run(name, query, limit, deadline=None):
    if name == "google_app":
        return phone(query, limit, deadline)
    route = ROUTES[name]
    cfg = config.load()["discovery"]
    diagnostics = {"query": query, "requests": [], "limit_note": route.limit_note}
    result = {"route": name, "outcome": "error", "hits": [], "diagnostics": diagnostics}
    headers = {"User-Agent": "Webdig/0.4.0" + (" (mailto:" + cfg["contact_email"] + ")" if cfg.get("contact_email") else "")}
    if name == "marginalia":
        headers["API-Key"] = "public"
    tor = name in cfg.get("tor_routes", [])

    def get(url):
        response = fetch.fetch(url, transport="auto" if name == "archive_today" and not tor else "http", local_search=name == "searxng", deadline=deadline,
                               wayback=False, search_spacing=route.spacing, headers=headers,
                               structured=name != "archive_today", tor_port=cfg.get("tor_port", 9050) if tor else None)
        diagnostics["requests"].append({"url": url, "status": response.status, "via": response.via,
                                       "error": response.error, "retry_after_seconds": response.retry_after_seconds})
        diagnostics["retry_after_seconds"] = response.retry_after_seconds
        if response.status in (401, 403, 429) or response.error in ("rate-limited", "access-blocked", "robots-disallowed") or (
            response.blocked and response.status < 500) or (name == "commoncrawl" and response.status == 503):
            result["outcome"] = "blocked"
        if response.status == 503 and (response.retry_after_seconds and any(
            s.startswith("Retry-After:") for s in response.notes) or fetch.looks_blocked(200, response.body)):
            result["outcome"] = "blocked"
        if name == "stackexchange" and response.status >= 400:
            try:
                problem = json.loads(response.body)
            except ValueError:
                problem = {}
            if isinstance(problem, dict) and problem.get("error_name") in ("throttle_violation", "temporarily_unavailable"):
                result["outcome"] = "blocked"
                delay = int(problem.get("backoff", 60))
                search_health.defer(urlsplit(url).netloc, "rate-limited", delay)
                diagnostics["retry_after_seconds"] = delay
        if name == "commoncrawl" and response.status == 503:
            search_health.defer(urlsplit(url).netloc, "rate-limited", response.retry_after_seconds or 60)
        return response

    try:
        base = route.base
        if tor:
            if name in ("commoncrawl", "searxng"):
                raise ValueError("This route must use a direct connection")
            if config.load()["fetch"]["allow_private_hosts"]:
                raise ValueError("Tor requires the public destination guard")
            if not isinstance(cfg.get("tor_port", 9050), int) or not 1 <= cfg.get("tor_port", 9050) <= 65535:
                raise ValueError("Expected a local Tor SOCKS port from 1 to 65535")
            import socks  # installed by the tor extra
            diagnostics["transport"] = "local Tor SOCKS5; public destination pinned locally"
        if name == "searxng":
            base = safety.check_local_service(cfg["searxng_url"]).rstrip("/") + "/search"
        if name == "commoncrawl":
            catalog = get(urljoin(base, "collinfo.json"))
            if not catalog.ok:
                return result
            collection = json.loads(catalog.body)[0]["id"]
            if not re.fullmatch(r"CC-MAIN-\d{4}-\d{2}", collection):
                raise ValueError("Invalid collection identifier")
            diagnostics["collection"] = collection
            base = urljoin(base, collection + "-index")
        response = get(request_url(name, query, limit, base))
        if name == "searxng" and not response.status and response.via != "scheduler" and response.error not in ("deadline", "timeout"):
            result["outcome"] = "local-service-down"
            diagnostics["error"] = f"No SearXNG instance answers at {cfg['searxng_url']}. Start it or correct discovery.searxng_url."
            return result
        if response.status == 404 and name == "pypi":
            if json.loads(response.body).get("message", "").lower() == "not found":
                result["outcome"] = "empty"
            return result
        if response.status == 404 and name == "commoncrawl":
            if "no captures found" in json.loads(response.body).get("message", "").lower():
                result["outcome"] = "empty"
            return result
        if not response.ok:
            if response.status == 200 and not response.error and not response.body and name == "commoncrawl":
                diagnostics["error"] = "Missing index response body"
            return result
        hits = decode(name, response, query, diagnostics)
        diagnostics["returned"] = len(hits)
        if name == "searxng" and re.search(r"\b(specification|standard|technical report)\b", query, re.I):
            # Preserve upstream order within each tier. Rank primary-document candidates
            # before clipping the JSON response; incidental mentions in snippets do not qualify.
            from .rank import tokens
            subject = set(tokens(re.sub(r"\b(technical|report|specification|standard)\b", "", query, flags=re.I)))
            def document_candidate(item):
                title_path = item["title"] + " " + urlsplit(item["url"]).path.replace("-", " ")
                genre = re.search(r"specification|\bstandard\b|technical report", title_path, re.I)
                return bool(genre and subject.intersection(tokens(title_path + " " + item["snippet"])))
            hits.sort(key=document_candidate, reverse=True)
        elif name == "searxng":
            hits = diversify_guides(hits, query, limit)
        result.update(outcome="ok" if hits else "empty", hits=hits[:limit])
        if not hits and (failures := diagnostics.get("unresponsive_engines")):
            result["outcome"] = "blocked" if all(re.search("captcha|block|denied|429|too many|suspend", str(f), re.I)
                                                  for f in failures) else "error"
        if name == "stackexchange" and diagnostics.get("backoff") and response.via != "cache":
            delay = int(diagnostics["backoff"])
            search_health.defer(urlsplit(base).netloc, "rate-limited", delay)
            diagnostics["retry_after_seconds"] = delay
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, OSError, ImportError) as exc:
        diagnostics["error"] = str(exc)
    return result


def local_search_status() -> str:
    """One line for `doctor`: whether the configured local SearXNG instance answers."""
    url = config.load()["discovery"].get("searxng_url") or ""
    if not url:
        return "not configured (optional): set discovery.searxng_url to add the engines of a local SearXNG instance"
    try:
        base = safety.check_local_service(url).rstrip("/")
    except safety.UnsafeURL as exc:
        return f"misconfigured: {exc}"
    import requests
    with requests.Session() as session:
        session.trust_env = False
        try:
            status = session.get(base + "/healthz", timeout=3, allow_redirects=False).status_code
        except requests.RequestException:
            return f"unreachable at {url}: nothing answers there. Start SearXNG or correct discovery.searxng_url"
    return f"ok ({url})" if status == 200 else f"answers HTTP {status} at {url}/healthz: check that this is a SearXNG instance"
