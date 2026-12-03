"""Turn a question into claims, queries and a choice of sources. Works with no model; a model, an
agent, or you can replace any part (claims via `claim add`, terms via --alt, languages via --langs)."""
from __future__ import annotations
import re
from . import config, engines, llm, safety
from .rank import key_terms

LEX = {
    "sqlite": r"\bsqlite\b",
    "ecology": r"\b(ecolog\w*|biodivers\w*|forestr\w*|forests?|\w*mycorrhiz\w*|soil|ecosystems?|conservation)\b",
    "earth": r"\b(geomagnet\w*|geophys\w*|earthquakes?|glaciers?|oceanograph\w*|paleo\w*|sediments?)\b",
    "biomed": r"\b(patients?|clinical|trial|disease|cancer|drug|vaccin\w+|therap\w+|dose|mortality|symptom\w*|diet|sleep"
              r"|gene|protein|cell|virus|infect\w+|medical|medicine|health|hormone|testosterone|cortisol|placebo|epidemi\w+|brain)\b",
    "psych": r"\b(psycholog\w+|priming|replicat\w+|behaviou?r\w*|cognitive|personality|willpower|ego depletion|power pos\w+|bias)\b",
    "cs": r"\b(algorithm\w*|neural|transformer|machine learning|deep learning|llm|compiler|database|distributed|consensus"
          r"|raft|paxos|benchmark|gpu|kernel|software|protocol|latency|throughput|cryptograph\w+|complexity)\b",
    "standards": r"\b(rfc|ietf|w3c|iso|nist|standard|specification|spec|http|tls|tcp|dns|html|css|unicode|posix|ieee 802|oauth)\b",
    "physics": r"\b(quantum|particle|relativity|superconduct\w+|plasma|photon|neutrino|fusion|reactor|nuclear)\b",
    "policy": r"\b(law|regulat\w+|statute|court|congress|parliament|policy|rule|agency|federal|legislation|treaty|directive)\b",
    "data": r"\b(dataset|data set|statistics|survey|census|rate|percent\w*|how many|how much|trend|per capita|gdp|emissions)\b",
    "history": r"\b(quote|said|attributed|origin\w*|first (used|said|coined)|coined|century|historical|history|myth|legend"
               r"|apocryphal|invented|\b1[5-9]\d\d\b)\b",
    "energy": r"\b(energy|solar|wind|battery|grid|hydrogen|doe|reactor)\b",
    "web": r"\b(javascript|browser|dom|css|html|web api)\b",
}
ROUTES = {
    "sqlite": ["sqlite_docs"],
    "ecology": ["nature_search", "nerc_archive"],
    "earth": ["nerc_archive", "nature_search"],
    "biomed": ["pubmed", "pmc", "europepmc", "biorxiv"],
    "psych": ["pubmed", "crossref", "semantic_scholar"],
    "cs": ["arxiv", "usenix", "dblp", "semantic_scholar", "github"],
    "standards": ["ietf", "nist", "github"],
    "physics": ["arxiv", "osti"],
    "policy": ["federal_register", "govinfo"],
    "data": ["data_gov", "zenodo"],
    "history": ["nerc_archive", "wikipedia", "archive_org", "hathitrust", "marginalia"],
    "energy": ["osti"],
    "web": ["mdn"],
}
COUNTER = ["criticism", "failed replication", "rebuttal OR refuted", "myth OR misconception", "limitations",
           "reanalysis", "comment reply", "retraction OR erratum"]
QUERY_FILLER = set(
    "find found establish established original contemporary subsequent modern research reports studies challenge regarding "
    "sources later show evidence official docs describe explain support".split()
)

def topics(question: str) -> list[str]:
    return [t for t, pat in LEX.items() if re.search(pat, question, re.I)]

