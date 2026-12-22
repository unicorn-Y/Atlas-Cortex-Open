from __future__ import annotations

import json
import re
import shutil
import os
import stat
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .db import CortexDB
from .brief_compiler import BEGIN as BRIEF_BEGIN, END as BRIEF_END, compile_brief

BEGIN_MARKER = "<!-- atlas-cortex-habits:begin -->"
END_MARKER = "<!-- atlas-cortex-habits:end -->"

CATEGORY_META = {
    "communication": "沟通表达",
    "coding": "编码工程",
    "environment": "环境与工具",
    "security": "安全隐私",
    "ui_taste": "界面与审美",
}

STRENGTH_LABEL = {
    "must": "铁律",
    "prefer": "偏好",
    "hint": "提示",
}


def get_sync_targets(db: CortexDB) -> list[dict[str, Any]]:
    home = Path.home()
    export_file = db.db_path.parent / "exports" / "cortex-habits.md"
    targets = [
        {
            "agent": "codex",
            "label": "Codex 全局规则",
            "path": str(home / ".codex" / "AGENTS.md"),
            "exists": (home / ".codex" / "AGENTS.md").exists(),
        },
        {
            "agent": "zcode",
            "label": "ZCode 全局规则",
            "path": str(home / ".zcode" / "AGENTS.md"),
            "exists": (home / ".zcode" / "AGENTS.md").exists(),
        },
        {
            "agent": "dsh",
            "label": "DSH 全局规则",
            "path": str(home / ".dsh" / "AGENTS.md"),
            "exists": (home / ".dsh" / "AGENTS.md").exists(),
        },
        {
            "agent": "hermes",
            "label": "Hermes 用户画像",
            "path": str(home / "AppData" / "Local" / "hermes" / "memories" / "USER.md"),
            "exists": (home / "AppData" / "Local" / "hermes" / "memories" / "USER.md").exists(),
        },
        {
            "agent": "antigravity",
            "label": "Antigravity 全局规则",
            "path": str(home / ".gemini" / "GEMINI.md"),
            "exists": (home / ".gemini" / "GEMINI.md").exists(),
        },
        {
            "agent": "export",
            "label": "Cortex 统一导出文件（随时供反重力/Atlas 引用）",
            "path": str(export_file),
            "exists": export_file.exists(),
        },
    ]
    for t in targets:
        p = Path(t["path"])
        t["has_managed_block"] = False
        if p.exists():
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
                t["has_managed_block"] = ((BEGIN_MARKER in txt and END_MARKER in txt) or
                                              (BRIEF_BEGIN in txt and BRIEF_END in txt))
            except Exception:
                pass
    return targets


def _row_to_habit(r: Any) -> dict[str, Any]:
    return {
        "id": r["id"],
        "category": r["category"],
        "title": r["title"],
        "content": r["content"],
        "strength": r["strength"],
        "scope_agents": json.loads(r["scope_agents_json"] or '["all"]'),
        "status": r["status"],
        "source": r["source"],
        "source_session_id": r["source_session_id"],
        "source_note": r["source_note"],
        "locked": bool(r["locked"]),
        "version": int(r["version"] or 1),
        "created_at": float(r["created_at"]),
        "updated_at": float(r["updated_at"]),
    }


def list_habits(db: CortexDB) -> dict[str, Any]:
    rows = db.conn.execute(
        """
        SELECT * FROM habits
        ORDER BY
            CASE status WHEN 'candidate' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,
            CASE strength WHEN 'must' THEN 0 WHEN 'prefer' THEN 1 ELSE 2 END,
            updated_at DESC
        """
    ).fetchall()
    items = [_row_to_habit(r) for r in rows]
    active_items = [h for h in items if h["status"] == "active"]
    compiled = compile_habits_markdown(active_items, target_agent="all")
    est_tokens = max(1, int(len(compiled) * 0.72)) if compiled else 0
    return {
        "items": items,
        "counts": {
            "total": len(items),
            "active": len(active_items),
            "candidate": sum(1 for h in items if h["status"] == "candidate"),
            "disabled": sum(1 for h in items if h["status"] == "disabled"),
        },
        "budget": {
            "chars": len(compiled),
            "est_tokens": est_tokens,
            "recommended_max_tokens": 1200,
        },
        "targets": get_sync_targets(db),
    }


