"""Local stdio diagnostics: validated literal commands, never arbitrary shell source."""
from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import psutil


def _workspace():
    root = Path(os.environ.get("ATLAS_GUARD_WORKSPACE") or Path.cwd()).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("invalid server workspace")
    return root


def _registered_pwsh(store):
    """Store aliases are not executables. Match only the Microsoft publisher's package."""
    import winreg

    key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as packages:
            for i in range(winreg.QueryInfoKey(packages)[0]):
                name = winreg.EnumKey(packages, i)
                if re.fullmatch(r"Microsoft\.PowerShell(?:Preview)?_[\d.]+_(?:x64|x86|arm64)__8wekyb3d8bbwe", name, re.I):
                    # Derive the protected PF location; never execute a path from HKCU.
                    yield store / name / "pwsh.exe"
    except OSError:
        return


def _usable(path, roots):
    if not path:
        return None
    try:
        exe = Path(path).resolve(strict=True)
        if (exe.name.casefold() == ("pwsh.exe" if os.name == "nt" else "pwsh")
                and exe.is_file() and os.access(exe, os.X_OK)
                and any(exe.is_relative_to(p) for p in roots)):
            return exe
    except (OSError, RuntimeError):
        pass
    return None


def _resolve_pwsh_executable():
    if os.name != "nt":
        return _usable(shutil.which("pwsh"), tuple(map(Path, ("/opt", "/usr/bin", "/usr/lib", "/usr/local"))))
    pf = Path(os.environ["ProgramFiles"])
    standard = pf / "PowerShell"
    local = Path(os.environ.get("LOCALAPPDATA", pf)) / "Programs" / "PowerShell"
    roots = (standard, local)
    candidates = [standard / d / "pwsh.exe" for d in ("7", "7-preview")]
    for root in roots:
        try:
            candidates.extend(sorted(root.glob("*/pwsh.exe"), reverse=True))
        except OSError:
            pass
    for path in candidates:
        if exe := _usable(path, roots):
            return exe
    # Check PATH defensively, including an alias that raises WinError 1920.
    path = shutil.which("pwsh")
    if exe := _usable(path, roots):
        return exe
    for path in _registered_pwsh(pf / "WindowsApps"):
        if exe := _usable(path, (path.parent,)):
            return exe
    return None


class _Blocked(ValueError):
    pass


def _in_workspace(base, value, *, directory=False):
    if value is not None and (not isinstance(value, str) or not value or len(value) > 4096):
        raise _Blocked("invalid workspace path")
    raw = value if value is not None else "."
    # Reject network/device/alternate-stream syntax before any filesystem operation.
    if (raw.startswith(("\\", "//", "~")) or ":" in os.path.splitdrive(raw)[1]
            or any(ord(ch) < 32 for ch in raw)):
        raise _Blocked("local filesystem path required")
    p = base / raw
    root = _workspace()
    if not p.is_relative_to(root) or ".." in p.relative_to(root).parts:
        raise _Blocked("outside authorized workspace")
    for part in p.relative_to(root).parts:
        name = part.casefold()
        if (name.startswith(".") or "secret" in name or "credential" in name or "private" in name
                or name.startswith(("id_rsa", "id_ed", "id_ecdsa", "id_dsa"))
                or name.endswith((".key", ".pem", ".pfx", ".p12", ".kdbx", ".env"))):
            raise _Blocked("protected workspace path")
    try:
        # Reject junctions / symlinks, including valid-looking names pointing at protected files.
        cur = root
        for part in p.relative_to(root).parts:
            cur /= part
            if cur.is_symlink() or getattr(cur, "is_junction", lambda: False)():
                raise _Blocked("linked workspace path")
        real = p.resolve(strict=True)
        if real != p or not real.is_relative_to(root):
            raise _Blocked("linked workspace path")
        if directory and not real.is_dir():
            raise _Blocked("cwd must be an existing directory")
        return real
    except (OSError, RuntimeError):
        raise _Blocked("workspace path unavailable") from None


# Consume a small literal command grammar. Never send caller source to -Command.
_TOKEN = re.compile(r"""[ \t]+|&&|"[^"\r\n]*"|'[^'\r\n]*'|[^\s"'&;|<>$\x60(){}\[\]@#]+""")
_LIMIT = 16 * 1024
_DEFAULT_PORTS = (8765, 18765, 9222, 7897)


def _segments(command):
    parts = [[]]
    pos = 0
    for m in _TOKEN.finditer(command):
        if m.start() != pos:
            raise _Blocked("unsupported shell syntax; use literal arguments and &&")
        token = m.group()
        pos = m.end()
        if token == "&&":
            if not parts[-1] or len(parts) >= 16:
                raise _Blocked("invalid or excessive command chain")
            parts.append([])
        elif not token.isspace():
            parts[-1].append(token[1:-1] if token[0] in ("'", '"') else token)
    if pos != len(command) or not parts[-1]:
        raise _Blocked("invalid command")
    return parts