def route(question: str, mode: str, only: list[str] | None = None) -> dict:
    """Which engines to use: general engines in configured order, specialists by topic."""
    reg = engines.registry()
    if only:
        return {"general": [e for e in only if e in reg and reg[e].kind == "general"],
                "specialist": [e for e in only if e in reg and reg[e].kind != "general"], "topics": topics(question)}
    tp = topics(question)
    spec: list[str] = []
    for t in tp:
        spec += [e for e in ROUTES[t] if e in reg and e not in spec]
    if not spec:
        spec = [e for e in ("crossref", "semantic_scholar") if e in reg]
    gen = [e for e in config.load()["discovery"]["general"] if e in reg]
    if "searxng" in reg:
        gen = ["searxng"] + gen
    return {"general": gen, "specialist": spec[: 3 if mode == "quick" else 6], "topics": tp}

def _assertion(question: str) -> str:
    q = question.strip().rstrip("?")
    q = re.sub(r"^(is it true that|is it true|does|do|did|is|are|was|were|can|could|should|has|have|what is|what are|why|how)\s+", "", q, flags=re.I)
    return q[:1].upper() + q[1:]

def split_claims(question: str) -> list[str]:
    """Without a model only explicit structure is split: sentences, semicolons, ', and whether'."""
    parts = re.split(r"(?<=[.?!;])\s+|,?\s+and (?=(?:whether|if|does|did|is|are|was|were|why|how|what|which)\b)", question.strip())
    parts = [p.strip(" ;.") for p in parts if p and len(p.split()) >= 3]
    return parts[:4] or [question.strip()]

def anchors(question: str) -> list[str]:
    """Names the whole question is about: capitalised words that do not start a sentence, acronyms, identifiers."""
    out = []
    for m in re.finditer(r"(?<![.?!]\s)(?<!^)\b([A-Z][\w-]*[a-z][\w-]*|[A-Z]{2,}[\w/.-]*|\w*\d[\w./-]*)\b", question):
        w = m.group(1)
        if w.lower() not in ("i",) and len(w) > 1 and w.lower() not in out:
            out.append(w.lower())
    return out[:4]

def heuristic_plan(question: str, mode: str, alt: list[str], extra_queries: list[str], user_claims: list[str]) -> dict:
    texts = user_claims or ([_assertion(p) for p in split_claims(question)] if mode == "deep" else [_assertion(question)])
    anc = anchors(question)
    claims = []
    for i, text in enumerate(texts):
        terms = [w for w in key_terms(text, 22) if w not in QUERY_FILLER]
        if i and len(terms) < 3:
            claims[0]["text"] += f"; {text}"
            continue
        local_anchors = [word for word in anc if word in text.lower()]
        claims.append({"n": len(claims) + 1, "text": text, "facet": "claim", "anchors": local_anchors,
                       "terms": list(dict.fromkeys(local_anchors + terms))[:12]})
    qs = [{"q": q, "intent": "support", "claim": 1} for q in extra_queries + alt]
    qs.extend({"q": " ".join(c["terms"][:9]) or c["text"], "intent": "support", "claim": c["n"]} for c in claims)
    for c in claims:
        terms = " ".join(c["terms"][:7]) or c["text"]
        if mode == "deep":
            qs += [{"q": f"{terms} study", "intent": "support", "claim": c["n"]},
                   {"q": f"{terms} {COUNTER[0]}", "intent": "counter", "claim": c["n"]},
                   {"q": f"{terms} original paper", "intent": "origin", "claim": c["n"]},
                   {"q": f"{terms} {COUNTER[1]}", "intent": "counter", "claim": c["n"]},
                   {"q": f"{terms} pdf", "intent": "support", "claim": c["n"]},
                   {"q": f"{terms} {COUNTER[2]}", "intent": "counter", "claim": c["n"]},
                   {"q": f"{terms} dataset", "intent": "support", "claim": c["n"]},
                   {"q": f"{terms} {COUNTER[3]}", "intent": "counter", "claim": c["n"]}]
    qs.append({"q": question.strip(), "intent": "support", "claim": 1})
    if mode == "deep":
        qs.extend({"q": f"{a} criticism", "intent": "counter", "claim": 1} for a in alt)
    return {"claims": claims, "queries": qs, "planner": "heuristic"}

