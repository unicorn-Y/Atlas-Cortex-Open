"""Evidence-only distillation. Never export shell arguments, arbitrary output or patch text."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from pathlib import PureWindowsPath

from .lessons import _ANSI, _EXIT, _FAILURE, _target, extract_lessons

_TEST = re.compile(r"(?im)^FAILED\s+([^\s:]+\.py)::([a-zA-Z_][\w:]*)")
_EXCEPTION = re.compile(
    r"(?m)^(?:E\s+|[\w.]+\.)?([A-Z]\w{1,45}(?:Error|Exception)|StopIteration)\b"
)
_MODULE = re.compile(r"""No module named\s+['"]([\w.-]{1,86})['"]""", re.I)
_SQL = re.compile(r"(?i)\b(ambiguous column name|no such column|no such table):\s*([\w.]{1,70})")
_ID = re.compile(r"\b(?:TS\d{4,5}|ERR_[A-Z_]{3,48}|EADDRINUSE|EACCES|ENOENT|ENOSPC|ETIMEDOUT)\b")
_SAFE = re.compile(r"^[A-Za-z_][A-Za-z_0-9.:-]{0,154}$")
_SECRET = re.compile(
    r"(?i)password|passwd|secret|private.key|access.token|api.key|(?:sk-|ghp_|gho_|AIza)[\w-]{8}|[A-Za-z0-9]{36,}"
)
_PY = re.compile(r"(?i)\bpytest\b")
_CLI = re.compile(
    r"""(?i)\bnode(?:\.exe)?\s+['"]?(\.{1,2})["']*[/\\]+node_modules[/\\]+([a-z][\w-]{0,32})[/\\]+bin[/\\]+([\w.-]+\.js)\s+(build|test)\b"""
)
_MANIFEST = re.compile(
    r"(?m)^\[atlas-boot-manifest\] rev=atlas-boot-[a-f0-9]+ entry=\./assets/[\w.-]+\.js "
    r"styles=\./assets/[\w.-]+\.css"
)
_VERSION = re.compile(r"(?m)^([\w./-]*?)node_modules/([\w-]+)/package.json\s+(\d+\.\d+\.\d+)\b")


def _clean(value):
    return value if _SAFE.fullmatch(value) and not _SECRET.search(value) else ""


def _leaf(value):
    return _clean(PureWindowsPath(value).name)


def diagnostic(text):
    """Return narrowly structured identifiers. No raw exception messages."""
    text = _ANSI.sub("", text)
    test, module, sql, code = (
        _TEST.search(text),
        _MODULE.search(text),
        _SQL.search(text),
        _ID.search(text),
    )
    exceptions = [name for name in _EXCEPTION.findall(text) if _clean(name)]
    pieces = []
    if module and _clean(module[1]):
        pieces.append("ModuleNotFoundError: No module named '" + module[1] + "'")
    elif sql and _clean(sql[2]):
        pieces.append(f"{sql[1]}: {sql[2]}")
    elif code:
        pieces.append(code[0])
    elif exceptions:
        pieces.append(exceptions[-1])
    if test and _leaf(test[1]) and _clean(test[2]):
        pieces.append(_leaf(test[1]) + "::" + test[2])
    return " · ".join(pieces)


def _structural_changes(added, removed):
    """Describe only identifiers and small structural changes, not string literals or comments."""

    def shape(lines):
        # Strip quoted data before recognizing calls. Do not emit expressions.
        source = "\n".join(line for line in lines if not line.startswith(("#", "//")))
        return re.sub(r"""(['"])(?:\\.|(?!\1).)*\1""", "''", source)

    old, new = shape(removed), shape(added)
    changes = []
    if "headers=" in new:
        route = re.compile(r"""["'](/[\w/-]{1,90})["']""")
        previous = route.findall("\n".join(removed))
        current = route.findall("\n".join(added))
        if (
            len(previous) == len(current) == 1
            and current[0] != previous[0]
            and current[0].endswith(previous[0])
        ):
            changes.append("补齐请求路径的路由前缀，需对照当前服务的挂载路径复验")
    if re.search(r"\buuid(?:\.uuid4|4)\(", new) and "uuid" not in old:
        changes.append("用独立生成的 UUID 区分实例，检查固定标识是否产生冲突")
    if "asyncio.gather(" in new and ".cancel(" in new:
        changes.append("取消未结束的任务后，用 asyncio.gather 等待清理")
    if "asyncio.sleep(" in new and "asyncio.sleep(" not in old:
        changes.append("加入异步等待，复验时检查时序和完成信号，不能仅靠延时判断成功")
    if re.search(r"(?m)^assert\b", old):
        changes.append(
            "调整了原有断言，需核对预期是否仍符合需求"
            if "assert" in new
            else "移除了断言行，需确认仍有等效校验"
        )
    elif re.search(r"(?m)^assert\b", new):
        changes.append("增加了断言")

    def calls(source):
        return {
            name
            for name in re.findall(r"(?<![\w.])([a-zA-Z_][\w.]{1,68})\(", source)
            if _clean(name)
            and name
            not in {
                "str",
                "int",
                "bool",
                "len",
                "dict",
                "list",
                "set",
                "tuple",
                "range",
                "float",
                "print",
            }
        }

    before, after = calls(old), calls(new)
    if after - before:
        changes.append("新增调用 " + "、".join(sorted(after - before)[:3]))
    if before - after:
        changes.append("移除调用 " + "、".join(sorted(before - after)[:2]))
    if not changes:
        names = [
            x
            for x in re.findall(
                r"(?m)^(?:if |elif |for |while )?([a-zA-Z_][\w.]{1,55})(?=\s*(?:=|\[| in | is ))",
                new,
            )
            if _clean(x)
        ]
        if names:
            changes.append("调整了涉及 " + "、".join(dict.fromkeys(names[:3])) + " 的逻辑")
    return changes