def _arg(s):
    # Build a literal expression; use straight AND typographic quotes safely by rejecting the latter.
    if any(ch in s for ch in "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f") or any(ord(c) < 32 for c in s):
        raise _Blocked("unsupported literal character")
    return "'" + s.replace("'", "''") + "'"


def _git():
    if os.name == "nt":
        p = Path(os.environ["ProgramFiles"]) / "Git" / "cmd" / "git.exe"
    else:
        p = Path("/usr/bin/git")
    if not p.is_file():
        raise _Blocked("trusted Git installation unavailable")
    return _arg(str(p))


def _compile(argv, cwd):
    name, args = argv[0].casefold(), argv[1:]
    if name in ("write-output", "echo", "write-error") and args:
        # Pass text positionally as one explicit parameter so it cannot bind a switch.
        s = _arg(" ".join(args))
        return ("Microsoft.PowerShell.Utility\\Write-Error -Message " if name == "write-error"
                else "Microsoft.PowerShell.Utility\\Write-Output -InputObject ") + s
    if name in ("get-location", "pwd") and not args:
        return "([Environment]::CurrentDirectory)"
    if name == "start-sleep" and len(args) == 2 and args[0].lower() == "-seconds" and re.fullmatch(r"[0-9]{1,3}",args[1]) and int(args[1]) <= 120:
        return "Microsoft.PowerShell.Utility\\Start-Sleep -Seconds " + str(int(args[1]))
    if name in ("get-content", "get-filehash", "get-item", "get-childitem", "test-path"):
        if args[:1] and args[0].casefold() in ("-path", "-literalpath"):
            args = args[1:]
        if len(args) != 1 and not (name == "get-childitem" and not args):
            raise _Blocked("provide one literal workspace path")
        target = _in_workspace(cwd, args[0] if args else ".",
                               directory=name == "get-childitem")
        literal = _arg(str(target))
        if name in ("get-content", "get-filehash"):
            if not target.is_file() or target.stat().st_size > 4 * 1024 * 1024:
                raise _Blocked("expected a workspace file of at most 4 MiB")
            op = ("Microsoft.PowerShell.Management\\Get-Content -Encoding utf8" if name == "get-content"
                  else "Microsoft.PowerShell.Utility\\Get-FileHash -Algorithm SHA256")
        else:
            op = "Microsoft.PowerShell.Management\\" + name
        return op + " -LiteralPath " + literal
    if name in ("python", "python3", "python.exe"):
        exe = "& " + _arg(sys.executable) + " -I -S -X utf8"
        if args in (["--version"], ["-V"]):
            return exe + " --version"
        if len(args) == 3 and args[:2] in (["-m", "json.tool"], ["-m", "py_compile"]):
            target = _in_workspace(cwd, args[2])
            if not target.is_file() or target.stat().st_size > 4 * 1024 * 1024:
                raise _Blocked("expected a workspace file of at most 4 MiB")
            if args[1] == "json.tool" and target.suffix.casefold() == ".json":
                return exe + " -m json.tool " + _arg(str(target))
            if args[1] == "py_compile" and target.suffix.casefold() == ".py":
                # Syntax/bytecode check without importing the project or writing __pycache__.
                check = "import sys; p=sys.argv[1]; compile(open(p,'rb').read(),p,'exec')"
                return exe + " -c " + _arg(check) + " " + _arg(str(target))
            raise _Blocked("file type does not match diagnostic")
        if len(args) == 2 and args[0] == "-c":
            try:
                node = ast.parse(args[1], mode="eval").body
            except SyntaxError:
                node = None
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "print" and not node.keywords
                    and all(isinstance(a, ast.Constant) and type(a.value) in (str, int, float, bool) for a in node.args)):
                return exe + " -c " + _arg("print(" + ",".join(ascii(a.value) for a in node.args) + ")")
        raise _Blocked("unsupported Python diagnostic")
    if name in ("git", "git.exe"):
        allowed = {("--version",), ("rev-parse", "HEAD"), ("rev-parse", "--show-toplevel"),
                   ("rev-parse", "--abbrev-ref", "HEAD"), ("branch", "--show-current"),
                   ("ls-files",), ("ls-files", "--cached")}
        if tuple(args) in allowed:
            return "& " + _git() + " --no-pager --no-optional-locks " + " ".join(map(_arg, args))
        raise _Blocked("unsupported Git operation; destructive or remote operations are not permitted")
    raise _Blocked("command not permitted for workspace diagnostics")


def _drain(stream, saved, truncated):
    with stream:
        while chunk := stream.read(8192):
            remaining = _LIMIT - len(saved)
            saved.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated.set()


