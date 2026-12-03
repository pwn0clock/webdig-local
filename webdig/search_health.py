"""Coordinate search requests from CLI and MCP processes sharing a Webdig home."""
from __future__ import annotations

import math
import sqlite3
import time
from contextlib import closing, contextmanager
from email.utils import parsedate_to_datetime

from . import config


def delay_seconds(value: str, now: float) -> int:
    try:
        if value.strip().isdigit():
            return max(0, int(value.strip()))
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - now))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _connect():
    db = sqlite3.connect(config.home() / "search-health.db", timeout=3)
    db.execute("""CREATE TABLE IF NOT EXISTS schedule
                  (host TEXT PRIMARY KEY, next_start REAL DEFAULT 0,
                   until REAL DEFAULT 0, reason TEXT DEFAULT '')""")
    db.execute("CREATE TABLE IF NOT EXISTS daily (key TEXT, day TEXT, n INTEGER DEFAULT 0, PRIMARY KEY (key, day))")
    return db


def count(key: str) -> int:
    """Requests recorded today (local date) under a key with a daily cap."""
    with closing(_connect()) as db:
        row = db.execute("SELECT n FROM daily WHERE key=? AND day=?", (key, time.strftime("%Y-%m-%d"))).fetchone()
    return row[0] if row else 0


def bump(key: str) -> None:
    with closing(_connect()) as db, db:
        db.execute("INSERT INTO daily(key, day, n) VALUES(?,?,1) ON CONFLICT(key, day) DO UPDATE SET n=n+1",
                   (key, time.strftime("%Y-%m-%d")))


def seconds_to_midnight() -> int:
    now = time.localtime()
    return 86400 - (now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec)


def acquire(host: str, spacing: float, deadline: float | None) -> tuple[str, int]:
    """Check again after sleeping so a concurrent 429 supersedes any pending slot."""
    while True:
        with closing(_connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO schedule(host) VALUES(?)", (host,))
            start, until, reason = db.execute(
                "SELECT next_start, until, reason FROM schedule WHERE host=?", (host,)).fetchone()
            now = time.time()
            if until > now:
                return reason, math.ceil(until - now)
            if deadline is not None and now >= deadline:
                return "deadline", 0
            wait = start - now
            if wait <= 0:
                db.execute("UPDATE schedule SET next_start=? WHERE host=?", (now + spacing, host))
                return "", 0
            if deadline is not None and start >= deadline:
                return "scheduled", math.ceil(wait)
        time.sleep(wait)


def defer(host: str, reason: str, seconds: int) -> None:
    until = time.time() + seconds
    with closing(_connect()) as db, db:
        db.execute("""INSERT INTO schedule(host, until, reason) VALUES(?,?,?)
                      ON CONFLICT(host) DO UPDATE SET until=excluded.until, reason=excluded.reason
                      WHERE excluded.until > schedule.until""", (host, until, reason))


@contextmanager
def host_lock(host, deadline):
    """OS releases the per-host lock even if a search worker dies mid-request."""
    import fcntl
    from hashlib import sha256
    directory = config.home() / "host-locks"
    directory.mkdir(exist_ok=True)
    with (directory / sha256(host.lower().encode()).hexdigest()).open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is not None and time.time() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        yield True
