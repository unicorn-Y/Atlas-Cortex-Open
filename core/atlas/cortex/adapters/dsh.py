from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator

try:
    import zstandard as zstd
except ImportError:
    zstd = None  # type: ignore[assignment]

from ..dlp import PendingCalls, fold_output
from ..models import UnifiedEvent, UnifiedSession


def _extract_blocks(content: object) -> tuple[str, str]:
    """返回 (普通文本, 思考文本)。"""
    if isinstance(content, str):
        return content.strip(), ""
    texts: list[str] = []
    thinks: list[str] = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, str):
                texts.append(b)
            elif isinstance(b, dict):
                btype = str(b.get("type") or "")
                if btype in ("thinking", "reasoning"):
                    t = b.get("thinking") or b.get("text") or ""
                    if isinstance(t, str) and t.strip():
                        thinks.append(t.strip())
                else:
                    t = b.get("text") or b.get("content") or ""
                    if isinstance(t, str) and t.strip():
                        texts.append(t.strip())
    return "\n".join(texts).strip(), "\n".join(thinks).strip()


def collect_dsh(
    device_id: str,
    existing_updated: dict[str, float],
    since_ts: float = 0.0,
    max_sessions: int = 0,
) -> tuple[str, Iterator[UnifiedSession]]:
    root = Path.home() / ".dsh" / "sessions"

    def _gen() -> Iterator[UnifiedSession]:
        if not root.exists() or zstd is None:
            return
        files = sorted(root.rglob("*.zstd"), key=lambda p: p.stat().st_mtime, reverse=True)
        candidates: list[tuple[float, Path]] = []
        for f in files:
            mtime = f.stat().st_mtime
            if since_ts and mtime < since_ts:
                continue
            candidates.append((mtime, f))

        emitted = 0

        dctx = zstd.ZstdDecompressor()
        for mtime, zf in candidates:
            if max_sessions > 0 and emitted >= max_sessions:
                break
            native_guess = zf.parent.name
            sid_guess = f"dsh:{native_guess}"
            if existing_updated.get(sid_guess, 0.0) >= mtime - 0.5:
                continue

            try:
                with open(zf, "rb") as fh:
                    raw = dctx.stream_reader(fh).read().decode("utf-8", errors="ignore")
            except FileNotFoundError:
                continue

            nid = native_guess
            cwd = ""
            title = ""
            model_name = ""
            started_at = mtime
            updated_at = mtime
            tokens_in = 0
            tokens_out = 0
            first_user_title = ""
            events: list[UnifiedEvent] = []
            pending = PendingCalls()
            seq = 0

            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                etype = obj.get("type") or ""
                data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                raw_t = obj.get("time") or obj.get("createdAt")
                ts = (float(raw_t) / 1000.0) if isinstance(raw_t, (int, float)) and raw_t > 1e11 else (float(raw_t) if isinstance(raw_t, (int, float)) else mtime)
                if ts > 0 and ts < started_at:
                    started_at = ts
                if ts > updated_at:
                    updated_at = ts

                if etype == "session":
                    if obj.get("id"):
                        nid = str(obj["id"])
                    if obj.get("cwd"):
                        cwd = str(obj["cwd"])
                elif etype == "session/title":
                    if data.get("title"):
                        title = str(data["title"]).strip()
                elif etype == "request/context":
                    if data.get("model"):
                        model_name = str(data["model"])
                elif etype == "user/message":
                    txt, _ = _extract_blocks(data.get("content"))
                    if txt:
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
                elif etype == "assistant/message":
                    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                    tokens_in += int(usage.get("inputTokens") or 0)
                    tokens_out += int(usage.get("outputTokens") or 0)
                    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                    txt, think = _extract_blocks(msg.get("content"))
                    if think:
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="assistant",
                                event_type="reasoning",
                                timestamp=ts,
                                text_content=think,
                                model=model_name,
                            )
                        )
                    if txt:
                        seq += 1
                        events.append(
                            UnifiedEvent(
                                seq=seq,
                                role="assistant",
                                event_type="message",
                                timestamp=ts,
                                text_content=txt,
                                model=model_name,
                                tokens=int(usage.get("outputTokens") or 0),
                            )
                        )
                elif etype == "tool/call":
                    pending.add(data.get("toolCallId") or data.get("id"), data.get("name") or "tool")
                    seq += 1
                    events.append(
                        UnifiedEvent(
                            seq=seq,
                            role="assistant",
                            event_type="tool_call",
                            timestamp=ts,
                            tool_name=str(data.get("name") or "tool"),
                            tool_args=str(data.get("arguments") or ""),
                            model=model_name,
                        )
                    )
                elif etype == "tool/result":
                    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                    out_txt, _ = _extract_blocks(msg.get("content"))
                    is_err = bool(msg.get("isError"))
                    name = pending.result(data.get("toolCallId") or msg.get("toolCallId"),
                                          data.get("name") or msg.get("toolName"))
                    seq += 1
                    events.append(UnifiedEvent(seq=seq, role="tool", event_type="tool_result",
                                               timestamp=ts, tool_name=name, tool_output=fold_output(name,out_txt),
                                               is_error=is_err))

            if not events:
                continue

            sid = f"dsh:{nid}"
            if existing_updated.get(sid, 0.0) >= updated_at - 0.5:
                continue

            emitted += 1
            yield UnifiedSession(
                session_id=sid,
                source_agent="dsh",
                device_id=device_id,
                native_id=nid,
                title=title or first_user_title or f"DSH {nid[:10]}",
                workspace=cwd,
                model=model_name,
                started_at=started_at,
                updated_at=updated_at,
                source_path=str(zf),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                events=events,
            )

    return str(root), _gen()
