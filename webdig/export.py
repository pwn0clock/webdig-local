"""Bibliography of the documents a run opened. Missing fields are omitted, never invented."""
from __future__ import annotations

import re
import time

from . import store

ACCESS = {"fulltext": "full text read", "partial_text": "partial text read", "abstract_only": "abstract only",
          "archived": "archived copy read", "no_text_layer": "no readable text", "blocked": "not readable"}


def _authors(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"\s*;\s*|\s+and\s+", value) if (";" in value or " and " in value) else [value]
    return [" ".join(str(a).split()) for a in value or [] if str(a).strip()]


def entries(rid: str) -> list[dict]:
    """One record per distinct work, sorted by title."""
    store.run(rid)
    out, seen = [], set()
    for row in store.docs(rid):
        if row["access"] == "blocked" or row["stable"] in seen:
            continue
        seen.add(row["stable"])
        try:
            doc = store.load_doc(row["doc"])
        except (KeyError, ValueError):
            continue
        meta = doc.meta
        year = re.search(r"(?:19|20)\d{2}", str(meta.get("date") or meta.get("pdf_created") or ""))
        out.append({"doc": row["doc"], "title": " ".join((doc.title or "").split()), "authors": _authors(meta.get("authors")),
                    "year": year[0] if year else "", "journal": meta.get("journal") or "", "doi": (meta.get("doi") or "").lower(),
                    "arxiv": meta.get("arxiv") or "", "url": doc.final_url or doc.url, "site": meta.get("site") or "",
                    "access": ACCESS.get(doc.access, doc.access)})
    return sorted(out, key=lambda e: (e["title"].casefold(), e["url"]))


def _tex(text: str) -> str:
    text = text.replace("\\", r"\textbackslash{}")
    text = re.sub(r"([&%$#_{}])", r"\\\1", text)
    return text.replace("~", r"\textasciitilde{}").replace("^", r"\textasciicircum{}")


def bibtex(items: list[dict], accessed: str) -> str:
    out, keys = [], set()
    for e in items:
        family = re.sub(r"[^A-Za-z]", "", (e["authors"][0].split(",")[0].split() or ["anon"])[-1 if "," not in e["authors"][0] else 0]) if e["authors"] else ""
        word = next((w for w in re.findall(r"[A-Za-z]{4,}", e["title"])), "untitled")
        base = (family or "anon").lower() + e["year"] + word.lower()
        key, n = base, 1
        while key in keys:
            n += 1
            key = f"{base}{n}"
        keys.add(key)
        kind = "article" if e["journal"] else "misc" if (e["doi"] or e["arxiv"]) else "online"
        fields = [("title", "{" + _tex(e["title"]) + "}" if e["title"] else ""), ("author", " and ".join(map(_tex, e["authors"]))),
                  ("year", e["year"]), ("journal", _tex(e["journal"])), ("doi", e["doi"]),
                  ("eprint", e["arxiv"]), ("archiveprefix", "arXiv" if e["arxiv"] else ""),
                  ("url", e["url"]), ("urldate", accessed), ("note", f"Webdig {e['doc']}: {e['access']}")]
        body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields if v)
        out.append(f"@{kind}{{{key},\n{body}\n}}")
    return "\n\n".join(out) + ("\n" if out else "")


def ris(items: list[dict], accessed: str) -> str:
    out = []
    for e in items:
        one = lambda v: " ".join(str(v).split())
        lines = [("TY", "JOUR" if e["journal"] else "GEN" if (e["doi"] or e["arxiv"]) else "ELEC"), ("TI", one(e["title"]))]
        lines += [("AU", one(a)) for a in e["authors"]]
        lines += [("PY", e["year"]), ("JO", one(e["journal"])), ("DO", e["doi"]), ("UR", e["url"]),
                  ("Y2", accessed.replace("-", "/")), ("N1", f"Webdig {e['doc']}: {e['access']}"), ("ER", "")]
        out.append("\n".join(f"{k}  - {v}" for k, v in lines if v or k == "ER"))
    return "\n\n".join(out) + ("\n" if out else "")


def bibliography(rid: str, fmt: str = "bibtex") -> str:
    if fmt not in ("bibtex", "ris"):
        raise ValueError("format must be bibtex or ris")
    items = entries(rid)
    accessed = time.strftime("%Y-%m-%d")
    return bibtex(items, accessed) if fmt == "bibtex" else ris(items, accessed)
