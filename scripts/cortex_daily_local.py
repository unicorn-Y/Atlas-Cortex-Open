import ctypes, datetime, json, shutil, sqlite3, sys, tempfile, zipfile
from pathlib import Path
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "core"))
src = root / "data/cortex/cortex.sqlite"
out = src.parent / "daily-local-v1"
out.mkdir(exist_ok=True)
state = out / "success.json"
try:
    ctypes.windll.kernel32.SetPriorityClass(-1, 0x4000)
    today = datetime.date.today().isoformat()
    if state.exists() and json.loads(state.read_text())["date"] == today:
        sys.exit()
    from atlas.cortex.cold_backup import create_cold_backup
    if shutil.disk_usage(out).free < src.stat().st_size * 3 + 2**31:
        raise OSError("space")
    tempfile.tempdir = str(out)
    with tempfile.TemporaryDirectory(dir=out) as staging:
        result = create_cold_backup(src, backup_dir=staging, rclone_remote="", keep_local=0)
        path = Path(result["archive_path"])
        with tempfile.TemporaryDirectory(dir=out) as tmp, zipfile.ZipFile(path) as archive:
            for entry in archive.namelist():
                if entry != "cortex.sqlite":
                    archive.read(entry)
            snapshot = Path(archive.extract("cortex.sqlite", tmp))
            db = sqlite3.connect(snapshot.as_uri()+"?mode=ro", uri=True)
            try:
                if db.execute("pragma quick_check").fetchall() != [("ok",)]:
                    raise ValueError("check")
                counts = db.execute("select count(*), sum(event_count) from sessions").fetchone()
            finally:
                db.close()
        path = path.rename(out / path.name)
    pending = out / "state.tmp"
    pending.write_text(json.dumps(dict(date=today, archive=str(path), size=path.stat().st_size, quick_check="ok", counts=counts)))
    for old in sorted(out.glob("cortex-backup-*.zip"), reverse=True)[5:]:
        old.unlink()
    pending.replace(state)
except Exception as exc:
    with (out / "failures.log").open("a") as log:
        print(datetime.datetime.now(),type(exc).__name__,file=log)
    raise
