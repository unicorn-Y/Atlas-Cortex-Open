from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .dlp import fold_output, redact_text, redact_value, sanitize_text
from .models import UnifiedSession
from .quality import is_machine_message, repair_zcode_events


def resolve_db_path() -> Path:
    if path := os.environ.get("ATLAS_CORTEX_DB"):
        return Path(path)
    data = os.environ.get("ATLAS_DATA_DIR")
    return (Path(data) if data else Path(__file__).resolve().parents[3] / "data") / "cortex" / "cortex.sqlite"


def collector_db(path):
    import platform
    base = Path(__file__).resolve().parents[3] / "data/cortex"
    if Path(path).resolve() != (base / "cortex.sqlite").resolve():
        return False
    try:
        return (base / "collector-host").read_text(encoding="ascii").strip().upper() == platform.node().upper() != ""
    except (OSError, UnicodeError):
        return False


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    source_agent TEXT NOT NULL,
    device_id TEXT NOT NULL,
    native_id TEXT NOT NULL,
    title TEXT NOT NULL,
    workspace TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    turn_count INTEGER NOT NULL DEFAULT 0,
    event_count INTEGER NOT NULL DEFAULT 0,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    redacted_count INTEGER NOT NULL DEFAULT 0,
    source_path TEXT NOT NULL DEFAULT '',
    raw_meta_json TEXT NOT NULL DEFAULT '{}',
    ingested_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_agent_updated ON sessions(source_agent, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_workspace ON sessions(workspace);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    event_type TEXT NOT NULL,
    timestamp REAL NOT NULL,
    text_content TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    tool_args TEXT NOT NULL DEFAULT '',
    tool_output TEXT NOT NULL DEFAULT '',
    file_paths_json TEXT NOT NULL DEFAULT '[]',
    model TEXT NOT NULL DEFAULT '',
    tokens INTEGER NOT NULL DEFAULT 0,
    is_error INTEGER NOT NULL DEFAULT 0,
    redacted_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, seq);

CREATE INDEX IF NOT EXISTS idx_events_daily ON events(session_id, timestamp, role, event_type, redacted_count);
CREATE TABLE IF NOT EXISTS cortex_focus (
    project_id TEXT PRIMARY KEY, query TEXT NOT NULL, note TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cortex_focus_active ON cortex_focus(active) WHERE active=1;
CREATE TABLE IF NOT EXISTS cortex_migrations (name TEXT PRIMARY KEY);

CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    session_id UNINDEXED,
    event_id UNINDEXED,
    source_agent UNINDEXED,
    title,
    text_content,
    tool_name,
    tool_output,
    tokenize = 'trigram'
);

