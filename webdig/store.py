"""Resumable research log: one SQLite file plus extracted documents as JSON."""
from __future__ import annotations
import json, os, re, secrets, sqlite3, tempfile, time
from . import config
from .document import Doc, canonical_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, question TEXT, mode TEXT, status TEXT, created REAL,
  updated REAL, budget REAL, spent REAL DEFAULT 0, stop_reason TEXT DEFAULT '', state TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS claims(run TEXT, n INTEGER, text TEXT, facet TEXT, terms TEXT DEFAULT '', anchors TEXT DEFAULT '[]', PRIMARY KEY(run,n));
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, run TEXT, t REAL, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS hits(run TEXT, canon TEXT, url TEXT, title TEXT, snippet TEXT, engines TEXT, best_rank INTEGER,
  query TEXT, intent TEXT, claim INTEGER, score REAL, opened INTEGER DEFAULT 0, src_doc TEXT DEFAULT '', PRIMARY KEY(run,canon));
CREATE TABLE IF NOT EXISTS docs(run TEXT, doc TEXT, url TEXT, title TEXT, source_type TEXT, access TEXT, stable TEXT,
  date TEXT, via TEXT, flags TEXT, parent TEXT DEFAULT '', PRIMARY KEY(run,doc));
CREATE TABLE IF NOT EXISTS evidence(id INTEGER PRIMARY KEY, run TEXT, claim INTEGER, doc TEXT, block INTEGER, quote TEXT,
  locator TEXT, stance TEXT, stance_by TEXT, score REAL, intent TEXT, cites TEXT DEFAULT '[]', note TEXT DEFAULT '',
  UNIQUE(run,claim,doc,block));
