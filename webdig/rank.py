"""Local ranking with no model: BM25 passages, source typing, stance cues, evidence grouping."""
from __future__ import annotations
import math, re
from collections import Counter
from urllib.parse import urlsplit
from .document import Doc, Block, canonical_url

STOP = set("""a an the and or but if of to in on at by for with from as is are was were be been being this that these
those it its into about over under than then so such not no nor do does did done can could should would may might must
will shall have has had having what which who whom whose when where why how there here their they them he she his her
we our you your i me my also very more most some any each other between both during before after above below up down out
off again further once only own same too s t just don now use used using say says said claim claims claimed really actually
true false whether evidence according""".split())

def tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[^\W_]+(?:[-–.][^\W_]+)*", (text or "").lower()):
        if w in STOP or len(w) < 2:
            continue
        if len(w) > 4 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out

def key_terms(text: str, n: int = 8) -> list[str]:
    """Distinct content words in their surface form (for queries); matching stems them via tokens()."""
    seen, out = set(), []
    for w in re.findall(r"[^\W_]+(?:[-–.][^\W_]+)*", (text or "").lower()):
        if w in STOP or len(w) < 2 or w in seen:
            continue
        seen.add(w)
        out.append(w)
    return out[:n]

def passages(doc: Doc, query: str, k: int = 3, min_cov: float = 0.0) -> list[dict]:
    """Top blocks for a query: BM25, plus `cov` = share of distinct query terms present in the block."""
    q = list(dict.fromkeys(tokens(query)))
    if not q or not doc.blocks:
        return []
    toks = [tokens(b.text) for b in doc.blocks]
    n = len(toks)
    avg = sum(map(len, toks)) / n or 1
    df = Counter(t for ts in toks for t in set(ts))
    in_refs = lambda b: b.section.lower().endswith(("references", "bibliography"))
    scored = []
    for b, ts in zip(doc.blocks, toks):
        if b.kind == "heading" or len(ts) < 4 or in_refs(b):
            continue
        tf = Counter(ts)
        s = 0.0
        hit = 0
        for t in q:
            if tf[t]:
                hit += 1
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(ts) / avg))
        cov = hit / len(q)
        if hit and cov >= min_cov:
            scored.append((s * (0.5 + cov), cov, b))
    scored.sort(key=lambda x: -x[0])
    return [{"block": b.i, "score": round(s, 2), "cov": round(cov, 2), "locator": b.locator(), "kind": b.kind,
             "quote": best_quote(b, q), "flags": b.flags} for s, cov, b in scored[:k]]

def best_quote(b: Block, q: list[str], limit: int = 340) -> str:
    if len(b.text) <= limit:
        return b.text
    if b.kind == "table":
        return b.text[:limit].rsplit("\n", 1)[0] or b.text[:limit]
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9“\"(\[])", b.text)
    windows = sents + [" ".join(sents[i:i + 2]) for i in range(len(sents) - 1)]
    terms = set(q)
    short = [w for w in windows if len(w) <= limit]
    out = max(short or sents, key=lambda w: len(set(tokens(w)) & terms) - 0.002 * len(w))
    return out if len(out) <= limit else out[:limit].rsplit(" ", 1)[0] or out[:limit]

# ---------------------------------------------------------------- source typing
PRIMARY_HOSTS = re.compile(r"(^|\.)(doi\.org|arxiv\.org|biorxiv\.org|medrxiv\.org|ssrn\.com|osf\.io|zenodo\.org|figshare\.com"
    r"|nature\.com|science\.org|sciencedirect\.com|springer\.com|link\.springer\.com|wiley\.com|onlinelibrary\.wiley\.com"
    r"|tandfonline\.com|sagepub\.com|journals\.sagepub\.com|cell\.com|thelancet\.com|bmj\.com|nejm\.org|jamanetwork\.com"
    r"|plos\.org|journals\.plos\.org|pnas\.org|oup\.com|academic\.oup\.com|cambridge\.org|jstor\.org|acm\.org|dl\.acm\.org"
    r"|ieee\.org|ieeexplore\.ieee\.org|usenix\.org|aclanthology\.org|openreview\.net|neurips\.cc|mlr\.press|frontiersin\.org"
    r"|mdpi\.com|elifesciences\.org|psycnet\.apa\.org|nber\.org|osti\.gov|hal\.science|europepmc\.org|semanticscholar\.org"
    r"|dataverse\.harvard\.edu|datadryad\.org|icpsr\.umich\.edu|pangaea\.de|kaggle\.com)$", re.I)