def _edit_diff(row):
    """Reconstruct changed lines only from acknowledged Edit operations (Claude/ZCode/Antigravity)."""
    if len(row["tool_args"]) > 64000:
        return None
    tname = (row["tool_name"] or "").lower()
    out = row["tool_output"] or ""
    if tname == "edit":
        if not re.match(r"^The file [^\r\n]+ has been updated successfully\.", out):
            return None
    elif tname == "edit_file":
        # Antigravity records edit_file as file_change with Target/Replacement or Edits in tool_args.
        if row["is_error"] or ("error" in out.casefold() and "updated" not in out.casefold()):
            return None
    else:
        return None
    try:
        args = json.loads(row["tool_args"])
    except (ValueError, RecursionError):
        return None
    if not isinstance(args, dict):
        return None
    path = args.get("file_path") or args.get("filePath") or args.get("Path") or args.get("TargetFile")
    if not isinstance(path, str) or not _leaf(path):
        return None
    pairs: list[tuple[str, str]] = []
    if isinstance(args.get("Edits"), list):
        for ed in args["Edits"][:8]:
            if isinstance(ed, dict) and isinstance(ed.get("Target"), str) and isinstance(ed.get("Replacement"), str):
                pairs.append((ed["Target"], ed["Replacement"]))
    else:
        old = args.get("old_string", args.get("oldString", args.get("Target")))
        new = args.get("new_string", args.get("newString", args.get("Replacement")))
        if isinstance(old, str) and isinstance(new, str):
            pairs.append((old, new))
    if not pairs:
        return None
    diff_lines: list[str] = []
    for old, new in pairs:
        if len(old) > 12000 or len(new) > 12000:
            return None
        before, after = old.splitlines(), new.splitlines()
        if before == after or max(len(before), len(after)) > 200:
            continue
        delta = difflib.unified_diff(before, after, n=0, lineterm="")
        diff_lines.extend(line for line in list(delta)[2:] if not line.startswith("@@"))
    if not diff_lines:
        return None
    # Relative hunk offsets in Edit blocks are not source file line numbers.
    return [path], "\n".join(diff_lines)