CREATE TABLE IF NOT EXISTS edges(run TEXT, src TEXT, dst_canon TEXT, kind TEXT, PRIMARY KEY(run,src,dst_canon));
"""

def db() -> sqlite3.Connection:
    con = sqlite3.connect(config.home() / "research.db", timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con

def new_run(question: str, mode: str, budget: float) -> str:
    rid = "r" + time.strftime("%m%d") + secrets.token_hex(6)
    with db() as con:
        con.execute("INSERT INTO runs(id,question,mode,status,created,updated,budget) VALUES(?,?,?,?,?,?,?)",
                    (rid, question, mode, "open", time.time(), time.time(), budget))
    return rid

def run(rid: str) -> dict:
    r = db().execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
    if not r:
        raise KeyError(f"no run {rid!r}; see `webdig runs`")
    d = dict(r)
    d["state"] = json.loads(d["state"] or "{}")
    return d

def update_run(rid: str, **kw) -> None:
    if "state" in kw:
        kw["state"] = json.dumps(kw["state"])
    kw["updated"] = time.time()
    with db() as con:
        con.execute(f"UPDATE runs SET {','.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), rid))

def runs() -> list[dict]:
    return [dict(r) for r in db().execute("SELECT id,question,mode,status,created,spent,stop_reason FROM runs ORDER BY created DESC")]

def log(rid: str, kind: str, /, **data) -> None:
    with db() as con:
        con.execute("INSERT INTO events(run,t,kind,data) VALUES(?,?,?,?)", (rid, time.time(), kind, json.dumps(data, default=str)))

def events(rid: str, kind: str | None = None) -> list[dict]:
    q = "SELECT t,kind,data FROM events WHERE run=?" + (" AND kind=?" if kind else "") + " ORDER BY id"
    return [{**json.loads(r["data"]), "t": r["t"], "kind": r["kind"]} for r in db().execute(q, (rid, kind) if kind else (rid,))]

def set_claims(rid: str, claims: list[dict]) -> None:
    with db() as con:
        for c in claims:
            con.execute("INSERT OR REPLACE INTO claims(run,n,text,facet,terms,anchors) VALUES(?,?,?,?,?,?)",
                        (rid, c["n"], c["text"], c.get("facet", "claim"), json.dumps(c.get("terms", [])), json.dumps(c.get("anchors", []))))

def add_claim(rid: str, text: str, facet: str = "claim") -> int:
    n = (db().execute("SELECT COALESCE(MAX(n),0) m FROM claims WHERE run=?", (rid,)).fetchone()["m"]) + 1
    set_claims(rid, [{"n": n, "text": text, "facet": facet}])
    return n

def claims(rid: str) -> list[dict]:
    return [dict(r) | {"terms": json.loads(r["terms"] or "[]"), "anchors": json.loads(r["anchors"] or "[]")} for r in db().execute("SELECT * FROM claims WHERE run=? ORDER BY n", (rid,))]

def add_hit(rid: str, h, score: float, claim: int = 0, src_doc: str = "") -> bool:
    """Insert or merge a candidate. Returns True when the URL is new to this run."""
    canon = canonical_url(h.url)
    with db() as con:
        row = con.execute("SELECT engines,score,best_rank FROM hits WHERE run=? AND canon=?", (rid, canon)).fetchone()
        if row:
            previous = set(json.loads(row["engines"]))
            engs = sorted(previous | {h.engine})
            con.execute("UPDATE hits SET engines=?,score=?,best_rank=? WHERE run=? AND canon=?",
                        (json.dumps(engs), max(row["score"], score) + (0.2 if h.engine not in previous else 0),
                         min(row["best_rank"], h.rank or 99), rid, canon))
            return False
        con.execute("INSERT INTO hits(run,canon,url,title,snippet,engines,best_rank,query,intent,claim,score,src_doc) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (rid, canon, h.url, h.title, h.snippet, json.dumps([h.engine]),
                                                         h.rank or 99, h.query, h.intent, claim, score, src_doc))
        return True

def hits(rid: str, opened: int | None = None) -> list[dict]:
    q = "SELECT * FROM hits WHERE run=?" + ("" if opened is None else f" AND opened={int(opened)}") + " ORDER BY score DESC"
    return [dict(r) | {"engines": json.loads(r["engines"])} for r in db().execute(q, (rid,))]

def mark_opened(rid: str, url: str, state: int = 1) -> None:
    with db() as con:
        con.execute("UPDATE hits SET opened=? WHERE run=? AND canon=?", (state, rid, canonical_url(url)))

def save_doc(doc: Doc, rid: str | None = None, source_type: str = "", parent: str = "") -> None:
    d = config.home() / "docs"
    d.mkdir(exist_ok=True)
    path = d / f"{doc.id}.json"
    if not path.exists():
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=d, delete=False) as f:
            temp = f.name
            try:
                json.dump(doc.to_json(), f)
                f.flush()
                os.link(temp, path)
            except FileExistsError:
                pass
            finally:
                os.unlink(temp)
    if rid:
        with db() as con:
            con.execute("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (rid, doc.id, doc.url, doc.title, source_type, doc.access, doc.stable_id(),
                         doc.meta.get("date") or doc.meta.get("pdf_created") or "", doc.via, json.dumps(doc.flags), parent))

def load_doc(doc_id: str) -> Doc:
    if not re.match(r"\Ad(?:[0-9a-f]{8}|[0-9a-f]{16})\Z", doc_id):
        raise ValueError(f"invalid document id {doc_id!r}")
    p = config.home() / "docs" / f"{doc_id}.json"
    if not p.exists():
        raise KeyError(f"no document {doc_id!r}; open it first with `webdig open URL`")
    return Doc.from_json(json.loads(p.read_text(encoding="utf8")))

def docs(rid: str) -> list[dict]:
    return [dict(r) for r in db().execute("SELECT * FROM docs WHERE run=?", (rid,))]

def add_evidence(rid: str, claim: int, doc: str, block: int, quote: str, locator: str, stance: str, stance_by: str,
                 score: float, intent: str = "support", cites: list[str] | None = None, note: str = "") -> bool:
    with db() as con:
        cur = con.execute("INSERT OR IGNORE INTO evidence(run,claim,doc,block,quote,locator,stance,stance_by,score,intent,cites,note) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (rid, claim, doc, block, quote, locator, stance, stance_by,
                                                              score, intent, json.dumps(cites or []), note))
        if not cur.rowcount and stance_by in ("agent", "model"):
            con.execute("UPDATE evidence SET stance=?,stance_by=?,note=? WHERE run=? AND claim=? AND doc=? AND block=?",
                        (stance, stance_by, note, rid, claim, doc, block))
        return bool(cur.rowcount)

def evidence(rid: str) -> list[dict]:
    return [dict(r) | {"cites": json.loads(r["cites"])} for r in db().execute("SELECT * FROM evidence WHERE run=? ORDER BY claim, score DESC", (rid,))]

def drop_evidence(rid: str, eid: int) -> None:
    with db() as con:
        con.execute("DELETE FROM evidence WHERE run=? AND id=?", (rid, eid))

def add_edge(rid: str, src: str, dst_url: str, kind: str = "cites") -> None:
    with db() as con:
        con.execute("INSERT OR IGNORE INTO edges VALUES(?,?,?,?)", (rid, src, canonical_url(dst_url), kind))

def edges(rid: str) -> list[dict]:
    return [dict(r) for r in db().execute("SELECT * FROM edges WHERE run=?", (rid,))]
