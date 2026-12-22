"""General-purpose reflection, anti-pattern detection, and pre-task recall for Atlas Cortex.

Turns raw multi-agent session traces into actionable, evidence-backed guardrails so
recurring mistakes, inefficient loops, and repeated manual workarounds are surfaced
BEFORE starting similar tasks — across any project, tool, or agent.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import PureWindowsPath
from typing import Any

from .dlp import sanitize_text
from .quality import is_machine_message
from .world_state import blocked, clean, connection, denies, norm

VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS reflection_scan_state (
    session_id TEXT PRIMARY KEY,
    ingested_at REAL NOT NULL,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reflection_signals (
    session_id TEXT NOT NULL,
    pattern_key TEXT NOT NULL,
    category TEXT NOT NULL,
    workspace TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'medium',
    title TEXT NOT NULL,
    advice TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    hits INTEGER NOT NULL DEFAULT 1,
    occurred_at REAL NOT NULL,
    PRIMARY KEY(session_id, pattern_key)
);
CREATE INDEX IF NOT EXISTS ix_refl_sig_pattern ON reflection_signals(pattern_key, occurred_at DESC);
CREATE INDEX IF NOT EXISTS ix_refl_sig_ws ON reflection_signals(workspace, occurred_at DESC);
CREATE TABLE IF NOT EXISTS reflection_patterns (
    pattern_key TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    advice TEXT NOT NULL,
    workspaces_json TEXT NOT NULL DEFAULT '[]',
    agents_json TEXT NOT NULL DEFAULT '[]',
    session_count INTEGER NOT NULL DEFAULT 0,
    total_hits INTEGER NOT NULL DEFAULT 0,
    severity TEXT NOT NULL DEFAULT 'medium',
    status TEXT NOT NULL DEFAULT 'active',
    promoted_procedure TEXT NOT NULL DEFAULT '',
    last_seen_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '[]'
);
"""

_READ_TOOLS = {"read_file", "read", "view_file", "cat", "get_file", "open_file"}
_SUBAGENT_TOOLS = {"invoke_subagent", "run_workflow", "task", "dispatch_agent", "swarm"}
_CMD_TOOLS = {"run_command", "bash", "shell", "powershell", "exec_command", "terminal", "command"}

# Generalizable error-class classifiers: (pattern_key, regex, title, advice)
_ERROR_CLASSES: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "err:ps51_shell_syntax",
        re.compile(
            r"(?i)ParserError|MissingEndParenthesis|MissingArgument|UnexpectedToken|"
            r"unterminated string literal|Token '&&' is not a valid statement separator|"
            r"Missing type name after '\['",
        ),
        "Windows PowerShell 5.1 引号转义或 && 语法反复报错",
        "复杂脚本不要拼单行引号：改用 PowerShell 单引号 here-string (@' ... '@ | python -) 或调用 pwsh / 独立脚本文件。",
    ),
    (
        "err:remote_encoding_cp1252",
        re.compile(r"(?i)UnicodeEncodeError.*(?:charmap|cp1252|gbk)|UnicodeDecodeError.*(?:gbk|cp936)"),
        "非交互终端或 SSH 远端默认编码导致中文输出报错",
        "跨机或管道跑 Python 时固定加 `-X utf8` 与 `sys.stdout.reconfigure(encoding='utf-8')`，不依赖系统默认代码页。",
    ),
    (
        "err:shell_cmd_not_found",
        re.compile(r"(?i)(?:command not found|is not recognized as the name of a cmdlet|不是内部或外部命令)"),
        "混用 POSIX/CMD/PowerShell 命令导致找不到命令",
        "在 fastsh 中用类 POSIX 命令（ls/rg），在 PowerShell 中用原生 cmdlet 或 Python，避免混用 dir/grep/head。",
    ),
    (
        "err:port_or_lock_conflict",
        re.compile(r"(?i)EADDRINUSE|address already in use|WinError 10048|database is locked|端口.*被占"),
        "端口冲突或数据库锁导致服务/验证反复失败",
        "启动或重启服务前先探测监听端口与残留进程，确认唯一实例后再操作。",
    ),
    (
        "err:module_or_venv_mismatch",
        re.compile(r"(?i)ModuleNotFoundError:\s*No module named|ImportError:\s*cannot import name"),
        "解释器环境错配导致缺模块或导入失败",
        "始终显式调用项目 `.venv` 解释器并确认工作目录，不依赖全局 python。",
    ),
    (
        "err:path_or_cwd_mismatch",
        re.compile(r"(?i)(?:FileNotFoundError|ENOENT|cannot find the path|file or directory not found|No such file or directory)"),
        "工作目录(CWD)或路径假设偏差导致找不到文件",
        "新命令默认在独立会话运行，先显式 Set-Location / 传绝对路径，或先确认目标工作区与 worktree 路径。",
    ),
    (
        "err:network_or_ssh_timeout",
        re.compile(r"(?i)(?:ETIMEDOUT|Connection refused|ConnectionResetError|timed out|HubUnavailable|远程主机强迫关闭)"),
        "网络/SSH/本地服务超时或不可达",
        "SSH 固定加 `-o BatchMode=yes -o ConnectTimeout=6`，HTTP 探测固定设短超时且绕过代理，失败即早停不死等。",
    ),
)

