"""Find public X posts: keyless web indexes first, optionally the Google app on the owner's phone, then read what was found."""
from __future__ import annotations

from contextlib import ExitStack
import re
import signal
import threading
import time
from urllib.parse import urlsplit

from . import android, config, engines, safety, x_posts

POST_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
POST_PATH = re.compile(r"/(?:[A-Za-z0-9_]+/status|i/(?:web/)?status)/([1-9][0-9]{0,19})(?:/.*)?")
X_SITE_LABEL = re.compile(r"(?:X|Twitter)(?:\s*[·•]\s*@?[\w.-]+)?", re.I)
SEARCHED = {"ok", "empty", "unresolved-only"}


def options(query, variants, pages, limit, budget_seconds):
    if not isinstance(query, str) or not query.strip() or len(query) > 250 or not query.isprintable():
        raise ValueError("Provide printable search terms up to 250 characters.")
    if variants is None:
        variants = []
    if type(variants) is not list or len(variants) > 5 or any(
        not isinstance(term, str) or not term.strip() or not term.isprintable() or len(term) > 250
        for term in variants
    ):
        raise ValueError("Provide up to five alternate search phrases of at most 250 characters each.")
    for value, low, high, label in ((pages, 1, 20, "pages per query"), (limit, 1, 100, "result limit"),
                                    (budget_seconds, 30, 300, "time budget in seconds")):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"Choose {label} between {low} and {high}.")
    return list(dict.fromkeys(term.strip() for term in [query, *variants]))


def post_id(path):
    match = POST_PATH.fullmatch(path)
    return match[1] if match else None


def stop_phone_search(_signum, _frame):
    raise SystemExit(143)


def index_search(terms, posts, coverage, limit, deadline):
    """Ask keyless web indexes for site:x.com results. An index that refuses is rested and reported, never read as empty."""
    names = [name for name in config.load()["x"]["index_engines"] if name in engines.registry()]
    resting, answered = set(), False
    for term in terms:
        for name in names:
            if name in resting or time.time() >= deadline or len(posts) >= limit:
                continue
            scoped = f"site:x.com {term}"
            result = engines.search(name, scoped, 10, deadline)
            state = result["outcome"]
            completed = state in ("ok", "explicit-empty")
            row = {"provider": name, "query": scoped, "pages": int(completed), "stop": state,
                   "detail": "" if completed else result.get("error", ""), "posts": 0, "leads": 0}
            coverage.append(row)
            for hit in result["hits"]:
                ident = x_posts.post_id(hit.url)
                if ident and ident not in posts:
                    posts[ident] = {"id": ident, "url": f"https://x.com/i/web/status/{ident}", "title": hit.title, "snippet": hit.snippet}
                    row["posts"] += 1
            answered = answered or completed
            if not completed:
                resting.add(name)
    return "searched web indexes" if answered else "web indexes unavailable"


