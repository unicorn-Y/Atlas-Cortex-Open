from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterator

from ..dlp import fold_output
from ..models import UnifiedEvent, UnifiedSession


def _extract_codex_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for c in content:
            if isinstance(c, str):
                parts.append(c)
            elif isinstance(c, dict):
                t = c.get("text") or c.get("content")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def collect_codex(
    device_id: str,
    existing_updated: dict[str, float],
    since_ts: float = 0.0,
    max_sessions: int = 0,
) -> tuple[str, Iterator[UnifiedSession]]:
    root = Path.home() / ".codex"
    state_db = root / "state_5.sqlite"
    hist_db = root / "thread_history_1.sqlite"

    def _gen() -> Iterator[UnifiedSession]:
        if not state_db.exists() or not hist_db.exists():
            return

        sconn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
        sconn.row_factory = sqlite3.Row
        hconn = sqlite3.connect(f"file:{hist_db}?mode=ro", uri=True)
        hconn.row_factory = sqlite3.Row

        try:
            sql = """
                SELECT id, rollout_path, created_at, updated_at, source, model_provider,
                       cwd, title, tokens_used, git_sha
                FROM threads
                WHERE updated_at >= ?
                ORDER BY updated_at DESC
            """
            rows = sconn.execute(sql, (int(since_ts),)).fetchall()

            candidates = []
            for r in rows:
                tid = r["id"]
                updated_at = float(r["updated_at"] or r["created_at"] or 0)
                sid = f"codex:{tid}"
                if existing_updated.get(sid, 0.0) >= updated_at - 0.5:
                    continue
                candidates.append(r)

            if max_sessions > 0:
                candidates = candidates[:max_sessions]

            for r in candidates:
                tid = r["id"]
                created_at = float(r["created_at"] or 0)
                updated_at = float(r["updated_at"] or created_at)
                items = hconn.execute(
                    """
                    SELECT rollout_ordinal, created_at_ms, item_type, item_json
                    FROM thread_items
                    WHERE thread_id = ?
                    ORDER BY rollout_ordinal ASC
                    """,
                    (tid,),
                ).fetchall()

                events: list[UnifiedEvent] = []
                seq = 0
                first_user_title = ""

                for it in items:
                    itype = it["item_type"] or ""
                    ts = float(it["created_at_ms"] or 0) / 1000.0 if it["created_at_ms"] else created_at
                    try:
                        obj = json.loads(it["item_json"])
                    except Exception:
                        continue

                    if itype == "userMessage":
                        txt = _extract_codex_text(obj.get("content"))
                        if not txt:
                            continue
                        if not first_user_title:
                            first_user_title = txt.splitlines()[0][:64]
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="user",
                                event_type="message",
                                timestamp=ts,
                                text_content=txt,
                            )
                        )
                    elif itype == "agentMessage":
                        txt = str(obj.get("text") or "").strip()
                        if not txt:
                            continue
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="assistant",
                                event_type="message",
                                timestamp=ts,
                                text_content=txt,
                            )
                        )
                    elif itype == "reasoning":
                        txt = _extract_codex_text(obj.get("summary")) or _extract_codex_text(obj.get("content"))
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
                            )
                        )
                    elif itype == "commandExecution":
                        cmd = str(obj.get("command") or "").strip()
                        out = str(obj.get("aggregatedOutput") or "").strip()
                        exit_code = obj.get("exitCode")
                        if type(exit_code) is int:
                            out = f"{out}\nExit code: {exit_code}".strip()
                        status = str(obj.get("status") or "")
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="tool",
                                event_type="command",
                                timestamp=ts,
                                tool_name="shell",
                                tool_args=cmd,
                                tool_output=out,
                                is_error=(exit_code not in (None, 0)) or (status == "failed"),
                            )
                        )
                    elif itype == "fileChange":
                        changes = obj.get("changes") or []
                        fpaths = [c.get("path", "") for c in changes if isinstance(c, dict) and c.get("path")]
                        diffs = []
                        for c in changes[:5]:
                            if isinstance(c, dict):
                                p = c.get("path", "")
                                d = str(c.get("diff") or "")[:1200]
                                diffs.append(f"--- {p}\n{d}")
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="tool",
                                event_type="file_change",
                                timestamp=ts,
                                tool_name="fileChange",
                                tool_args=", ".join(fpaths),
                                tool_output="\n".join(diffs),
                                file_paths=fpaths,
                            )
                        )
                    elif itype in ("mcpToolCall", "collabAgentToolCall", "webSearch"):
                        tname = f"{obj.get('server')}.{obj.get('tool')}" if obj.get("server") else (obj.get("tool") or itype)
                        args = json.dumps(obj.get("arguments") or obj.get("query") or {}, ensure_ascii=False)
                        res = obj.get("result") or {}
                        out = _extract_codex_text(res.get("content")) if isinstance(res, dict) else str(res)
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="tool",
                                event_type="tool_call",
                                timestamp=ts,
                                tool_name=str(tname),
                                tool_args=args,
                                tool_output=fold_output(str(tname), out),
                                is_error=str(obj.get("status") or "") == "failed",
                            )
                        )
                    elif itype == "contextCompaction":
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="system",
                                event_type="compaction",
                                timestamp=ts,
                                text_content="Codex 触发上下文压缩（Compaction）",
                            )
                        )

                if not events:
                    continue

                title = (r["title"] or "").strip() or first_user_title or f"Codex {tid[:8]}"
                yield UnifiedSession(
                    session_id=f"codex:{tid}",
                    source_agent="codex",
                    device_id=device_id,
                    native_id=tid,
                    title=title,
                    workspace=r["cwd"] or "",
                    model=r["model_provider"] or "codex",
                    started_at=created_at,
                    updated_at=updated_at,
                    source_path=r["rollout_path"] or str(hist_db),
                    tokens_in=int(r["tokens_used"] or 0),
                    tokens_out=0,
                    raw_meta={"git_sha": r["git_sha"] or "", "source": r["source"] or ""},
                    events=events,
                )
        finally:
            sconn.close()
            hconn.close()

    return str(hist_db), _gen()
