"""Online-safe SQLite cold backup & optional rclone cloud archive for Atlas Cortex.

Uses SQLite's native `.backup()` API so live WAL writes never corrupt snapshots.
Zero hardcoded personal paths or cloud credentials: remote destination is read
from `ATLAS_CORTEX_RCLONE_REMOTE` (e.g. `quark:AtlasCortexBackups`).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from .db import resolve_db_path


def _tz_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def create_cold_backup(
    db_path: Path | str | None = None,
    *,
    backup_dir: Path | str | None = None,
    rclone_remote: str | None = None,
    keep_local: int = 14,
    dry_run: bool = False,
) -> dict[str, Any]:
    src_db = Path(db_path) if db_path else resolve_db_path()
    data_dir = src_db.parent
    out_dir = Path(backup_dir) if backup_dir else Path(
        os.getenv("ATLAS_CORTEX_BACKUP_DIR") or (data_dir / "backups")
    )
    remote = (rclone_remote if rclone_remote is not None else os.getenv("ATLAS_CORTEX_RCLONE_REMOTE", "")).strip()
    stamp = _tz_now().strftime("%Y-%m-%d-%H%M%S")
    archive_name = f"cortex-backup-{stamp}.zip"
    archive_path = out_dir / archive_name

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "source_db": str(src_db),
            "archive_path": str(archive_path),
            "rclone_remote": remote,
        }

    if not src_db.exists():
        raise FileNotFoundError(f"Cortex DB not found: {src_db}")

    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    included: list[str] = []

    with tempfile.TemporaryDirectory(prefix="cortex-bak-") as tmp:
        tmp_dir = Path(tmp)
        snap_db = tmp_dir / "cortex.sqlite"
        # Safe online backup even while WAL writes are active
        src_conn = sqlite3.connect(str(src_db), timeout=10.0)
        dst_conn = sqlite3.connect(str(snap_db))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        tmp_zip = out_dir / f".{archive_name}.tmp"
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.write(snap_db, "cortex.sqlite")
                included.append("cortex.sqlite")
                for md_name in ("world_state.md", "living_profile.md"):
                    p = data_dir / md_name
                    if p.is_file():
                        zf.write(p, md_name)
                        included.append(md_name)
                jdir = data_dir / "journals"
                if jdir.is_dir():
                    for jf in sorted(jdir.glob("*.md")):
                        arc = f"journals/{jf.name}"
                        zf.write(jf, arc)
                        included.append(arc)
            os.replace(tmp_zip, archive_path)
        finally:
            if tmp_zip.exists():
                tmp_zip.unlink(missing_ok=True)

    sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    size_bytes = archive_path.stat().st_size

    # Prune old local backups
    pruned: list[str] = []
    if keep_local > 0:
        existing = sorted(out_dir.glob("cortex-backup-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in existing[keep_local:]:
            try:
                old.unlink()
                pruned.append(old.name)
            except OSError:
                pass

    # Optional rclone push
    rclone_result: dict[str, Any] = {"configured": bool(remote), "pushed": False, "detail": "not configured"}
    if remote:
        rclone_bin = os.getenv("ATLAS_CORTEX_RCLONE_BIN") or shutil.which("rclone")
        if not rclone_bin:
            rclone_result = {"configured": True, "pushed": False, "detail": "rclone executable not found"}
        else:
            proc = subprocess.run(
                [rclone_bin, "copy", str(archive_path), remote],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            rclone_result = {
                "configured": True,
                "pushed": proc.returncode == 0,
                "returncode": proc.returncode,
                "detail": (proc.stderr or proc.stdout or "ok").strip()[:400],
            }

    return {
        "ok": True,
        "archive_path": str(archive_path),
        "archive_name": archive_name,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "included_count": len(included),
        "pruned_local": pruned,
        "rclone": rclone_result,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Atlas Cortex safe SQLite cold backup & rclone archiver")
    parser.add_argument("--db", default=None, help="Path to cortex.sqlite")
    parser.add_argument("--out", default=None, help="Local backup directory")
    parser.add_argument("--remote", default=None, help="Optional rclone remote destination")
    parser.add_argument("--keep", type=int, default=14, help="Number of local archives to retain")
    parser.add_argument("--dry-run", action="store_true")
    ns = parser.parse_args()
    res = create_cold_backup(
        ns.db, backup_dir=ns.out, rclone_remote=ns.remote, keep_local=ns.keep, dry_run=ns.dry_run
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
