"""Turn what a dig read into a research brief, by rules only.

For each source: the sentence where it says what it is or does, the sentence where it states a result, and the
sentence where it names a limit or an open problem. Every passage is a quotation with its document and paragraph,
so a person or any connected model can write from it and check it. Nothing here is a judgment of truth."""
from __future__ import annotations

import re

from . import rank

CUES = {
    "does": re.compile(
        r"\b(we (?:propose|present|introduce|develop\w*|design\w*|buil[dt]|implement\w*|evaluate|study|studied|analy[sz]e\w*|benchmark\w*|"
        r"investigate\w*|explore\w*|systematically)|(?:this|the|our) (?:paper|work|article|post|tool|project|repo\w*|study|write-?up|guide|"
        r"framework|benchmark|library) (?:presents?|introduces?|proposes?|describes?|is|provides?|explores?|shows?|covers?|"
        r"examines?|lets?|allows?|helps?)|is an? [\w-]+(?: [\w-]+){0,3} (?:tool|framework|library|benchmark|dataset|scanner|server|"
        r"toolkit|plugin|agent|technique|attack|method))\b", re.I),
    "found": re.compile(
        r"\b(we (?:find|found|show(?:ed)?|demonstrate\w*|observe\w*|discover\w*|identif\w+|report\w*|were able|managed to|confirm\w*)|"
        r"(?:results?|experiments?|evaluation|analysis|findings?|tests?|researchers?) (?:show\w*|indicate\w*|demonstrate\w*|reveal\w*|suggest\w*|"
        r"confirm\w*|found|discover\w*)|achiev\w+|outperform\w*|success rates?|reduc\w+ .{0,40}by|\d+(?:\.\d+)?\s?%|\d+ (?:out )?of \d+|"
        r"vulnerable to|can be (?:exploited|abused|bypassed|hijacked))\b", re.I),
    "open": re.compile(
        r"\b(limitations? (?:of|is|are|include\w*|remain\w*)|(?:a|one|key|main|major|important) limitation|future (?:work|research|"
        r"directions?)|open (?:problems?|questions?|challenges?)|remains? (?:an? )?(?:open|"
        r"unsolved|unclear|challenging|unexplored|difficult|largely)|not yet (?:been|clear|known|understood|addressed|studied|explored|"
        r"solved|supported|verified|possible)|(?:has|have) not (?:yet )?been|to (?:the best of )?our knowledge|"
        r"no (?:existing|prior|known|standard|reliable)|little (?:work|attention|research|is known)|under-?explored|under-?studied|lack of|lacking an? (?:systematic|comprehensive|standard|reliable)|"
        r"does not (?:address|cover|handle|support|prevent)|cannot (?:detect|prevent|handle|defend)|out of scope|we leave|"
        r"still (?:an open|unsolved|unclear|lacks?))\b", re.I),
}
LABELS = {"does": "What it is", "found": "What it reports", "open": "What it says is still open"}
ORDER = {"learn": ("list", "course", "article", "book", "tool", "paper", "forum"),
         "academic": ("paper", "article", "tool", "list", "forum", "book", "course"),
         "build": ("tool", "paper", "article", "list", "forum", "book", "course")}
JUNK = re.compile(r"cookie|subscribe|sign up|newsletter|all rights reserved|privacy policy|click here|javascript|log in|©|star the repo|"
                  r"pull request|contributing\.md|(?:#\w+\W+){3}|:$", re.I)
STRONG = re.compile(r"\b(we (?:find|found|show|demonstrate|observe|discover)|results? (?:show|indicate|demonstrate|reveal)|achiev\w+|"
                    r"outperform\w*|success rate|\d+(?:\.\d+)?\s?%)", re.I)


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z\[(\"“])", " ".join(text.split())) if s.strip()]


