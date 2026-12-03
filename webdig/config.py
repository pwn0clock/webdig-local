"""Configuration. Plain TOML, no secrets. Nothing in this package reads a search API key."""
from __future__ import annotations
import copy, os, tomllib
from pathlib import Path

DEFAULTS: dict = {
    "fetch": {
        "user_agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
        "timeout": 12,
        "ca_bundle": "",
        "upstream_proxy": "",
        "min_delay_per_host": 1.5,     # seconds between requests to one host
        "max_bytes": 40_000_000,
        "respect_robots": False,       # search-result pages are usually disallowed; see README
        "cache_ttl": 86_400,
        "allow_private_hosts": False,  # SSRF guard; tests turn this on for 127.0.0.1
        "browser_fallback": True,      # retry blocked / JS-only pages in the local browser
        "wayback_fallback": True,      # retry dead pages through the Wayback Machine
        "wayback_base": "https://web.archive.org",
    },
    "browser": {
        "enabled": "auto",             # auto | true | false
        "executable_path": "",         # empty = installed Google Chrome, then Chromium
        "args": [],
        "headless": True,
        "sandbox": True,
        "startup_timeout_ms": 7000,
        "settle_ms": 650,
    },
    "discovery": {
        "metadata_routes": False,
        "contact_email": "",
        "tor_routes": [],
        "tor_port": 9050,
        "general": ["yahoo_jp", "mwmbl", "ddg_browser", "seznam_browser", "marginalia", "mojeek", "bing", "google_browser", "brave", "wiby", "wikipedia"],
        "copy_engines": ["yahoo_jp", "nerc_archive"],
        "general_per_round": 2,
        "max_results": 10,
        "disabled": ["google_scholar"],
        "searxng_url": "",             # optional LOCAL instance, e.g. http://127.0.0.1:8888
    },
    "android": {
        "enabled": False,              # phone searches run under the owner's Google account; opt in
        "adb": "adb",
        "serial": "",                  # needed only when several phones are attached
        "spacing": 20,                 # seconds between phone searches
        "max_per_run": 4,
        "deep_max_per_run": 10, "deep_per_hour": 15,        # phone searches in one `dig` run; each may load several result pages
        "max_per_day": 60,
        "max_taps": 10,                # results opened briefly on the phone to read their exact URL
        "launch_timeout": 25,
        "challenge_cooldown_hours": 6,
    },
    "pdf": {"ocr": "auto", "ocr_max_pages": 8, "ocr_timeout": 12, "tables": True},
    "budget": {"quick_seconds": 90, "deep_seconds": 900, "quick_docs": 6, "docs_per_round": 6,
               "max_rounds": 8, "novelty_rounds": 2, "min_new_per_round": 1},
    "model": {"kind": "none",          # none | command | openai_compat
              "command": "",           # reads prompt on stdin, writes completion on stdout
              "base_url": "http://127.0.0.1:11434/v1", "model": "", "timeout": 25,
              "max_tokens": 768, "temperature": 0.2,   # raise max_tokens for a model that reasons before it answers
              "json_mode": "off"},                     # off | json_object | json_schema: constrain JSON replies on servers that support it
    "mcp": {"profile": "full",          # full | core (eight tools with short descriptions, for small local models)
            "max_output_chars": 0},     # ceiling for one tool result; 0 = none (full) or 12,000 (core)
    "x": {"read_posts": True,           # read a public post by its link through X's public embed endpoint
          "index_engines": ["yahoo_jp", "ddg_html"]},   # keyless web indexes asked for site:x.com results
    "languages": [],
    "source_types": {},                # regex -> primary|preprint|dataset|official|archive|secondary|tertiary
    "engines": {},                     # user-defined or overridden engines
}

def home() -> Path:
    p = Path(os.environ.get("WEBDIG_HOME") or Path.home() / ".webdig")
    p.mkdir(parents=True, exist_ok=True)
    return p

def _merge(a: dict, b: dict) -> dict:
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            _merge(a[k], v)
        else:
            a[k] = v
    return a

_cache: dict | None = None

def load(reload: bool = False) -> dict:
    global _cache
    if _cache is not None and not reload:
        return _cache
    cfg = copy.deepcopy(DEFAULTS)
    path = Path(os.environ.get("WEBDIG_CONFIG") or home() / "config.toml")
    if path.exists():
        _merge(cfg, tomllib.loads(path.read_text(encoding="utf8")))
    cfg["_path"] = str(path)
    _cache = cfg
    return cfg
