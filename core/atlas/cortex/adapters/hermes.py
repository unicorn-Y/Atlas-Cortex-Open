from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterator

from ..dlp import PendingCalls, fold_output
from ..models import UnifiedEvent, UnifiedSession


def _find_hermes_dbs() -> list[Path]:
    home = Path.home()
    candidates = [
        home / "AppData" / "Local" / "hermes" / "state.db",
        home / "AppData" / "Local" / "hermes" / "profiles" / "clean" / "state.db",
        home / ".hermes" / "state.db",
    ]
    return [p for p in candidates if p.exists() and p.stat().st_size > 0]


def collect_hermes(
    device_id: str,
    existing_updated: dict[str, float],
    since_ts: float = 0.0,
    max_sessions: int = 0,
) -> tuple[str, Iterator[UnifiedSession]]:
    dbs = _find_hermes_dbs()
    primary_path = str(dbs[0]) if dbs else str(Path.home() / "AppData" / "Local" / "hermes" / "state.db")

    def _gen() -> Iterator[UnifiedSession]:
        emitted = 0
        for db_path in dbs:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                srows = conn.execute(
                    """
                    SELECT id, source, display_name, title, model, cwd, git_branch,
                           started_at, ended_at, last_activity_at,
                           input_tokens, output_tokens, message_count, tool_call_count
                    FROM sessions
                    WHERE COALESCE(last_activity_at, ended_at, started_at, 0) >= ?
                    ORDER BY COALESCE(last_activity_at, ended_at, started_at, 0) DESC
                    """,
                    (float(since_ts),),
                ).fetchall()

                for sr in srows:
                    if max_sessions > 0 and emitted >= max_sessions:
                        return
                    nid = sr["id"]
                    started_at = float(sr["started_at"] or 0)
                    updated_at = float(sr["last_activity_at"] or sr["ended_at"] or started_at)
                    sid = f"hermes:{nid}"
                    if existing_updated.get(sid, 0.0) >= updated_at - 0.5:
                        continue

                    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
                    call_col = "tool_call_id" if "tool_call_id" in cols else "NULL AS tool_call_id"
                    mrows = conn.execute(
                        f"""
                        SELECT {call_col},role, content, tool_name, tool_calls, timestamp, token_count,
                               reasoning_content, reasoning
                        FROM messages
                        WHERE session_id = ?
                        ORDER BY id ASC
                        """,
                        (nid,),
                    ).fetchall()

                    events: list[UnifiedEvent] = []
                    pending = PendingCalls()
                    seq = 0
                    first_user_title = ""

                    for mr in mrows:
                        role = str(mr["role"] or "assistant")
                        ts = float(mr["timestamp"] or started_at)
                        content = str(mr["content"] or "").strip()
                        reasoning = str(mr["reasoning_content"] or mr["reasoning"] or "").strip()

                        if role == "system":
                            continue

                        if reasoning:
                            seq += 1
                            events.append(
                                UnifiedEvent(
                                    seq=seq,
                                    role="assistant",
                                    event_type="reasoning",
                                    timestamp=ts,
                                    text_content=reasoning,
                                    model=sr["model"] or "",
                                )
                            )

                        if role == "user":
                            if content:
                                if not first_user_title:
                                    first_user_title = content.splitlines()[0][:64]
                                seq += 1
                                events.append(
                                    UnifiedEvent(
                                        seq=seq,
                                        role="user",
                                        event_type="message",
                                        timestamp=ts,
                                        text_content=content,
                                        tokens=int(mr["token_count"] or 0),
                                    )
                                )
                        elif role == "assistant":
                            if mr["tool_calls"]:
                                try:
                                    tcs = json.loads(mr["tool_calls"])
                                    if isinstance(tcs, list):
                                        for tc in tcs:
                                            fn = tc.get("function") if isinstance(tc, dict) else None
                                            tname = (fn.get("name") if isinstance(fn, dict) else tc.get("name")) or "tool"
                                            pending.add(tc.get("id"), tname)
                                            targs = (fn.get("arguments") if isinstance(fn, dict) else tc.get("arguments")) or ""
                                            seq += 1
                                            events.append(
                                                UnifiedEvent(
                                                    seq=seq,
                                                    role="assistant",
                                                    event_type="tool_call",
                                                    timestamp=ts,
                                                    tool_name=str(tname),
                                                    tool_args=targs if isinstance(targs, str) else json.dumps(targs, ensure_ascii=False),
                                                    model=sr["model"] or "",
                                                )
                                            )
                                except Exception:
                                    pass
                            if content:
                                seq += 1
                                events.append(
                                    UnifiedEvent(
                                        seq=seq,
                                        role="assistant",
                                        event_type="message",
                                        timestamp=ts,
                                        text_content=content,
                                        model=sr["model"] or "",
                                        tokens=int(mr["token_count"] or 0),
                                    )
                                )
                        elif role == "tool":
                            tname = pending.result(mr["tool_call_id"], mr["tool_name"])
                            seq += 1
                            events.append(UnifiedEvent(seq=seq, role="tool", event_type="tool_result",
                                                       timestamp=ts, tool_name=tname, tool_output=fold_output(tname,content)))

                    if not events:
                        continue

                    title = (sr["title"] or sr["display_name"] or "").strip() or first_user_title or f"Hermes {nid[:10]}"
                    emitted += 1
                    yield UnifiedSession(
                        session_id=sid,
                        source_agent="hermes",
                        device_id=device_id,
                        native_id=nid,
                        title=title,
                        workspace=sr["cwd"] or "",
                        model=sr["model"] or "",
                        started_at=started_at,
                        updated_at=updated_at,
                        source_path=str(db_path),
                        tokens_in=int(sr["input_tokens"] or 0),
                        tokens_out=int(sr["output_tokens"] or 0),
                        raw_meta={"source": sr["source"] or "", "git_branch": sr["git_branch"] or ""},
                        events=events,
                    )
            finally:
                conn.close()

    return primary_path, _gen()
