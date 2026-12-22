"""Recognize injected ZCode messages without deleting their source records."""
import re
import sqlite3

_MACHINE = re.compile(
    r"<(?:total_tokens|task-notification|subagent-message|system-reminder)(?=[\s/>])"
    r"|The user hasn['’]t heard from you in a while\."
    r"|The TodoWrite tool hasn['’]t been used\b"
    r"|You are powered by the model named\b",
    re.IGNORECASE,
)


def is_machine_message(text: str) -> bool:
    return bool(_MACHINE.match(text.lstrip()))


def repair_zcode_events(conn: sqlite3.Connection) -> int:
    """Repair historical imports in the caller's transaction."""
    rows = conn.execute("""
        SELECT e.id, e.session_id, e.text_content
        FROM sessions s JOIN events e USING(session_id)
        WHERE s.source_agent='zcode' AND e.role='user' AND e.event_type='message'
    """)
    fixes = [(eid, sid) for eid, sid, text in rows if is_machine_message(text)]
    if fixes:
        conn.executemany(
            "UPDATE events SET role='system', event_type='system' WHERE id=?",
            [(eid,) for eid, _ in fixes],
        )
        conn.executemany("""
            UPDATE sessions SET turn_count=(
                SELECT count(*) FROM events WHERE session_id=sessions.session_id
                AND role='user' AND event_type='message'
            ) WHERE session_id=?
        """, {(sid,) for _, sid in fixes})
    return len(fixes)
