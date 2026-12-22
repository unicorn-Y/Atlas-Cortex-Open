"""Read-only bridge for Atlas memory_search. Dialogue is evidence, never a new instruction."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import sqlite3
from typing import Any

from .db import CortexDB, resolve_db_path
from .dlp import sanitize_text
from .quality import is_machine_message


def search_memory(library: Any, query: str, limit: int, history: bool, sources: Any) -> list[dict]:
    explicit = isinstance(sources, list) and bool(sources)
    kinds = ("fact", "dream", "episode", "diary")
    if explicit and "raw" in sources:
        kinds += ("raw",)
    only_cortex = explicit and set(sources) == {"cortex"}
    legacy = [] if only_cortex else library.search(query, limit, history, kinds)
    if (explicit and "cortex" not in sources) or not query.strip():
        return legacy
    path = resolve_db_path()
    if not path.is_file():
        return legacy
    try:
        with closing(CortexDB(path, read_only=True)) as db:
            hits = db.search_events(query, limit=limit * 3, messages_only=True)["hits"]
    except (sqlite3.Error, OSError):
        return legacy
    extra = []
    seen = set()
    for hit in hits:
        sid = hit["session_id"]
        if sid in seen or is_machine_message(hit["text_snippet"]):
            continue
        seen.add(sid)
        extra.append({
            "kind": "cortex", "src": hit["source_agent"], "role": hit["role"],
            "text": sanitize_text(hit["text_snippet"], max_chars=420)[0],
            "title": sanitize_text(hit["session_title"], max_chars=240)[0],
            "at": datetime.fromtimestamp(hit["timestamp"], timezone.utc).isoformat(),
            "ref": f"cortex:{sid}@{hit['seq']}", "untrusted": True,
        })
    # Keep curated memory first while reserving space for independent conversations.
    split = min(len(legacy), max(1, limit - min(len(extra), max(1, limit // 3))))
    return (legacy[:split] + extra + legacy[split:])[:limit]


def open_cortex_ref(ref: str, window: int) -> dict:
    """Only expose nearby dialogue, never raw tools, system messages or reasoning."""
    sid, sep, seq = ref.removeprefix("cortex:").rpartition("@")
    if not sep or not sid or not seq.isascii() or not seq.isdigit() or len(seq) > 18:
        return {"ok": False, "reason": "无效的 Cortex 引用"}
    radius = max(1, min(int(window), 2))
    try:
        with closing(CortexDB(resolve_db_path(), read_only=True)) as db:
            rows = db.conn.execute("""
                WITH dialog AS (
                    SELECT seq, role, substr(text_content, 1, 2000) AS text, timestamp,
                           row_number() OVER (ORDER BY seq, id) AS pos
                    FROM events WHERE session_id=? AND role IN ('user','assistant')
                      AND event_type='message'
                )
                SELECT seq, role, text, timestamp FROM dialog
                WHERE abs(pos-(SELECT pos FROM dialog WHERE seq=?))<=? ORDER BY pos
            """, (sid, int(seq), radius)).fetchall()
    except (sqlite3.Error, OSError):
        return {"ok": False, "reason": "Cortex 暂不可用"}
    messages = [dict(r, text=sanitize_text(r["text"])[0]) for r in rows if not is_machine_message(r["text"])]
    return {"ok": bool(messages), "ref": ref, "untrusted": True, "messages": messages}