PMC = re.compile(r"(ncbi\.nlm\.nih\.gov/pmc/|pmc\.ncbi\.nlm\.nih\.gov/articles/)", re.I)
OFFICIAL_HOSTS = re.compile(r"(\.gov(\.[a-z]{2})?|\.gouv\.fr|\.europa\.eu|\.int|\.mil|(^|\.)ietf\.org|rfc-editor\.org|w3\.org|iso\.org"
    r"|itu\.int|whatwg\.org|ecma-international\.org|unicode\.org|oasis-open\.org|khronos\.org|who\.int|oecd\.org|worldbank\.org"
    r"|un\.org|imf\.org|httpwg\.org|kernel\.org|python\.org|rust-lang\.org|developer\.mozilla\.org|postgresql\.org)$", re.I)
TERTIARY_HOSTS = re.compile(r"(wikipedia\.org|wikiwand\.com|britannica\.com|quora\.com|reddit\.com|stackexchange\.com"
    r"|stackoverflow\.com|medium\.com|substack\.com|answers\.com|fandom\.com|grokipedia\.com)$", re.I)
ARCHIVE_HOSTS = re.compile(r"(archive\.org|hathitrust\.org|loc\.gov|gutenberg\.org|europeana\.eu|trove\.nla\.gov\.au|archives\.gov)$", re.I)

def source_type(url: str, doc: Doc | None = None) -> str:
    """primary | preprint | dataset | official | archive | tertiary | secondary | code | unknown (a heuristic, shown as such)."""
    u = urlsplit(url)
    host, path = u.netloc.lower().removeprefix("www."), u.path.lower()
    from . import config
    for pat, typ in config.load().get("source_types", {}).items():   # your own rules win
        if re.search(pat, url, re.I):
            return typ
    if TERTIARY_HOSTS.search(host):
        return "tertiary"
    if re.search(r"(arxiv|biorxiv|medrxiv|ssrn|osf|openreview)\.", host):
        return "preprint"
    if re.search(r"(zenodo|figshare|dataverse|datadryad|icpsr|pangaea|kaggle)\.|catalog\.data\.gov|/dataset[s/]", host + path):
        return "dataset"
    if host == "sqlite.org" and not path.startswith("/forum/"):
        return "official"
    if doc is not None:
        if doc.meta.get("genre") == "newspaper":
            return "primary"
        editorial = re.search(r"editorial|opinion|viewpoint|commentary|news|review", doc.meta.get("article_type", ""), re.I)
        if editorial or re.search(r"(?:^|[.?:]\s+)(?:viewpoint|opinion|editorial|commentary|review)\b|re.examining the evidence", doc.title, re.I):
            return "secondary"
    if PRIMARY_HOSTS.search(host) or PMC.search(url):
        return "primary"
    if OFFICIAL_HOSTS.search(host):
        return "official"
    if ARCHIVE_HOSTS.search(host):
        return "archive"
    if doc is not None:
        heads = " ".join(b.text.lower() for b in doc.blocks if b.kind == "heading")
        sci = len(re.findall(r"\b(abstract|methods?|results|discussion|references|evaluation|related work|conclusions?)\b", heads))
        if doc.meta.get("doi") or (len(doc.refs) >= 8 and sci >= 2) or (doc.kind == "pdf" and (sci >= 2 or len(doc.refs) >= 8)):
            return "primary"
        if doc.kind == "pdf" and re.search(r"\b(technical report|working paper|white paper|dissertation|thesis)\b",
                                           " ".join(b.text for b in doc.blocks[:25]), re.I):
            return "primary"
    if host in ("github.com", "gitlab.com", "raw.githubusercontent.com"):
        return "code"
    if host.endswith(".edu") or ".ac." in host:
        return "primary" if path.endswith(".pdf") else "secondary"
    return "secondary" if doc is not None else "unknown"