PLAN_PROMPT = """You plan web research. Question: {question}

Reply with ONE JSON object and nothing else:
{{"claims": ["2-5 short, checkable factual claims the answer depends on"],
 "queries": ["4-8 search queries using alternate terminology, synonyms, technical names"],
 "counter_queries": ["3-5 queries that would surface credible contradicting evidence, failed replications, criticism"],
 "translated_queries": {{"<lang code>": ["query in that language"]}}}}
Languages to cover besides English: {langs}. Use an empty object if none are relevant."""

def _strings(value: object) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("Expected a list of strings")
    return [item.strip() for item in value if item.strip()]


def model_plan(question: str, mode: str, langs: list[str], model: dict | None) -> dict | None:
    try:
        raw = llm.complete(PLAN_PROMPT.format(question=question, langs=", ".join(langs) or "none"), model)
        reply = llm.json_from(raw)
        if not isinstance(reply, dict):
            return None
        texts = _strings(reply.get("claims", []))[:5]
        support = _strings(reply.get("queries", []))[:8]
        counter = _strings(reply.get("counter_queries", []))[:5]
        translations = reply.get("translated_queries", {})
        if not texts or not isinstance(translations, dict):
            return None
        translations = {lang: _strings(terms)[:3] for lang, terms in translations.items() if lang in langs}
    except Exception:
        return None  # transport, optional backend, or malformed tool response

    anchor = anchors(question)
    claims = [{"n": i + 1, "text": text[:300], "facet": "claim", "anchors": anchor,
               "terms": list(dict.fromkeys(anchor + key_terms(text, 10)))} for i, text in enumerate(texts)]
    queries = [{"q": question.strip(), "intent": "support", "claim": 1}]
    for intent, items in (("support", support), ("counter", counter)):
        for i, query in enumerate(items):
            # Model follow-ups sometimes lose the subject. Put its names back in the query.
            missing = [term for term in anchor[:2] if term.lower() not in query.lower()]
            queries.append({"q": (" ".join(missing + [query]))[:230], "intent": intent,
                            "claim": 1 + i % len(claims)})
    for lang, items in translations.items():
        queries.extend({"q": query[:200], "intent": "support", "claim": 1, "lang": lang} for query in items)
    return {"claims": claims, "queries": queries, "planner": "model"}


def plan(question: str, mode: str = "deep", alt: list[str] | None = None, langs: list[str] | None = None,
         extra_queries: list[str] | None = None, use_model: bool = False, model: dict | None = None,
         user_claims: list[str] | None = None) -> dict:
    p = None
    if use_model and llm.available(model) and not user_claims:
        p = model_plan(question, mode, langs or config.load()["languages"], model)
    if p is None:
        p = heuristic_plan(question, mode, alt or [], extra_queries or [], user_claims or [])
        if use_model:
            p["planner"] = "heuristic (model unavailable or reply unusable)"
    elif alt or extra_queries:
        p["queries"][:0] = [{"q": q, "intent": "support", "claim": 1} for q in (extra_queries or []) + (alt or [])]
    seen, uniq = set(), []
    for q in p["queries"]:
        k = q["q"].lower().strip()
        if k and k not in seen:
            seen.add(k)
            uniq.append(q)
    p["queries"] = uniq
    return p

STANCE_PROMPT = """Claim: {claim}

{passage}

Does the passage support the claim, challenge it, give only context, or is it irrelevant?
Answer with one word: supports, challenges, context, or irrelevant."""

def model_stance(claim: str, quote: str, model: dict | None, *, timeout=None) -> str | None:
    if claim.rstrip().endswith("?"):
        return "context"
    try:
        raw = llm.complete(STANCE_PROMPT.format(claim=claim, passage=safety.wrap_untrusted(quote)),
                           model, timeout=timeout).lower().strip()
    except Exception:
        return None
    answer = raw.rstrip(".")
    return answer if answer in {"supports", "challenges", "context", "irrelevant"} else None
