"""Rank public copy leads and check bibliographic identity against the retrieved text."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from urllib.parse import unquote, urlsplit

from . import rank
from .document import Doc, ids_in


def words(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", plain))


def surname(author: str) -> str:
    if "," in author:
        return author.split(",", 1)[0].strip()
    return author.split()[-1] if author.split() else ""


def search_terms(doc: Doc) -> list[str]:
    authors = doc.meta.get("authors") or []
    first_author = surname(authors[0]) if authors else ""
    year = re.search(r"\b(?:18|19|20)\d{2}\b", doc.meta.get("date") or "")
    key_terms = rank.key_terms(doc.title, 7)
    title_query = " ".join(part for part in [first_author, year[0] if year else "", *key_terms, "PDF"] if part)
    if doi := doc.meta.get("doi"):
        return [title_query, f"\"{doi}\" PDF"] if key_terms else [f"\"{doi}\" PDF"]
    return [title_query] if len(key_terms) >= 4 else []


def lead_score(doc: Doc, title: str, url: str, snippet: str = "") -> float:
    doi = doc.meta.get("doi", "").casefold()
    target = unquote(url).casefold()
    expected = set(rank.tokens(doc.title))
    visible = set(rank.tokens(f"{title} {snippet}"))
    overlap = len(expected & visible) / max(1, len(expected))
    pdf = urlsplit(target).path.endswith(".pdf")
    if doi and doi in target:
        return 3 + pdf
    if overlap >= (0.45 if pdf else 0.7):
        return 1 + overlap + pdf
    return 0


def same_work(expected: Doc, candidate: Doc) -> str:
    """Return the observed identity signal, or an empty string when it cannot be established."""
    if candidate.access not in ("fulltext", "archived") or candidate.chars() < 550:
        return ""
    target_doi = expected.meta.get("doi", "").casefold()
    own_doi = candidate.meta.get("doi", "").casefold()
    if target_doi and own_doi:
        return "DOI" if target_doi == own_doi else ""
    title = words(expected.title)
    if len(title.split()) < 5:
        return ""
    if candidate.kind == "pdf":
        front = words(" ".join(b.text for b in candidate.blocks if b.page == 1)[:24000])
        _, match, after = f" {front} ".partition(f" {title} ")
        authors = expected.meta.get("authors") or []
        surnames = [words(surname(a)) for a in authors[:3] if surname(a)]
        if match and (not surnames or any(f" {name} " in after[:550] for name in surnames)):
            return "title and front matter on first PDF page"
    if candidate.kind == "html" and title == words(candidate.meta.get("title", candidate.title)):
        return "article title"
    return ""


def indexed_copy_identity(expected: Doc, candidate: Doc) -> str:
    """Check an indexed location against the retrieved body rather than its URL."""
    if candidate.chars() < 1500:
        return ""
    body_sections = any(
        block.kind == "heading" and re.search(r"\b(methods?|results|discussion|materials|conclusions?)\b", block.text, re.I)
        for block in candidate.blocks
    )
    if candidate.kind == "html" and not body_sections:
        return ""
    if candidate.kind == "pdf":
        pages = {block.page for block in candidate.blocks if block.page and block.text}
        if len(pages) < 2 and not body_sections:
            return ""
        front = " ".join(block.text for block in candidate.blocks if block.page == 1)[:12000]
        observed_doi, _ = ids_in(front)
        doi = candidate.meta.get("doi", "").casefold()
        if doi and doi != observed_doi.casefold() and doi == expected.meta.get("doi", "").casefold():
            candidate = replace(candidate, meta={key: value for key, value in candidate.meta.items() if key != "doi"})
    return same_work(expected, candidate)


def doi_from_url(url: str) -> str:
    return ids_in(unquote(urlsplit(url).path))[0]