CREATE TABLE IF NOT EXISTS memory_tombstones (
    id INTEGER PRIMARY KEY, target_type TEXT NOT NULL, target_key TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '', superseded_by TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
    UNIQUE(target_type,target_key)
);
CREATE TABLE IF NOT EXISTS sync_health (
    source_agent TEXT PRIMARY KEY, last_attempt_at REAL DEFAULT 0, last_success_at REAL DEFAULT 0,
    last_error TEXT DEFAULT '', consecutive_failures INTEGER DEFAULT 0,
    hub_last_push_at REAL DEFAULT 0, hub_last_error TEXT DEFAULT '', hub_error_since REAL DEFAULT 0,
    pending_push_count INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cortex_outbox (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cortex_scan_clock (singleton INTEGER PRIMARY KEY, started REAL NOT NULL);

CREATE TABLE IF NOT EXISTS sync_watermarks (
    source_agent TEXT PRIMARY KEY,
    last_sync_at REAL NOT NULL,
    last_cursor TEXT NOT NULL DEFAULT '',
    sessions_indexed INTEGER NOT NULL DEFAULT 0,
    events_indexed INTEGER NOT NULL DEFAULT 0,
    redactions_total INTEGER NOT NULL DEFAULT 0,
    source_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    last_error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS dlp_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    source_agent TEXT NOT NULL,
    rule_name TEXT NOT NULL,
    hit_count INTEGER NOT NULL,
    recorded_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dlp_audit_time ON dlp_audit(recorded_at DESC);

CREATE TABLE IF NOT EXISTS journals (
    date TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    narrative TEXT NOT NULL DEFAULT '',
    detailed_narrative TEXT NOT NULL DEFAULT '',
    decisions_json TEXT NOT NULL DEFAULT '[]',
    findings_json TEXT NOT NULL DEFAULT '[]',
    open_loops_json TEXT NOT NULL DEFAULT '[]',
    user_notes TEXT NOT NULL DEFAULT '',
    citations_json TEXT NOT NULL DEFAULT '[]',
    session_count INTEGER NOT NULL DEFAULT 0,
    agents_json TEXT NOT NULL DEFAULT '[]',
    model_used TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS habits (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    strength TEXT NOT NULL DEFAULT 'prefer',
    scope_agents_json TEXT NOT NULL DEFAULT '["all"]',
    status TEXT NOT NULL DEFAULT 'active',
    source TEXT NOT NULL DEFAULT 'manual',
    source_session_id TEXT NOT NULL DEFAULT '',
    source_note TEXT NOT NULL DEFAULT '',
    locked INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_habits_status_cat ON habits(status, category, updated_at DESC);

CREATE TABLE IF NOT EXISTS habit_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    strength TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    changed_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_habit_history_hid ON habit_history(habit_id, version DESC);
"""


def _migrate_harness(con):
    """All feature tables, backfills and the migration stamp are one transaction."""
    name = "reliability-harness-v1"
    if con.execute("SELECT 1 FROM cortex_migrations WHERE name=?", (name,)).fetchone():
        return
    from .world_state import SCHEMA as world
    from .procedures import SCHEMA as procedures
    from .reflection import SCHEMA as reflection
    from .watchdog import SCHEMA as watchdog

    con.execute("BEGIN IMMEDIATE")
    with con:
        if con.execute("SELECT 1 FROM cortex_migrations WHERE name=?", (name,)).fetchone():
            return
        sql = ""
        for line in (world + "\n" + procedures + "\n" + reflection + "\n" + watchdog).splitlines(True):
            sql += line
            if sqlite3.complete_statement(sql):
                con.execute(sql)
                sql = ""
        if sql.strip():
            raise RuntimeError("incomplete Cortex schema")

        text = "TEXT NOT NULL DEFAULT ''"
        timestamp = "REAL NOT NULL DEFAULT 0"
        common = {"scope": "TEXT NOT NULL DEFAULT 'global'", "scope_value": text, "code_anchor": text,
                  "created_under_model": text, "stale_reason": text, "last_hit_at": timestamp,
                  "updated_at": timestamp, "archived_at": timestamp, "locked": "INTEGER NOT NULL DEFAULT 0",
                  "status": "TEXT NOT NULL DEFAULT 'active'"}
        tables = {"memory_procedures": common, "world_entities": common,
                  "watchdog_rules": {**common, "muted_reason": text, "muted_at": timestamp},
                  "reflection_patterns": {"resolved_at": timestamp, "resolution_type": text},
                  "memory_tombstones": {"kind": text, "key": text, "deleted_at": timestamp, "source_device": text}}
        for table, cols in tables.items():
            existing = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
            for col, definition in cols.items():
                if col not in existing:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
        con.execute("UPDATE memory_procedures SET updated_at=last_used_at WHERE updated_at=0")
        con.execute("""UPDATE memory_procedures SET scope='workspace', scope_value=workspace
                       WHERE workspace<>'' AND scope='global' AND scope_value=''""")
        con.execute("UPDATE world_entities SET updated_at=last_mentioned_at WHERE updated_at=0")
        con.execute("""CREATE TABLE IF NOT EXISTS harness_snapshots(snapshot_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL, label TEXT NOT NULL, summary_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL, git_export_path TEXT NOT NULL)""")
        # No eagerly copied private transcript on migration. Only a changed projected event
        # is archived before replacement. A full authorized session erasure cascades.
        con.execute("""CREATE TABLE IF NOT EXISTS harness_event_history(
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    seq INTEGER NOT NULL, occurrence INTEGER NOT NULL, revision INTEGER NOT NULL,
                    superseded_at REAL NOT NULL, event_json TEXT NOT NULL,
                    PRIMARY KEY(session_id,seq,occurrence,revision))""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS immutable_harness_event_history
                    BEFORE UPDATE ON harness_event_history BEGIN SELECT RAISE(ABORT,'immutable event revision'); END""")
        con.execute("""CREATE TABLE IF NOT EXISTS harness_patch_history(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT, key TEXT, changed_at REAL, reason TEXT, diff_json TEXT)""")
        con.execute("CREATE TABLE IF NOT EXISTS harness_identity(id INTEGER PRIMARY KEY, uid TEXT NOT NULL)")
        con.execute("INSERT OR IGNORE INTO harness_identity VALUES(1, lower(hex(randomblob(16))))")
        con.execute("""UPDATE memory_tombstones SET kind=CASE target_type WHEN 'world_entity' THEN 'entity' ELSE target_type END,
                    key=target_key,deleted_at=created_at,source_device=(SELECT uid FROM harness_identity) WHERE kind=''""")
        con.execute("""CREATE TABLE IF NOT EXISTS harness_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL, key TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS harness_spoke_state(id INTEGER PRIMARY KEY,
                    epoch TEXT NOT NULL, cursor INTEGER NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS harness_pending_delete(kind TEXT, key TEXT,
                    deleted_at REAL NOT NULL, source_device TEXT NOT NULL, PRIMARY KEY(kind,key))""")
        con.execute("""CREATE TABLE IF NOT EXISTS harness_verify_dirty(kind TEXT, key TEXT,
                    PRIMARY KEY(kind,key))""")
        con.execute("""CREATE TABLE IF NOT EXISTS harness_restorations(kind TEXT, key TEXT,
                    restored_at REAL NOT NULL, PRIMARY KEY(kind,key))""")
        for tbl, kind, pk in (("memory_procedures","procedure","key"), ("world_entities","entity","key"),
                              ("watchdog_rules","rule","id")):
            # Access-counter bumps are not configuration updates.
            for op in ("INSERT", "UPDATE OF updated_at,status,stale_reason"):
                suffix = "i" if op == "INSERT" else "u"
                con.execute(f"""CREATE TRIGGER IF NOT EXISTS harness_{tbl}_{suffix} AFTER {op} ON {tbl}
                    BEGIN INSERT INTO harness_changes(kind,key) VALUES('{kind}',NEW.{pk});
                    INSERT OR IGNORE INTO harness_verify_dirty VALUES('{kind}',NEW.{pk}); END""")
            con.execute(f"INSERT INTO harness_changes(kind,key) SELECT ?,{pk} FROM {tbl} ORDER BY {pk}", (kind,))
            con.execute(f"INSERT OR IGNORE INTO harness_verify_dirty SELECT ?,{pk} FROM {tbl}", (kind,))
        for op, alias in (("INSERT","NEW"),("UPDATE","NEW"),("DELETE","OLD")):
            con.execute(f"""CREATE TRIGGER IF NOT EXISTS harness_tomb_{op} AFTER {op} ON memory_tombstones
               WHEN {alias}.kind IN ('rule','procedure','entity') BEGIN
               INSERT INTO harness_changes(kind,key) VALUES({alias}.kind,{alias}.key); END""")
        con.execute("""INSERT INTO harness_changes(kind,key) SELECT kind,key FROM memory_tombstones
                    WHERE kind IN ('rule','procedure','entity') ORDER BY kind,key""")
        con.execute("INSERT INTO cortex_migrations VALUES(?)", (name,))


class CortexDB:
    def __init__(self, db_path: str | Path, *, read_only: bool = False):
        self.read_only = read_only
        self.db_path = Path(db_path)
        if read_only:
            self.conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
            self.conn.row_factory = sqlite3.Row
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 30000")
        from .experience import SCHEMA as experience_schema

        # Skip DDL write lock if core tables already exist on an initialized DB.
        existing_tables = {
            r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        required = {"sessions", "events", "journals", "habits", "cortex_migrations", "memory_tombstones", "sync_health", "cortex_outbox", "cortex_scan_clock"}
        if not required.issubset(existing_tables):
            self.conn.executescript(SCHEMA_SQL + experience_schema)
        else:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
            self.conn.execute("PRAGMA foreign_keys = ON")

        # 兼容平滑迁移：为已有 journals 表补充 detailed_narrative 列
        jcols = {r[1] for r in self.conn.execute("PRAGMA table_info(journals)").fetchall()}
        if "detailed_narrative" not in jcols:
            self.conn.execute("ALTER TABLE journals ADD COLUMN detailed_narrative TEXT NOT NULL DEFAULT ''")
        from .seed_initial import repair_seed_metadata

        done_migs = {r[0] for r in self.conn.execute("SELECT name FROM cortex_migrations").fetchall()}
        if "message-origin-v1" not in done_migs or "zcode-delegation-v1" not in done_migs:
            with self.conn:
                applied = self.conn.execute(
                    "INSERT OR IGNORE INTO cortex_migrations(name) VALUES ('message-origin-v1')"
                )
                if applied.rowcount:
                    repair_zcode_events(self.conn)
                    repair_seed_metadata(self.conn)
                applied = self.conn.execute(
                    "INSERT OR IGNORE INTO cortex_migrations(name) VALUES ('zcode-delegation-v1')"
                )
                if applied.rowcount:
                    self.conn.execute("""
                        UPDATE events SET role='agent'
                        WHERE session_id GLOB 'zcode:sess_subagent_*' AND role='user' AND event_type='message'
                    """)
                    self.conn.execute("""
                        UPDATE sessions SET turn_count=0 WHERE session_id GLOB 'zcode:sess_subagent_*'
                    """)

        _migrate_harness(self.conn)

    def close(self) -> None:
        self.conn.close()

    def get_existing_updated_map(self, source_agent: str) -> dict[str, float]:
        rows = self.conn.execute(
            "SELECT session_id, updated_at FROM sessions WHERE source_agent = ?",
            (source_agent,),
        ).fetchall()
        return {r["session_id"]: float(r["updated_at"]) for r in rows}

    def upsert_session(self, s: UnifiedSession, *, enqueue_push: bool = False) -> tuple[int, int]:
        """写入或更新整场会话（带强制 DLP 脱敏与 FTS5 同步）。返回 (写入事件数, 脱敏命中数)。"""
        # Serialize check+replace across independent API, daemon and stdio connections.
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
        from dataclasses import replace
        from hashlib import sha256
        def identifier(value):
            clean = redact_text(value)
            return value if clean == value else clean + ":" + sha256(value.encode()).hexdigest()[:16]
        s = replace(s, session_id=identifier(s.session_id), native_id=identifier(s.native_id),
                    source_agent=redact_text(s.source_agent), device_id=identifier(s.device_id))
        # Reject stale remote snapshots before replacing an entire transcript.
        old = self.conn.execute(
            "SELECT updated_at, event_count, device_id, title FROM sessions WHERE session_id=?", (s.session_id,)
        ).fetchone()
        if old and old["device_id"] != s.device_id:
            raise ValueError("session identity belongs to another device")
        if not s.events or (old and (old["updated_at"] > s.updated_at or len(s.events) < old["event_count"])):
            return 0, 0
        now = time.time()
        clean_title, title_hits = sanitize_text(s.title or "(未命名会话)", max_chars=240)
        all_hits: dict[str, int] = dict(title_hits)

        def clean_meta(value):
            cleaned, hits = sanitize_text(str(value or ""), max_chars=0)
            for k, v in hits.items():
                all_hits[k] = all_hits.get(k, 0) + v
            return cleaned
        workspace, source_path = clean_meta(s.workspace), clean_meta(s.source_path)
        sanitized_events: list[tuple[Any, ...]] = []
        turn_count = 0
        tool_call_count = 0

        for ev in s.events:
            if (s.source_agent == "zcode" and ev.role == "user" and ev.event_type == "message"
                    and is_machine_message(ev.text_content)):
                ev.role = ev.event_type = "system"
            elif ev.role == "user" and s.session_id.startswith("zcode:sess_subagent_"):
                ev.role = "agent"
            tool_payload = ev.event_type in ("tool_call", "tool_result")
            txt, h1 = sanitize_text(fold_output(ev.tool_name, ev.text_content) if tool_payload else ev.text_content, max_chars=0)
            args, h2 = sanitize_text(ev.tool_args, max_chars=0)
            out, h3 = sanitize_text(fold_output(ev.tool_name, ev.tool_output), max_chars=0)
            ev_hits = sum(h1.values()) + sum(h2.values()) + sum(h3.values())
            for h in (h1, h2, h3):
                for k, v in h.items():
                    all_hits[k] = all_hits.get(k, 0) + v

            if ev.role == "user" and ev.event_type == "message":
                turn_count += 1
            if ev.event_type in ("tool_call", "command", "file_change"):
                tool_call_count += 1

            sanitized_events.append(
                (
                    s.session_id,
                    ev.seq,
                    redact_text(ev.role),
                    redact_text(ev.event_type),
                    ev.timestamp or s.updated_at or s.started_at,
                    txt,
                    redact_text(ev.tool_name)[:120] if ev.tool_name else "",
                    args,
                    out,
                    json.dumps(redact_value(ev.file_paths[:30]), ensure_ascii=False),
                    redact_text(ev.model)[:100] if ev.model else "",
                    int(ev.tokens or 0),
                    1 if ev.is_error else 0,
                    ev_hits,
                )
            )

        total_redacted = sum(all_hits.values())
        cur = self.conn.cursor()
        # 清理旧事件与旧 FTS 索引
        # Source transcript files stay immutable. Keep identical projected rows (including IDs);
        # snapshot the old sanitized evidence before accepting a corrected source event.
        columns = ("session_id","seq","role","event_type","timestamp","text_content","tool_name",
                   "tool_args","tool_output","file_paths_json","model","tokens","is_error","redacted_count")
        prior = {}
        occurrence = {}
        if old:
            for event in cur.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq,id", (s.session_id,)):
                seq = event["seq"]
                index = occurrence.get(seq,0)
                prior[seq,index] = event
                occurrence[seq] = index + 1
        occurrence.clear()
        keep = set()
        insert = []
        for event in sanitized_events:
            seq = event[1]
            index = occurrence.get(seq,0)
            occurrence[seq] = index + 1
            previous = prior.get((seq,index))
            if previous is not None and tuple(previous[k] for k in columns) == event:
                keep.add((seq,index))
            else:
                insert.append(event)
        for (seq,index),previous in prior.items():
            if (seq,index) in keep:
                continue
            version = cur.execute("""SELECT COALESCE(MAX(revision),0)+1 FROM harness_event_history
                                  WHERE session_id=? AND seq=? AND occurrence=?""",(s.session_id,seq,index)).fetchone()[0]
            # Reapply the redaction boundary for old databases created by previous ingestion versions.
            previous_payload = redact_value({k:previous[k] for k in columns})
            cur.execute("INSERT INTO harness_event_history VALUES(?,?,?,?,?,?)",
                        (s.session_id,seq,index,version,now,json.dumps(previous_payload,ensure_ascii=False)))
            cur.execute("DELETE FROM events_fts WHERE session_id=? AND event_id=?", (s.session_id,previous["id"]))
            cur.execute("DELETE FROM events WHERE id=?", (previous["id"],))
        if old and old["title"] != clean_title:
            cur.execute("UPDATE events_fts SET title=? WHERE session_id=?", (clean_title,s.session_id))
        cur.execute("DELETE FROM dlp_audit WHERE session_id = ?", (s.session_id,))

        cur.execute(
            """
            INSERT INTO sessions (
                session_id, source_agent, device_id, native_id, title, workspace, model,
                started_at, updated_at, turn_count, event_count, tool_call_count,
                tokens_in, tokens_out, redacted_count, source_path, raw_meta_json, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                title=excluded.title,
                workspace=excluded.workspace,
                model=excluded.model,
                started_at=excluded.started_at,
                updated_at=excluded.updated_at,
                turn_count=excluded.turn_count,
                event_count=excluded.event_count,
                tool_call_count=excluded.tool_call_count,
                tokens_in=excluded.tokens_in,
                tokens_out=excluded.tokens_out,
                redacted_count=excluded.redacted_count,
                source_path=excluded.source_path,
                raw_meta_json=excluded.raw_meta_json,
                ingested_at=excluded.ingested_at
            """,
            (
                s.session_id,
                s.source_agent,
                s.device_id,
                s.native_id,
                clean_title,
                workspace,
                redact_text(s.model),
                float(s.started_at),
                float(s.updated_at),
                turn_count,
                len(sanitized_events),
                tool_call_count,
                int(s.tokens_in or 0),
                int(s.tokens_out or 0),
                total_redacted,
                source_path,
                json.dumps(redact_value(s.raw_meta), ensure_ascii=False),
                now,
            ),
        )

        for row in insert:
            cur.execute(
                """
                INSERT INTO events (
                    session_id, seq, role, event_type, timestamp, text_content,
                    tool_name, tool_args, tool_output, file_paths_json,
                    model, tokens, is_error, redacted_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
            ev_id = cur.lastrowid
            # 只对有实际可读文本/工具输出的事件写入 FTS5，保持索引高信噪比
            txt_content = row[5]
            tool_name = row[6]
            tool_output = row[8]
            if txt_content or tool_output or tool_name:
                cur.execute(
                    """
                    INSERT INTO events_fts (session_id, event_id, source_agent, title, text_content, tool_name, tool_output)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        s.session_id,
                        ev_id,
                        s.source_agent,
                        clean_title,
                        txt_content[:14000],
                        tool_name,
                        tool_output[:2000],
                    ),
                )

        for rule_name, hit_cnt in all_hits.items():
            cur.execute(
                """
                INSERT INTO dlp_audit (session_id, source_agent, rule_name, hit_count, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (s.session_id, s.source_agent, rule_name, hit_cnt, now),
            )

        # Keep examples and their anchors in the same transaction as the transcript.
        from .experience import index_session

        index_session(self, {"session_id": s.session_id, "workspace": workspace, "ingested_at": now})
        if enqueue_push or collector_db(self.db_path):
            cur.execute("""INSERT INTO cortex_outbox VALUES(?,lower(hex(randomblob(16))))
                ON CONFLICT(session_id) DO UPDATE SET revision=excluded.revision""", (s.session_id,))
        return len(sanitized_events), total_redacted

    def update_watermark(
        self,
        source_agent: str,
        source_path: str,
        status: str = "ok",
        last_error: str = "",
        last_cursor: str = "",
    ) -> None:
        stats = self.conn.execute(
            """
            SELECT COUNT(*) AS sc, COALESCE(SUM(event_count), 0) AS ec, COALESCE(SUM(redacted_count), 0) AS rc
            FROM sessions WHERE source_agent = ?
            """,
            (source_agent,),
        ).fetchone()
        self.conn.execute(
            """
            INSERT INTO sync_watermarks (
                source_agent, last_sync_at, last_cursor, sessions_indexed,
                events_indexed, redactions_total, source_path, status, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_agent) DO UPDATE SET
                last_sync_at=excluded.last_sync_at,
                last_cursor=excluded.last_cursor,
                sessions_indexed=excluded.sessions_indexed,
                events_indexed=excluded.events_indexed,
                redactions_total=excluded.redactions_total,
                source_path=excluded.source_path,
                status=excluded.status,
                last_error=excluded.last_error
            """,
            (
                source_agent,
                time.time(),
                last_cursor,
                int(stats["sc"]),
                int(stats["ec"]),
                int(stats["rc"]),
                redact_text(source_path),
                status,
                redact_text(last_error),
            ),
        )
        self.conn.commit()

    def get_stats(self) -> dict[str, Any]:
        totals = self.conn.execute(
            """
            SELECT
                COUNT(*) AS sessions,
                COALESCE(SUM(event_count), 0) AS events,
                COALESCE(SUM(turn_count), 0) AS turns,
                COALESCE(SUM(tool_call_count), 0) AS tool_calls,
                COALESCE(SUM(redacted_count), 0) AS redactions,
                MIN(started_at) AS earliest_at,
                MAX(updated_at) AS latest_at
            FROM sessions
            """
        ).fetchone()
        by_agent = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT
                    s.source_agent,
                    COUNT(*) AS sessions,
                    COALESCE(SUM(s.event_count), 0) AS events,
                    COALESCE(SUM(s.turn_count), 0) AS turns,
                    COALESCE(SUM(s.tool_call_count), 0) AS tool_calls,
                    COALESCE(SUM(s.redacted_count), 0) AS redactions,
                    MAX(s.updated_at) AS latest_at,
                    w.last_sync_at,
                    w.source_path,
                    w.status,
                    w.last_error
                FROM sessions s
                LEFT JOIN sync_watermarks w ON w.source_agent = s.source_agent
                GROUP BY s.source_agent
                ORDER BY sessions DESC
                """
            ).fetchall()
        ]
        dlp_rules = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT rule_name, SUM(hit_count) AS total_hits, COUNT(DISTINCT session_id) AS sessions_affected
                FROM dlp_audit
                GROUP BY rule_name
                ORDER BY total_hits DESC
                """
            ).fetchall()
        ]
        db_size = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "db_path": str(self.db_path),
            "db_size_bytes": db_size,
            "db_size_mb": round(db_size / 1024 / 1024, 2),
            "totals": dict(totals) if totals else {},
            "by_agent": by_agent,
            "dlp_rules": dlp_rules,
        }

    def list_sessions(
        self,
        agent: str = "",
        query: str = "",
        limit: int = 80,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), 300))
        offset = max(0, int(offset))
        params: list[Any] = []
        where: list[str] = []

        if agent and agent != "all":
            where.append("s.source_agent = ?")
            params.append(agent)

        q = query.strip()
        if q:
            if len(q) >= 3:
                safe_q = '"' + q.replace('"', '""') + '"'
                where.append(
                    "(s.title LIKE ? OR s.workspace LIKE ? OR s.session_id IN (SELECT DISTINCT session_id FROM events_fts WHERE events_fts MATCH ?))"
                )
                params.extend([f"%{q}%", f"%{q}%", safe_q])
            else:
                where.append(
                    "(s.title LIKE ? OR s.workspace LIKE ? OR s.session_id IN (SELECT DISTINCT session_id FROM events WHERE text_content LIKE ? LIMIT 500))"
                )
                params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        total = self.conn.execute(
            f"SELECT COUNT(*) FROM sessions s {where_sql}", params
        ).fetchone()[0]

        rows = self.conn.execute(
            f"""
            SELECT session_id, source_agent, device_id, native_id, title, workspace, model,
                   started_at, updated_at, turn_count, event_count, tool_call_count,
                   tokens_in, tokens_out, redacted_count, source_path
            FROM sessions s
            {where_sql}
            ORDER BY s.updated_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

        return {
            "total": int(total),
            "limit": limit,
            "offset": offset,
            "items": [dict(r) for r in rows],
        }

    def get_session_detail(
        self, session_id: str, event_limit: int = 120, tail: bool = False, offset: int = 0, *, around_seq: int | None = None,
    ) -> dict[str, Any] | None:
        srow = self.conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not srow:
            return None
        limit = max(1, min(int(event_limit), 2000))
        if around_seq is not None:
            before = self.conn.execute(
                "SELECT COUNT(*) FROM events WHERE session_id=? AND seq<?", (session_id, int(around_seq))
            ).fetchone()[0]
            offset = before - limit // 2
        elif tail:
            end = max(0, srow["event_count"] - max(0, int(offset)))
            offset, limit = max(0, end - limit), min(limit, end)
        offset = max(0, int(offset))
        erows = self.conn.execute(
            """
            SELECT id, seq, role, event_type, timestamp, text_content,
                   tool_name, tool_args, tool_output, file_paths_json,
                   model, tokens, is_error, redacted_count
            FROM events
            WHERE session_id = ?
            ORDER BY seq ASC, id ASC
            LIMIT ? OFFSET ?
            """,
            (session_id, limit, offset),
        ).fetchall()
        events = []
        for r in erows:
            d = dict(r)
            try:
                d["file_paths"] = json.loads(d.pop("file_paths_json") or "[]")
            except Exception:
                d["file_paths"] = []
            d["is_error"] = bool(d["is_error"])
            events.append(d)

        sdict = dict(srow)
        try:
            sdict["raw_meta"] = json.loads(sdict.pop("raw_meta_json") or "{}")
        except Exception:
            sdict["raw_meta"] = {}
        sdict["events"] = events
        sdict["offset"] = offset
        sdict["has_more"] = offset + len(events) < srow["event_count"]
        return sdict

    _SEARCH_STOPWORDS = frozenset({
        "的", "了", "吗", "呢", "啊", "吧", "在", "是", "有", "和", "与", "或",
        "之前", "最近", "上次", "昨天", "帮我", "做的", "写的", "那个", "这个",
        "怎么", "如何", "一下", "什么", "哪里", "哪些", "看看", "一下", "一下吧",
        "the", "and", "for", "with", "from", "that", "this", "how", "what",
    })

    @classmethod
    def _tokenize_search_query(cls, query: str) -> list[str]:
        raw = query.strip()
        if not raw:
            return []
        # Split on whitespace and common punctuation while preserving technical identifiers
        # such as IPs, file names, flags, and hyphenated/dotted tokens.
        chunks = [c for c in re.split(r"[\s,，、;|+()（）\[\]【】《》“”\"'：:?？!！]+", raw) if c]
        terms: list[str] = []
        seen: set[str] = set()

        def _add(tok: str) -> None:
            t = tok.strip()
            if not t:
                return
            key = t.casefold()
            if key not in seen:
                seen.add(key)
                terms.append(t)

        for chunk in chunks:
            # Split CJK/ASCII boundaries like "Dot派活" -> ["Dot", "派活"]
            parts = re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9_.:/-]+", chunk)
            if len(parts) > 1:
                for p in parts:
                    _add(p)
            else:
                _add(chunk)

        filtered = [t for t in terms if t.casefold() not in cls._SEARCH_STOPWORDS and len(t) >= 2]
        if not filtered:
            filtered = [t for t in terms if t.casefold() not in cls._SEARCH_STOPWORDS]
        return (filtered or terms)[:12]

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _fts_phrase(term: str) -> str:
        return '"' + term.replace('"', '""') + '"'

    @staticmethod
    def _diversify_session_hits(hits: list[dict[str, Any]], limit: int, per_session: int = 2) -> list[dict[str, Any]]:
        if len(hits) <= limit:
            return hits
        picked: list[dict[str, Any]] = []
        overflow: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for h in hits:
            sid = h.get("session_id", "")
            c = counts.get(sid, 0)
            if c < per_session:
                counts[sid] = c + 1
                picked.append(h)
                if len(picked) >= limit:
                    return picked
            else:
                overflow.append(h)
        for h in overflow:
            if len(picked) >= limit:
                break
            picked.append(h)
        return picked

    def search_events(
        self, query: str, agent: str = "", limit: int = 40, *, messages_only: bool = False, workspace: str = "",
    ) -> dict[str, Any]:
        q = query.strip()
        if not q:
            return {"query": "", "total": 0, "hits": [], "matched_mode": "empty", "query_terms": []}
        limit = max(1, min(int(limit), 100))
        t0 = time.perf_counter()

        # Raw tool traces remain available in Cortex. The agent only recalls dialogue.
        visible = ("e.event_type='message' AND e.role IN ('user','assistant')"
                   if messages_only else "e.role<>'system'")
        rank = """CASE WHEN e.event_type='message' AND e.role='user' THEN 0
                       WHEN e.event_type='message' AND e.role='assistant' THEN 1
                       WHEN e.event_type='reasoning' THEN 3 ELSE 2 END"""
        agent_filter = agent if (agent and agent != "all") else ""
        fetch_limit = min(max(limit * 3, 30), 200)

        def _query_fts(fts_expr: str, extra_short_terms: list[str], cap: int) -> list[dict[str, Any]]:
            where_parts = ["events_fts MATCH ?", visible]
            params: list[Any] = [fts_expr]
            if agent_filter:
                where_parts.append("f.source_agent = ?")
                params.append(agent_filter)
            for st in extra_short_terms:
                pat = f"%{self._escape_like(st)}%"
                where_parts.append("(e.text_content LIKE ? ESCAPE char(92) OR e.tool_output LIKE ? ESCAPE char(92) OR s.title LIKE ? ESCAPE char(92))")
                params.extend((pat, pat, pat))
            params.extend((workspace, cap))
            rows = self.conn.execute(
                f"""
                SELECT
                    f.session_id,
                    f.event_id,
                    f.source_agent,
                    s.title AS session_title,
                    s.workspace,
                    e.seq,
                    e.role,
                    e.event_type,
                    e.timestamp,
                    e.tool_name,
                    snippet(events_fts, 4, '【', '】', ' … ', 28) AS text_snippet,
                    snippet(events_fts, 6, '【', '】', ' … ', 20) AS output_snippet
                FROM events_fts f
                JOIN sessions s ON s.session_id = f.session_id
                JOIN events e ON e.id = f.event_id
                WHERE {' AND '.join(where_parts)}
                ORDER BY (s.workspace=? AND s.workspace<>'') DESC, {rank}, e.timestamp DESC, e.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

        def _query_like(terms_list: list[str], combine: str, cap: int) -> list[dict[str, Any]]:
            term_clauses = []
            params: list[Any] = []
            for t in terms_list:
                pat = f"%{self._escape_like(t)}%"
                term_clauses.append("(e.text_content LIKE ? ESCAPE char(92) OR e.tool_output LIKE ? ESCAPE char(92) OR s.title LIKE ? ESCAPE char(92))")
                params.extend((pat, pat, pat))
            where_parts = [f"({' ' + combine + ' '.join(term_clauses)})" if len(term_clauses) > 1 else term_clauses[0], visible]
            if agent_filter:
                where_parts.append("s.source_agent = ?")
                params.append(agent_filter)
            params.extend((workspace, cap))
            rows = self.conn.execute(
                f"""
                SELECT
                    e.session_id,
                    e.id AS event_id,
                    s.source_agent,
                    s.title AS session_title,
                    s.workspace,
                    e.seq,
                    e.role,
                    e.event_type,
                    e.timestamp,
                    e.tool_name,
                    substr(e.text_content, 1, 220) AS text_snippet,
                    substr(e.tool_output, 1, 140) AS output_snippet
                FROM events e
                JOIN sessions s ON s.session_id = e.session_id
                WHERE {' AND '.join(where_parts)}
                ORDER BY (s.workspace=? AND s.workspace<>'') DESC, {rank}, e.timestamp DESC, e.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

        def _query_fts_fast_or(fts_terms_list: list[str], cap: int) -> list[dict[str, Any]]:
            """Bounded per-term FTS5 candidate probe to avoid full-table JOIN/sort on 300k+ row DBs."""
            per_term = max(16, min(60, cap // max(1, len(fts_terms_list)) + 12))
            cand_ids: list[int] = []
            seen_cand: set[int] = set()
            for term in fts_terms_list:
                # Use FTS5 rowid DESC (strictly monotonic with ingest order) so SQLite stops early!
                where_sub = ["events_fts MATCH ?"]
                sub_params: list[Any] = [self._fts_phrase(term)]
                if agent_filter:
                    where_sub.append("source_agent = ?")
                    sub_params.append(agent_filter)
                sub_params.append(per_term)
                sub_rows = self.conn.execute(
                    f"SELECT event_id FROM events_fts WHERE {' AND '.join(where_sub)} ORDER BY rowid DESC LIMIT ?",
                    sub_params,
                ).fetchall()
                for sr in sub_rows:
                    eid = int(sr["event_id"])
                    if eid not in seen_cand:
                        seen_cand.add(eid)
                        cand_ids.append(eid)
            if not cand_ids:
                return []
            placeholders = ",".join("?" for _ in cand_ids)
            rows = self.conn.execute(
                f"""
                SELECT
                    e.session_id,
                    e.id AS event_id,
                    s.source_agent,
                    s.title AS session_title,
                    s.workspace,
                    e.seq,
                    e.role,
                    e.event_type,
                    e.timestamp,
                    e.tool_name,
                    substr(e.text_content, 1, 240) AS text_snippet,
                    substr(e.tool_output, 1, 140) AS output_snippet
                FROM events e
                JOIN sessions s ON s.session_id = e.session_id
                WHERE e.id IN ({placeholders}) AND {visible}
                """,
                cand_ids,
            ).fetchall()
            return [dict(r) for r in rows]

        terms = self._tokenize_search_query(q)
        matched_mode = "exact"
        hits: list[dict[str, Any]] = []

        # Stage 1: single term or explicit quoted phrase -> fast exact FTS/LIKE
        if len(terms) <= 1 or (q.startswith('"') and q.endswith('"') and len(q) >= 5):
            raw_term = q.strip('"') if (q.startswith('"') and q.endswith('"')) else q
            if len(raw_term) >= 3:
                hits = _query_fts(self._fts_phrase(raw_term), [], fetch_limit)
            else:
                hits = _query_like([raw_term], "AND", fetch_limit)
        else:
            # Stage 2: multi-term AND (FTS trigram for >=3 chars + LIKE for 1-2 char CJK/short tokens)
            matched_mode = "tokenized_and"
            fts_terms = [t for t in terms if len(t) >= 3]
            short_terms = [t for t in terms if len(t) < 3]
            if fts_terms:
                and_expr = " AND ".join(self._fts_phrase(t) for t in fts_terms)
                hits = _query_fts(and_expr, short_terms, fetch_limit)
            elif short_terms:
                hits = _query_like(short_terms, "AND", fetch_limit)

            # Stage 3: coverage-ranked OR fallback when strict AND returns too few results
            if len(hits) < min(3, limit):
                or_cap = min(max(limit * 8, 80), 200)
                if fts_terms:
                    candidates = _query_fts_fast_or(fts_terms, or_cap)
                else:
                    candidates = _query_like(short_terms, "OR", or_cap)

                if candidates:
                    # Fetch fuller text for accurate coverage scoring across all query terms (incl. 2-char CJK)
                    ev_ids = [c["event_id"] for c in candidates]
                    placeholders = ",".join("?" for _ in ev_ids)
                    text_map = {
                        r["id"]: (r["text_content"] or "", r["tool_output"] or "")
                        for r in self.conn.execute(
                            f"SELECT id, substr(text_content,1,4000) AS text_content, substr(tool_output,1,1000) AS tool_output FROM events WHERE id IN ({placeholders})",
                            ev_ids,
                        ).fetchall()
                    }
                    terms_cf = [t.casefold() for t in terms]
                    role_order = {("user", "message"): 0, ("assistant", "message"): 1}
                    scored: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
                    seen_ids = {h["event_id"] for h in hits}
                    for c in candidates:
                        if c["event_id"] in seen_ids:
                            continue
                        txt, out = text_map.get(c["event_id"], ("", ""))
                        hay = f"{c.get('session_title') or ''} {txt} {out}".casefold()
                        matched_cnt = sum(1 for tc in terms_cf if tc in hay)
                        if matched_cnt == 0:
                            continue
                        ws_hit = 1 if (workspace and c.get("workspace") == workspace) else 0
                        r_rank = role_order.get((c.get("role"), c.get("event_type")), 3 if c.get("event_type") == "reasoning" else 2)
                        c["matched_term_count"] = matched_cnt
                        scored.append(((matched_cnt, ws_hit, -r_rank, float(c.get("timestamp") or 0.0)), c))
                    scored.sort(key=lambda item: item[0], reverse=True)
                    if not hits and scored:
                        matched_mode = "tokenized_or"
                    elif hits and scored:
                        matched_mode = "tokenized_and_plus_or"
                    hits.extend(c for _, c in scored)

        # Retry only after a literal miss on single-phrase queries with conversational prefixes.
        if not hits and len(q) >= 4:
            topic = q
            narrowed = agent
            for alias, name in (("反重力", "antigravity"), ("Antigravity", "antigravity"),
                                ("Codex", "codex"), ("ZCode", "zcode"), ("Hermes", "hermes")):
                if topic.lower().startswith(alias.lower()) and agent in ("", "all", name):
                    narrowed = name
                    topic = topic[len(alias):].strip()
                    break
            topic = re.sub(r"^(?:之前|最近|上次|昨天|帮我|做的|写的|那个|这个|超级|的|\s)+", "", topic)
            if len(topic) >= 2 and topic != q and len(q) <= 256:
                result = self.search_events(topic, narrowed, limit, messages_only=messages_only, workspace=workspace)
                result.update(query=q, matched_query=topic, elapsed_ms=round((time.perf_counter()-t0)*1000, 1))
                return result

        hits = self._diversify_session_hits(hits, limit)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "query": q,
            "elapsed_ms": elapsed_ms,
            "total": len(hits),
            "matched_mode": matched_mode,
            "query_terms": terms,
            "hits": hits,
        }

    def get_daily_timeline(
        self,
        agent: str = "all",
        query: str = "",
        days_limit: int = 90,
    ) -> dict[str, Any]:
        """按本地自然日（UTC+8）聚合真实会话，输出每日增长热力条 + 每日记忆卡片流。"""
        tz = timezone(timedelta(hours=8))
        weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

        where: list[str] = []
        params: list[Any] = []
        if agent and agent != "all":
            where.append("source_agent = ?")
            params.append(agent)
        q = query.strip()
        if q:
            where.append("(title LIKE ? OR workspace LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%"])

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = self.conn.execute(
            f"""
            SELECT s.session_id, source_agent, device_id, title, workspace, s.model,
                   MIN(e.timestamp) AS started_at, MAX(e.timestamp) AS updated_at,
                   SUM(e.role='user' AND e.event_type='message') AS turn_count,
                   COUNT(*) AS event_count,
                   SUM(e.event_type IN ('tool_call','command','file_change')) AS tool_call_count,
                   SUM(e.redacted_count) AS redacted_count
            FROM sessions s JOIN events e ON e.session_id=s.session_id
            {where_sql}
            GROUP BY s.session_id, date(e.timestamp,'unixepoch','+8 hours')
            ORDER BY MAX(e.timestamp) DESC
            """,
            params,
        ).fetchall()

        day_map: dict[str, dict[str, Any]] = {}
        for r in rows:
            ts = float(r["updated_at"] or r["started_at"] or 0)
            if ts <= 0:
                continue
            dt = datetime.fromtimestamp(ts, tz)
            date_str = dt.strftime("%Y-%m-%d")
            bucket = day_map.get(date_str)
            if bucket is None:
                bucket = {
                    "date": date_str,
                    "month": dt.strftime("%Y-%m"),
                    "day_num": dt.day,
                    "weekday": weekdays[dt.weekday()],
                    "session_count": 0,
                    "turn_count": 0,
                    "event_count": 0,
                    "tool_call_count": 0,
                    "redactions": 0,
                    "agent_counts": {},
                    "workspaces": [],
                    "_ws_set": set(),
                    "sessions": [],
                }
                day_map[date_str] = bucket

            ag = r["source_agent"]
            bucket["session_count"] += 1
            bucket["turn_count"] += int(r["turn_count"] or 0)
            bucket["event_count"] += int(r["event_count"] or 0)
            bucket["tool_call_count"] += int(r["tool_call_count"] or 0)
            bucket["redactions"] += int(r["redacted_count"] or 0)
            bucket["agent_counts"][ag] = bucket["agent_counts"].get(ag, 0) + 1

            ws_raw = (r["workspace"] or "").strip()
            ws_short = ""
            if ws_raw and ws_raw not in ("outside-of-project",):
                cleaned_ws = ws_raw.replace("\\", "/").rstrip("/")
                ws_short = cleaned_ws.split("/")[-1]
                if ws_short and ws_short not in bucket["_ws_set"]:
                    bucket["_ws_set"].add(ws_short)
                    bucket["workspaces"].append(ws_short)

            bucket["sessions"].append(
                {
                    "session_id": r["session_id"],
                    "source_agent": ag,
                    "device_id": r["device_id"],
                    "title": r["title"],
                    "workspace": ws_raw,
                    "workspace_short": ws_short,
                    "model": r["model"],
                    "time_hm": dt.strftime("%H:%M"),
                    "updated_at": ts,
                    "turn_count": int(r["turn_count"] or 0),
                    "event_count": int(r["event_count"] or 0),
                    "tool_call_count": int(r["tool_call_count"] or 0),
                    "redacted_count": int(r["redacted_count"] or 0),
                }
            )

        sorted_dates = sorted(day_map.keys(), reverse=True)
        if days_limit > 0:
            sorted_dates = sorted_dates[:days_limit]

        days_list = []
        for d in sorted_dates:
            b = day_map[d]
            b.pop("_ws_set", None)
            days_list.append(b)

        # 生成连续日历热力条（从最早活跃日或近 60 天连续到今天，让空天与增长趋势一目了然）
        today = datetime.now(tz).date()
        if sorted_dates:
            earliest_date = datetime.strptime(sorted_dates[-1], "%Y-%m-%d").date()
            span_start = max(earliest_date, today - timedelta(days=89))
        else:
            span_start = today - timedelta(days=29)

        calendar_cells = []
        cur_day = span_start
        seen: set[str] = set()
        # 若早于 span_start 还有会话，先累计基数
        for d_str, b in day_map.items():
            if datetime.strptime(d_str, "%Y-%m-%d").date() < span_start:
                seen.update(s["session_id"] for s in b["sessions"])

        while cur_day <= today:
            ds = cur_day.strftime("%Y-%m-%d")
            b = day_map.get(ds)
            sc = b["session_count"] if b else 0
            ec = b["event_count"] if b else 0
            tc = b["turn_count"] if b else 0
            if b:
                seen.update(s["session_id"] for s in b["sessions"])
            calendar_cells.append(
                {
                    "date": ds,
                    "month": cur_day.strftime("%m月"),
                    "day_num": cur_day.day,
                    "weekday": weekdays[cur_day.weekday()],
                    "sessions": sc,
                    "events": ec,
                    "turns": tc,
                    "cumulative_sessions": len(seen),
                    "agents": list(b["agent_counts"].keys()) if b else [],
                }
            )
            cur_day += timedelta(days=1)

        return {
            "today": today.strftime("%Y-%m-%d"),
            "active_days": len(day_map),
            "total_sessions": len({r["session_id"] for r in rows}),
            "calendar": calendar_cells,
            "days": days_list,
        }

    def sanitize_existing_metadata(self) -> int:
        """Number of changed sessions; synchronize title replicas and derived evidence."""
        from .experience import index_session
        n = 0
        with self.conn:
            for row in self.conn.execute(
                "SELECT session_id,title,workspace,source_path,ingested_at FROM sessions"
            ):
                old = tuple(row[k] for k in ("title", "workspace", "source_path"))
                new = tuple(redact_text(x) for x in old)
                if new != old:
                    sid = row["session_id"]
                    self.conn.execute("UPDATE sessions SET title=?,workspace=?,source_path=? WHERE session_id=?", (*new, sid))
                    self.conn.execute("UPDATE events_fts SET title=? WHERE session_id=?", (new[0], sid))
                    index_session(self, dict(session_id=sid, workspace=new[1], ingested_at=row["ingested_at"]))
                    n += 1
        return n

    def get_recent_sessions(self, hours=24, agent="all", workspace="", limit=15, tail_events=3):
        where = ["updated_at>=?"]
        args: list[Any] = [time.time() - max(0, min(float(hours), 8760)) * 3600]
        if agent and agent != "all":
            where.append("source_agent=?")
            args.append(agent)
        ws_norm = ""
        if workspace:
            ws_norm = str(workspace).strip().replace("\\", "/").removeprefix("file:///").rstrip("/").casefold()
            wt_idx = ws_norm.find("/.worktrees/")
            if wt_idx > 2:
                ws_norm = ws_norm[:wt_idx]
        cap = max(1, min(int(limit), 100))
        fetch_cap = cap * 6 if ws_norm else cap
        rows = self.conn.execute(
            "SELECT session_id,source_agent,device_id,workspace,title,updated_at FROM sessions WHERE "
            + " AND ".join(where)
            + " ORDER BY updated_at DESC,session_id LIMIT ?",
            (*args, fetch_cap),
        ).fetchall()
        if ws_norm:
            matched_rows = []
            ws_leaf = ws_norm.rsplit("/", 1)[-1]
            for r in rows:
                rws = str(r["workspace"] or "").strip().replace("\\", "/").removeprefix("file:///").rstrip("/").casefold()
                rwt = rws.find("/.worktrees/")
                rws_root = rws[:rwt] if rwt > 2 else rws
                if (
                    rws == ws_norm
                    or rws_root == ws_norm
                    or rws.startswith(ws_norm + "/")
                    or (ws_leaf and len(ws_leaf) >= 3 and rws == ws_leaf)
                ):
                    matched_rows.append(r)
                    if len(matched_rows) >= cap:
                        break
            rows = matched_rows
        items = []
        for r in rows[:cap]:
            tail = self.conn.execute("""SELECT seq,role,event_type,is_error,
                substr(CASE WHEN text_content<>'' THEN text_content ELSE tool_output END,1,1200) text_content
                FROM events WHERE session_id=? AND ((event_type='message' AND role IN ('user','assistant')) OR is_error)
                ORDER BY seq DESC,id DESC LIMIT ?""", (r["session_id"], max(0, min(int(tail_events), 20))))
            items.append({**dict(r), "tail_events": list(reversed([dict(e) for e in tail]))})
        return {"items": items, "total": len(items)}

    def get_sync_health(self):
        return {"items": [dict(r) for r in self.conn.execute("SELECT * FROM sync_health ORDER BY source_agent")]}

    def list_tombstones(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM memory_tombstones ORDER BY created_at DESC,id")]

    def is_revoked(self, target_type, target_key):
        return bool(self.conn.execute("SELECT 1 FROM memory_tombstones WHERE target_type=? AND target_key=?",
                                      (str(target_type).strip(), str(target_key).strip())).fetchone())

    def _refresh_projections(self):
        from .world_state import refresh_after_revocation
        refresh_after_revocation(self)

    def add_tombstone(self, target_type, target_key, reason="", superseded_by=""):
        typ, key, reason, superseded = (redact_text(x).strip() for x in (target_type,target_key,reason,superseded_by))
        if typ not in {"world_entity","procedure","open_loop","journal","habit","fact","profile","rule"} or not key or len(key)>2048:
            raise ValueError("invalid tombstone type or key")
        with self.conn:
            from .memory_hygiene import record_tombstone
            record_tombstone(self.conn, "entity" if typ == "world_entity" else typ, key,
                             reason=reason, superseded_by=superseded)
            row = self.conn.execute("SELECT * FROM memory_tombstones WHERE target_type=? AND target_key=?", (typ,key)).fetchone()
        self._refresh_projections()
        return dict(row)

    def restore_tombstone(self, id):
        with self.conn:
            row = self.conn.execute("SELECT kind,key FROM memory_tombstones WHERE id=?", (int(id),)).fetchone()
            if row and row["kind"] in {"entity","rule","procedure"}:
                if os.environ.get("ATLAS_CORTEX_HUB_URL"):
                    raise ValueError("restore revocations on the authoritative Hub")
                from .memory_hygiene import mark_restored
                mark_restored(self.conn,row["kind"],row["key"],time.time())
            changed = self.conn.execute("DELETE FROM memory_tombstones WHERE id=?", (int(id),)).rowcount > 0
        if changed:
            self._refresh_projections()
        return changed
