"""Read-only evidence pairs. Only allowlisted outcome fragments leave this module."""
from __future__ import annotations

import json
import re
from typing import Any

from .db import CortexDB

_EXIT = re.compile(
    r'(?im)^\s*(?:(?:process )?exited with code|exit[ _]?code|return[ _]?code|退出码)'
    r'\s*[:：=]?\s*(-?\d+)\s*[.]?\s*$'
)
_FAILURE = re.compile(
    r"(?i)\b(?:ModuleNotFoundError|FileNotFoundError|PermissionError|SyntaxError|"
    r"AssertionError|TypeError|ValueError|ImportError|Permission denied|command not found|"
    r"No such file or directory|[1-9]\d* (?:failed|errors?))\b"
    r"|(?m:^[ \t]*(?:ERROR|FAILED|FAIL|Error|失败)(?=[:：\s]|$))"
)
_PASS = re.compile(
    r"(?im)^[= \t]*(?:[1-9]\d* passed\b|PASS(?:ED)?(?=[ \t]*$)|"
    r"(?:build|tests?) (?:succeeded|passed|successful)\b|"
    r"(?:file )?(?:written|updated|edited|saved) successfully\b|"
    r"success(?:ful)?[.!]?\s*$|测试通过|写入成功|修改成功)"
)
_COMMAND_TOOLS = {"bash", "shell", "powershell", "exec_command", "run_command", "terminal", "command"}


def _target(row: Any) -> tuple[str, str, str] | None:
    tool = row["tool_name"]
    args = row["tool_args"].strip()
    if not re.fullmatch(r"[\w.-]{1,80}", tool) or "[REDACTED:" in args:
        return None
    try:
        data = json.loads(args)
    except (ValueError, RecursionError):
        data = {}
    if isinstance(data, dict):
        cwd = str(data.get("cwd") or data.get("workdir") or data.get("Cwd") or "")
        for key in ("command", "cmd", "CommandLine", "filePath", "file_path", "path", "TargetFile"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return tool, cwd, value.strip()
    if tool.lower() in _COMMAND_TOOLS or row["event_type"] == "command":
        if args and not args.startswith(("{", "[")):
            return tool, "", args
        return None
    try:
        paths = json.loads(row["file_paths_json"])
    except (ValueError, RecursionError):
        return None
    if isinstance(paths, list) and len(paths) == 1 and isinstance(paths[0], str) and paths[0]:
        return tool, "", paths[0]
    return None


def _outcome(row: Any) -> tuple[bool, str] | None:
    output = row["tool_output"]
    codes = [match[1] for match in _EXIT.finditer(output)]
    if output.lstrip().startswith("{"):
        try:
            data = json.loads(output)
        except (ValueError, RecursionError):
            data = {}
        for key in ("exitCode", "exit_code", "returncode"):
            if type(data.get(key)) is int:
                codes.append(str(data[key]))
    error = _FAILURE.search(output)
    bad_code = next((c for c in codes if c != "0"), None)
    if row["is_error"] or bad_code or error:
        reason = error[0].strip() if error else "工具报告失败"
        if bad_code:
            reason = f"{reason} · 退出码 {bad_code}"
        return False, reason[:100]
    passed = _PASS.search(output)
    if passed:
        return True, passed[0].strip("= \t\r\n")[:100]
    if codes:
        return True, "退出码 0"
    return None


def extract_lessons(db: CortexDB, session_ids: list[str], limit: int = 8) -> list[dict]:
    """Return observed failure/recovery pairs without inferring what caused recovery."""
    if limit <= 0:
        return []
    pairs = []
    for sid in dict.fromkeys(session_ids):
        pending = {}
        open_calls: list[Any] = []
        rows = db.conn.execute("""
            SELECT seq, timestamp, event_type, tool_name, tool_args, tool_output,
                   file_paths_json, is_error FROM events
            WHERE session_id=? AND event_type IN ('command','tool_call','tool_result','file_change')
            ORDER BY seq, id
        """, (sid,))
        for row in rows:
            if row["event_type"] == "tool_result":
                matched_call = None
                rname = (row["tool_name"] or "").strip()
                if rname:
                    # Match the earliest open call with the same tool_name within a reasonable window.
                    for idx, cand in enumerate(open_calls):
                        if cand["tool_name"] == rname and row["seq"] - cand["seq"] <= 24:
                            matched_call = open_calls.pop(idx)
                            break
                elif open_calls and open_calls[-1]["seq"] + 1 == row["seq"]:
                    matched_call = open_calls.pop()
                if matched_call is None:
                    continue
                target = _target(matched_call)
            else:
                if not row["tool_output"] and not row["is_error"]:
                    if row["event_type"] in ("tool_call", "command", "file_change"):
                        open_calls.append(row)
                        if len(open_calls) > 12:
                            open_calls = open_calls[-12:]
                    continue
                target = _target(row)
            if target is None:
                continue
            outcome = _outcome(row)
            if outcome is None:
                continue
            success, excerpt = outcome
            if not success:
                pending[target] = (row["seq"], excerpt)
            elif target in pending:
                seq, problem = pending.pop(target)
                pairs.append(dict(session_id=sid, failure_seq=seq, success_seq=row["seq"],
                                  tool=target[0], problem=problem, result=excerpt,
                                  timestamp=row["timestamp"]))
    pairs.sort(key=lambda item: (item["timestamp"], item["session_id"], item["success_seq"]), reverse=True)
    return pairs[:limit]


_TEST_SUMMARY = re.compile(r"(?im)^[= \t]*(?:tests?\s+)?([1-9]\d* (?:passed|failed|errors?))\b")
_ANSI = re.compile(r"\x1b\[[\d;]*m")


def recent_test_evidence(db: CortexDB, sid: str) -> dict | None:
    """A single test invocation is evidence about that run, not the whole project."""
    for row in db.conn.execute("""
        SELECT seq,timestamp,is_error,tool_output FROM events
        WHERE session_id=? AND event_type IN ('command','tool_call','tool_result')
        AND (tool_output LIKE '% passed%' OR tool_output LIKE '% failed%' OR tool_output LIKE '% errors%')
        ORDER BY seq DESC LIMIT 16
    """, (sid,)):
        text = _ANSI.sub("", row["tool_output"])
        matches = _TEST_SUMMARY.findall(text)
        if not matches:
            continue
        result = matches[-1]
        if result.lower().endswith("passed") and (row["is_error"] or _FAILURE.search(text)
                                                  or any(m[1] != "0" for m in _EXIT.finditer(text))):
            result = "记录中同时有错误，需核对"
        return dict(session_id=sid, seq=row["seq"], timestamp=row["timestamp"], text=result)
    return None