def _edit_summary(row):
    tname = (row["tool_name"] or "").lower()
    if row["event_type"] == "tool_call" or (row["event_type"] == "file_change" and tname == "edit_file" and not row["tool_output"]):
        edit = _edit_diff(row)
        if not edit:
            return None
        paths, diff = edit
    else:
        try:
            paths = json.loads(row["file_paths_json"])
        except ValueError:
            paths = []
        diff = row["tool_output"][:10000]
    files = [_leaf(p) for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
    if not files:
        files = [_leaf(p) for p in re.findall(r"(?m)^--- ([^\r\n]+)", diff)]
    files = sorted({f for f in files if f})[:3]
    if not files:
        return None
    names = "、".join(files)
    added = [
        line[1:].strip()
        for line in diff.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    removed = [
        line[1:].strip()
        for line in diff.splitlines()
        if line.startswith("-") and not line.startswith("---")
    ]
    changes = []
    for i, line in enumerate(added):
        if not line or line.startswith(("#", "//")):
            continue
        match = re.fullmatch(r"if (not )?([\w.]+) (in|not in|is|is not) ([\w.]+):", line)
        if match and _clean(match[2]) and _clean(match[4]):
            action = next((x for x in added[i + 1 :] if x and not x.startswith("#")), "")
            if action in ("continue", "return", "return None", "break"):
                changes.append(f"增加分支 {line[:-1]} → {action}")
        match = re.match(r"(?:async )?(def|class|function|import|from)\s+([\w.]+)", line)
        if match and _clean(match[2]):
            changes.append(f"新增 {match[1]} {match[2]}")
        match = re.fullmatch(r"([\w.]+)\s*=\s*(True|False|None|\d{1,5})[,;]?", line)
        if match and _clean(match[1]):
            for old in removed:
                before = re.fullmatch(
                    re.escape(match[1]) + r"\s*=\s*(True|False|None|\d{1,5})[,;]?", old
                )
                if before and before[1] != match[2]:
                    changes.append(f"{match[1]} 从 {before[1]} 调为 {match[2]}")
        match = re.search(r"\b(?:SELECT|,)\s*([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\b", line, re.I)
        if (
            match
            and _clean(match[0].split()[-1])
            and any(re.search(r"\b" + re.escape(match[2]) + r"\b", x) for x in removed)
        ):
            changes.append(f"为列 {match[2]} 指定表别名 {match[1]}")
    line = re.search(r"(?m)^@@ .*?\+(\d{1,7})", diff)
    where = f"（当时第 {line[1]} 行附近）" if line else ""
    changes.extend(_structural_changes(added, removed))
    detail = "，".join(list(dict.fromkeys(changes))[:3])
    return (
        f"{names}{where}" + (f" 记录到{detail}" if detail else " 有文件变更，需回看差异"),
        files,
        detail,
    )


def _evidence(db, sid, pair):
    start, end = pair["failure_seq"], pair["success_seq"]
    if end - start > 48:
        return None
    rows = db.conn.execute(
        """
        SELECT seq,event_type,tool_name,tool_output,file_paths_json,is_error,timestamp,tool_args,role
        FROM events WHERE session_id=? AND seq BETWEEN ? AND ?
        AND (seq IN (?,?) OR event_type='file_change' OR role='user'
             OR (event_type='tool_call' AND lower(tool_name) IN ('edit','edit_file'))) ORDER BY seq
    """,
        (sid, start, end, start, end),
    ).fetchall()
    if len(rows) < 2 or len(rows) > 8 or rows[-1]["timestamp"] - rows[0]["timestamp"] > 3600:
        return None
    if rows[0]["event_type"] == "file_change" or rows[-1]["event_type"] == "file_change":
        return None
    if any(r["role"] == "user" or r["is_error"] for r in rows[1:-1]):
        return None
    error = _ANSI.sub("", rows[0]["tool_output"])
    problem = diagnostic(error)
    if not problem or not re.search(
        r"(?i)passed|通过|退出码 0|succeeded|successful", pair["result"]
    ):
        return None
    edits = []
    for row in rows[1:-1]:
        summary = _edit_summary(row)
        if summary:
            edits.append((row["seq"], summary))
        elif row["event_type"] == "tool_call":
            return None
    missing = _MODULE.search(error)
    if missing and not _clean(missing[1]):
        return None
    if not edits and not missing:
        return None
    files = sorted({f for _, e in edits for f in e[1]})
    test = _TEST.search(error)
    affected = next((f for f in files if f.startswith("test_") or ".test." in f), None)
    if test and _leaf(test[1]) and _clean(test[2]):
        check = f"单独重跑 {_leaf(test[1])}::{test[2]}，再跑所在测试文件，确认没有跳过或失败。"
    else:
        check = "在同一工作目录和依赖环境重新运行最初失败的检查，确认报错消失且退出码为 0。"
    steps = []
    if missing and _clean(missing[1]):
        steps.append(f"核对运行进程的解释器与依赖所在环境是否一致，检查 {missing[1]} 的导入路径。")
        check = f"在原解释器中验证 {missing[1]} 能被导入，再重跑原检查。"
    if affected:
        steps.append("期间修改了测试文件。先对照原断言和覆盖范围，排除仅放宽测试导致的通过。")
    steps.extend(dict.fromkeys(e[0] for _, e in edits))
    if not steps or (not missing and not any(e[2] for _, e in edits)):
        return None
    if not test and not missing and problem.endswith(("Error", "Exception")) and files:
        problem += " · " + files[0]
    runner = "pytest" if test or _PY.search(rows[0]["tool_args"]) else pair["tool"]
    return dict(
        pair,
        problem=problem,
        runner=runner,
        steps=steps,
        verification=check,
        edit_seqs=[s for s, _ in edits],
    )


def _package_switches(db, sid):
    """Recognize a changed JS package resolution, not two arbitrary commands with the same name."""
    prior = {}
    rows = db.conn.execute(
        """
        SELECT seq,tool_name,tool_args,tool_output,timestamp,event_type,is_error,file_paths_json
        FROM events WHERE session_id=? AND event_type IN ('command','tool_call')
          AND tool_args LIKE '%node_modules%' AND tool_args LIKE '%node%'
        ORDER BY seq
    """,
        (sid,),
    )
    for row in rows:
        target = _target(row)
        if not target:
            continue
        cli = _CLI.search(target[2])
        if not cli or cli[4].casefold() != "build" or _SECRET.search(cli[2]):
            continue
        out = _ANSI.sub("", row["tool_output"])
        key = (
            target[0],
            target[1],
            target[2][: cli.start()],
            cli.groups()[1:],
            target[2][cli.end() :].strip(),
        )
        if row["is_error"] or re.search(r"(?im)^(?:✗ )?build failed|^error during build", out):
            prior[key] = (row, cli[1])
            continue
        if key not in prior:
            continue
        fail, prefix = prior.pop(key)
        if (
            prefix == cli[1]
            or row["seq"] - fail["seq"] > 16
            or row["timestamp"] - fail["timestamp"] > 1800
        ):
            continue
        if _FAILURE.search(out) or any(m[1] != "0" for m in _EXIT.finditer(out)):
            continue
        if _MANIFEST.search(out):
            result = "已生成包含 JS 和 CSS 入口的启动清单"
        elif re.search(r"(?im)^(?:✓ )?(?:built in \d|build succeeded|exit code: 0\b)", out):
            result = "构建成功或退出码 0"
        else:
            continue
        problem = diagnostic(fail["tool_output"])
        if "app entry chunk not found in Vite bundle" in fail["tool_output"]:
            problem = "app entry chunk not found in Vite bundle"
        if not problem:
            continue
        between = db.conn.execute(
            """
            SELECT seq,role,event_type,tool_output,tool_name FROM events
            WHERE session_id=? AND seq>? AND seq<?
              AND (role='user' OR event_type='file_change' OR tool_output LIKE '%package.json%'
                   OR (event_type='tool_call' AND lower(tool_name)='edit'))
        """,
            (sid, fail["seq"], row["seq"]),
        ).fetchall()
        if any(
            r["role"] == "user"
            or r["event_type"] == "file_change"
            or (r["tool_name"] or "").lower() == "edit"
            for r in between
        ):
            continue
        versions = {}
        for r in between:
            for match in _VERSION.finditer(r["tool_output"]):
                if match[2] == cli[2]:
                    versions[bool(match[1])] = match[3]
        package = cli[2]
        steps = [f"核对当前工作目录、package.json 声明的 {package} 版本和实际解析到的版本。"]
        if len(versions) == 2:
            steps.append(
                f"当时仓库根目录为 {versions[False]}，子项目为 {versions[True]}。版本仅作历史参考。"
            )
        steps.append(
            f"当时将 {package} 入口从 {prefix}/node_modules 改为 {cli[1]}/node_modules。"
            "先确认当前项目依赖布局再选择入口。"
        )
        yield dict(
            problem=problem,
            runner=package,
            steps=steps,
            verification=f"在原目录用选定的 {package} 入口重跑 {cli[4]}，核对退出码和构建产物。",
            session_id=sid,
            failure_seq=fail["seq"],
            success_seq=row["seq"],
            edit_seqs=[],
            tool=target[0],
            result=result,
            timestamp=row["timestamp"],
        )


def derive(db, session):
    sid = session["session_id"]
    pairs = extract_lessons(db, [sid], limit=1000)
    cases = [_evidence(db, sid, pair) for pair in pairs]
    cases.extend(_package_switches(db, sid))
    for item in cases:
        if not item:
            continue
        ws = session["workspace"]
        platform = "Windows" if re.match(r"^(?:\\\\\?\\)?[A-Za-z]:[\\/]", ws) else ""
        item["environment"] = " · ".join(filter(None, [platform, item.pop("runner")]))
        # Keep unrelated remedies separate; movement of patch lines alone is immaterial.
        key = [
            item["problem"].casefold(),
            item["environment"].casefold(),
            [re.sub(r"（当时第 \d+ 行附近）", "", x) for x in item["steps"]],
        ]
        item["id"] = (
            "exp-" + hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:24]
        )
        yield item