def passages(doc, plan: dict) -> dict:
    """The best sentence for each cue, with the paragraph it came from. Earlier and more on-topic wins."""
    terms = [t for t in plan["terms"] if len(t) > 2]
    best, summary = {}, None
    title = " ".join((doc.title or "").split())
    for position, block in enumerate(b for b in doc.blocks if b.kind not in ("code", "heading") and b.text):
        for sentence in sentences(block.text):
            if title and len(title) > 20 and sentence.startswith(title):   # a page header glued to the first sentence
                sentence = sentence[len(title):].strip()
            if not 60 <= len(sentence) <= 420 or JUNK.search(sentence):
                continue
            lowered = sentence.lower()
            topical = sum(t in lowered for t in terms)
            if not topical:
                continue
            if summary is None and topical >= min(2, len(terms)):
                summary = {"text": sentence, "block": block.i}
            for label, cue in CUES.items():
                if cue.search(sentence):
                    value = topical + (1.5 if label == "found" and STRONG.search(sentence) else 0) - 0.02 * position
                    if label not in best or value > best[label][0]:
                        best[label] = (value, {"text": sentence, "block": block.i})
    out = {label: item for label, (_, item) in best.items()}
    if "open" in out and out.get("found", {}).get("text") == out["open"]["text"]:
        del out["found"]                                         # one sentence, shown once, under the more specific heading
    for label in ("found", "open"):
        if label in out and out.get("does", {}).get("text") == out[label]["text"]:
            del out["does"]
    if summary and "does" not in out:
        out["does"] = summary
    return out


MECHANISM = "architecture kernel driver drivers firmware memory runtime stack loads loading loaded internals pipeline library libraries".split()


def aspects(plan: dict) -> list[str]:
    """The words of the request, and of any queries the caller added, that are not its subject: what is being asked about it."""
    subject = set(plan["topic"].lower().split()[:3])
    words = rank.tokens(" ".join([plan["question"], *plan.get("asked", ())]))
    extra = MECHANISM if "depth" in plan.get("criteria", ()) else []
    return sorted({w for w in [*words, *extra] if len(w) > 2 and w not in rank.STOP and w not in subject and not w.isdigit()})


def closest(doc, plan: dict, keep: int = 2) -> list[dict]:
    """The paragraphs that speak most directly to the request: most of its asking words, in one place."""
    wanted, subject = aspects(plan), plan["topic"].lower().split()[:3]
    found = []
    for block in doc.blocks:
        if block.kind in ("heading", "code") or not 150 <= len(block.text) <= 1400 or JUNK.search(block.text[:200]):
            continue
        lowered = block.text.lower()
        hits = [w for w in wanted if re.search(rf"\b{re.escape(w)}", lowered)]
        if len(hits) >= 3:
            found.append({"score": len(hits) + 0.5 * sum(w in lowered for w in subject), "text": " ".join(block.text.split())[:700],
                          "block": block.i, "matched": hits[:10]})
    return sorted(found, key=lambda f: -f["score"])[:keep]


