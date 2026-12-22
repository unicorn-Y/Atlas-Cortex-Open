"""Local world cards. SQLite is canonical; Markdown is a replace-only projection."""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
from pathlib import Path

from .dlp import sanitize_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS world_entities (
 key TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, summary TEXT NOT NULL,
 aliases_json TEXT NOT NULL, access_count INTEGER NOT NULL DEFAULT 0,
 last_mentioned_at REAL NOT NULL, version INTEGER NOT NULL, meta_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS world_entity_history (
 key TEXT NOT NULL, version INTEGER NOT NULL, changed_at REAL NOT NULL, snapshot TEXT NOT NULL,
 PRIMARY KEY(key,version));
"""
GROUPS = (
    ("笔记本", "另一台电脑", "便携电脑", "随身电脑", "便携机", "主脑", "远端电脑", "notebook", "laptop"),
    ("台式机", "主机", "台式电脑", "本机", "desktop", "workstation"),
    ("手机", "魅族", "安卓", "备用机", "控台", "meizu", "android", "phone"),
    ("网盘", "夸克", "冷归档", "云盘", "冷备", "备份", "quark", "rclone", "backup"),
    ("代理", "节点", "梯子", "科学上网", "分流", "clash", "proxy", "vpn"),
    ("派活", "子代理", "任务书", "调度", "dot", "astra", "subagent"),
    ("代码仓", "仓库", "源码", "repository", "repo"),
    ("入口", "服务地址", "endpoint", "service"),
    ("日志", "运行记录", "log", "诊断记录"),
)


@contextlib.contextmanager
def connection(db, schema="", *, write=False):
    """Never commit a different request's transaction on CortexDB's shared handle."""
    readonly = getattr(db, "read_only", False)
    if write and readonly:
        raise ValueError("read-only Cortex database")
    con = (sqlite3.connect(Path(db.db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
           if readonly else sqlite3.connect(str(db.db_path), timeout=5))
    con.row_factory = sqlite3.Row
    try:
        if schema and not readonly:
            con.executescript(schema)
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield con
        con.commit()
    finally:
        con.close()


def atomic_text(path: Path, text: str):
    """Same-directory replace, 0600 temp and no partial file on failed writes."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent,
                                     prefix=".cortex-", delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def clean(value, maximum=500):
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError("Expected bounded text")
    return sanitize_text(value.strip(), max_chars=0)[0]


def norm(value):
    return " ".join(unicodedata.normalize("NFKC", str(value)).casefold().split())


def table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def denies(con):
    """Expand historical world-card aliases as well as keys; never expand tombstone reasons."""
    result = set()
    if table(con, "memory_tombstones"):
        result = {(norm(r[0]), norm(r[1])) for r in con.execute(
            "SELECT target_type,target_key FROM memory_tombstones")}
    terms = {v for k, v in result if k in {"fact", "text", "memory"}}
    for k, v in result:
        if k in {"world_entity", "entity", "world"}:
            terms.add(v)
            if table(con, "world_entity_history"):
                for row in con.execute("SELECT snapshot FROM world_entity_history WHERE key=?", (v,)):
                    card = json.loads(row[0])
                    terms.update(norm(i) for i in [card["name"], *card["aliases"], card["summary"]] if i)
    return result, terms


def blocked(value, terms):
    s = norm(value)
    return any(t and t in s for t in terms)


def _card(row):
    c = dict(row)
    c["aliases"] = json.loads(c.pop("aliases_json"))
    c["meta_json"] = json.loads(c["meta_json"])
    return c


def _rank(c):
    days = max(0, time.time() - c["last_mentioned_at"]) / 86400
    return (math.log1p(c["access_count"]) + 2 / (1 + days / 14)) * (0.1 if c.get("stale_reason") else 1)


def _active(con):
    denied, terms = denies(con)
    cards = []
    for row in con.execute("SELECT * FROM world_entities WHERE status='active'"):
        card = _card(row)
        if blocked(" ".join([card["key"], card["name"], card["summary"], *card["aliases"]]), terms):
            continue
        cards.append(card)
    cards.sort(key=lambda c: (-_rank(c), c["key"]))
    for i, c in enumerate(cards):
        c["tier"] = "active" if i < 15 else "dormant"
    return cards


def _project(con, db):
    lines = ["# 现实档案", ""]
    for c in _active(con):
        lines.append(f"- [{c['kind']}] {c['name']} ({', '.join(c['aliases'])}) · {c['summary']}")
    atomic_text(db.db_path.parent / "world_state.md", "\n".join(lines) + "\n")


def refresh_after_revocation(db):
    with connection(db, SCHEMA, write=True) as con:
        _project(con, db)
    from .living_profile import refresh_profile_markdown
    refresh_profile_markdown(db)
    from .procedures import refresh_procedures_markdown
    refresh_procedures_markdown(db)


def upsert_world_entity(db, payload):
    key = norm(clean(payload.get("key"), 160))
    if not key:
        raise ValueError("Entity key required")
    with connection(db, SCHEMA, write=True) as con:
        row = con.execute("SELECT * FROM world_entities WHERE key=?", (key,)).fetchone()
        old = _card(row) if row else {}
        from .memory_hygiene import _patch, insert_metadata
        if row:
            _patch(con, db, "entity", key, {k:v for k,v in payload.items() if k != "key"}, "entity upsert")
            obj = _card(con.execute("SELECT * FROM world_entities WHERE key=?", (key,)).fetchone())
            obj["tier"] = next((c["tier"] for c in _active(con) if c["key"] == key), "dormant")
            return obj
        aliases = payload.get("aliases", old.get("aliases", []))
        if not isinstance(aliases, list) or len(aliases) > 40:
            raise ValueError("Expected up to 40 aliases")
        name = clean(payload.get("name", old.get("name", key)), 160)
        kind = clean(payload.get("kind", old.get("kind", "other")), 80)
        summary = clean(payload.get("summary", old.get("summary", "")), 2000)
        aliases = list(dict.fromkeys(clean(a, 160) for a in aliases if a))
        if not name or not kind:
            raise ValueError("Name and kind required")
        _, terms = denies(con)
        if blocked(" ".join([key, name, summary, *aliases]), terms):
            raise ValueError("Revoked entity or fact; restore its tombstone first")
        version = old.get("version", 0) + 1
        now = time.time()
        con.execute("""INSERT INTO world_entities(key,name,kind,summary,aliases_json,last_mentioned_at,version)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET name=excluded.name,kind=excluded.kind,
                    summary=excluded.summary,aliases_json=excluded.aliases_json,
                    last_mentioned_at=excluded.last_mentioned_at,version=excluded.version""",
                    (key, name, kind, summary, json.dumps(aliases, ensure_ascii=False), now, version))
        insert_metadata(con, "entity", key, payload, now)
        card = _card(con.execute("SELECT * FROM world_entities WHERE key=?", (key,)).fetchone())
        con.execute("INSERT INTO world_entity_history VALUES(?,?,?,?)",
                    (key, version, now, json.dumps(card, ensure_ascii=False)))
        _project(con, db)
        return next(c for c in _active(con) if c["key"] == key)


def revoke_world_entity(db, key, reason=""):
    key = norm(clean(key, 160))
    if not world_entity_history(db, key):
        raise KeyError(key)
    return db.add_tombstone("world_entity", key, clean(reason, 500))


def list_world_entities(db):
    with connection(db, SCHEMA) as con:
        return _active(con)


def world_entity_history(db, key):
    with connection(db, SCHEMA) as con:
        return [dict(json.loads(r[0]), changed_at=r[1]) for r in con.execute(
            "SELECT snapshot,changed_at FROM world_entity_history WHERE key=? ORDER BY version DESC", (norm(key),))]


def _expand(text):
    s = norm(text)
    return s + " " + " ".join(group[0] for group in GROUPS if any(x in s for x in group))


def _grams(text):
    units = re.findall(r"\w+", _expand(text), re.UNICODE)
    return collections.Counter(token for u in units for token in
                               ([u] + [u[i:i+n] for n in (2, 3) for i in range(len(u)-n+1)]))


def _cos(a, b):
    denom = math.sqrt(sum(x*x for x in a.values()) * sum(x*x for x in b.values()))
    return sum(x*b[k] for k, x in a.items()) / denom if denom else 0


def _vec_scores(con, query, cards):
    """Optional sqlite-vec fixed feature-hash index, requires no model download.
    See https://alexgarcia.xyz/sqlite-vec/python.html . Keys/revisions invalidate stale vectors.
    """
    if os.getenv("ATLAS_CORTEX_SQLITE_VEC") != "1":
        return {}
    try:
        import sqlite_vec
        try:
            con.enable_load_extension(True)
            sqlite_vec.load(con)
        finally:
            con.enable_load_extension(False)

        def embed(text):
            v = [0.] * 384
            for term, n in _grams(text).items():
                h = hashlib.blake2s(term.encode(), digest_size=4).digest()
                v[int.from_bytes(h, "big") % len(v)] += n
            return sqlite_vec.serialize_float32(v)

        con.execute("""CREATE TABLE IF NOT EXISTS world_entity_vectors(
                    key TEXT PRIMARY KEY,version INTEGER NOT NULL,vector BLOB NOT NULL)""")
        for c in cards:
            row = con.execute("SELECT version FROM world_entity_vectors WHERE key=?", (c["key"],)).fetchone()
            if not row or row[0] != c["version"]:
                con.execute("INSERT OR REPLACE INTO world_entity_vectors VALUES(?,?,?)",
                            (c["key"], c["version"], embed(" ".join([c["name"], *c["aliases"], c["summary"]]))))
        return {k: 1 - d for k, d in con.execute("SELECT key,vec_distance_cosine(vector,?) FROM world_entity_vectors",
                                                 (embed(query),)) if d is not None}
    except (ImportError, AttributeError, sqlite3.Error, OSError):
        return {}


def _embed_scores(con, query, cards):
    """Optional real OpenAI-compatible /embeddings cosine similarity with SQLite cache."""
    from .llm_client import fetch_embedding, resolve_embed_config
    cfg = resolve_embed_config()
    if not cfg:
        return {}
    q_vec = fetch_embedding(query, embed_config=cfg)
    if not q_vec:
        return {}
    con.execute("""CREATE TABLE IF NOT EXISTS world_entity_embeddings(
                key TEXT PRIMARY KEY, version INTEGER NOT NULL, model TEXT NOT NULL, vec_json TEXT NOT NULL)""")
    scores = {}
    q_norm = math.sqrt(sum(x * x for x in q_vec))
    if not q_norm:
        return {}
    for c in cards:
        row = con.execute(
            "SELECT version, model, vec_json FROM world_entity_embeddings WHERE key=?", (c["key"],)
        ).fetchone()
        vec = None
        if row and row[0] == c["version"] and row[1] == cfg["model"]:
            try:
                vec = json.loads(row[2])
            except ValueError:
                vec = None
        if vec is None:
            doc = " ".join([c["name"], *c["aliases"], c["kind"], c["summary"]])
            vec = fetch_embedding(doc, embed_config=cfg)
            if vec:
                con.execute(
                    "INSERT OR REPLACE INTO world_entity_embeddings VALUES(?,?,?,?)",
                    (c["key"], c["version"], cfg["model"], json.dumps(vec)),
                )
        if vec and len(vec) == len(q_vec):
            v_norm = math.sqrt(sum(x * x for x in vec))
            if v_norm:
                scores[c["key"]] = sum(a * b for a, b in zip(q_vec, vec)) / (q_norm * v_norm)
    return scores


def query_world_entities(db, query, limit=8, *, workspace="", active_tools=None):
    q = norm(clean(query, 2000))
    if not q:
        return []
    # Optional vec/embedding cache only needs write mode when enabled.
    need_cache_write = os.getenv("ATLAS_CORTEX_SQLITE_VEC") == "1"
    with connection(db, SCHEMA, write=need_cache_write) as con:
        from .memory_hygiene import scope_matches
        cards = [r for r in _active(con) if scope_matches(r,workspace,active_tools)]
        vec = _vec_scores(con, q, cards)
        emb = _embed_scores(con, q, cards)
        grams = _grams(q)
        scores = []
        for c in cards:
            labels = [norm(x) for x in [c["key"], c["name"], *c["aliases"]] if x]
            doc = " ".join([*labels, c["kind"], c["summary"]])
            lexical = max([4 if x == q else 3 if x in q else 2 if q in x else 0 for x in labels] or [0])
            sim = _cos(grams, _grams(doc))
            score = lexical + (1.3 if q in norm(doc) else 0) + sim + 0.3 * vec.get(c["key"], 0) + 2.2 * max(0.0, emb.get(c["key"], 0))
            if score > .07:
                scores.append(((score + min(.065, _rank(c) / 100)) * (.1 if c.get("stale_reason") else 1), c))
        scores.sort(key=lambda item: (-item[0], item[1]["key"]))
        hits = [c for _, c in scores[:max(0,min(int(limit),100))]]
    if hits and not getattr(db, "read_only", False):
        # Best-effort access_count touch; never fail a read query under concurrent sync write locks.
        try:
            with connection(db, SCHEMA, write=True) as wcon:
                for c in hits:
                    wcon.execute("UPDATE world_entities SET access_count=access_count+1,last_hit_at=? WHERE key=?", (time.time(),c["key"]))
                    c["access_count"] += 1
        except sqlite3.OperationalError:
            pass
    return hits
