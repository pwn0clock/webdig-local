"""Read one public X post by its link.

X serves the text of a public post to any website that embeds it. This module asks that embed endpoint
for a post whose id is already known. No login and no key. It reads one post per request and cannot search."""
from __future__ import annotations

import html
import json
import math
import re
from urllib.parse import urlsplit

from . import fetch
from .document import Block, Doc

HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
PATH = re.compile(r"/(?:[A-Za-z0-9_]{1,15}/status|i/(?:web/)?status)/([1-9][0-9]{0,19})(?:/.*)?")
EMBED = "https://cdn.syndication.twimg.com/tweet-result"


def post_id(url: str) -> str | None:
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in HOSTS:
        return None
    match = PATH.fullmatch(parts.path)
    return match[1] if match else None


def token(ident: str) -> str:
    """The value X's embed script sends with a post id: id / 1e15 * pi in base 36, without zeros or the point."""
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    value = int(ident) / 1e15 * math.pi
    whole, part, out = int(value), value - int(value), ""
    while whole:
        out = digits[whole % 36] + out
        whole //= 36
    for _ in range(8):
        part *= 36
        out += digits[int(part)]
        part -= int(part)
    return out.replace("0", "") or "0"


def _person(user: dict) -> str:
    handle, name = user.get("screen_name") or "", user.get("name") or ""
    return f"{name} (@{handle})" if name and handle else name or (f"@{handle}" if handle else "unknown author")


def _text(post: dict) -> str:
    """Post text with shortened links replaced by their targets and the trailing media link removed."""
    text = post.get("text") or ""
    entities = post.get("entities") or {}
    for link in entities.get("urls") or []:
        if link.get("url") and link.get("expanded_url"):
            text = text.replace(link["url"], link["expanded_url"])
    for media in entities.get("media") or []:
        if media.get("url"):
            text = text.replace(media["url"], "")
    return html.unescape(text).strip()


def to_doc(post: dict) -> Doc:
    ident = str(post.get("id_str") or "")
    user = post.get("user") or {}
    author, body = _person(user), _text(post)
    url = f"https://x.com/{user.get('screen_name') or 'i/web'}/status/{ident}"
    created = str(post.get("created_at") or "")
    doc = Doc(url=url, final_url=url, kind="html", via="x-embed",
              title=f"{author} on X: {' '.join(body.split())[:90]}",
              meta={"authors": [author], "date": created[:10], "site": "X", "post_id": ident,
                    "likes": post.get("favorite_count") or 0, "replies": post.get("conversation_count") or 0})
    lines = [body or "(post without text)",
             f"Posted {created[:16].replace('T', ' ')} UTC by {author} · {doc.meta['likes']} likes · {doc.meta['replies']} replies"]
    for label, key in (("In reply to", "parent"), ("Quoted post by", "quoted_tweet")):
        other = post.get(key) or {}
        if other.get("text"):
            handle = (other.get("user") or {}).get("screen_name") or "unknown"
            lines.append(f"{label} @{handle}: {_text(other)}")
    for media in post.get("mediaDetails") or []:
        lines.append(f"Attached {media.get('type') or 'media'}: {media.get('ext_alt_text') or 'no description; not read'}")
    doc.blocks = [Block(n, "para", line) for n, line in enumerate(lines)]
    doc.links = [{"text": link.get("display_url") or link["expanded_url"], "url": link["expanded_url"], "block": 0}
                 for link in (post.get("entities") or {}).get("urls") or [] if link.get("expanded_url")]
    if post.get("note_tweet"):
        doc.access = "partial_text"
        doc.notes.append("long post: the embed endpoint returns only its opening")
    return doc


def read(ident: str, deadline: float | None = None) -> tuple[Doc | None, str]:
    """(document, "") for a readable public post, else (None, reason). A removed post is not a failed request."""
    response = fetch.fetch(f"{EMBED}?id={ident}&token={token(ident)}&lang=en", transport="http", deadline=deadline,
                           wayback=False, structured=True)
    if response.status == 404:
        return None, "x-post-not-found: deleted, protected or never public"
    if not response.ok:
        return None, "x-embed: " + (response.error or f"http-{response.status}")
    try:
        post = json.loads(response.body)
    except ValueError:
        post = None
    if not isinstance(post, dict) or not post:
        return None, "x-embed: unrecognized response"
    if post.get("__typename") != "Tweet" or not post.get("id_str"):
        reason = ((post.get("tombstone") or {}).get("text") or {}).get("text") or "no public text"
        return None, f"x-post-unavailable: {' '.join(str(reason).split())[:160]}"
    return to_doc(post), ""