def build(rows: list[dict], plan: dict, *, blocked_routes=(), unreadable=(), unread=()) -> dict:
    """rows: kept sources, each with key, title, url, kind, score, doc, passages, recommended_by, links_to."""
    want = ORDER["learn" if plan.get("learning_request") else "academic" if "academic" in plan.get("intents", ()) else
                 "build" if "build" in plan.get("intents", ()) else "academic"]
    ranked = sorted(rows, key=lambda r: r["score"], reverse=True)
    informative = [r for r in ranked if r["passages"]]
    chosen, per_kind, named = [], {}, set()
    for row in informative:                                      # the strongest few of every kind, most wanted kind first
        room = 8 if row["kind"] in want[:3] else 4
        name = " ".join(rank.tokens(re.sub(r"^(?:paper page|github) - ", "", row["title"], flags=re.I)))[:80]
        if name in named:                                        # the same work hosted in several places is one source
            continue
        if per_kind.get(row["kind"], 0) < room:
            named.add(name)
            per_kind[row["kind"]] = per_kind.get(row["kind"], 0) + 1
            chosen.append(row)
    chosen.sort(key=lambda r: (want.index(r["kind"]) if r["kind"] in want else 9, -r["score"]))
    titles = {r["key"]: r for r in chosen}

    def item(row):
        return {"title": row["title"], "url": row["url"], "kind": row["kind"], "score": row["score"], "doc": row["doc"],
                "passages": row["passages"], "recommended_by": sorted(row["recommended_by"])[:8],
                "builds_on": [{"title": titles[k]["title"], "url": titles[k]["url"]} for k in sorted(row.get("links_to", ()))
                              if k in titles and k != row["key"]][:6],
                "cited_by": [{"title": other["title"], "url": other["url"]} for other in chosen
                             if other is not row and row["key"] in other.get("links_to", ())][:6]}

    start = []
    for kind in want:                                            # one of each wanted kind, never three of the same
        first = next((r for r in chosen if r["kind"] == kind), None)
        if first and len(start) < 3:
            start.append({"title": first["title"], "url": first["url"], "kind": kind,
                          "why": (f"recommended by {len(first['recommended_by'])} other sites; " if first["recommended_by"] else "")
                          + f"highest-scored {kind}"})
    gaps, seen = [], set()
    for row in ranked:
        gap = row["passages"].get("open")
        fingerprint = " ".join(sorted(set(rank.tokens(gap["text"])) - set(rank.STOP))[:12]) if gap else ""
        if gap and fingerprint not in seen and len(gaps) < 12:
            seen.add(fingerprint)
            gaps.append({"text": gap["text"], "block": gap["block"], "title": row["title"], "url": row["url"], "doc": row["doc"]})
    near, used = [], set()
    for score, row, hit in sorted(((h["score"], r, h) for r in ranked for h in r.get("closest", ())), key=lambda t: (t[1].get("verdict") != "yes" if any(r.get("verdict") for r in ranked) else False, -t[0], -t[1]["score"])):
        mark = hit["text"][:120]
        if mark not in used and sum(n["url"] == row["url"] for n in near) < 2 and len(near) < 14:
            used.add(mark)
            near.append({"text": hit["text"], "block": hit["block"], "matched": hit["matched"], "title": row["title"], "url": row["url"], "doc": row["doc"]})
    return {"start_here": start, "closest_passages": near, "sources": [item(r) for r in chosen], "stated_gaps": gaps,
            "blind_spots": {"blocked_routes": list(blocked_routes), "unreadable_recommended": list(unreadable)[:12],
                            "not_read": list(unread)[:12], "sources_without_usable_passage": len(ranked) - len(informative)},
            "note": "Every passage is quoted from the page it names. They are the sources' own statements, not checked facts. "
                    "'Still open' lists what sources say is unsolved; it cannot show what nobody has written about."}


def render(brief: dict) -> list[str]:
    lines = ["## Research brief", "### Start here"]
    lines += [f"{n}. **{s['title'][:110]}** ({s['kind']}; {s['why']})\n   {s['url']}" for n, s in enumerate(brief["start_here"], 1)] or ["Nothing usable yet."]
    if brief.get("closest_passages"):
        lines += ["", "### Passages closest to your question"]
        lines += [f"- “{p['text']}” — {p['title'][:80]} [doc {p['doc']} ¶{p['block']}] {p['url']}" for p in brief["closest_passages"]]
    lines += ["", "### What exists"]
    for s in brief["sources"]:
        lines.append(f"- **{s['title'][:120]}** ({s['kind']}, score {s['score']}) {s['url']}")
        for label, heading in LABELS.items():
            p = s["passages"].get(label)
            if p:
                lines.append(f"  - {heading}: “{p['text']}” [doc {s['doc']} ¶{p['block']}]")
        if s["builds_on"]:
            lines.append("  - Links to: " + "; ".join(b["title"][:70] for b in s["builds_on"]))
        if s["cited_by"]:
            lines.append("  - Linked from: " + "; ".join(b["title"][:70] for b in s["cited_by"]))
        if s["recommended_by"]:
            lines.append("  - Recommended by: " + ", ".join(s["recommended_by"]))
    lines += ["", "### What sources say is still open"]
    lines += [f"- “{g['text']}” — {g['title'][:80]} [doc {g['doc']} ¶{g['block']}] {g['url']}" for g in brief["stated_gaps"]] or ["No source stated a limit or open problem in words this tool recognises."]
    blind = brief["blind_spots"]
    lines += ["", "### Blind spots"]
    if blind["blocked_routes"]:
        lines.append("- Search sources that refused or failed: " + ", ".join(blind["blocked_routes"]))
    lines += [f"- Recommended by {u['recommended']} sites but unreadable: {u['title'][:80]} {u['url']}" for u in blind["unreadable_recommended"]]
    lines += [f"- Recommended but not read ({u['kind']}): {u['title'][:80]} {u['url']}" for u in blind["not_read"]]
    if blind["sources_without_usable_passage"]:
        lines.append(f"- {blind['sources_without_usable_passage']} relevant pages gave no sentence this tool could quote; they are in the lists below.")
    lines += ["- " + brief["note"], ""]
    return lines
