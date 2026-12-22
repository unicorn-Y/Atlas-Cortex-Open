from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import CortexDB

# Synthetic examples only. Replace or omit them for your own installation.
_JOURNALS = [
    dict(date=f"2000-01-0{i}", title=f"示例日记 {i}", narrative="示例：整理项目资料并记录下一步。",
         decisions=[], findings=[], open_loops=[], user_notes="", citations=[], model_used="seed", status="draft")
    for i in (1, 2)
]
_HABITS = [
    dict(id="hab-zh-direct" if i == 0 else f"example-habit-{i}", category="communication",
         title=f"示例习惯 {i + 1}", content="示例：清楚记录任务进展。", strength="must" if i < 5 else "prefer",
         scope_agents=["all"], status="candidate", source="seed" if i < 6 else "ai_extracted", locked=False)
    for i in range(10)
]

def repair_seed_metadata(conn: sqlite3.Connection) -> int:
    """Relabel only pristine legacy seeds. Leave edited rows alone."""
    before = conn.total_changes
    for j in _JOURNALS:
        conn.execute("""
            UPDATE journals SET model_used='seed', status='draft'
            WHERE date=? AND title=? AND narrative=? AND detailed_narrative=?
            AND model_used='gemini-neon-high' AND status='verified'
            AND user_notes='' AND created_at=updated_at
        """, (j["date"], j["title"], j["narrative"].strip(), j.get("detailed_narrative", "").strip()))
    for h in _HABITS:
        if h["source"] != "seed":
            continue
        conn.execute("""
            UPDATE habits SET source='seed'
            WHERE id=? AND title=? AND content=? AND category=? AND strength=?
            AND source='manual' AND status='active' AND version=1 AND created_at=updated_at
        """, (h["id"], h["title"], h["content"], h["category"], h["strength"]))
    return conn.total_changes - before


def seed_initial_data(db: CortexDB) -> dict[str, int]:
    """幂等初始化：仅当 journals / habits 为空时写入合成示例内容。"""
    from .habits_sync import create_habit
    from .journals import upsert_journal

    j_cnt = db.conn.execute("SELECT COUNT(*) FROM journals").fetchone()[0]
    h_cnt = db.conn.execute("SELECT COUNT(*) FROM habits").fetchone()[0]
    created_journals = 0
    created_habits = 0

    if j_cnt == 0:
        for journal in _JOURNALS:
            upsert_journal(db, journal)
            created_journals += 1
    if h_cnt == 0:
        for h in _HABITS:
            create_habit(db, h)
            created_habits += 1

    return {"created_journals": created_journals, "created_habits": created_habits}


if __name__ == "__main__":
    from .db import CortexDB

    db_path = Path(__file__).resolve().parent.parent / "data" / "cortex.sqlite"
    db = CortexDB(db_path)
    res = seed_initial_data(db)
    db.close()
    print(res)