# Generalizable repeated ad-hoc script intents (automation / SOP candidates)
_ADHOC_SCRIPT_CLASSES: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "adhoc:transcript_archaeology",
        re.compile(r"(?i)transcript\.jsonl|\.system_generated[\\/]logs"),
        "跨会话反复手写脚本翻旧 transcript.jsonl 考古",
        "先调 cortex_preflight / cortex_handoff 或维护 ≤30 行交接卡，不要每场会话现写脚本扒原始日志。",
    ),
    (
        "adhoc:cdp_playwright_verify",
        re.compile(r"(?i)(?:playwright|chromium|webSocketDebuggerUrl|9222.*json/list|Page\.captureScreenshot)"),
        "反复现场手写 CDP/Playwright 截图与探测脚本",
        "把常用探测/抓 console/压缩截图固化为独立 CLI 脚本并用 cortex_remember 记成一行标准命令。",
    ),
    (
        "adhoc:proc_port_probe",
        re.compile(r"(?i)(?:Get-NetTCPConnection|Get-CimInstance\s+Win32_Process|netstat\s+-ano|Stop-Process)"),
        "反复手动查端口与进程状态",
        "合并进单条体检命令一次性输出端口、进程与健康状态，减少多轮试探。",
    ),
)

# High-confidence user correction phrases (Chinese & English)
_CORRECTION_RE = re.compile(
    r"(?i)(?:不是这样|不是这个意思|别再|不要再|不要搞|上次(?:已经)?说过|跟你说过|为什么(?:老是|总是|还是)|"
    r"又犯|重复犯|别每次都|下次记得|以后(?:不要|别|统一)|错了[，,。!！]|"
    r"\b(?:stop doing|don't do that|i already told you|why do you keep|not what i asked)\b)"
)

_SEV_RANK = {"high": 0, "medium": 1, "low": 2}


def _norm_ws(ws: str) -> str:
    s = str(ws or "").strip().replace("\\", "/").removeprefix("file:///").rstrip("/")
    if s.casefold() in {"", "outside-of-project", "default-workspace", "new-chat"}:
        return ""
    wt = s.casefold().find("/.worktrees/")
    if wt > 2:
        s = s[:wt]
    return s


_GENERIC_BASENAMES = {"__init__.py", "index.ts", "index.tsx", "index.js", "main.py", "main.ts", "main.tsx"}

_BRIEF_SLOGANS: dict[str, str] = {
    "eff:session_bloat_no_delegation": "侦察放子代理,独立读写并行,单任务控30轮",
    "err:ps51_shell_syntax": "PS5.1用@'...'@|python-,禁&&与嵌套引号",
    "err:remote_encoding_cp1252": "跨机/管道Python加-X utf8与utf-8 stdout",
    "err:shell_cmd_not_found": "fastsh用POSIX,PS用cmdlet,勿混dir/grep",
    "err:port_or_lock_conflict": "启停服务前先探端口与残留进程",
    "err:module_or_venv_mismatch": "固定调用项目.venv解释器并核对CWD",
    "err:path_or_cwd_mismatch": "新命令显式切CWD或传绝对路径",
    "err:network_or_ssh_timeout": "SSH加BatchMode+ConnectTimeout=6,失败早停",
    "adhoc:transcript_archaeology": "先调cortex_preflight/handoff,勿扒旧日志",
    "adhoc:cdp_playwright_verify": "把CDP/截图固化为CLI再用cortex_remember",
    "adhoc:proc_port_probe": "端口/进程体检合并为单条命令输出",
}