def search(query, *, variants=None, pages=6, limit=60, budget_seconds=180, phone=False, indexes=True, read=8):
    terms = options(query, variants, pages, limit, budget_seconds)
    if type(phone) is not bool or type(indexes) is not bool:
        raise ValueError("Choose true or false for phone and for indexes.")
    if type(read) is not int or not 0 <= read <= 20:
        raise ValueError("Choose how many posts to read in full, from 0 to 20.")
    report = {"posts": [], "leads": [], "coverage": [], "outcome": "phone required", "query": terms[0], "not_searched": [], "read": 0}
    if not phone and not indexes:
        return report

    deadline = time.time() + budget_seconds
    posts, leads, linked_titles = {}, {}, set()
    if indexes:
        report["outcome"] = index_search(terms, posts, report["coverage"], limit, deadline)
    # Every phrase is searched on x.com before any phrase is repeated on twitter.com: the per-run cap is small.
    queries = [(term, f"site:{domain} inurl:status {term}") for domain in ("x.com", "twitter.com") for term in terms]
    searched = set()
    with ExitStack() as cleanup:
        if phone and threading.current_thread() is threading.main_thread():
            handler = signal.signal(signal.SIGTERM, stop_phone_search)
            cleanup.callback(signal.signal, signal.SIGTERM, handler)
        if phone:
            report["outcome"] = "searched Google app"
        for index, (term, scoped) in enumerate(queries if phone else ()):
            if len(posts) + len(leads) >= limit:
                report["outcome"] = "result limit"
                break
            if index >= android.cfg()["max_per_run"]:
                report["outcome"] = "phone query limit"
                break
            if time.time() >= deadline:
                report["outcome"] = "time budget"
                break
            result = android.search(scoped, limit, deadline, pages=pages, inspect_only=True)
            searched.add(term)
            state = result["outcome"]
            diagnostics = result["diagnostics"]
            row = {"provider": "google_app", "query": scoped, "pages": diagnostics.get("pages", 0),
                   "stop": state, "detail": diagnostics.get("detail", ""), "posts": 0, "leads": 0}
            report["coverage"].append(row)
            for item in result["unresolved"]:
                try:
                    url = urlsplit(item["origin"])
                except ValueError:
                    continue
                site = item["site"].strip()
                if url.netloc.lower() not in POST_HOSTS and site.casefold() not in POST_HOSTS and not X_SITE_LABEL.fullmatch(site):
                    continue
                title = item["title"]
                snippet = item["snippet"]
                ident = post_id(url.path) if url.scheme in {"http", "https"} and url.netloc.lower() in POST_HOSTS else None
                key = " ".join(title.casefold().split())
                if ident:
                    posts.setdefault(ident, {"id": ident, "url": f"https://x.com/i/web/status/{ident}", "title": title, "snippet": snippet})
                    linked_titles.add(key)
                    leads.pop(key, None)
                    row["posts"] += 1
                elif key not in linked_titles:
                    leads.setdefault(key, {"title": title, "snippet": snippet})
                    row["leads"] += 1
            if state not in SEARCHED:
                report["outcome"] = state
                break
    if phone:
        report["not_searched"] = [term for term in terms if term not in searched]
    report["posts"] = list(posts.values())[:limit]
    report["leads"] = list(leads.values())[:max(0, limit - len(report["posts"]))]
    if read and config.load()["x"]["read_posts"]:
        from . import workflow
        until = max(deadline, time.time() + 20)                 # reading what was found may add up to 20 seconds
        for post in report["posts"][:read]:
            if time.time() >= until:
                break
            doc, _, error = workflow.open_url(post["url"], None, until)
            if doc:
                post.update(url=doc.final_url, doc=doc.id, author=doc.meta["authors"][0], date=doc.meta["date"],
                            likes=doc.meta["likes"], replies=doc.meta["replies"], text=doc.blocks[0].text,
                            partial=doc.access != "fulltext")
                report["read"] += 1
            else:
                post["unread"] = error
    return report


def render(report):
    lines = [f"X search · {len(report['posts'])} post links · {len(report['leads'])} indexed leads · "
             f"{report.get('read', 0)} read in full · {report['outcome']}"]
    if report["outcome"] == "phone required":
        lines.append("Nothing was searched: indexes is off and phone is off. Leave indexes on to search public web indexes, "
                     "or pass phone=true to use the Google app on the owner's USB phone.")
    elif report["posts"]:
        lines.append("Posts shown with their text were read in full. Read any other with open(url). These are what the indexes hold, not X's live results.")
    else:
        lines.append("No post links came back. Try other phrasings in variants; phone=true adds the Google app on the owner's USB phone.")
    if report["outcome"] in {"challenge", "cooldown"}:
        lines.append("Google requested a check. Automatic Google searching is paused.")
    if report.get("not_searched"):
        lines.append("Not searched on the phone: " + "; ".join(report["not_searched"]) + ". Phone searches are capped per call; call again with these phrases.")
    fetched = []
    for row in report["coverage"]:
        message = f"{row['provider']} · {row['query']} · {row['pages']} page(s) · {row['posts']} links · {row['leads']} leads · {row['stop']}"
        if row["detail"] and row["detail"] != row["stop"]:
            message += f" ({row['detail']})"
        fetched.append(message)
    for item in [*report["posts"], *report["leads"]]:
        if item.get("text"):
            head = f"{item['author']} · {item['date']} · {item['likes']} likes · {item['replies']} replies · doc {item['doc']}"
            fetched.append("\n".join(["", head, item["url"], item["text"] + (" […long post, opening only]" if item.get("partial") else "")]))
        else:
            note = f"(not read: {item['unread']})" if item.get("unread") else ""
            fetched.append("\n".join(["", *(part for part in (item["title"], item.get("url", "Indexed lead with no post link"), item["snippet"], note) if part)]))
    if fetched:
        lines.append(safety.wrap_untrusted("\n".join(fetched)))
    return "\n".join(lines)
