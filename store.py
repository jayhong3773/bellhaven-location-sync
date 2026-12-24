"""SQLite-backed proposal queue.

Idempotency: every proposal has key = sha1(kind + signature). The signature holds only
decision-relevant content (account ids, target field values), never dates or note text.
  - key already decided (approved/rejected/superseded) -> never re-proposed
  - key pending -> evidence refreshed in place
  - pending key not produced by today's run -> marked stale (CRM/website changed under it)
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from config import DB_PATH

DECIDED = ("approved", "rejected", "superseded")

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
  key TEXT PRIMARY KEY,
  kind TEXT, subject TEXT, title TEXT, confidence TEXT, grp TEXT, url TEXT,
  evidence TEXT, actions TEXT, signature TEXT,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected|superseded|stale|failed|info
  first_seen TEXT, last_seen TEXT, decided_at TEXT, reviewer_comment TEXT, result TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  run_id INTEGER PRIMARY KEY AUTOINCREMENT, started TEXT, finished TEXT,
  locations INTEGER, accounts INTEGER, new_pending INTEGER, refreshed INTEGER, skipped_decided INTEGER,
  staled INTEGER
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def key_for(p: dict) -> str:
    raw = p["kind"] + "|" + json.dumps(p["signature"], sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def upsert_run(con, proposals: list[dict], n_locs: int, n_accts: int) -> dict:
    started = now()
    stats = {"new_pending": 0, "refreshed": 0, "skipped_decided": 0, "staled": 0}
    seen = set()
    for p in proposals:
        k = key_for(p)
        seen.add(k)
        row = con.execute("SELECT status FROM proposals WHERE key=?", (k,)).fetchone()
        status = "info" if p["kind"] == "CONFIRMED" else "pending"
        vals = (p["kind"], p["subject"], p["title"], p["confidence"], p.get("group"), p.get("url", ""),
                json.dumps(p["evidence"]), json.dumps(p["actions"]), json.dumps(p["signature"]))
        if row is None:
            con.execute("""INSERT INTO proposals (kind,subject,title,confidence,grp,url,evidence,actions,signature,
                           key,status,first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (*vals, k, status, started, started))
            stats["new_pending"] += status == "pending"
        elif row["status"] in DECIDED:
            stats["skipped_decided"] += 1
            con.execute("UPDATE proposals SET last_seen=? WHERE key=?", (started, k))
        else:  # pending / stale / failed / info -> refresh with latest evidence, reopen
            con.execute("""UPDATE proposals SET kind=?,subject=?,title=?,confidence=?,grp=?,url=?,evidence=?,
                           actions=?,signature=?,status=?,last_seen=? WHERE key=?""",
                        (*vals, status if row["status"] != "failed" else "failed", started, k))
            stats["refreshed"] += 1
    for r in con.execute("SELECT key FROM proposals WHERE status IN ('pending','info')").fetchall():
        if r["key"] not in seen:
            con.execute("UPDATE proposals SET status='stale', result=? WHERE key=?",
                        ("Not produced by latest run: CRM or website already changed.", r["key"]))
            stats["staled"] += 1
    con.execute("""INSERT INTO runs (started,finished,locations,accounts,new_pending,refreshed,skipped_decided,staled)
                   VALUES (?,?,?,?,?,?,?,?)""", (started, now(), n_locs, n_accts, *stats.values()))
    con.commit()
    return stats


def get(con, key):
    return con.execute("SELECT * FROM proposals WHERE key=?", (key,)).fetchone()


def decide(con, key, status, comment="", result=""):
    con.execute("UPDATE proposals SET status=?, decided_at=?, reviewer_comment=?, result=? WHERE key=?",
                (status, now(), comment, result, key))
    con.commit()
