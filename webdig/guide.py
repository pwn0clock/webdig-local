"""Find and compare resources for a plain-language request, without a language model.

A request such as "I want to learn X but I don't know maths, what should I read?" is parsed by rules
into a topic and criteria, turned into search queries, sent to the search routes (including the
Google app on the phone when enabled), and the best candidates are opened and compared. Criteria are
judged by wording found on each page and are reported with the passage that triggered them. They are
signals, not verified judgments. A configured local model can add queries; nothing depends on it.
"""
from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from . import android, config, llm, rank, routes, safety, store, workflow
from .document import canonical_url

ABBREVIATIONS = {"llm": "large language models", "llms": "large language models", "ml": "machine learning",
                 "ai": "artificial intelligence", "nlp": "natural language processing", "dl": "deep learning",
                 "rag": "retrieval augmented generation", "dsa": "data structures and algorithms",
                 "os": "operating systems", "dbms": "database systems", "cn": "computer networks"}
# key, label, how the request states it, words added to queries, wording that supports it on a page, wording against it
CRITERIA = [
    ("no_math", "needs little or no maths",
     r"(?:don'?t|do not|no|without|not good at|weak (?:in|at)|zero|bad at|hate)\W+(?:\w+\W+){0,4}?(?:maths?|mathematics|calculus|algebra|statistics)",
     ["without math", "intuitive explanation"],
     r"no math|without (?:the |any |much )?math|non-?mathematical|math-?free|no (?:prior )?(?:calculus|linear algebra)|intuitive (?:explanation|guide|introduction|understanding|way)|build(?:ing)? (?:an )?intuition|plain english|in simple terms|visual(?:ly)? explain\w*|no equations|for (?:everyone|non-?experts)",
     r"linear algebra|calculus|partial derivative|eigen\w+|jacobian|\\frac|\\sum|softmax\(|cross-entropy loss|matrix multiplication|backpropagat\w+ (?:equation|derivation)"),
    ("no_code", "needs little or no coding",
     r"(?:don'?t|do not|no|without|not good at|weak (?:in|at)|zero|bad at)\W+(?:\w+\W+){0,6}?(?:cod(?:e|ing)|program(?:ming)?|python)",
     ["no coding required", "for non-programmers"],
     r"no cod(?:e|ing)|without (?:any |writing )?cod(?:e|ing)|non-?programmers?|no programming|non-?technical|no technical background|conceptual (?:overview|introduction|understanding|guide|explanation)",
     r"import torch|pip install|jupyter|pytorch|tensorflow|def \w+\(|git clone|implement\w* (?:it )?(?:from scratch )?in python|coding exercise"),
    ("beginner", "starts from the beginning",
     r"beginner|from scratch|new to|newbie|start(?:ing)? out|no (?:prior )?background|don'?t know|do not know|basics",
     ["for beginners", "from scratch"],
     r"beginner|introduction to|introductory|from scratch|no prior (?:knowledge|experience)|\b101\b|explained simply|gentle (?:intro|guide)|primer|step[- ]by[- ]step|fundamentals|the basics|for everyone",
     r"prerequisites?:|assumes? (?:familiarity|knowledge|you (?:know|are familiar))|graduate[- ]level|advanced (?:course|topics)|research paper"),
    ("depth", "explains how it actually works",
     r"tech(?:nical)?(?:ie)? (?:person|people|pov|perspective|background)|engineer|properly|in[- ]depth|deep(?:ly)?|\bcore\b|under the hood|how .{0,30}works?|internals",
     ["how it works", "under the hood"],
     r"how (?:it|they|\w+) (?:actually |really )?works?|under the hood|architecture|internals|mechanism|attention|tokeni[sz]\w+|embedding|training|step by step|deep dive",
     r""),
    ("free", "free to use", r"\bfree\b|no cost|without paying", ["free"],
     r"\bfree\b|open access|no cost|creative commons", r"\$\d+|subscription|enroll(?:ment)? fee|buy now|paid course"),
]
GOAL = re.compile(r"\b(learn|study|understand|guides?|courses?|resources?|roadmap|tutorials?|books?|refer|read|watch|start)\b", re.I)
FILLER = set("""i i'm im want wanna need would like to learn learning study understand properly proper from a an the person people pov
point view perspective but and or all what which should refer referring guide guides resource resources know knowing do does don't
dont not no without my me for of in on at is are be it this that there some any can could please help how get good best really
actually kind kinda stuff etc also so with as about into then just very much more most way ways thing things tell give suggest
recommend recommendation recommendations list maths math mathematics coding code programming tech technical background
read reading watch watching use using find finding look looking begin buy pick choose
book books am explain explained explains work works working weak great nice video videos course courses tutorial tutorials
beginner beginners prior experience experienced newbie scratch free level
college university school class assignment detect detects detecting need needs already exist exists
build building develop developing create creating make making tool tools app apps project projects idea ideas research
researching paper papers study studies existing similar new own something anything everything related work done topic
core basic basics fundamental fundamentals concept concepts deep deeply advanced topic topics subject whole entire
through before after against between within during via per while when where who whose their them they these those its has have had
been was were will than such only each both either exist out up by if them our we you your
technically technical specifically specific unique uniquely uses used exactly basically generally mainly
across compare role roles lets creates already meaningful remain""".split())
# A request naming many things at once ("X attacks on Y in Z apps") is searched as overlapping parts, not as one long phrase.
COMPOUND = 5
RESEARCH_TEMPLATES = {"build": ["{core} github", "{core} open source tool"], "academic": ["{core} paper", "{core} survey"],
                      "": ["{core} writeup", "{core} blog"]}
