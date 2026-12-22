from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterator

from ..quality import is_machine_message
from ..dlp import fold_output
from ..models import UnifiedEvent, UnifiedSession


def collect_zcode(
    device_id: str,
    existing_updated: dict[str, float],
    since_ts: float = 0.0,
    max_sessions: int = 0,
) -> tuple[str, Iterator[UnifiedSession]]:
    db_path = Path.home() / ".zcode" / "cli" / "db" / "db.sqlite"

    def _gen() -> Iterator[UnifiedSession]:
        if not db_path.exists():
            return

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            since_ms = int(since_ts * 1000)
            srows = conn.execute(
                """
                SELECT id, directory, path, title, time_created, time_updated,
                       summary_additions, summary_deletions, summary_files
                FROM session
                WHERE time_updated >= ?
                ORDER BY time_updated DESC
                """,
                (since_ms,),
            ).fetchall()

            candidates = []
            for r in srows:
                updated_at = float(r["time_updated"] or r["time_created"] or 0) / 1000.0
                sid = f"zcode:{r['id']}"
                if existing_updated.get(sid, 0.0) >= updated_at:
                    continue
                candidates.append(r)

            if max_sessions > 0:
                candidates = candidates[:max_sessions]

            for sr in candidates:
                nid = sr["id"]
                started_at = float(sr["time_created"] or 0) / 1000.0
                updated_at = float(sr["time_updated"] or sr["time_created"] or 0) / 1000.0

                mrows = conn.execute(
                    "SELECT id, time_created, data FROM message WHERE session_id = ? ORDER BY sequence ASC, time_created ASC",
                    (nid,),
                ).fetchall()
                msg_meta: dict[str, dict] = {}
                model_name = ""
                for mr in mrows:
                    try:
                        d = json.loads(mr["data"])
                    except Exception:
                        d = {}
                    msg_meta[mr["id"]] = d
                    if d.get("modelId"):
                        model_name = str(d["modelId"])

                prows = conn.execute(
                    "SELECT message_id, time_created, data FROM part WHERE session_id = ? ORDER BY time_created ASC, sequence ASC",
                    (nid,),
                ).fetchall()

                events: list[UnifiedEvent] = []
                seq = 0
                tokens_in = 0
                tokens_out = 0
                first_user_title = ""

                for pr in prows:
                    try:
                        p = json.loads(pr["data"])
                    except Exception:
                        continue
                    ptype = p.get("type") or ""
                    m = msg_meta.get(pr["message_id"], {})
                    role = str(m.get("role") or "assistant")
                    ts = float(pr["time_created"] or 0) / 1000.0 if pr["time_created"] else started_at

                    if ptype == "text":
                        txt = str(p.get("text") or "").strip()
                        if not txt:
                            continue
                        if role == "user" and is_machine_message(txt):
                            role = "system"
                        elif role == "user" and nid.startswith("sess_subagent_"):
                            role = "agent"
                        if role == "user" and not first_user_title:
                            first_user_title = txt.splitlines()[0][:64]
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role=role,
                                event_type="system" if role == "system" else "message",
                                timestamp=ts,
                                text_content=txt,
                                model=str(m.get("modelId") or ""),
                            )
                        )
                    elif ptype == "reasoning":
                        txt = str(p.get("text") or "").strip()
                        if not txt:
                            continue
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="assistant",
                                event_type="reasoning",
                                timestamp=ts,
                                text_content=txt,
                                model=str(m.get("modelId") or ""),
                            )
                        )
                    elif ptype == "tool":
                        tname = str(p.get("tool") or "tool")
                        st = p.get("state") if isinstance(p.get("state"), dict) else {}
                        inp = st.get("input") or {}
                        args_str = json.dumps(inp, ensure_ascii=False) if isinstance(inp, (dict, list)) else str(inp)
                        out_str = str(st.get("output") or st.get("error") or "")
                        fpaths: list[str] = []
                        if isinstance(inp, dict):
                            for k in ("filePath", "path", "file_path"):
                                if isinstance(inp.get(k), str):
                                    fpaths.append(inp[k])
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="tool",
                                event_type="file_change" if tname in ("edit", "write", "apply_patch") else "tool_call",
                                timestamp=ts,
                                tool_name=tname,
                                tool_args=args_str,
                                tool_output=fold_output(tname, out_str),
                                file_paths=fpaths,
                                is_error=str(st.get("status") or "") == "error",
                            )
                        )
                    elif ptype == "step-finish":
                        toks = p.get("tokens")
                        if isinstance(toks, dict):
                            tokens_in += int(toks.get("input") or 0)
                            tokens_out += int(toks.get("output") or 0)

                if not events:
                    continue

                title = (sr["title"] or "").strip() or first_user_title or f"ZCode {nid[:8]}"
                if is_machine_message(title):
                    title = first_user_title or f"ZCode {nid[:8]}"
                yield UnifiedSession(
                    session_id=f"zcode:{nid}",
                    source_agent="zcode",
                    device_id=device_id,
                    native_id=nid,
                    title=title,
                    workspace=sr["directory"] or sr["path"] or "",
                    model=model_name,
                    started_at=started_at,
                    updated_at=updated_at,
                    source_path=str(db_path),
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    raw_meta={
                        "additions": sr["summary_additions"],
                        "deletions": sr["summary_deletions"],
                        "files": sr["summary_files"],
                    },
                    events=events,
                )
        finally:
            conn.close()

    return str(db_path), _gen()
