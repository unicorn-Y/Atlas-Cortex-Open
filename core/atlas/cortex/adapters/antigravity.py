from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Iterator

from ..dlp import PendingCalls, fold_output
from ..models import UnifiedEvent, UnifiedSession

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
_WIN_PATH_RE = re.compile(r"([A-Za-z]:[\\/][^\"'\r\n<>|*?`]+)")
_IGNORE_PATH_PARTS = (
    "/.gemini/",
    "/appdata/",
    "/windows/",
    "/program files",
    "/programdata/",
    "/temp/",
    "/tmp/",
    "/.system_generated/",
)
_GENERIC_WORKSPACES = {
    "",
    "outside-of-project",
    "default-workspace",
    "new-chat",
}


def _infer_project_root(raw_path: str) -> str:
    """Resolve an observed file/command path to its project/repo root (collapsing .worktrees)."""
    cleaned = raw_path.strip().strip("\"'`,;()[]{}").replace("\\", "/")
    if len(cleaned) < 4 or cleaned[1] != ":":
        return ""
    low = cleaned.casefold()
    # Always ignore Antigravity internal brain/log directories
    if "/.gemini/" in low or "/.system_generated/" in low:
        return ""
    # Collapse git worktree paths like D:/Atlas/.worktrees/foo/... -> D:/Atlas
    wt_idx = low.find("/.worktrees/")
    if wt_idx > 2:
        return cleaned[:wt_idx]
    try:
        p = Path(cleaned)
        cur = p if p.is_dir() else p.parent
        # Walk up to find a real .git marker first (bounded depth to stay fast)
        for _ in range(8):
            if (cur / ".git").exists():
                res = str(cur).replace("\\", "/")
                wt_pos = res.casefold().find("/.worktrees/")
                return res[:wt_pos] if wt_pos > 2 else res
            if cur.parent == cur:
                break
            cur = cur.parent
    except OSError:
        pass
    if any(part in low for part in _IGNORE_PATH_PARTS):
        return ""
    # Fallback: take drive + first non-user project segment (e.g. D:/Atlas)
    parts = [seg for seg in cleaned.split("/") if seg]
    if len(parts) >= 2 and parts[1].casefold() not in {"users", "windows", "program files"}:
        return f"{parts[0]}/{parts[1]}"
    return ""


def _infer_workspace_from_events(events: list[UnifiedEvent]) -> str:
    counts: Counter[str] = Counter()
    for ev in events:
        for fp in ev.file_paths or ():
            root = _infer_project_root(fp)
            if root:
                counts[root] += 3
        if ev.tool_args:
            for match in _WIN_PATH_RE.findall(ev.tool_args[:4000]):
                root = _infer_project_root(match)
                if root:
                    counts[root] += 1
    if not counts:
        return ""
    return counts.most_common(1)[0][0]


def _parse_iso_ts(val: str | None, fallback: float) -> float:
    if not val:
        return fallback
    try:
        s = val.strip().replace("Z", "+00:00")
        # Python 3.11 fromisoformat handles up to 6 fractional digits; trim >6 digits
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return fallback