TEMPLATES = ["best resources to learn {long}", "{long} explained {audience}", "how {long} work {style}",
             "{short} learning roadmap {audience}", "{long} {extra}", "{long} visual guide intuitive explanation",
             "{short} course {audience}", "{long} book {audience}", "reddit best way to learn {short} {audience}",
             "{short} explained from scratch blog"]
SEARCH_ROUTES = ("google_app", "searxng", "mwmbl", "marginalia", "wiby", "hn")
# What kind of request it is decides which extra sources and queries are worth the time.
BUILD = re.compile(r"\b(build\w*|develop\w*|creat\w+|mak(?:e|ing)|implement\w*|tools?|apps?|projects?|startup|product|idea|prior art|existing|"
                   r"alternatives?|competitors?|open[- ]source|librar(?:y|ies)|frameworks?|plugin|extension|cli)\b", re.I)
ACADEMIC = re.compile(r"\b(research\w*|papers?|stud(?:y|ies)|thesis|dissertation|literature|survey|college|universit\w+|journals?|academic|"
                      r"citations?|state of the art|experiments?|findings|evidence)\b", re.I)
EXTRA_ROUTES = {"build": ("github",), "academic": ("crossref", "openalex", "semantic_scholar")}
EXTRA_TEMPLATES = {"build": ["{long} open source tool", "{short} github", "existing tools for {long}", "{long} alternatives comparison",
                             "how I built {long} write-up", "{long} architecture design"],
                   "academic": ["{long} survey", "{long} literature review", "{long} state of the art", "{long} open problems"]}
SKIP_HOSTS = re.compile(r"(^|\.)(facebook|twitter|x|instagram|linkedin|pinterest|tiktok|t|bit|goo|amzn|play\.google|apps\.apple|"
                        r"accounts\.google|policies\.google|support\.google|web\.archive|creativecommons|gravatar|wordpress|doubleclick)\.(com|org|co|ly|gl|to|net)$")
KINDS = [("video", r"youtube\.com|youtu\.be|vimeo\.com"), ("forum", r"reddit\.com|news\.ycombinator|stackexchange|stackoverflow|quora\.com|lobste\.rs"),
         ("paper", r"arxiv\.org|doi\.org|aclanthology|openreview"), ("course", r"coursera|udemy|edx\.org|udacity|deeplearning\.ai|/courses?/|khanacademy|fast\.ai|/learn/"),
         ("book", r"manning\.com|oreilly\.com|/books?/|goodreads|amazon\.[a-z.]+/.*/dp/")]
LISTY = re.compile(r"\b(best|top \d+|\d+ (?:best|free|great)|resources|roadmap|awesome|curated|reading list|where to start|how to learn|study plan|learning path)\b", re.I)
CLAUSE = re.compile(r"[?!;]|\.(?=\s|$)|,\s*(?=which |what |lets? |and (?:creates?|compare|explain))|\band (?:explain|compare)\b", re.I)
CODE_NAME = re.compile(r"`([\w][\w.+:#/-]*)`|\b([a-zA-Z_]\w*(?:(?:::|\.)\w+)*)\s*\(\)")
NAMED_ROLES = re.compile(r"\broles? of ([\w.-]+(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+)[\w.-]+)+)", re.I)


