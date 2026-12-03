"""Structure-preserving HTML extraction.

Phase-1 finding: article extractors (trafilatura, readability) kept <1% of a long standards
document. This walker keeps every heading, paragraph, list and table in order, drops chrome and
hidden text, and tags each block with its section path and nearest anchor."""
from __future__ import annotations
import re
from bs4 import BeautifulSoup, Tag, NavigableString
from .document import Doc, Block, parse_ref, ids_in, DOI_RE
from .fetch import absolutize
from . import safety

DROP = {"script", "style", "noscript", "template", "svg", "iframe", "form", "button", "nav", "footer",
        "aside", "select", "dialog", "canvas", "object", "embed", "header-nav", "input", "textarea"}
CHROME = re.compile(r"(^|[\s_-])(nav|navbar|menu|sidebar|footer|cookie|consent|banner|advert|ads?|promo|share|social"
                    r"|breadcrumb|newsletter|subscribe|related|popup|modal|toolbar|skip-link|comments?)([\s_-]|$)", re.I)
HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|opacity\s*:\s*0(\.0+)?\s*(;|$)"
                    r"|(left|top|text-indent)\s*:\s*-\d{3,}", re.I)
BLOCKS = {"p", "li", "pre", "blockquote", "dd", "dt", "figcaption", "td", "th", "caption", "summary"}
HEAD = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
PAYWALL = re.compile(r"(access through your institution|purchase (this )?(article|pdf|access)|buy (this )?article"
                     r"|subscribe to (read|continue|journal)|get (full )?access|log ?in to (view|read) (the )?full"
                     r"|rent this article|this is a preview of subscription content|institutional (login|access)"
                     r"|full text (is )?not available from this repository)", re.I)

def _txt(s: str) -> str:
    return re.sub(r"[ \t\r\f\v\u00a0]+", " ", re.sub(r"\s*\n\s*", " ", s)).strip()

def _is_hidden(el: Tag) -> bool:
    if el.has_attr("hidden") or el.get("aria-hidden") == "true":
        return True
    return bool(el.get("style") and HIDDEN.search(el["style"]))

def _is_chrome(el: Tag) -> bool:
    if el.name in ("main", "article", "body", "html"):
        return False
    if el.get("role") in ("navigation", "banner", "contentinfo", "complementary", "search"):
        return True
    sig = " ".join(el.get("class") or []) + " " + (el.get("id") or "")
    return bool(sig.strip()) and bool(CHROME.search(sig)) and len(el.get_text(" ", strip=True)) < 4000

def _table_md(tb: Tag) -> str:
    rows = []
    for tr in tb.find_all("tr"):
        if tr.find_parent("table") is not tb:
            continue
        cells = [_txt(c.get_text(" ")).replace("|", "/") for c in tr.find_all(["th", "td"], recursive=False)]
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    cap = tb.find("caption")
    head = (_txt(cap.get_text(" ")) + "\n") if cap else ""
    return head + "\n".join(rows)

def _meta(soup: BeautifulSoup) -> dict:
    def get(*names: str) -> str:
        for n in names:
            m = soup.find("meta", attrs={"name": re.compile(f"^{re.escape(n)}$", re.I)}) or \
                soup.find("meta", attrs={"property": re.compile(f"^{re.escape(n)}$", re.I)})
            if m and m.get("content"):
                return _txt(m["content"])
        return ""
    def all_(name: str) -> list[str]:
        return [_txt(m["content"]) for m in soup.find_all("meta", attrs={"name": re.compile(f"^{name}$", re.I)}) if m.get("content")]
    meta = {
        "title": get("citation_title", "dc.title", "og:title"),
        "doi": get("citation_doi", "dc.identifier", "prism.doi", "bepress_citation_doi"),
        "authors": all_("citation_author") or all_("dc.creator"),
        "date": get("citation_publication_date", "citation_date", "citation_online_date", "dc.date",
                    "article:published_time", "date"),
        "journal": get("citation_journal_title", "citation_conference_title", "citation_technical_report_institution"),
        "article_type": get("citation_article_type", "dc.type"),
        "pdf_url": get("citation_pdf_url"),
        "abstract": get("citation_abstract", "dc.description", "description", "og:description"),
        "site": get("og:site_name"),
        "arxiv": get("citation_arxiv_id"),
        "refs": all_("citation_reference"),
    }
    d = DOI_RE.search(meta["doi"] or "")
    meta["doi"] = d.group(1) if d else ""
    return {k: v for k, v in meta.items() if v}