def _safe_basename(raw_path: str) -> str:
    cleaned = str(raw_path or "").strip().strip("\"'")
    if not cleaned:
        return ""
    p = PureWindowsPath(cleaned)
    name = p.name
    if not name or len(name) > 80:
        return ""
    if name.casefold() in _GENERIC_BASENAMES and p.parent.name:
        name = f"{p.parent.name}/{name}"
    return sanitize_text(name, max_chars=80)[0]


def _extract_cmd(tool_args: str) -> str:
    if not tool_args:
        return ""
    s = tool_args.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                for k in ("CommandLine", "command", "cmd"):
                    v = obj.get(k)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
        except (ValueError, RecursionError):
            pass
    return s


def _extract_read_path(tool_args: str, file_paths_json: str) -> str:
    if file_paths_json and file_paths_json != "[]":
        try:
            arr = json.loads(file_paths_json)
            if isinstance(arr, list) and arr and isinstance(arr[0], str):
                return arr[0]
        except ValueError:
            pass
    if tool_args and tool_args.lstrip().startswith("{"):
        try:
            obj = json.loads(tool_args)
            if isinstance(obj, dict):
                for k in ("Path", "path", "file_path", "filePath", "TargetFile"):
                    v = obj.get(k)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
        except (ValueError, RecursionError):
            pass
    return ""


