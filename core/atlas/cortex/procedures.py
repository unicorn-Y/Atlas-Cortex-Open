"""Procedural memory (muscle memory / reusable SOPs & runbooks) for Atlas Cortex.

SQLite (`memory_procedures`) is canonical; `procedures.md` is a replace-only projection.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from typing import Any

from .dlp import sanitize_text
from .world_state import (
    GROUPS as WORLD_GROUPS,
    _cos,
    _grams,
    atomic_text,
    blocked,
    clean,
    connection,
    denies,
    norm,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_procedures (
    key TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    triggers_json TEXT NOT NULL DEFAULT '[]',
    command TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    pitfalls_json TEXT NOT NULL DEFAULT '[]',
    verify TEXT NOT NULL DEFAULT '',
    workspace TEXT NOT NULL DEFAULT '',
    use_count INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS memory_procedure_history (
    key TEXT NOT NULL,
    version INTEGER NOT NULL,
    changed_at REAL NOT NULL,
    snapshot TEXT NOT NULL,
    PRIMARY KEY(key, version)
);
"""

PROCEDURE_GROUPS = WORLD_GROUPS + (
    ("脚本", "命令", "命令行", "入口", "工具", "script", "command", "cli", "dispatch"),
    ("架构", "源码", "目录", "结构", "路由", "前端", "后端", "router", "frontend", "backend", "electron"),
    ("排障", "超时", "休眠", "乱码", "编码", "连接", "ssh", "cdp", "9222", "zerotier", "tailscale"),
)


def _clean_list(values: Any, max_items: int = 30, max_len: int = 400) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("Expected list of strings")
    if len(values) > max_items:
        raise ValueError(f"Too many items (max {max_items})")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = clean(str(item), max_len)
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            out.append(text)
    return out


def _proc_from_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["triggers"] = json.loads(d.pop("triggers_json") or "[]")
    d["steps"] = json.loads(d.pop("steps_json") or "[]")
    d["pitfalls"] = json.loads(d.pop("pitfalls_json") or "[]")
    d["meta"] = json.loads(d.pop("meta_json") or "{}")
    return d


def _rank(p: dict[str, Any]) -> float:
    days = max(0.0, time.time() - float(p.get("last_used_at") or 0.0)) / 86400.0
    return (math.log1p(int(p.get("use_count") or 0)) + 2.0 / (1.0 + days / 21.0)) * (0.1 if p.get("stale_reason") else 1)


def _expand(text: str) -> str:
    s = norm(text)
    extras = [g[0] for g in PROCEDURE_GROUPS if any(x in s for x in g)]
    return f"{s} {' '.join(extras)}" if extras else s


def _terms(text: str) -> list[str]:
    chunks = [c for c in re.split(r"[\s,，、;|+()（）\[\]【】《》\"'：:?？!！]+", norm(text)) if c]
    out: list[str] = []
    seen: set[str] = set()
    for ch in chunks:
        parts = re.findall(r"[\u4e00-\u9fff]+|[a-z0-9_.:/-]+", ch)
        for p in (parts if len(parts) > 1 else [ch]):
            if len(p) >= 2 and p not in seen:
                seen.add(p)
                out.append(p)
    return out[:16]


def _active_procedures(con: sqlite3.Connection, workspace: str = "") -> list[dict[str, Any]]:
    excluded, terms = denies(con)
    items: list[dict[str, Any]] = []
    for row in con.execute("SELECT * FROM memory_procedures WHERE status = 'active'"):
        p = _proc_from_row(row)
        if ("procedure", p["key"].casefold()) in excluded:
            continue
        blob = " ".join([
            p["key"], p["title"], p["summary"], p["command"], p["verify"],
            *p["triggers"], *p["steps"], *p["pitfalls"],
        ])
        if blocked(blob, terms):
            continue
        if workspace and p["workspace"] and norm(p["workspace"]) != norm(workspace):
            continue
        items.append(p)
    items.sort(key=lambda item: (-_rank(item), item["key"]))
    return items


def _project(con: sqlite3.Connection, db: Any) -> None:
    lines = ["# 程序性记忆（肌肉记忆 / SOP）", ""]
    for p in _active_procedures(con):
        trig = ", ".join(p["triggers"][:8])
        lines.append(f"## {p['title']} (`{p['key']}`)")
        if trig:
            lines.append(f"- 触发词: {trig}")
        lines.append(f"- 摘要: {p['summary']}")
        if p["command"]:
            lines.append(f"- 标准入口: `{p['command']}`")
        if p["steps"]:
            lines.append("- 步骤: " + " -> ".join(p["steps"][:8]))
        if p["pitfalls"]:
            lines.append("- 避坑: " + " | ".join(p["pitfalls"][:8]))
        if p["verify"]:
            lines.append(f"- 验收: {p['verify']}")
        lines.append("")
    atomic_text(db.db_path.parent / "procedures.md", "\n".join(lines).rstrip() + "\n")


def refresh_procedures_markdown(db: Any) -> None:
    with connection(db, SCHEMA) as con:
        _project(con, db)