def collect_antigravity(
    device_id: str,
    existing_updated: dict[str, float],
    since_ts: float = 0.0,
    max_sessions: int = 0,
) -> tuple[str, Iterator[UnifiedSession]]:
    root = Path.home() / ".gemini" / "antigravity"
    summary_db = root / "conversation_summaries.db"
    brain_dir = root / "brain"

    def _gen() -> Iterator[UnifiedSession]:
        if not brain_dir.exists():
            return
        meta_map: dict[str, dict] = {}
        if summary_db.exists():
            try:
                conn = sqlite3.connect(f"file:{summary_db}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                for r in conn.execute(
                    "SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris, project_id FROM conversation_summaries"
                ).fetchall():
                    meta_map[r["conversation_id"]] = dict(r)
                conn.close()
            except Exception:
                pass

        dirs = [d for d in brain_dir.iterdir() if d.is_dir()]
        candidates: list[tuple[float, Path, str]] = []
        for d in dirs:
            tfile = d / ".system_generated" / "logs" / "transcript.jsonl"
            if not tfile.exists():
                continue
            cid = d.name
            mtime = tfile.stat().st_mtime
            m = meta_map.get(cid, {})
            updated_at = max(mtime, _parse_iso_ts(m.get("last_modified_time"), mtime))
            if since_ts and updated_at < since_ts:
                continue
            sid = f"antigravity:{cid}"
            if existing_updated.get(sid, 0.0) >= updated_at:
                continue
            candidates.append((updated_at, tfile, cid))

        candidates.sort(key=lambda x: x[0], reverse=True)
        if max_sessions > 0:
            candidates = candidates[:max_sessions]

        for updated_at, tfile, cid in candidates:
            m = meta_map.get(cid, {})
            events: list[UnifiedEvent] = []
            pending = PendingCalls()
            seq = 0
            started_at = updated_at
            model_name = ""
            tokens_in = 0
            tokens_out = 0
            first_user_title = ""

            try:
                with open(tfile, "r", encoding="utf-8", errors="ignore") as fh:
                    for raw_line in fh:
                        complete_line = raw_line.endswith("\n")
                        raw_line = raw_line.strip()
                        if not raw_line:
                            continue
                        try:
                            obj = json.loads(raw_line)
                        except (TypeError,ValueError):
                            if complete_line:
                                raise ValueError("invalid Antigravity transcript record") from None
                            continue  # a still-open partial final record
                        etype = obj.get("type")
                        ts = _parse_iso_ts(obj.get("created_at"), updated_at)
                        if ts < started_at:
                            started_at = ts

                        if etype == "USER_INPUT":
                            raw_c = obj.get("content") or ""
                            match = _USER_REQ_RE.search(raw_c)
                            text = (match.group(1) if match else raw_c).strip()
                            if not text:
                                continue
                            if not first_user_title:
                                first_user_title = text.splitlines()[0][:64]
                            seq += 1
                            events.append(
                                UnifiedEvent(
                                    seq=seq,
                                    role="user",
                                    event_type="message",
                                    timestamp=ts,
                                    text_content=text,
                                )
                            )
                        elif etype == "PLANNER_RESPONSE":
                            if obj.get("model"):
                                model_name = str(obj["model"])
                            tokens_in += int(obj.get("input_tokens") or 0)
                            tokens_out += int(obj.get("output_tokens") or 0)

                            thinking = (obj.get("thinking") or "").strip()
                            if thinking:
                                seq += 1
                                events.append(
                                    UnifiedEvent(
                                        seq=seq,
                                        role="assistant",
                                        event_type="reasoning",
                                        timestamp=ts,
                                        text_content=thinking,
                                        model=model_name,
                                    )
                                )

                            for tc in obj.get("tool_calls") or []:
                                tname = str(tc.get("name") or tc.get("tool_name") or "tool")
                                pending.add(tc.get("id") or tc.get("tool_call_id"), tname)
                                args = tc.get("arguments") or tc.get("args") or {}
                                fpaths: list[str] = []
                                if isinstance(args, dict):
                                    if isinstance(args.get("Path"), str):
                                        fpaths.append(args["Path"])
                                    args_str = json.dumps(args, ensure_ascii=False)
                                else:
                                    args_str = str(args)
                                seq += 1
                                events.append(
                                    UnifiedEvent(
                                        seq=seq,
                                        role="assistant",
                                        event_type="file_change" if tname in ("write_file", "edit_file") else "tool_call",
                                        timestamp=ts,
                                        tool_name=tname,
                                        tool_args=args_str,
                                        file_paths=fpaths,
                                        model=model_name,
                                    )
                                )

                            content = (obj.get("content") or "").strip()
                            if content:
                                seq += 1
                                events.append(
                                    UnifiedEvent(
                                        seq=seq,
                                        role="assistant",
                                        event_type="message",
                                        timestamp=ts,
                                        text_content=content,
                                        model=model_name,
                                        tokens=int(obj.get("output_tokens") or 0),
                                    )
                                )
                        elif etype == "GENERIC":
                            out_txt = str(obj.get("content") or "").strip()
                            if not out_txt or out_txt.endswith(" OK") or len(out_txt) < 12:
                                continue
                            name = pending.result(obj.get("tool_call_id") or obj.get("call_id"),
                                                  obj.get("tool_name") or obj.get("name"))
                            seq += 1
                            events.append(UnifiedEvent(seq=seq, role="tool", event_type="tool_result",
                                                       timestamp=ts, tool_name=name, tool_output=fold_output(name,out_txt)))
            except FileNotFoundError:
                continue  # removed during scan

            if not events:
                continue

            title = (m.get("title") or "").strip() or first_user_title or f"Antigravity {cid[:8]}"
            ws = str(m.get("workspace_uris") or m.get("project_id") or "").strip()
            if ws.casefold() in _GENERIC_WORKSPACES:
                inferred = _infer_workspace_from_events(events)
                if inferred:
                    ws = inferred
            yield UnifiedSession(
                session_id=f"antigravity:{cid}",
                source_agent="antigravity",
                device_id=device_id,
                native_id=cid,
                title=title,
                workspace=ws,
                model=model_name,
                started_at=started_at,
                updated_at=updated_at,
                source_path=str(tfile),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                raw_meta={"step_count": m.get("step_count", 0)},
                events=events,
            )

    return str(root), _gen()