def analyze_session(db: Any, session_row: Any) -> list[dict[str, Any]]:
    """Inspect one session's events and emit evidence-backed reflection signals."""
    sid = session_row["session_id"]
    ws = _norm_ws(session_row["workspace"])
    agent = str(session_row["source_agent"] or "")
    updated_at = float(session_row["updated_at"] or 0.0)

    rows = db.conn.execute(
        """
        SELECT seq, role, event_type, timestamp, text_content, tool_name,
               tool_args, tool_output, file_paths_json, is_error
        FROM events
        WHERE session_id = ?
        ORDER BY seq, id
        """,
        (sid,),
    ).fetchall()
    if not rows:
        return []

    signals: list[dict[str, Any]] = []
    err_hits: dict[str, list[int]] = defaultdict(list)
    read_counts: Counter[str] = Counter()
    adhoc_hits: dict[str, list[int]] = defaultdict(list)
    user_corrections: list[tuple[int, str]] = []

    tool_call_count = 0
    subagent_count = 0
    cmd_error_count = 0

    for r in rows:
        etype = r["event_type"]
        role = r["role"]
        tname = (r["tool_name"] or "").strip().lower()
        targs = r["tool_args"] or ""
        tout = r["tool_output"] or ""
        seq = int(r["seq"])

        if etype in ("tool_call", "command", "file_change"):
            tool_call_count += 1
            if tname in _SUBAGENT_TOOLS:
                subagent_count += 1
            if tname in _READ_TOOLS:
                bname = _safe_basename(_extract_read_path(targs, r["file_paths_json"] or ""))
                if bname and not bname.endswith(".json") and bname != "transcript.jsonl":
                    read_counts[bname] += 1
            if tname in _CMD_TOOLS or etype == "command":
                cmd = _extract_cmd(targs)
                if cmd:
                    for key, pat, _, _ in _ADHOC_SCRIPT_CLASSES:
                        if pat.search(cmd):
                            adhoc_hits[key].append(seq)

        # Classify error outputs (tool_result or command/tool_call with output)
        if tout and (
            r["is_error"]
            or "exited with code 1" in tout
            or "exited with code 2" in tout
            or "Traceback (most recent call last)" in tout
            or "ParserError" in tout
            or "SyntaxError" in tout
            or "Error:" in tout
        ):
            is_cmd_err = bool(r["is_error"]) or ("exited with code " in tout and "exited with code 0" not in tout)
            if is_cmd_err:
                cmd_error_count += 1
            sample = tout[:3500]
            for key, pat, _, _ in _ERROR_CLASSES:
                if pat.search(sample):
                    err_hits[key].append(seq)

        # User correction signal
        if role == "user" and etype == "message":
            txt = (r["text_content"] or "").strip()
            if 6 <= len(txt) <= 400 and not is_machine_message(txt) and _CORRECTION_RE.search(txt):
                cleaned = sanitize_text(" ".join(txt.split()), max_chars=140)[0]
                if cleaned:
                    user_corrections.append((seq, cleaned))

    # 1. Recurring error classes (emit if seen >= 1 in a session so cross-session aggregation catches repeats)
    err_meta = {k: (title, advice) for k, _, title, advice in _ERROR_CLASSES}
    for key, seqs in err_hits.items():
        title, advice = err_meta[key]
        sev = "high" if len(seqs) >= 3 else "medium"
        signals.append(
            {
                "session_id": sid,
                "pattern_key": key,
                "category": "recurring_error",
                "workspace": ws,
                "agent": agent,
                "severity": sev,
                "title": title,
                "advice": advice,
                "evidence": {"seqs": seqs[:8], "session_id": sid},
                "hits": len(seqs),
                "occurred_at": updated_at,
            }
        )

    # 2. Repeated file thrashing (reading the same source file >= 4 times in one session)
    for fname, cnt in read_counts.most_common(3):
        if cnt >= 4:
            signals.append(
                {
                    "session_id": sid,
                    "pattern_key": f"thrash:file:{fname.casefold()}",
                    "category": "file_thrashing",
                    "workspace": ws,
                    "agent": agent,
                    "severity": "high" if cnt >= 7 else "medium",
                    "title": f"单会话反复翻读 {fname}（本次 {cnt} 次）",
                    "advice": f"修改 {fname} 前先用符号/行号定位脚本拿精确范围，一次性读取目标片段，避免分段反复重读。",
                    "evidence": {"file": fname, "read_count": cnt, "session_id": sid},
                    "hits": cnt,
                    "occurred_at": updated_at,
                }
            )

    # 3. Session bloat / lack of delegation (O(N^2) token burn)
    if tool_call_count >= 55 and subagent_count == 0:
        sev = "high" if tool_call_count >= 100 or cmd_error_count >= 10 else "medium"
        signals.append(
            {
                "session_id": sid,
                "pattern_key": "eff:session_bloat_no_delegation",
                "category": "efficiency",
                "workspace": ws,
                "agent": agent,
                "severity": sev,
                "title": "长会话单线硬扛导致上下文平方级膨胀",
                "advice": "跨文件侦察与日志排查交给只读子代理隔离上下文，独立读写并行批处理，单子任务闭环后及时 compact 或切新会话。",
                "evidence": {
                    "tool_calls": tool_call_count,
                    "subagents": subagent_count,
                    "cmd_errors": cmd_error_count,
                    "session_id": sid,
                },
                "hits": tool_call_count,
                "occurred_at": updated_at,
            }
        )

    # 4. Repeated ad-hoc inline scripts (automation / SOP candidates)
    adhoc_meta = {k: (title, advice) for k, _, title, advice in _ADHOC_SCRIPT_CLASSES}
    for key, seqs in adhoc_hits.items():
        if len(seqs) >= 2:
            title, advice = adhoc_meta[key]
            signals.append(
                {
                    "session_id": sid,
                    "pattern_key": key,
                    "category": "automation_candidate",
                    "workspace": ws,
                    "agent": agent,
                    "severity": "high" if len(seqs) >= 4 else "medium",
                    "title": title,
                    "advice": advice,
                    "evidence": {"seqs": seqs[:8], "session_id": sid},
                    "hits": len(seqs),
                    "occurred_at": updated_at,
                }
            )

    # 5. User correction signals
    if user_corrections:
        last_seq, excerpt = user_corrections[-1]
        signals.append(
            {
                "session_id": sid,
                "pattern_key": f"corr:{sid}",
                "category": "user_correction",
                "workspace": ws,
                "agent": agent,
                "severity": "medium",
                "title": f"用户纠偏：{excerpt[:48]}",
                "advice": "复盘该纠偏内容，若属通用规律请用 cortex_remember 固化为肌肉记忆或 cortex_propose_habit 提议为长期习惯。",
                "evidence": {
                    "ref": f"cortex:{sid}@{last_seq}",
                    "excerpt": excerpt,
                    "count": len(user_corrections),
                },
                "hits": len(user_corrections),
                "occurred_at": updated_at,
            }
        )

    return signals