PRIOR = {"primary": 1.0, "preprint": 0.9, "dataset": 0.9, "official": 0.8, "archive": 0.6, "code": 0.4,
         "unknown": 0.3, "secondary": 0.3, "tertiary": 0.1}

def url_prior(url: str) -> float:
    p = PRIOR[source_type(url)]
    if url.lower().split("?")[0].endswith(".pdf"):
        p = max(p, 0.7)
    return p

# ---------------------------------------------------------------- stance (cue words only; labelled heuristic)
NEG = re.compile(r"\b(no (significant |reliable |credible |such )?(effect|evidence|difference|association|support)"
                 r"|(failed?|failure|unable) to replicate|did not replicate|not replicat\w+|non-?replicat\w+"
                 r"|myth|misattribut\w+|apocryphal|debunk\w+|retract\w+|contrary to|contradict\w+|refut\w+|disput\w+"
                 r"|unfounded|unsupported|not supported|incorrect|inaccurate|misconception|never (said|wrote)|spurious"
                 r"|overstat\w+|exaggerat\w+|no record|did not (find|observe|say|write)|cannot be (found|confirmed|verified))\b", re.I)

def stance_cue(quote: str, intent: str) -> str:
    if NEG.search(quote or ""):
        return "challenges"
    return "context" if intent in ("counter", "forward") else "supports"

# ---------------------------------------------------------------- grouping
def _shingles(text: str) -> set:
    t = tokens(text)
    return {" ".join(t[i:i + 3]) for i in range(max(1, len(t) - 2))}

def group_evidence(items: list[dict], docs: dict[str, dict], edges: list[dict]) -> list[list[dict]]:
    """Union evidence rows that rest on the same underlying source:
    same stable id · one cites the other · both cite the same target · near-identical passages."""
    parent = list(range(len(items)))
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    def union(i, j):
        parent[find(i)] = find(j)
    canon_of = {d: canonical_url(docs[d]["url"]) for d in docs}
    alias = {d: {canon_of[d]} | ({canon_of[docs[d]["parent"]]} if docs[d].get("parent") in canon_of else set()) for d in docs}
    stable = {d: docs[d]["stable"] for d in docs}
    out_edges: dict[str, set] = {}
    for e in edges:
        out_edges.setdefault(e["src"], set()).add(e["dst_canon"])
    sh = [_shingles(it["quote"]) for it in items]
    for i, a in enumerate(items):
        for j in range(i + 1, len(items)):
            b = items[j]
            da, db_ = a["doc"], b["doc"]
            if da == db_ or (stable.get(da) and stable.get(da) == stable.get(db_)):
                union(i, j)
            elif alias.get(db_, set()) & out_edges.get(da, set()) or alias.get(da, set()) & out_edges.get(db_, set()):
                union(i, j)
            elif set(a.get("cites", [])) & set(b.get("cites", [])):
                union(i, j)
            elif len(sh[i]) > 6 and len(sh[i] & sh[j]) / max(1, len(sh[i] | sh[j])) >= 0.6:
                union(i, j)
            elif docs.get(da, {}).get("parent") == db_ or docs.get(db_, {}).get("parent") == da:
                union(i, j)
    groups: dict[int, list[dict]] = {}
    for i, it in enumerate(items):
        groups.setdefault(find(i), []).append(it)
    return sorted(groups.values(), key=lambda g: -max(x["score"] for x in g))
