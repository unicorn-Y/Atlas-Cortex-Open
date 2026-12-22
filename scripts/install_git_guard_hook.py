"""Opt-in installer. Never replaces an existing hook or edits git configuration."""
from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import sys
from pathlib import Path


def install(repo):
    repo = Path(repo).resolve(strict=True)
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf8").strip()
    if Path(git("rev-parse", "--show-toplevel")).resolve() != repo:
        raise ValueError("run from the chosen repository root")
    script = repo / "scripts/hooks/pre_commit_atlas.py"
    hook = Path(git("rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-commit")).resolve()
    gitdir = Path(git("rev-parse","--absolute-git-dir")).resolve()
    if not hook.is_relative_to(gitdir) or not script.is_file() or not script.resolve().is_relative_to(repo):
        raise ValueError("only install inside this checkout's private Git directory")
    if hook.exists() or hook.is_symlink():
        raise FileExistsError("pre-commit already exists")
    policy = repo / "core/atlas/cortex/dlp.py"
    if not policy.is_file() or not policy.resolve().is_relative_to(repo):
        raise ValueError("missing DLP policy")
    checker, rules = script.read_bytes(), policy.read_bytes()
    version = hashlib.sha256(checker + b"\\0" + rules).hexdigest()[:16]
    frozen = gitdir / ("atlas-precommit-" + version)
    frozen.mkdir(exist_ok=True)
    if not frozen.resolve().is_relative_to(gitdir):
        raise ValueError("invalid guard location")
    for target, payload in ((frozen/"check.py", checker),(frozen/"atlas_dlp_policy.py", rules)):
        if target.is_symlink() or target.exists() and target.read_bytes() != payload:
            raise ValueError("existing guard has different content")
        if not target.exists():
            with target.open("xb") as f:
                f.write(payload)
    script = frozen / "check.py"
    hook.parent.mkdir(exist_ok=True)
    with hook.open("x", encoding="utf8", newline="\n") as f:
        f.write("#!/bin/sh\nexec "+shlex.quote(Path(sys.executable).as_posix())+" -IB "+
                shlex.quote(script.as_posix())+" --check-staged\n")
    os.chmod(hook, 0o755)
    return hook


if __name__ == "__main__":
    print(install(Path.cwd()))