def extract(html: str, url: str) -> Doc:
    soup = BeautifulSoup(html, "lxml")
    doc = Doc(url=url, final_url=url, kind="html")
    meta = _meta(soup)
    meta_refs = meta.pop("refs", [])
    doc.meta = meta
    if soup.html and soup.html.get("lang"):
        doc.meta["lang"] = soup.html["lang"][:5]
    doc.title = meta.get("title") or (_txt(soup.title.get_text()) if soup.title else "")
    for c in soup.find_all(string=lambda s: type(s).__name__ == "Comment"):
        c.extract()
    hidden = 0
    for el in list(soup.find_all(True)):
        if el.decomposed or el.name is None:
            continue
        if el.name in DROP:
            el.decompose()
        elif _is_hidden(el):
            if safety.injection_flags(el.get_text(" ")):
                doc.flags.append("hidden-instruction-text-removed")
            hidden += 1
            el.decompose()
        elif _is_chrome(el):
            el.decompose()
    if hidden:
        doc.notes.append(f"{hidden} hidden element(s) dropped")
    root = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.body or soup
    body_len = len((soup.body or soup).get_text(" ", strip=True))
    if len(root.get_text(" ", strip=True)) < 0.5 * body_len:   # <main> that holds only part of the content
        root = soup.body or soup
    path: list[tuple[int, str]] = []
    state = {"anchor": "", "table": 0}
    blocks: list[Block] = []

    def emit(kind: str, text: str, el: Tag | None = None, table: int = 0) -> None:
        text = text.strip()
        if not text:
            return
        b = Block(i=len(blocks), kind=kind, text=text, section=" > ".join(t for _, t in path),
                  anchor=state["anchor"], table=table)
        b.flags = ["instruction-like-text"] if safety.injection_flags(text) else []
        blocks.append(b)
        if el is not None:
            for a in el.find_all("a", href=True):
                href = absolutize(url, a["href"])
                if href.startswith("http"):
                    doc.links.append({"text": _txt(a.get_text(" "))[:120], "url": href, "block": b.i})

    def walk(el: Tag) -> None:
        loose: list = []
        def flush() -> None:
            if loose:
                wrap = soup.new_tag("span")
                for n in loose:
                    wrap.append(n.__copy__() if isinstance(n, Tag) else NavigableString(str(n)))
                emit("para", _txt(wrap.get_text(" ")), wrap)
                loose.clear()
        for ch in list(el.children):
            if isinstance(ch, NavigableString):
                if str(ch).strip():
                    loose.append(ch)
                continue
            if not isinstance(ch, Tag):
                continue
            if ch.get("id"):
                state["anchor"] = ch["id"]
            name = ch.name
            if name in HEAD:
                flush()
                t = _txt(ch.get_text(" "))
                if t:
                    lvl = HEAD[name]
                    while path and path[-1][0] >= lvl:
                        path.pop()
                    path.append((lvl, t[:120]))
                    aid = ch.get("id") or next((x.get("id") for x in ch.find_all(True) if x.get("id")), "")
                    if not aid and isinstance(ch.parent, Tag) and ch.parent.name in ("section", "div") and ch.parent.get("id"):
                        aid = ch.parent["id"]
                    if aid:
                        state["anchor"] = aid
                    emit("heading", t, ch)
            elif name == "table":
                flush()
                md = _table_md(ch)
                if md.count("\n") >= 1 and md.count("|") >= 6:      # a data table, not a layout table
                    m = re.match(r"\s*Table\s+(\d+)", md)
                    state["table"] = int(m.group(1)) if m else state["table"] + 1
                    emit("table", md, ch, table=state["table"])
                else:
                    walk(ch)
            elif name in ("ul", "ol", "dl"):
                flush()
                items = [_txt(li.get_text(" ")) for li in ch.find_all(["li", "dt", "dd"], recursive=False)]
                items = [x for x in items if x]
                if items and sum(map(len, items)) / len(items) < 300 and not ch.find(["ul", "ol", "table", "p"]):
                    emit("list", "\n".join("- " + x for x in items), ch)
                else:
                    walk(ch)
            elif name == "pre":
                flush()
                emit("code", ch.get_text().strip("\n")[:6000], ch)
            elif name in BLOCKS or (name == "div" and not ch.find(list(BLOCKS | set(HEAD) | {"div", "table", "ul", "ol", "section", "article"}))):
                flush()
                if ch.find(["p", "table", "ul", "ol", "pre"] + list(HEAD)):
                    walk(ch)
                else:
                    emit("caption" if name in ("figcaption", "caption") else "para", _txt(ch.get_text(" ")), ch)
            elif name in ("a", "span", "b", "i", "em", "strong", "code", "sup", "sub", "small", "abbr", "cite", "q",
                          "mark", "u", "time", "label", "font", "var", "kbd", "bdi", "s"):
                loose.append(ch)
            elif name == "br":
                continue
            else:
                flush()
                walk(ch)
        flush()

    walk(root)
    doc.blocks = blocks
    # references: <meta citation_reference>, then list items under a References-like heading
    refs = [parse_ref(r) for r in meta_refs]
    if not refs:
        for b in blocks:
            sec = b.section.split(" > ")[-1].lower()
            if b.kind in ("list", "para") and re.search(r"\b(references|bibliography|works cited|literature cited)\b|^(sources|footnotes|notes|citations)\b", sec):
                for line in b.text.split("\n"):
                    line = line.lstrip("- ").strip()
                    if len(line) > 25:
                        r = parse_ref(line)
                        if not r.url:
                            cands = [l["url"] for l in doc.links if l["block"] == b.i and l["text"] and l["text"] in line]
                            r.url = next((u for u in cands if "doi.org" in u), cands[0] if cands else "")
                        refs.append(r)
    doc.refs = refs[:400]
    if not doc.meta.get("doi"):
        can = soup.find("link", rel="canonical")
        doi, arx = ids_in((can.get("href") if can else "") + " " + url)
        if doi and "doi.org" in ((can.get("href") if can else "") + url):
            doc.meta["doi"] = doi
        if arx:
            doc.meta["arxiv"] = arx
    # access level
    text_len = doc.chars()
    body_txt = " ".join(b.text for b in blocks[:400])
    heads = " ".join(b.text.lower() for b in blocks if b.kind == "heading")
    has_body = bool(re.search(r"\b(methods?|results|discussion|introduction|materials|conclusions?)\b", heads))
    if PAYWALL.search(body_txt) and not has_body:
        doc.access = "abstract_only"
        doc.notes.append("paywall / login wording found and no body sections")
    elif (doc.meta.get("pdf_url") or doc.meta.get("doi") or doc.meta.get("arxiv")) and not has_body and text_len < 6000:
        doc.access = "abstract_only"
        doc.notes.append("landing page: metadata and abstract only")
    elif text_len < 80:
        doc.access = "blocked"
        doc.notes.append("almost no text extracted")
    if any(b.flags for b in blocks):
        doc.flags.append("instruction-like-text")
    doc.flags = sorted(set(doc.flags))
    return doc
