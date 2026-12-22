"""Unit tests for Cortex v3 reflection, anti-pattern guardrails, workspace inference, and preflight recall."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from atlas.cortex import brief_compiler, habits_sync, mcp_stdio, procedures, reflection
from atlas.cortex.adapters.antigravity import collect_antigravity
from atlas.cortex.db import CortexDB
from atlas.cortex.experience import lookup as lookup_experience, refresh_index
from atlas.cortex.lessons import extract_lessons
from atlas.cortex.models import UnifiedEvent as E, UnifiedSession

pytestmark = pytest.mark.unit


@pytest.fixture
def db(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("ATLAS_CORTEX_HUB_URL", raising=False)
    store = CortexDB(tmp_path / "cortex_v3.sqlite")
    try:
        yield store
    finally:
        store.close()


def _upsert(db: CortexDB, sid: str, agent: str, workspace: str, events: list[E], ts: float | None = None):
    now = ts or time.time()
    with db.conn:
        db.upsert_session(
            UnifiedSession(
                session_id=sid,
                source_agent=agent,
                device_id="dev1",
                native_id=sid.split(":", 1)[-1],
                title=f"Session {sid}",
                workspace=workspace,
                model="test-model",
                started_at=now - 60,
                updated_at=now,
                source_path="synthetic.jsonl",
                events=events,
            )
        )


def test_parallel_tool_calls_and_antigravity_edit_file_experience(db):
    """Interleaved tool_call/tool_result and Antigravity edit_file must produce experience_cases."""
    args_cmd = json.dumps({"CommandLine": "pytest tests/test_demo.py"})
    args_edit = json.dumps(
        {
            "Path": "D:/private/demo.py",
            "Target": "def foo():\n    return 1",
            "Replacement": "def foo():\n    import helper_mod\n    return helper_mod.calc()",
        }
    )
    events = [
        # Parallel: read_file + run_command dispatched together before results come back
        E(1, "assistant", "tool_call", 1.0, tool_name="read_file", tool_args='{"Path":"D:/private/a.py"}'),
        E(2, "assistant", "tool_call", 1.1, tool_name="run_command", tool_args=args_cmd),
        E(3, "tool", "tool_result", 1.2, tool_name="read_file", tool_output="content of a.py"),
        E(
            4,
            "tool",
            "tool_result",
            1.3,
            tool_name="run_command",
            tool_output="ModuleNotFoundError: No module named 'helper_mod'\nCommand exited with code 1.",
            is_error=True,
        ),
        E(
            5,
            "assistant",
            "file_change",
            2.0,
            tool_name="edit_file",
            tool_args=args_edit,
            file_paths=["D:/private/demo.py"],
        ),
        E(6, "assistant", "tool_call", 3.0, tool_name="run_command", tool_args=args_cmd),
        E(7, "tool", "tool_result", 3.1, tool_name="run_command", tool_output="3 passed in 0.2s\nCommand exited with code 0."),
    ]
    _upsert(db, "antigravity:s1", "antigravity", "D:/DemoRepo", events)

    pairs = extract_lessons(db, ["antigravity:s1"])
    assert len(pairs) == 1
    assert pairs[0]["failure_seq"] == 4 and pairs[0]["success_seq"] == 7

    refresh_index(db)
    found = lookup_experience(db, "No module named 'helper_mod'")
    assert found["total"] == 1
    assert "demo.py" in str(found["items"][0]["steps"])
    assert "private" not in str(found)


def test_antigravity_workspace_inference_and_recent_matching(db, tmp_path):
    """outside-of-project sessions should infer project root from paths and collapse .worktrees."""
    repo = tmp_path / "MyRepo"
    (repo / ".git").mkdir(parents=True)
    wt_file = repo / ".worktrees" / "fix-1" / "src" / "app.py"
    wt_file.parent.mkdir(parents=True)
    wt_file.write_text("x = 1\n", encoding="utf-8")

    brain_log = (
        Path.home()
        / ".gemini"
        / "antigravity"
        / "brain"
        / "cid-infer-1"
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    brain_log.parent.mkdir(parents=True)
    records = [
        {"type": "USER_INPUT", "content": "<USER_REQUEST>Fix app bug</USER_REQUEST>"},
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"id": "c1", "name": "read_file", "arguments": {"Path": str(wt_file)}},
                {"id": "c2", "name": "edit_file", "arguments": {"Path": str(wt_file), "Target": "x = 1", "Replacement": "x = 2"}},
            ],
        },
    ]
    brain_log.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    _, sessions = collect_antigravity("dev1", {})
    collected = list(sessions)
    assert len(collected) == 1
    expected_root = str(repo).replace("\\", "/")
    assert collected[0].workspace.casefold() == expected_root.casefold()

    with db.conn:
        db.upsert_session(collected[0])
    # Matching works across backslash, case, and .worktrees query forms
    got = db.get_recent_sessions(hours=24, workspace=str(repo / ".worktrees" / "fix-1"))
    assert got["total"] == 1
    assert got["items"][0]["session_id"] == "antigravity:cid-infer-1"


def test_reflection_detects_recurring_errors_thrashing_bloat_and_corrections(db):
    """Reflection engine must catch recurring cross-session errors, file thrashing, bloat, and corrections."""
    now = time.time()
    # Session 1: PS5.1 error + 5 reads of BigFile.tsx + user correction + 60 tool calls without subagent
    s1_events = [
        E(1, "user", "message", now - 100, "帮我修个问题"),
        E(2, "tool", "tool_result", now - 90, tool_name="run_command", tool_output="ParserError: MissingEndParenthesis\nCommand exited with code 1.", is_error=True),
        E(3, "user", "message", now - 80, "别再每次都现写脚本翻日志了，下次记得用固定命令"),
    ]
    seq = 4
    for i in range(5):
        s1_events.append(E(seq, "assistant", "tool_call", now - 70 + i, tool_name="read_file", tool_args='{"Path":"D:/Proj/BigFile.tsx"}'))
        seq += 1
    for i in range(56):
        s1_events.append(E(seq, "assistant", "tool_call", now - 60 + i * 0.1, tool_name="run_command", tool_args='{"CommandLine":"python -c \\"open(\'transcript.jsonl\')\\""}'))
        seq += 1
    _upsert(db, "antigravity:r1", "antigravity", "D:/Proj", s1_events, ts=now - 10)

    # Session 2: same PS5.1 error + 4 reads of BigFile.tsx
    s2_events = [
        E(1, "user", "message", now - 5, "继续修 BigFile"),
        E(2, "tool", "tool_result", now - 4, tool_name="run_command", tool_output="Token '&&' is not a valid statement separator\nCommand exited with code 1.", is_error=True),
    ]
    for i in range(4):
        s2_events.append(E(3 + i, "assistant", "tool_call", now - 3 + i * 0.1, tool_name="read_file", tool_args='{"Path":"D:/Proj/BigFile.tsx"}'))
    _upsert(db, "antigravity:r2", "antigravity", "D:/Proj", s2_events, ts=now)

    report = reflection.get_reflection_report(db, workspace="D:/Proj")
    keys = {p["pattern_key"] for p in report["patterns"]}
    assert "err:ps51_shell_syntax" in keys
    assert "thrash:file:bigfile.tsx" in keys
    assert "eff:session_bloat_no_delegation" in keys
    assert "adhoc:transcript_archaeology" in keys
    assert any(k.startswith("corr:") for k in keys)

    # Brief compiler surfaces top recurring guardrails while strictly keeping <= 1200 bytes
    brief = brief_compiler.compile_brief(db, "antigravity")
    assert brief["est_tokens"] <= 1200
    assert "防复发戒律" in brief["compiled_markdown"]
    assert "cortex_preflight" in brief["compiled_markdown"]

    # Preflight returns procedures + guardrails + recent sessions in one call
    procedures.upsert_procedure(
        db,
        {
            "key": "proj_debug_sop",
            "title": "Proj Debug SOP",
            "summary": "Locate symbols before reading BigFile",
            "triggers": ["BigFile", "Proj"],
            "command": "python scripts/locate.py",
            "workspace": "D:/Proj",
        },
    )
    pf = mcp_stdio.call_local_tool(db, "cortex_preflight", {"task": "修 BigFile 报错", "workspace": "D:/Proj"})
    assert pf["ok"] is True
    assert pf["procedures"][0]["key"] == "proj_debug_sop"
    assert len(pf["guardrails"]) >= 2
    assert len(pf["recent_sessions"]) == 2

    # Resolving via cortex_remember closes the loop and refreshes enrolled managed brief
    rule_file = Path.home() / ".gemini" / "GEMINI.md"
    rule_file.parent.mkdir(parents=True, exist_ok=True)
    rule_file.write_text(f"top\n{brief_compiler.BEGIN}\nold\n{brief_compiler.END}\n", encoding="utf-8")

    rem = mcp_stdio.call_local_tool(
        db,
        "cortex_remember",
        {
            "kind": "procedure",
            "key": "ps51_safe_python",
            "title": "PS5.1 安全传参",
            "summary": "用单引号 here-string 传给 python -",
            "command": "@'...'@ | python -",
            "resolves_pattern": "err:ps51_shell_syntax",
        },
    )
    assert rem["ok"] is True
    after_report = reflection.get_reflection_report(db, workspace="D:/Proj")
    assert "err:ps51_shell_syntax" not in {p["pattern_key"] for p in after_report["patterns"]}
    updated_md = rule_file.read_text(encoding="utf-8")
    assert "ps51_safe_python" in updated_md
    assert "cortex_preflight" in updated_md