def upsert_procedure(db: Any, payload: dict[str, Any]) -> dict[str, Any]:
    key = norm(clean(payload.get("key") or "", 160)).replace(" ", "_")
    if not key:
        raise ValueError("Procedure key required")
    with connection(db, SCHEMA, write=True) as con:
        row = con.execute("SELECT * FROM memory_procedures WHERE key = ?", (key,)).fetchone()
        old = _proc_from_row(row) if row else {}

        from .memory_hygiene import _patch, insert_metadata
        if row:
            _patch(con, db, "procedure", key, {k:v for k,v in payload.items() if k != "key"}, "procedure upsert")
            return _proc_from_row(con.execute("SELECT * FROM memory_procedures WHERE key=?", (key,)).fetchone())
        title = clean(payload.get("title", old.get("title", "")), 180)
        summary = clean(payload.get("summary", old.get("summary", "")), 1000)
        if not title or not summary:
            raise ValueError("Procedure title and summary required")

        triggers = _clean_list(
            payload.get("triggers", old.get("triggers", [])), max_items=30, max_len=120
        )
        command = clean(str(payload.get("command", old.get("command", ""))), 600)
        steps = _clean_list(
            payload.get("steps", old.get("steps", [])), max_items=20, max_len=400
        )
        pitfalls = _clean_list(
            payload.get("pitfalls", old.get("pitfalls", [])), max_items=20, max_len=400
        )
        verify = clean(str(payload.get("verify", old.get("verify", ""))), 500)
        workspace = clean(str(payload.get("workspace", old.get("workspace", ""))), 240)
        status = str(payload.get("status", old.get("status", "active"))).strip() or "active"
        if status not in ("active", "archived"):
            raise ValueError("Invalid procedure status")
        meta = payload.get("meta", old.get("meta", {}))
        if not isinstance(meta, dict):
            raise ValueError("meta must be a dict")
        safe_meta = json.loads(sanitize_text(json.dumps(meta, ensure_ascii=False), max_chars=0)[0])

        excluded, deny_terms = denies(con)
        blob = " ".join([key, title, summary, command, verify, *triggers, *steps, *pitfalls])
        if ("procedure", key.casefold()) in excluded or blocked(blob, deny_terms):
            raise ValueError("Revoked procedure or fact; restore its tombstone first")

        version = int(old.get("version", 0)) + 1
        now = time.time()
        use_count = int(old.get("use_count", 0))
        con.execute(
            """
            INSERT INTO memory_procedures (
                key, title, summary, triggers_json, command, steps_json, pitfalls_json,
                verify, workspace, use_count, last_used_at, version, status, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                title=excluded.title,
                summary=excluded.summary,
                triggers_json=excluded.triggers_json,
                command=excluded.command,
                steps_json=excluded.steps_json,
                pitfalls_json=excluded.pitfalls_json,
                verify=excluded.verify,
                workspace=excluded.workspace,
                last_used_at=excluded.last_used_at,
                version=excluded.version,
                status=excluded.status,
                meta_json=excluded.meta_json
            """,
            (
                key, title, summary,
                json.dumps(triggers, ensure_ascii=False),
                command,
                json.dumps(steps, ensure_ascii=False),
                json.dumps(pitfalls, ensure_ascii=False),
                verify, workspace, use_count, now, version, status,
                json.dumps(safe_meta, ensure_ascii=False),
            ),
        )
        insert_metadata(con, "procedure", key, payload, now)
        saved = _proc_from_row(con.execute("SELECT * FROM memory_procedures WHERE key = ?", (key,)).fetchone())
        con.execute(
            "INSERT INTO memory_procedure_history (key, version, changed_at, snapshot) VALUES (?, ?, ?, ?)",
            (key, version, now, json.dumps(saved, ensure_ascii=False)),
        )
        _project(con, db)
        return saved


def revoke_procedure(db: Any, key: str, reason: str = "") -> dict[str, Any]:
    norm_key = norm(clean(key, 160)).replace(" ", "_")
    if not procedure_history(db, norm_key):
        raise KeyError(norm_key)
    tomb = db.add_tombstone("procedure", norm_key, clean(reason, 500))
    refresh_procedures_markdown(db)
    return tomb


def list_procedures(db: Any, workspace: str = "") -> list[dict[str, Any]]:
    with connection(db, SCHEMA) as con:
        return _active_procedures(con, workspace=workspace)


def procedure_history(db: Any, key: str) -> list[dict[str, Any]]:
    norm_key = norm(key).replace(" ", "_")
    with connection(db, SCHEMA) as con:
        rows = con.execute(
            "SELECT snapshot, changed_at FROM memory_procedure_history WHERE key = ? ORDER BY version DESC",
            (norm_key,),
        ).fetchall()
        return [dict(json.loads(r[0]), changed_at=r[1]) for r in rows]


