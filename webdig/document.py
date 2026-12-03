"""Document model shared by the HTML and PDF extractors.

A document is a list of blocks. Every block carries a locator a human can check:
a page number (PDF), a section heading and anchor (HTML), a table number."""
from __future__ import annotations
import hashlib, re
from dataclasses import dataclass, field, asdict

DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>{}|\\^`\[\],;]+[^\s\"<>{}|\\^`\[\],;.:)])", re.I)
ARXIV_RE = re.compile(r"(?:arxiv[:.\s/]*(?:abs/|pdf/)?|arxiv\.org/(?:abs|pdf)/)(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})", re.I)

@dataclass
class Block:
    i: int
    kind: str                 # heading | para | list | table | code | caption
    text: str
    section: str = ""         # heading path, e.g. "5 The Raft consensus algorithm > 5.2 Leader election"
    anchor: str = ""          # HTML fragment id
    page: int = 0             # 1-based PDF page
    table: int = 0            # table number within the document
    flags: list[str] = field(default_factory=list)

    def locator(self) -> str:
        parts = []
        if self.page:
            parts.append(f"p. {self.page}")
        if self.table:
            parts.append(f"Table {self.table}")
        if self.section:
            parts.append("§ " + self.section.split(" > ")[-1][:70])
        if self.anchor:
            parts.append("#" + self.anchor)
        return ", ".join(parts) or f"block {self.i}"

@dataclass
class Ref:
    raw: str
    doi: str = ""
    arxiv: str = ""
    url: str = ""
    title: str = ""

    def target(self) -> str:
        if self.url:
            return self.url
        if self.doi:
            return "https://doi.org/" + self.doi
        if self.arxiv:
            return "https://arxiv.org/abs/" + self.arxiv
        return ""

@dataclass
class Doc:
    url: str
    final_url: str = ""
    kind: str = "html"        # html | pdf | text
    title: str = ""
    meta: dict = field(default_factory=dict)   # doi, arxiv, authors, date, journal, pdf_url, site, lang
    blocks: list[Block] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)   # {text, url, block}
    refs: list[Ref] = field(default_factory=list)
    access: str = "fulltext"  # fulltext | partial_text | abstract_only | archived | no_text_layer | blocked
    via: str = "http"
    notes: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        if checksum := self.meta.get("sha256"):
            identity = "\n".join((canonical_url(self.url), self.via, checksum))
            return "d" + hashlib.sha256(identity.encode()).hexdigest()[:16]
        return doc_id(self.url)

    def chars(self) -> int:
        return sum(len(b.text) for b in self.blocks)

    def to_json(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_json(d: dict) -> "Doc":
        d = dict(d)
        d["blocks"] = [Block(**b) for b in d.get("blocks", [])]
        d["refs"] = [Ref(**r) for r in d.get("refs", [])]
        return Doc(**d)

    def stable_id(self) -> str:
        if self.meta.get("doi"):
            return "doi:" + self.meta["doi"].lower()
        if self.meta.get("arxiv"):
            return "arxiv:" + self.meta["arxiv"]
        return canonical_url(self.final_url or self.url)

def canonical_url(url: str) -> str:
    u = re.sub(r"#.*$", "", url.strip())
    u = re.sub(r"^https?://(www\.)?", "", u, flags=re.I)
    u = re.sub(r"[?&](utm_[^=&]+|fbclid|gclid|ref|source)=[^&]*", "", u)
    return u.rstrip("/?&").lower()

def doc_id(url: str) -> str:
    return "d" + hashlib.sha1(canonical_url(url).encode()).hexdigest()[:8]

def ids_in(text: str) -> tuple[str, str]:
    d = DOI_RE.search(text or "")
    a = ARXIV_RE.search(text or "")
    return (d.group(1).rstrip(".") if d else ""), (re.sub(r"v\d+$", "", a.group(1)) if a else "")

def parse_ref(raw: str) -> Ref:
    raw = re.sub(r"\s+", " ", raw).strip()
    doi, arx = ids_in(raw)
    m = re.search(r"https?://[^\s<>\"]+", raw)
    url = m.group(0).rstrip(".,;)") if m else ""
    q = re.search(r"[“\"]([^”\"]{15,250})[”\"]", raw)
    if q:
        title = q.group(1)
    else:  # longest sentence-like segment that is not an author list or a venue
        segs = [s.strip() for s in re.split(r"(?<=[a-z0-9\)])\.\s+(?=[A-Z“\"])", re.sub(r"^\[?\d+[\].]?\s*", "", raw))]
        segs = [s for s in segs if len(s.split()) >= 4 and not re.match(r"^(In |Proc|Journal|http|doi|arXiv|pp?\.)", s)]
        segs = [s for s in segs if s.count(",") < len(s.split()) / 2.5] or segs
        title = max(segs[:3], key=len) if segs else ""
    return Ref(raw=raw[:600], doi=doi, arxiv=arx, url=url, title=title.strip(" .,")[:250])