def site(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    parts = host.split(".")
    keep = 3 if len(parts) > 2 and parts[-2] in ("co", "com", "ac", "org", "edu", "gov", "github", "substack", "medium") else 2
    return ".".join(parts[-keep:])

def subject_words(text: str) -> list[str]:
    """Keep terms in their original order, including punctuation in identifiers."""
    return list(dict.fromkeys(w.replace("-learning", " learning")
                             for w in re.findall(r"[a-z0-9][a-z0-9+#._-]*", text.lower())
                             if len(w) > 1 and w not in FILLER and w not in rank.STOP and not w.endswith("-specific")))


def understand(question: str, topic: str = "") -> dict:
    """Rules only: topic words, stated criteria and search queries."""
    lowered = question.lower()
    criteria = [key for key, _, stated, *_ in CRITERIA if re.search(stated, lowered)]
    named, focused, clauses = [], [], []
    if not topic:
        cleaned = lowered
        for key, _, stated, *_ in CRITERIA:
            if key != "depth":                      # "how X works" contains the topic itself
                cleaned = re.sub(stated, " ", cleaned)
        cleaned = re.sub(r"under the hood|in[- ]depth|internals|(?:from|for|as) an? [\w ]{0,25}?(?:pov|perspective|point of view|engineer|"
                         r"developer|person|student|programmer)s?\b", " ", cleaned)
        cleaned = re.sub(r"\b(?:field )?studies (?:report|find|show)\b", " ", cleaned)
        # "machine learning" is a topic; "learning" alone is the user's verb.
        cleaned = re.sub(r"\b(machine|deep|federated|reinforcement|transfer|supervised|unsupervised|self-supervised|continual|meta|active|"
                         r"online|few-shot|representation|contrastive) learning\b", r"\1-learning", cleaned)
        clauses = [subject_words(part.strip(" ,")) for part in CLAUSE.split(cleaned) if part.strip(" ,")]
        words = subject_words(cleaned)
        main = next((clause for clause in clauses if len(clause) >= 4), words)
        named = [a or b for a, b in CODE_NAME.findall(question)]
        named += [w for group in NAMED_ROLES.findall(question) for w in subject_words(group)]
        named = list(dict.fromkeys(w.lower() for w in named))[:6]
        if named:
            context = [w for w in main if w not in named][:1]
            focused = [" ".join([*context, *named]), *(" ".join([*context, name]) for name in named)]
            for clause in clauses:
                if set(named) & set(clause):
                    facet = [w for w in clause if w not in named][:3]
                    focused.append(" ".join([*named, *facet]))
            main = list(dict.fromkeys([*context, *named, *main]))
        selected = main if len(main) <= 8 else list(dict.fromkeys([*main[:5], *main[-3:]]))
        topic = " ".join(selected)
    if not topic:
        raise ValueError("Could not find a topic in the request; pass one explicitly")
    short = topic
    long = " ".join(ABBREVIATIONS.get(w, w) for w in topic.split())
    audience = "for beginners" if "beginner" in criteria or {"no_math", "no_code"} & set(criteria) else ""
    style = next((c[3][0] for c in CRITERIA if c[0] in criteria and c[0] in ("no_math", "no_code")), "explained simply")
    extras = [phrase for c in CRITERIA if c[0] in criteria for phrase in c[3]]
    queries = []
    for template in TEMPLATES:
        for extra in (extras or [""]) if "{extra}" in template else [""]:
            q = " ".join(template.format(long=long, short=short, audience=audience, style=style, extra=extra).split())
            if q not in queries:
                queries.append(q)
    intents = [name for name, pattern in (("build", BUILD), ("academic", ACADEMIC)) if pattern.search(question)]
    for name in intents:
        queries[4:4] = [q for q in (" ".join(t.format(long=long, short=short).split()) for t in EXTRA_TEMPLATES[name]) if q not in queries][:4]
    terms = set(rank.tokens(long + " " + short)) - set(rank.STOP)
    learning = bool(GOAL.search(question)) and "academic" not in intents
    parts = short.split()
    search_topic = long
    if len(parts) >= COMPOUND:
        mid = len(parts) // 2
        head = parts[:3]                                         # the subject comes first; every part keeps hold of it
        cores = list(dict.fromkeys(" ".join(dict.fromkeys(p)) for p in (parts[:4], parts[:2] + parts[-2:], head + parts[mid:mid + 2],
                                                                        parts[-4:], head)))
        # Product and project names written with capitals or digits ("LiteRT", "GPT-4") are the most specific words in a request.
        names = [n for n in dict.fromkeys(re.findall(r"(?<![.!?] )(?<!^)\b(?:[A-Z][a-z]+[A-Z]\w*|[A-Z]{2,}[\w-]*|[A-Za-z]+\d[\w.-]*)", question.strip()))
                 if n.lower() not in FILLER][:4]
        search_topic = " ".join(head)
        compound = [short, *cores]
        if "academic" in intents and not named:
            focused += [" ".join(head + parts[-3:]), " ".join(parts[1:3] + parts[-2:])]
        if "build" in intents and not named:
            for clause in clauses[1:3]:
                if clause and not set(clause) <= set(parts):
                    focused.append(" ".join([*parts[2:4], *clause[:4]]))
        compound += [f"{n} {' '.join(w for w in parts[:3] if w != n.lower())}" for n in names if n.lower() not in parts[:3]]
        for name in (*intents, ""):
            compound += [t.format(core=cores[0]) for t in RESEARCH_TEMPLATES[name]]
        compound += [f"{' '.join(head)} {phrase}" for c in CRITERIA if c[0] in criteria for phrase in c[3]]
        compound += [f"{c} {s}" for c in cores[1:3] for s in (("paper",) if "academic" in intents else ()) + (("github",) if "build" in intents else ())]
        queries = list(dict.fromkeys(" ".join(q.split()) for q in compound + (queries[:3] if learning else [])))
    elif intents and not learning:                               # a project or research request is not asking for courses
        plain = [long] + [" ".join(t.format(long=long, short=short).split()) for name in intents for t in EXTRA_TEMPLATES[name]]
        plain += [t.format(core=long) for name in (*intents, "") for t in RESEARCH_TEMPLATES[name]] + [f"{long} explained"]
        queries = list(dict.fromkeys(plain))
    queries = list(dict.fromkeys([*focused, *queries]))[:20 if len(parts) >= COMPOUND else 18]
    return {"question": question.strip(), "topic": short, "topic_expanded": long, "search_topic": search_topic, "terms": sorted(terms),
            "named_terms": named, "criteria": criteria, "intents": intents, "learning_request": learning, "queries": queries}


def model_queries(plan: dict, model: dict | None) -> list[str]:
    """Optional: let whichever local model is configured suggest more queries. Failure is not an error."""
    prompt = ("Suggest 5 web search queries that would find the best resources for this request. Reply with a JSON list of "
              f"strings only.\nRequest: {plan['question']}\nTopic: {plan['topic_expanded']}")
    try:
        found = llm.json_from(llm.complete(prompt, model, timeout=30))
        return [q.strip()[:160] for q in found if isinstance(q, str) and q.strip()][:6] if isinstance(found, list) else []
    except (llm.ModelError, ValueError, TypeError, OSError):
        return []


ROUTE_WEIGHT = {"google_app": 3.0, "searxng": 2.0, "hn": 1.5}      # general engines rank better than small indexes
EXPLAINS = re.compile(r"\b(explain\w*|guide|intro\w*|how .{0,40}works?|learn\w*|course|tutorial|roadmap|primer|visual\w*|illustrated|"
                      r"beginners?|understanding|what (?:is|are)|from scratch|101|crash course|handbook|reading list|resources)\b", re.I)


def title_fit(title: str, plan: dict) -> float:
    """1.0 when the title is about the topic and reads like something that teaches it."""
    lowered = (title or "").lower()
    about = plan["topic_expanded"].lower().rstrip("s") in lowered or any(
        re.search(rf"\b{re.escape(w)}s?\b", lowered) for w in plan["topic"].lower().split())
    return (0.5 if about else 0.0) + (0.5 if EXPLAINS.search(lowered) else 0.0)


def matches_topic(plan: dict, blob: str) -> bool:
    """The whole phrase, or its abbreviation plus at least half of the other topic words."""
    blob = blob.lower()
    if plan["topic_expanded"].lower().rstrip("s") in blob or plan["topic"].lower() in blob:
        return True
    words = plan["topic"].lower().split()
    if len(words) >= COMPOUND:                                   # many concepts: enough of them, in any order
        found = sum(bool(re.search(rf"\b{re.escape(w[:max(4, len(w) - 2)])}", blob)) or ABBREVIATIONS.get(w, "\0").rstrip("s") in blob
                    for w in words)
        return found >= max(2, math.ceil(0.4 * len(words)))
    short = [w for w in words if w in ABBREVIATIONS]
    other = [w for w in words if w not in ABBREVIATIONS]
    named = not short or any(re.search(rf"\b{re.escape(w)}s?\b", blob) or ABBREVIATIONS[w].rstrip("s") in blob for w in short)
    need = math.ceil((0.5 if short else 0.6) * len(other))
    return named and sum(bool(re.search(rf"\b{re.escape(w[:max(4, len(w) - 2)])}", blob)) for w in other) >= need


def kind_of(url: str, title: str, outbound: int = 0, words: int = 0) -> str:
    for kind, pattern in KINDS:
        if re.search(pattern, url, re.I):
            return kind
    link_heavy = outbound >= 25 and (not words or words / outbound < 80)   # a long essay with many references is not a list
    return "list" if LISTY.search(title or "") or link_heavy else "article"


def judge(doc, plan: dict) -> dict:
    """Wording-based signals for each stated criterion, each with the passage that triggered it."""
    blocks = [b for b in doc.blocks if b.text]
    text = "\n".join(b.text for b in blocks)
    words = max(1, len(text.split()))
    lowered = text.lower()
    hits = sum(lowered.count(t) for t in plan["terms"] if len(t) > 2)
    code_blocks = sum(b.kind == "code" for b in blocks)
    names = plan["topic"].lower().split()                        # how many of the request's own words the page uses at all
    # The first words of a request name its subject ("model extraction ..."); the rest narrow it. Missing the subject costs double.
    weights = [2 if n < 3 else 1 for n in range(len(names))]
    present = sum(weight for w, weight in zip(names, weights)
                  if re.search(rf"\b{re.escape(w[:max(4, len(w) - 2)])}", lowered) or ABBREVIATIONS.get(w, "\0").rstrip("s") in lowered)
    out = {"words": words, "topic_density": round(1000 * hits / words, 1), "topic_coverage": round(present / max(1, sum(weights)), 2),
           "code_blocks": code_blocks, "criteria": {}}
    for key, label, _, _, good, bad in CRITERIA:
        if key not in plan["criteria"]:
            continue
        plus = [(b, m) for b in blocks for m in [re.search(good, b.text, re.I)] if m]
        minus = [(b, m) for b in blocks for m in [re.search(bad, b.text, re.I)] if m] if bad else []
        against = len(minus) + (code_blocks if key == "no_code" else 0)
        # A page describes itself in its headings and opening; a stray phrase deep in the text is weak.
        early = [(b, m) for b, m in plus if b.kind == "heading" or b.i <= 25]
        verdict = ("against" if against > len(plus) else "supports" if early and against <= max(1, len(plus) // 2)
                   else "mixed" if plus else "unclear")
        block, match = minus[0] if verdict == "against" and minus else (early or plus or minus or [(None, None)])[0]
        quote = ""
        if block is not None:
            start = max(0, match.start() - 90)
            quote = " ".join(block.text[start:match.end() + 130].split())
        out["criteria"][key] = {"label": label, "verdict": verdict, "for": len(plus), "against": against, "quote": quote,
                                "block": block.i if block is not None else None,
                                "note": f"{code_blocks} code blocks" if key == "no_code" and code_blocks else ""}
    return out


def run(question: str, *, budget: float = 420, max_read: int = 36, limit: int = 8, topic: str = "", phone: bool = True,
        use_model: bool = False, model: dict | None = None, extra_queries: tuple = (), progress=None, rid: str | None = None) -> dict:
    if not math.isfinite(budget) or budget < 30 or not 1 <= max_read <= 80 or not 1 <= limit <= 20:
        raise ValueError("Use a budget of at least 30 seconds, 1-80 pages to read and 1-20 results per query")
    say = progress or (lambda *_: None)
    start = time.time()
    deadline = start + budget
    plan = understand(question, topic)
    plan["planner"] = "rules"
    if use_model and llm.available(model):
        added = model_queries(plan, model)
        plan["queries"] += [q for q in added if q not in plan["queries"]]
        plan["planner"] = "rules + model" if added else "rules (model gave no usable queries)"
    plan["queries"] = list(dict.fromkeys([*extra_queries, *plan["queries"]]))
    rid = rid or store.new_run(question, "guide", budget)
    store.update_run(rid, status="running")
    store.add_claim(rid, f"Resources about {plan['topic_expanded']}")
    cfg = config.load()
    usable = [r for r in SEARCH_ROUTES if r not in cfg["discovery"]["disabled"]
              and (r != "searxng" or cfg["discovery"]["searxng_url"]) and (r != "google_app" or (phone and cfg["android"]["enabled"]))]
    # The phone gets the request as written (Google handles plain language) and the leading queries.
    phone_queries = [plan["question"], *plan["queries"]][:cfg["android"]["max_per_run"]] if "google_app" in usable else []
    tasks = [("google_app", q) for q in phone_queries] + [(r, q) for q in plan["queries"] for r in usable if r != "google_app"]
    search_until, phone_until = start + budget * 0.3, start + budget * 0.65
    ledger = defaultdict(lambda: {"queries": 0, "hits": 0, "outcomes": defaultdict(int)})
    found, attempts = {}, []
    say(f"searching: {len(plan['queries'])} queries on {', '.join(usable)}")

    def one(task):
        try:
            return task, routes.run(*task, limit, phone_until if task[0] == "google_app" else search_until)
        except Exception as exc:                                   # a route bug must not sink the run
            return task, {"outcome": "error", "hits": [], "diagnostics": {"error": str(exc), "requests": []}}

    def absorb(futures):
        for (route, query), result in (f.result() for f in futures):
            entry = ledger[route]
            entry["queries"] += 1
            entry["hits"] += len(result["hits"])
            entry["outcomes"][result["outcome"]] += 1
            attempts.append({"route": route, "query": query, "outcome": result["outcome"], "hits": len(result["hits"]),
                             "detail": result["diagnostics"].get("detail") or result["diagnostics"].get("error") or ""})
            for position, item in enumerate(result["hits"], 1):
                host = site(item["url"])
                if not host or SKIP_HOSTS.search(host):
                    continue
                row = found.setdefault(canonical_url(item["url"]), {"url": item["url"], "title": item["title"], "snippet": item["snippet"],
                                                                     "routes": set(), "queries": set(), "best_rank": 99, "recommended_by": set()})
                row["routes"].add(route)
                row["queries"].add(query)
                row["best_rank"] = min(row["best_rank"], position)
                if len(item["title"]) > len(row["title"]):
                    row["title"] = item["title"]
                row["snippet"] = row["snippet"] or item["snippet"]

    # The phone does one search at a time. It keeps searching while the other routes' results are read.
    phone_pool = ThreadPoolExecutor(max_workers=1)
    phone_jobs = [phone_pool.submit(one, task) for task in tasks if task[0] == "google_app"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        absorb([pool.submit(one, task) for task in tasks if task[0] != "google_app"])

    def on_topic(row):
        blob = f"{row['title']} {row['snippet']} {row['url']}".lower()
        return matches_topic(plan, blob)

    def lead_score(row):
        blob = f"{row['title']} {row['snippet']}"
        fit = sum(bool(re.search(c[4], blob, re.I)) for c in CRITERIA if c[0] in plan["criteria"])
        kind = kind_of(row["url"], row["title"])
        return (0.6 * len(row["queries"]) + sum(ROUTE_WEIGHT.get(r, 1) for r in row["routes"]) + 3.0 * len(row["recommended_by"]) + 1.2 * fit
                + 2.0 * title_fit(row["title"], plan) + 1.0 / row["best_rank"] + rank.url_prior(row["url"])
                + (2.5 if wave == 1 and kind in ("list", "forum") else 0) - (4.0 if kind == "paper" and plan["learning_request"] else 0))

    off_topic = []

    def prune():
        for key in [k for k, row in found.items() if not row["recommended_by"] and k not in opened and not on_topic(row)]:
            off_topic.append(key)
            del found[key]

    opened, failed = {}, []
    prune()

    def read(key):
        row = found[key]
        remaining = deadline - time.time()
        if remaining < 4:
            return False
        try:
            doc, _, err = workflow.open_url(row["url"], rid, min(deadline, time.time() + 25), recover=True, title_hint=row["title"])
        except Exception as exc:
            doc, err = None, str(exc)
        if not doc or doc.access == "blocked" or doc.chars() < 400:
            failed.append({"url": row["url"], "title": row["title"], "reason": err or (doc.access if doc else "") or "too little readable text"})
            row["unreadable"] = True
            return True
        outbound = [l for l in doc.links if l.get("url", "").startswith("http") and site(l["url"]) != site(doc.final_url or row["url"])
                    and not SKIP_HOSTS.search(site(l["url"])) and len((l.get("text") or "").strip()) >= 3]
        row.update(doc=doc.id, final_url=doc.final_url or row["url"], title=doc.title or row["title"], access=doc.access,
                   kind=kind_of(doc.final_url or row["url"], doc.title or row["title"], len(outbound)), judged=judge(doc, plan))
        opened[key] = row
        # Lists and discussions recommend other resources: that is the comparison signal no single page gives.
        if row["kind"] in ("list", "forum"):
            for link in outbound[:120]:
                target = canonical_url(link["url"])
                try:
                    safety.check_url(link["url"], cfg["fetch"]["allow_private_hosts"], resolve=False)
                except ValueError:
                    continue
                other = found.setdefault(target, {"url": link["url"], "title": " ".join(link["text"].split())[:200], "snippet": "",
                                                  "routes": set(), "queries": set(), "best_rank": 99, "recommended_by": set()})
                other["recommended_by"].add(site(row["final_url"]))
        return True

    for wave in (1, 2):
        if wave == 2:
            say("collecting phone results")
            absorb(phone_jobs)
            phone_pool.shutdown()
            prune()
        # Wave 2 adds resources that the lists read in wave 1 recommend, when several independent sites agree.
        pool = [k for k, row in found.items() if k not in opened and not row.get("unreadable")
                and kind_of(row["url"], row["title"]) != "video"
                and (row["routes"] or len(row["recommended_by"]) >= 2 or on_topic(row))]
        pool.sort(key=lambda k: lead_score(found[k]), reverse=True)
        quota = max_read // 2 if wave == 1 else max_read - len(opened) - len(failed)
        say(f"reading wave {wave}: up to {max(0, quota)} of {len(pool)} candidates")
        for key in pool[:max(0, quota)]:
            if not read(key):
                break

    def final(row):
        j = row["judged"]
        verdicts = [c["verdict"] for c in j["criteria"].values()]
        fit = sum({"supports": 1.0, "mixed": 0.5, "unclear": 0.25, "against": -0.5}[v] for v in verdicts) / max(1, len(verdicts))
        agreement = min(1.0, (0.5 * len(row["queries"]) + sum(ROUTE_WEIGHT.get(r, 1) for r in row["routes"])
                              + 2.5 * len(row["recommended_by"])) / 10)
        substance = min(1.0, j["words"] / 1500) * (1.0 if row["access"] == "fulltext" else 0.6)
        topical = min(1.0, j["topic_density"] / 8)
        row["score"] = round(100 * max(0.0, 0.3 * fit + 0.25 * agreement + 0.2 * title_fit(row["title"], plan)
                                       + 0.15 * topical + 0.1 * substance))
        return row["score"]

    ranked = sorted(opened.values(), key=final, reverse=True)

    def public(row):
        out = {k: row.get(k) for k in ("score", "kind", "title", "final_url", "doc", "access")}
        out.update(url=out.pop("final_url") or row["url"], found_by=sorted(row["routes"]), queries_matched=len(row["queries"]),
                   recommended_by=sorted(row["recommended_by"]), words=row["judged"]["words"], code_blocks=row["judged"]["code_blocks"],
                   criteria=row["judged"]["criteria"])
        return out

    unread = sorted((row for key, row in found.items() if key not in opened), key=lead_score, reverse=True)
    report = {"run": rid, "question": plan["question"], "understood": plan,
              "resources": [public(r) for r in ranked if r["kind"] not in ("list", "forum", *(["paper"] if plan["learning_request"] else []))],
              "papers": [public(r) for r in ranked if r["kind"] == "paper" and plan["learning_request"]],
              "lists_and_discussions": [public(r) for r in ranked if r["kind"] in ("list", "forum")],
              "recommended_but_unread": [{"title": r["title"], "url": r["url"], "recommended_by": sorted(r["recommended_by"]),
                                          "found_by": sorted(r["routes"]), "kind": kind_of(r["url"], r["title"])}
                                         for r in unread if len(r["recommended_by"]) >= 2
                                         or (kind_of(r["url"], "") == "video" and (r["routes"] or r["recommended_by"]))][:25],
              "coverage": {"routes": {name: {"queries": e["queries"], "hits": e["hits"], "outcomes": dict(e["outcomes"])} for name, e in ledger.items()},
                           "routes_not_used": [r for r in SEARCH_ROUTES if r not in usable], "attempts": attempts,
                           "candidates_found": len(found) + len(off_topic), "dropped_off_topic": len(off_topic),
                           "pages_read": len(opened), "pages_failed": failed, "candidates_not_opened": len(unread) - len(failed),
                           "seconds": round(time.time() - start), "stopped_by_budget": time.time() >= deadline - 4,
                           "note": "Criteria verdicts come from wording on each page, shown with the passage that triggered them. "
                                   "They are signals, not verified judgments. Videos and blocked pages were not read."}}
    store.update_run(rid, status="done", stop_reason="budget" if report["coverage"]["stopped_by_budget"] else "complete",
                     spent=time.time() - start, state={"guide": report})
    return report


MARK = {"supports": "yes", "mixed": "partly", "unclear": "not stated", "against": "no"}


def render(report: dict, top: int = 15) -> str:
    plan, cov = report["understood"], report["coverage"]
    labels = {c[0]: c[1] for c in CRITERIA}
    lines = [f"# Resources for: {plan['topic_expanded']}", f"Run {report['run']} · {cov['seconds']} s · planner: {plan['planner']}", "",
             "## How the request was read", f"- Topic: {plan['topic']}" + (f" ({plan['topic_expanded']})" if plan["topic_expanded"] != plan["topic"] else ""),
             "- Criteria: " + (", ".join(labels[c] for c in plan["criteria"]) or "none stated"),
             "- Queries: " + "; ".join(plan["queries"]), ""]

    def entry(n, r):
        out = [f"{n}. **{r['title'][:120]}** ({r['kind']}, score {r['score']})", f"   {r['url']}",
               f"   Found by {', '.join(r['found_by']) or 'recommendation only'} on {r['queries_matched']} queries"
               + (f"; recommended by {', '.join(r['recommended_by'][:6])}" if r["recommended_by"] else "")
               + f"; {r['words']} words" + (f"; {r['code_blocks']} code blocks" if r["code_blocks"] else "")
               + ("" if r["access"] == "fulltext" else f"; access: {r['access']}")]
        for c in r["criteria"].values():
            where = f" [doc {r['doc']} block {c['block']}]" if c["block"] is not None else ""
            out.append(f"   - {c['label']}: {MARK[c['verdict']]}" + (f" — “{c['quote'][:220]}”{where}" if c["quote"] else ""))
        return out

    body = ["## Best matches"]
    for n, r in enumerate(report["resources"][:top], 1):
        body += entry(n, r)
    if not report["resources"]:
        body.append("No readable resource matched. See coverage below.")
    if report["lists_and_discussions"]:
        body += ["", "## Lists and discussions that recommend resources"]
        for n, r in enumerate(report["lists_and_discussions"][:8], 1):
            body += entry(n, r)
    if report.get("papers"):
        body += ["", "## Research papers found (rarely beginner material)"]
        body += [f"- {r['title'][:110]} {r['url']}" for r in report["papers"][:8]]
    if report["recommended_but_unread"]:
        body += ["", "## Recommended elsewhere or video, not read"]
        body += [f"- {r['title'][:100]} ({r['kind']}) {r['url']}" + (f" — recommended by {', '.join(r['recommended_by'][:5])}" if r["recommended_by"] else "")
                 for r in report["recommended_but_unread"][:15]]
    lines.append(safety.wrap_untrusted("\n".join(body)))
    lines += ["", "## Coverage"]
    lines += [f"- {name}: {e['queries']} queries, {e['hits']} hits, {json.dumps(e['outcomes'])}" for name, e in cov["routes"].items()]
    if cov["routes_not_used"]:
        lines.append("- Not used: " + ", ".join(cov["routes_not_used"]))
    lines += [f"- {cov['candidates_found']} candidates, {cov['dropped_off_topic']} dropped as off-topic, {cov['pages_read']} read, "
              f"{len(cov['pages_failed'])} could not be read, {cov['candidates_not_opened']} not opened"
              + (" (budget ended)" if cov["stopped_by_budget"] else ""), "- " + cov["note"]]
    return "\n".join(lines)