def _rebuild_patterns(con: sqlite3.Connection) -> int:
    """Aggregate per-session signals into cross-session reflection_patterns while preserving status."""
    existing = {
        r["pattern_key"]: (r["status"], r["promoted_procedure"])
        for r in con.execute("SELECT pattern_key, status, promoted_procedure FROM reflection_patterns")
    }
    rows = con.execute(
        """
        SELECT pattern_key, category, workspace, agent, severity, title, advice,
               evidence_json, hits, occurred_at, session_id
        FROM reflection_signals
        ORDER BY occurred_at DESC
        """
    ).fetchall()

    grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        grouped[r["pattern_key"]].append(r)

    now = time.time()
    upserted = 0
    for pkey, items in grouped.items():
        cat = items[0]["category"]
        session_count = len(items)
        total_hits = sum(int(i["hits"] or 1) for i in items)

        # Keep noise out: recurring_error needs >=2 sessions OR >=3 hits in one session;
        # user_correction / file_thrashing / efficiency / automation_candidate qualify directly.
        if cat == "recurring_error" and session_count < 2 and total_hits < 3:
            continue

        workspaces = sorted({i["workspace"] for i in items if i["workspace"]})[:6]
        agents = sorted({i["agent"] for i in items if i["agent"]})[:6]
        last_seen = max(float(i["occurred_at"] or 0.0) for i in items)
        evidences = []
        for i in items[:4]:
            try:
                ev = json.loads(i["evidence_json"] or "{}")
            except ValueError:
                ev = {}
            evidences.append({"session_id": i["session_id"], "hits": i["hits"], **ev})

        base_sev = min((i["severity"] for i in items), key=lambda s: _SEV_RANK.get(s, 9))
        if session_count >= 3 or total_hits >= 10:
            sev = "high"
        else:
            sev = base_sev

        title = items[0]["title"]
        if cat == "file_thrashing":
            fname = evidences[0].get("file") or pkey.split(":")[-1]
            title = f"热点文件 {fname} 跨 {session_count} 场会话被反复翻读（共 {total_hits} 次）"

        advice = items[0]["advice"]
        old_status, promoted = existing.get(pkey, ("active", ""))
        # If previously resolved but recurs AFTER last update, keep user's dismissed state,
        # otherwise preserve existing status.
        status = old_status if old_status in ("active", "resolved", "dismissed", "regressed") else "active"

        con.execute(
            """
            INSERT INTO reflection_patterns (
                pattern_key, category, title, advice, workspaces_json, agents_json,
                session_count, total_hits, severity, status, promoted_procedure,
                last_seen_at, updated_at, evidence_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(pattern_key) DO UPDATE SET
                category=excluded.category,
                title=excluded.title,
                advice=excluded.advice,
                workspaces_json=excluded.workspaces_json,
                agents_json=excluded.agents_json,
                session_count=excluded.session_count,
                total_hits=excluded.total_hits,
                severity=excluded.severity,
                status=excluded.status,
                promoted_procedure=excluded.promoted_procedure,
                last_seen_at=excluded.last_seen_at,
                updated_at=excluded.updated_at,
                evidence_json=excluded.evidence_json
            """,
            (
                pkey,
                cat,
                title,
                advice,
                json.dumps(workspaces, ensure_ascii=False),
                json.dumps(agents, ensure_ascii=False),
                session_count,
                total_hits,
                sev,
                status,
                promoted,
                last_seen,
                now,
                json.dumps(evidences, ensure_ascii=False),
            ),
        )
        upserted += 1
    return upserted


