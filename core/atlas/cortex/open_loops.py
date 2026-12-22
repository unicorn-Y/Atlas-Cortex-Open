"""Stable open-loop identities survive journal regeneration; manual states win."""
from __future__ import annotations

import hashlib
import json
import time

from .world_state import blocked, clean, connection, denies, norm

SCHEMA = """
CREATE TABLE IF NOT EXISTS open_loops (
 id TEXT PRIMARY KEY,text TEXT NOT NULL,status TEXT NOT NULL,source_date TEXT NOT NULL,
 updated_at REAL NOT NULL,meta_json TEXT NOT NULL DEFAULT '{}');
"""
STATES = {"open", "done", "snoozed", "revoked"}


def _item(text, source_date):
    text = clean(text, 2000)
    if not text:
        raise ValueError("Loop text required")
    key = hashlib.sha256(norm(text).encode("utf-8")).hexdigest()[:32]
    return "loop-" + key, text, clean(source_date, 32)


def _put(con, text, date, deny):
    key, text, date = _item(text, date)
    excluded, terms = deny
    if (("open_loop", key) in excluded or ("journal", date) in excluded or blocked(text, terms)):
        return None
    con.execute("""INSERT INTO open_loops(id,text,status,source_date,updated_at)
                VALUES(?,?,'open',?,?) ON CONFLICT(id) DO NOTHING""", (key, text, date, time.time()))
    return dict(con.execute("SELECT * FROM open_loops WHERE id=?", (key,)).fetchone())


def sync_journal_loops(con, date, items):
    """Inherit the journal's transaction; never use executescript's implicit commit."""
    con.execute(SCHEMA)
    deny = denies(con)
    for item in items:
        if isinstance(item, str) and item.strip():
            _put(con, item[:2000], date, deny)


def add_open_loop(db, text, source_date=""):
    with connection(db, SCHEMA, write=True) as con:
        item = _put(con, text, source_date, denies(con))
        if not item:
            raise ValueError("Loop is revoked")
        return item


def list_open_loops(db, status=None):
    if status and status not in STATES:
        raise ValueError("Unknown status")
    with connection(db, SCHEMA, write=True) as con:
        deny = denies(con)
        for date, raw in con.execute("SELECT date,open_loops_json FROM journals"):
            for item in json.loads(raw or "[]"):
                if isinstance(item, str) and item.strip():
                    _put(con, item[:2000], date, deny)
        excluded, terms = deny
        return [dict(r) for r in con.execute("SELECT * FROM open_loops ORDER BY updated_at DESC,id")
                if (r["status"] == status if status else r["status"] != "revoked")
                and ("open_loop", r["id"]) not in excluded and ("journal", r["source_date"]) not in excluded
                and not blocked(r["text"], terms)]


def update_open_loop(db, id, status):
    if status not in STATES:
        raise ValueError("Unknown loop status")
    with connection(db, SCHEMA, write=True) as con:
        if not con.execute("UPDATE open_loops SET status=?,updated_at=? WHERE id=?", (status,time.time(),id)).rowcount:
            raise KeyError(id)
        return dict(con.execute("SELECT * FROM open_loops WHERE id=?", (id,)).fetchone())