def safe_shell(operation="version", timeout=30, *, command="", cwd=None):
    named = {"version": "$PSVersionTable.PSVersion.ToString()", "cwd": "[Environment]::CurrentDirectory"}
    if not isinstance(operation, str) or operation not in named:
        raise ValueError("unknown named operation")
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise ValueError("timeout must be 1..120 seconds")
    if not isinstance(command, str) or len(command) > 24576:
        raise ValueError("expected a command of at most 24576 characters")
    result = dict(ok=False, operation="command" if command else operation, exit_code=None, stdout="", stderr="",
                  pwsh_path=None, cwd=None, truncated=False, output="")
    try:
        directory = _in_workspace(_workspace(), cwd, directory=True)
        result["cwd"] = str(directory)
        body = " && ".join(_compile(a, directory) for a in _segments(command)) if command else named[operation]
    except _Blocked as exc:
        return {**result, "blocked_reason": str(exc)}
    exe = _resolve_pwsh_executable()
    if not exe:
        raise RuntimeError("PowerShell 7 (pwsh) unavailable: no trusted executable")
    result["pwsh_path"] = str(exe)
    env = {k: os.environ[k] for k in ("SystemRoot", "SystemDrive", "WINDIR", "ProgramFiles", "ProgramData", "TEMP", "TMP") if k in os.environ}
    env.update(POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off",
               PSModulePath=str(exe.parent / "Modules"), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_CEILING_DIRECTORIES=str(_workspace().parent), PYTHONIOENCODING="utf-8")
    if os.name == "nt":
        # Without PATHEXT pwsh can treat .exe files as documents (no captured output).
        env.update(PATH=str(Path(env["SystemRoot"]) / "System32"), PATHEXT=".EXE;.COM")
    script = ("[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
              "$OutputEncoding=[Console]::OutputEncoding;$env:PSModulePath=$PSHOME+'/Modules';"
              "$PSStyle.OutputRendering='PlainText';" + body +
              ";if(-not $?){if($LASTEXITCODE){exit $LASTEXITCODE};exit 1}")
    if len(script.encode("utf-16-le")) // 2 > 30000:
        return {**result, "blocked_reason": "compiled command too long"}
    buffers = [bytearray(), bytearray()]
    clipped = threading.Event()
    with subprocess.Popen([str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                          cwd=directory, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        threads = [threading.Thread(target=_drain, args=(stream, buf, clipped), daemon=True)
                   for stream, buf in zip((proc.stdout, proc.stderr), buffers)]
        for thread in threads:
            thread.start()
        try:
            result["exit_code"] = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Native Python/Git checks can inherit a pipe. Terminate only this call's
            # descendants, then reap the shell before waiting for EOF on both streams.
            try:
                children = psutil.Process(proc.pid).children(recursive=True)
            except psutil.Error:
                children = []
            proc.kill()
            for child in reversed(children):
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            proc.wait()
            result["error"] = "timeout"
        for thread in threads:
            thread.join()
    stdout, stderr = (bytes(b).decode("utf8", errors="ignore") for b in buffers)
    result.update(ok=result["exit_code"] == 0, stdout=stdout, stderr=stderr,
                  output=stdout.strip()[:500], truncated=clipped.is_set())
    return result


def _ports(value):
    if value is None:
        conf = os.getenv("ATLAS_GUARD_LOOPBACK_PORTS", "").strip()
        if not conf:
            return list(_DEFAULT_PORTS)
        tokens = [v.strip() for v in conf.split(",")]
        if any(not re.fullmatch(r"[0-9]{1,5}", v) for v in tokens):
            raise ValueError("invalid configured port")
        value = [int(v) for v in tokens]
    if (not isinstance(value, list) or len(value) > 16
            or any(type(p) is not int or not 1 <= p <= 65535 for p in value)):
        raise ValueError("expected up to 16 integer ports in 1..65535")
    return list(dict.fromkeys(value))


def diag_env(ports=None, workspace=None):
    selected = _ports(ports)
    root = _in_workspace(_workspace(), workspace, directory=True)
    info = {str(p): dict(listening=False, pid=None, process=None) for p in selected}
    # OS table only. No packets to any service (including production and wildcard binds).
    if selected:
        try:
            rows = psutil.net_connections(kind="tcp4")
        except (psutil.Error, OSError):
            return {"ok": False, "error": "local TCP listener table unavailable"}
        for row in rows:
            key = str(row.laddr.port) if row.laddr else ""
            if key not in info or row.status != psutil.CONN_LISTEN or row.laddr.ip not in ("127.0.0.1", "0.0.0.0"):
                continue
            name = None
            if row.pid:
                try:
                    name = psutil.Process(row.pid).name()
                except (psutil.Error, OSError):
                    pass
            info[key] = dict(listening=True, pid=row.pid, process=name)
    exe = _resolve_pwsh_executable()
    return {"ok": True, "cwd": str(Path.cwd()), "workspace": str(root), "cwd_matches": root == Path.cwd().resolve(),
            "python": sys.executable, "venv_active": sys.prefix != sys.base_prefix, "venv": sys.prefix,
            "modules": {m: bool(importlib.util.find_spec(m)) for m in ("atlas", "sqlite3", "pytest", "fastapi")},
            "loopback_ports": info, "pwsh_available": bool(exe), "pwsh_path": str(exe) if exe else None}