def create_habit(db: CortexDB, payload: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    hid = str(payload.get("id") or f"hab-{uuid.uuid4().hex[:8]}")
    category = str(payload.get("category") or "communication")
    title = str(payload.get("title") or "").strip()
    content = str(payload.get("content") or "").strip()
    if not title or not content:
        raise ValueError("习惯标题与具体内容不能为空")

    strength = str(payload.get("strength") or "prefer")
    scope_agents = payload.get("scope_agents") or ["all"]
    status = str(payload.get("status") or "active")
    source = str(payload.get("source") or "manual")
    source_session_id = str(payload.get("source_session_id") or "")
    source_note = str(payload.get("source_note") or "")
    locked = 1 if payload.get("locked") else 0

    db.conn.execute(
        """
        INSERT INTO habits (
            id, category, title, content, strength, scope_agents_json,
            status, source, source_session_id, source_note, locked, version,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
        """,
        (
            hid,
            category,
            title,
            content,
            strength,
            json.dumps(scope_agents, ensure_ascii=False),
            status,
            source,
            source_session_id,
            source_note,
            locked,
            now,
            now,
        ),
    )
    db.conn.execute(
        """
        INSERT INTO habit_history (habit_id, version, title, content, strength, reason, changed_at)
        VALUES (?, 1, ?, ?, ?, ?, ?)
        """,
        (hid, title, content, strength, "初始创建", now),
    )
    db.conn.commit()
    row = db.conn.execute("SELECT * FROM habits WHERE id = ?", (hid,)).fetchone()
    return _row_to_habit(row)


def update_habit(db: CortexDB, habit_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    row = db.conn.execute("SELECT * FROM habits WHERE id = ?", (habit_id,)).fetchone()
    if not row:
        raise KeyError("habit not found")

    old = _row_to_habit(row)
    now = time.time()
    new_category = str(payload.get("category", old["category"]))
    new_title = str(payload.get("title", old["title"])).strip()
    new_content = str(payload.get("content", old["content"])).strip()
    new_strength = str(payload.get("strength", old["strength"]))
    new_scope = payload.get("scope_agents", old["scope_agents"])
    new_status = str(payload.get("status", old["status"]))
    new_locked = 1 if payload.get("locked", old["locked"]) else 0
    reason = str(payload.get("reason") or "手动更新").strip()

    content_changed = (
        new_title != old["title"]
        or new_content != old["content"]
        or new_strength != old["strength"]
    )
    new_version = old["version"] + (1 if content_changed else 0)

    db.conn.execute(
        """
        UPDATE habits SET
            category = ?, title = ?, content = ?, strength = ?,
            scope_agents_json = ?, status = ?, locked = ?, version = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            new_category,
            new_title,
            new_content,
            new_strength,
            json.dumps(new_scope, ensure_ascii=False),
            new_status,
            new_locked,
            new_version,
            now,
            habit_id,
        ),
    )
    if content_changed:
        db.conn.execute(
            """
            INSERT INTO habit_history (habit_id, version, title, content, strength, reason, changed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (habit_id, new_version, new_title, new_content, new_strength, reason, now),
        )
    db.conn.commit()
    updated = db.conn.execute("SELECT * FROM habits WHERE id = ?", (habit_id,)).fetchone()
    return _row_to_habit(updated)


def delete_habit(db: CortexDB, habit_id: str) -> bool:
    cur = db.conn.execute("DELETE FROM habits WHERE id = ?", (habit_id,))
    db.conn.commit()
    return cur.rowcount > 0


def get_habit_history(db: CortexDB, habit_id: str) -> list[dict[str, Any]]:
    rows = db.conn.execute(
        "SELECT version, title, content, strength, reason, changed_at FROM habit_history WHERE habit_id = ? ORDER BY version DESC",
        (habit_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def compile_habits_markdown(active_habits: list[dict[str, Any]], target_agent: str = "all") -> str:
    """将生效中的习惯按目标 Agent 过滤并编译为极紧凑、低 Token 消耗的托管区块。"""
    matched = []
    for h in active_habits:
        scopes = h.get("scope_agents") or ["all"]
        if target_agent in ("all", "export") or "all" in scopes or target_agent in scopes:
            matched.append(h)

    if not matched:
        return ""

    by_cat: dict[str, list[dict[str, Any]]] = {}
    for h in matched:
        by_cat.setdefault(h["category"], []).append(h)

    lines = [
        BEGIN_MARKER,
        "# 用户核心习惯与工作规则（由 Atlas Cortex 自动同步，勿手改此区块）",
        "",
    ]
    for cat_key, cat_label in CATEGORY_META.items():
        group = by_cat.get(cat_key)
        if not group:
            continue
        lines.append(f"## {cat_label}")
        for h in group:
            tag = STRENGTH_LABEL.get(h["strength"], h["strength"])
            lines.append(f"- **[{tag}] {h['title']}**：{h['content']}")
        lines.append("")
    lines.append(END_MARKER)
    return "\n".join(lines).strip() + "\n"


def preview_sync(db: CortexDB) -> dict[str, Any]:
    return {"targets":[{**t, **compile_brief(db,t["agent"])} for t in get_sync_targets(db)]}


def _replace_managed(original, block):
    markers = [(BEGIN_MARKER,END_MARKER),(BRIEF_BEGIN,BRIEF_END)]
    spans = []
    for begin,end in markers:
        if original.count(begin) != original.count(end) or original.count(begin)>1:
            raise ValueError("Malformed managed block; no changes written")
        if begin in original:
            i,j = original.index(begin),original.index(end)
            if i>=j:
                raise ValueError("Malformed managed block; no changes written")
            spans.append((i,j+len(end)))
    if len(spans)>1:
        raise ValueError("Ambiguous managed blocks; no changes written")
    newline = "\r\n" if "\r\n" in original else "\n"
    block = block.rstrip("\n").replace("\n",newline)
    if spans:
        i,j = spans[0]
        return original[:i]+block+original[j:]
    sep = newline*2 if original and not original.endswith(newline) else newline if original else ""
    return original+sep+block+newline


def apply_sync(db: CortexDB, selected_agents: list[str]) -> dict[str, Any]:
    """Write only owner-selected targets. Reject broken markers; preserve surrounding bytes."""
    targets = {t["agent"]:t for t in get_sync_targets(db)}
    results = []
    for agent in dict.fromkeys(selected_agents):
        if agent not in targets:
            continue
        p = Path(targets[agent]["path"])
        try:
            block = compile_brief(db,agent)["compiled_markdown"]
            existed = p.exists()
            if p.is_symlink():
                raise ValueError("Refusing a symbolic-link target")
            before = p.read_bytes() if existed else b""
            after = _replace_managed(before.decode("utf-8"),block).encode("utf-8")
            backup_path = ""
            if after != before:
                p.parent.mkdir(parents=True, exist_ok=True)
                if existed:
                    backup = p.with_name(p.name+".cortex-bak")
                    if backup.is_symlink():
                        raise ValueError("Refusing a symbolic-link backup")
                    shutil.copy2(p,backup)
                    backup_path = str(backup)
                with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as f:
                    temp = Path(f.name)
                    try:
                        f.write(after)
                    except BaseException:
                        f.close()
                        temp.unlink(missing_ok=True)
                        raise
                try:
                    if existed:
                        temp.chmod(stat.S_IMODE(p.stat().st_mode))
                    if p.exists()!=existed or (existed and p.read_bytes()!=before):
                        raise ValueError("Target changed since read; retry")
                    os.replace(temp,p)
                finally:
                    temp.unlink(missing_ok=True)
            results.append({"agent":agent,"path":str(p),"ok":True,"backup_path":backup_path,"chars":len(block)})
        except (OSError,UnicodeError,ValueError) as exc:
            results.append({"agent":agent,"path":str(p),"ok":False,"error":str(exc)})
    return {"ok":all(r["ok"] for r in results),"results":results}


def sync_existing_managed_briefs(db: CortexDB) -> dict[str, Any]:
    """Refresh only already-enrolled managed brief blocks (never creates unmanaged files)."""
    enrolled = [
        t["agent"]
        for t in get_sync_targets(db)
        if t.get("exists") and t.get("has_managed_block") and t["agent"] != "export"
    ]
    if not enrolled:
        return {"ok": True, "results": []}
    return apply_sync(db, enrolled)