def refresh_reflections(db: Any, *, limit_sessions: int = 200) -> dict[str, int]:
    """Incrementally analyze newly ingested or updated sessions and refresh pattern aggregates."""
    with connection(db, SCHEMA, write=True) as con:
        pending = con.execute(
            """
            SELECT s.session_id, s.workspace, s.source_agent, s.ingested_at, s.updated_at
            FROM sessions s
            LEFT JOIN reflection_scan_state r ON r.session_id = s.session_id
            WHERE (r.ingested_at IS NULL OR r.ingested_at <> s.ingested_at OR r.version <> ?)
              AND s.session_id NOT GLOB 'zcode:sess_subagent_*'
            ORDER BY s.updated_at DESC
            LIMIT ?
            """,
            (VERSION, max(1, min(int(limit_sessions), 2000))),
        ).fetchall()

        scanned = 0
        for srow in pending:
            sigs = analyze_session(db, srow)
            sid = srow["session_id"]
            con.execute("DELETE FROM reflection_signals WHERE session_id = ?", (sid,))
            for sig in sigs:
                con.execute(
                    """
                    INSERT OR REPLACE INTO reflection_signals (
                        session_id, pattern_key, category, workspace, agent, severity,
                        title, advice, evidence_json, hits, occurred_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sig["session_id"],
                        sig["pattern_key"],
                        sig["category"],
                        sig["workspace"],
                        sig["agent"],
                        sig["severity"],
                        sig["title"],
                        sig["advice"],
                        json.dumps(sig["evidence"], ensure_ascii=False),
                        sig["hits"],
                        sig["occurred_at"],
                    ),
                )
            con.execute(
                """
                INSERT INTO reflection_scan_state (session_id, ingested_at, version)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    ingested_at=excluded.ingested_at, version=excluded.version
                """,
                (sid, srow["ingested_at"], VERSION),
            )
            scanned += 1

        patterns_count = _rebuild_patterns(con) if scanned else con.execute(
            "SELECT COUNT(*) FROM reflection_patterns WHERE status='active'"
        ).fetchone()[0]
    checked = verify_resolved_patterns(db)
    return {"scanned_sessions": scanned, "patterns": int(patterns_count), "regressed_count": len(checked["regressed"])}


def _pattern_from_row(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "pattern_key": r["pattern_key"],
        "category": r["category"],
        "title": r["title"],
        "advice": r["advice"],
        "workspaces": json.loads(r["workspaces_json"] or "[]"),
        "agents": json.loads(r["agents_json"] or "[]"),
        "session_count": int(r["session_count"] or 0),
        "total_hits": int(r["total_hits"] or 0),
        "severity": r["severity"],
        "status": r["status"],
        "promoted_procedure": r["promoted_procedure"],
        "resolved_at": r["resolved_at"],
        "resolution_type": r["resolution_type"],
        "last_seen_at": float(r["last_seen_at"] or 0.0),
        "evidence": json.loads(r["evidence_json"] or "[]"),
    }


def list_reflection_patterns(
    db: Any,
    *,
    workspace: str = "",
    include_resolved: bool = False,
    limit: int = 12,
    categories: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    ws_norm = _norm_ws(workspace).casefold()
    with connection(db, SCHEMA) as con:
        excluded, deny_terms = denies(con)
        rows = con.execute(
            """
            SELECT * FROM reflection_patterns
            WHERE (? OR status IN ('active','regressed'))
            ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                     session_count DESC, total_hits DESC, last_seen_at DESC
            """,
            (int(include_resolved),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            p = _pattern_from_row(r)
            if categories and p["category"] not in categories:
                continue
            if ("fact", p["pattern_key"].casefold()) in excluded:
                continue
            if blocked(f"{p['title']} {p['advice']}", deny_terms):
                continue
            if ws_norm:
                pws = [w.casefold() for w in p["workspaces"]]
                if pws and not any(w == ws_norm or ws_norm.endswith("/" + w) or w.endswith("/" + ws_norm) for w in pws):
                    # Keep global cross-project error/efficiency guardrails even if workspace differs,
                    # but filter workspace-specific file thrashing / user corrections.
                    if p["category"] in ("file_thrashing", "user_correction"):
                        continue
            out.append(p)
            if len(out) >= max(1, min(int(limit), 50)):
                break
        return out


def update_pattern_status(
    db: Any, pattern_key: str, status: str, *, promoted_procedure: str = "", resolution_type: str = "sop"
) -> dict[str, Any]:
    if status == "resolved" and resolution_type not in {"tool", "hook", "sop"}:
        raise ValueError("resolution_type must be tool, hook or sop")
    if status not in ("active", "resolved", "dismissed"):
        raise ValueError("Invalid reflection pattern status")
    with connection(db, SCHEMA, write=True) as con:
        cur = con.execute(
            """
            UPDATE reflection_patterns
            SET resolved_at = CASE WHEN ?='resolved' AND status!='resolved' THEN ? ELSE resolved_at END,
                resolution_type = CASE WHEN ?='resolved' THEN ? ELSE resolution_type END,
                status = ?, promoted_procedure = COALESCE(NULLIF(?, ''), promoted_procedure), updated_at = ?
            WHERE pattern_key = ?
            """,
            (status, time.time(), status, resolution_type, status, clean(promoted_procedure, 160), time.time(), pattern_key.strip()),
        )
        if not cur.rowcount:
            raise KeyError(pattern_key)
        row = con.execute(
            "SELECT * FROM reflection_patterns WHERE pattern_key = ?", (pattern_key.strip(),)
        ).fetchone()
        return _pattern_from_row(row)


def verify_resolved_patterns(db, lookback_days=14):
    """Measure the period immediately after resolution; don't reset it on each rebuild."""
    window = max(14, min(28, int(lookback_days))) * 86400
    now = time.time()
    regressed, checked = [], []
    with connection(db, SCHEMA, write=True) as con:
        for r in con.execute("SELECT pattern_key,resolved_at FROM reflection_patterns WHERE status='resolved' AND resolved_at>0").fetchall():
            key, since = r
            until = min(now, since + window)
            hits, sessions = con.execute(
                "SELECT coalesce(sum(hits),0), count(*) FROM reflection_signals WHERE pattern_key=? AND occurred_at>? AND occurred_at<=?",
                (key,since,until)).fetchone()
            observed, = con.execute("SELECT count(*) FROM sessions WHERE updated_at>? AND updated_at<=?",(since,until)).fetchone()
            checked.append({"pattern_key":key,"hits":hits,"affected_sessions":sessions,"observed_sessions":observed,
                            "affected_session_rate":sessions/observed if observed else None,"window_complete":now>=since+window})
            if hits:
                con.execute("UPDATE reflection_patterns SET status='regressed',updated_at=? WHERE pattern_key=?", (now,key))
                regressed.append(key)
    return {"ok":True,"checked":checked,"regressed":regressed}


def top_guardrails_for_brief(db: Any, limit: int = 2) -> list[str]:
    """Return ultra-compact recurring anti-pattern lines for injection into brief_compiler."""
    try:
        items = list_reflection_patterns(
            db,
            limit=limit * 2,
            categories=("recurring_error", "efficiency", "automation_candidate", "file_thrashing"),
        )
    except sqlite3.Error:
        return []
    lines: list[str] = []
    for p in items:
        if p["session_count"] < 2 and p["total_hits"] < 5:
            continue
        slogan = _BRIEF_SLOGANS.get(p["pattern_key"])
        if slogan:
            lines.append(f"- [{p['session_count']}场] {slogan}")
        else:
            lines.append(f"- [{p['session_count']}场] {p['title']}")
        if len(lines) >= limit:
            break
    return lines


def _suggest_procedure_draft(p: dict[str, Any]) -> dict[str, Any]:
    slug = re.sub(r"[^a-z0-9_]+", "_", p["pattern_key"].casefold()).strip("_")[:48]
    return {
        "kind": "procedure",
        "key": f"guard_{slug}",
        "title": p["title"][:80],
        "summary": p["advice"][:240],
        "pitfalls": [f"{p['title']}（已出现 {p['session_count']} 场会话 / {p['total_hits']} 次）"],
        "steps": [p["advice"]],
    }


def get_reflection_report(
    db: Any, *, workspace: str = "", include_resolved: bool = False, limit: int = 12
) -> dict[str, Any]:
    """Refresh reflections and return actionable recurring mistakes, anti-patterns, and SOP drafts."""
    stats = refresh_reflections(db)
    items = list_reflection_patterns(
        db, workspace=workspace, include_resolved=include_resolved, limit=limit
    )
    return {
        "ok": True,
        "scan": stats,
        "total": len(items),
        "patterns": items,
        "promotion_drafts": [
            _suggest_procedure_draft(p)
            for p in items[:3]
            if p["status"] == "active" and not p["promoted_procedure"]
        ],
    }


def _match_score_pattern(p: dict[str, Any], task_norm: str, ws_norm: str) -> float:
    score = 0.0
    blob = norm(f"{p['pattern_key']} {p['title']} {p['advice']}")
    for tok in re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9_.-]{3,}", task_norm):
        if tok in blob:
            score += 2.0
    if ws_norm and any(ws_norm == w.casefold() for w in p["workspaces"]):
        score += 3.0
    if p["category"] in ("recurring_error", "efficiency", "automation_candidate"):
        score += 1.5
    if p["severity"] == "high":
        score += 1.5
    score += min(3.0, p["session_count"] * 0.6)
    return score


