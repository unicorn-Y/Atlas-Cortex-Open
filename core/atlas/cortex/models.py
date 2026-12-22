from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class UnifiedEvent:
    seq: int
    role: str  # user | assistant | agent | tool | system | command
    event_type: str  # message | reasoning | tool_call | tool_result | file_change | command | compaction | meta
    timestamp: float  # unix seconds
    text_content: str = ""
    tool_name: str = ""
    tool_args: str = ""
    tool_output: str = ""
    file_paths: list[str] = field(default_factory=list)
    model: str = ""
    tokens: int = 0
    is_error: bool = False


@dataclass
class UnifiedSession:
    session_id: str  # e.g. "codex:<native_id>"
    source_agent: str  # antigravity | codex | zcode | hermes | dsh | powershell
    device_id: str
    native_id: str
    title: str
    workspace: str
    model: str
    started_at: float  # unix seconds
    updated_at: float  # unix seconds
    source_path: str
    tokens_in: int = 0
    tokens_out: int = 0
    raw_meta: dict[str, Any] = field(default_factory=dict)
    events: list[UnifiedEvent] = field(default_factory=list)