def query_procedures(
    db: Any, query: str, limit: int = 5, *, workspace: str = "", touch: bool = True, active_tools=None
) -> list[dict[str, Any]]:
    q = norm(clean(query, 2000))
    if not q:
        return []
    q_terms = _terms(q)
    q_grams = _grams(_expand(q))
    limit = max(0, min(int(limit), 50))
    if limit == 0:
        return []

    can_write = touch and not getattr(db, "read_only", False)
    with connection(db, SCHEMA, write=False) as con:
        from .memory_hygiene import scope_matches
        items = [r for r in _active_procedures(con) if scope_matches(r,workspace,active_tools)]
        scored: list[tuple[float, dict[str, Any]]] = []
        for p in items:
            labels = [norm(x) for x in [p["key"], p["title"], *p["triggers"]] if x]
            doc = norm(" ".join([
                *labels, p["summary"], p["command"], p["verify"],
                *p["steps"], *p["pitfalls"],
            ]))
            exact_label = max([4.5 if x == q else 3.2 if x in q else 2.2 if q in x else 0.0 for x in labels] or [0.0])
            term_label_hits = sum(1 for t in q_terms if any(t in lb or lb in t for lb in labels))
            term_doc_hits = sum(1 for t in q_terms if t in doc)
            coverage = (term_doc_hits / len(q_terms)) if q_terms else 0.0
            sim = _cos(q_grams, _grams(_expand(doc)))
            ws_bonus = 0.6 if (workspace and p["workspace"] and norm(workspace) == norm(p["workspace"])) else 0.0
            score = (
                exact_label
                + 1.3 * term_label_hits
                + 0.7 * term_doc_hits
                + 1.5 * coverage
                + (1.2 if q in doc else 0.0)
                + 1.4 * sim
                + ws_bonus
            )
            if score >= 0.45:
                scored.append(((score + min(0.35, _rank(p) / 20.0)) * (.1 if p.get("stale_reason") else 1), p))
        scored.sort(key=lambda item: (-item[0], item[1]["key"]))
        hits = [p for _, p in scored[:limit]]

    if can_write and hits:
        # Best-effort Hebbian touch: never fail a read recall if a background sync holds the write lock.
        try:
            now = time.time()
            with connection(db, SCHEMA, write=True) as wcon:
                for p in hits:
                    wcon.execute(
                        "UPDATE memory_procedures SET use_count = use_count + 1, last_used_at = ?, last_hit_at = ? WHERE key = ?",
                        (now, now, p["key"]),
                    )
                    p["use_count"] = int(p["use_count"]) + 1
                    p["last_used_at"] = now
        except sqlite3.OperationalError:
            pass
    return hits


def query_distilled_memory(
    db: Any, query: str, *, workspace: str = "", limit: int = 5
) -> dict[str, list[dict[str, Any]]]:
    """Layered fast recall across distilled memory before falling back to raw transcripts."""
    from .world_state import query_world_entities

    q = norm(clean(query, 2000))
    if not q:
        return {"procedures": [], "entities": [], "habits": [], "journals": []}

    q_terms = _terms(q)
    procedures = query_procedures(db, q, limit=min(limit, 5), workspace=workspace)
    entities = query_world_entities(db, q, limit=min(limit, 5), workspace=workspace)

    # Match active habits
    matched_habits: list[dict[str, Any]] = []
    try:
        rows = db.conn.execute(
            "SELECT id, category, title, content, strength FROM habits WHERE status = 'active'"
        ).fetchall()
        scored_h: list[tuple[int, dict[str, Any]]] = []
        for r in rows:
            if db.is_revoked("habit", r["id"]):
                continue
            hay = norm(f"{r['title']} {r['content']}")
            cnt = sum(1 for t in q_terms if t in hay) + (2 if q in hay else 0)
            if cnt > 0:
                scored_h.append((cnt, dict(r)))
        scored_h.sort(key=lambda x: (-x[0], x[1]["id"]))
        matched_habits = [h for _, h in scored_h[:min(limit, 3)]]
    except sqlite3.Error:
        pass

    # Match distilled journals (recent summaries/findings/decisions)
    matched_journals: list[dict[str, Any]] = []
    try:
        rows = db.conn.execute(
            "SELECT date, title, narrative, findings_json, decisions_json FROM journals ORDER BY date DESC LIMIT 30"
        ).fetchall()
        scored_j: list[tuple[tuple[int, str], dict[str, Any]]] = []
        for r in rows:
            if db.is_revoked("journal", r["date"]):
                continue
            hay = norm(f"{r['title']} {r['narrative']} {r['findings_json']} {r['decisions_json']}")
            cnt = sum(1 for t in q_terms if t in hay) + (2 if q in hay else 0)
            if cnt > 0:
                scored_j.append((
                    (cnt, r["date"]),
                    {
                        "date": r["date"],
                        "title": r["title"],
                        "preview": (r["narrative"] or "")[:240],
                    },
                ))
        scored_j.sort(key=lambda x: x[0], reverse=True)
        matched_journals = [j for _, j in scored_j[:min(limit, 3)]]
    except sqlite3.Error:
        pass

    return {
        "procedures": procedures,
        "entities": entities,
        "habits": matched_habits,
        "journals": matched_journals,
    }