def preflight_brief(
    db: Any, task: str, *, workspace: str = "", limit: int = 4
) -> dict[str, Any]:
    """One-shot pre-task recall: SOPs + recurring guardrails + past fixes + compact handoff."""
    from .experience import lookup as lookup_experience, refresh_index
    from .procedures import query_procedures
    from .projects import get_handoff

    q = clean(task or "", 1000)
    ws = _norm_ws(workspace)
    lim = max(1, min(int(limit), 8))

    # Incremental refresh (fast when already up to date; read-only safe)
    if not getattr(db, "read_only", False):
        try:
            refresh_reflections(db, limit_sessions=40)
            refresh_index(db)
        except sqlite3.Error:
            pass

    procs = query_procedures(db, q or ws, limit=lim, workspace=ws)
    compact_procs = [
        {
            "key": p["key"],
            "title": p["title"],
            "command": p["command"],
            "steps": p["steps"][:4],
            "pitfalls": p["pitfalls"][:4],
            "verify": p["verify"],
        }
        for p in procs
    ]

    all_patterns = list_reflection_patterns(db, workspace=ws, limit=20)
    task_norm = norm(q)
    ws_norm = ws.casefold()
    scored_patterns = sorted(
        all_patterns,
        key=lambda p: (-_match_score_pattern(p, task_norm, ws_norm), -p["last_seen_at"]),
    )
    guardrails = [
        {
            "pattern_key": p["pattern_key"],
            "category": p["category"],
            "severity": p["severity"],
            "occurrences": f"{p['session_count']} sessions / {p['total_hits']} hits",
            "title": p["title"],
            "advice": p["advice"],
        }
        for p in scored_patterns[:lim]
    ]

    exps = lookup_experience(db, q, limit=min(3, lim), automatic=False)["items"] if q else []
    compact_exps = [
        {
            "id": e["id"],
            "problem": e["problem"],
            "steps": e["steps"][:3],
            "verification": e["verification"],
            "occurrences": e["occurrences"],
        }
        for e in exps
    ]

    # Compact handoff: recent workspace sessions or topic handoff
    recent_ws = db.get_recent_sessions(hours=72, workspace=ws, limit=3, tail_events=2)["items"] if ws else []
    handoff_text = ""
    try:
        h = get_handoff(db, query=ws.rsplit("/", 1)[-1] if ws else q[:48], limit=3)
        if isinstance(h, dict) and h.get("handoff"):
            handoff_text = str(h["handoff"])[:900]
    except Exception:
        pass

    return {
        "ok": True,
        "task": q,
        "workspace": ws,
        "procedures": compact_procs,
        "guardrails": guardrails,
        "experiences": compact_exps,
        "recent_sessions": [
            {
                "session_id": s["session_id"],
                "agent": s["source_agent"],
                "title": s["title"],
                "workspace": s["workspace"],
            }
            for s in recent_ws
        ],
        "handoff": handoff_text,
        "protocol_reminder": (
            "先执行命中的肌肉记忆命令与防复发建议；跨文件侦察交子代理，完成新避坑后用 cortex_remember 固化。"
        ),
    }
