from __future__ import annotations

from pathlib import Path
from typing import Iterator

from ..models import UnifiedEvent, UnifiedSession


def collect_powershell(
    device_id: str,
    existing_updated: dict[str, float],
    since_ts: float = 0.0,
    max_sessions: int = 0,
) -> tuple[str, Iterator[UnifiedSession]]:
    hist_path = (
        Path.home()
        / "AppData"
        / "Roaming"
        / "Microsoft"
        / "Windows"
        / "PowerShell"
        / "PSReadLine"
        / "ConsoleHost_history.txt"
    )

    def _gen() -> Iterator[UnifiedSession]:
        if not hist_path.exists():
            return
        mtime = hist_path.stat().st_mtime
        sid = f"powershell:{device_id}-recent"
        if existing_updated.get(sid, 0.0) >= mtime - 0.5:
            return
        lines = [
            l.strip()
            for l in hist_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if l.strip()
        ]
        if not lines:
            return
        # Command history has no tool result channel. Mentions of Cortex are not recall output.
        recent = lines[-400:]
        events = [
            UnifiedEvent(
                seq=idx,
                role="command",
                event_type="command",
                timestamp=mtime - (len(recent) - idx),
                tool_name="powershell",
                tool_args=cmd,
                text_content=cmd,
            )
            for idx, cmd in enumerate(recent, 1)
        ]
        yield UnifiedSession(
            session_id=sid,
            source_agent="powershell",
            device_id=device_id,
            native_id="ConsoleHost_history",
            title=f"PowerShell 独立终端命令记录（最近 {len(recent)} 条）",
            workspace=str(Path.home()),
            model="pwsh",
            started_at=mtime - len(recent),
            updated_at=mtime,
            source_path=str(hist_path),
            raw_meta={"total_lines": len(lines)},
            events=events,
        )

    return str(hist_path), _gen()
