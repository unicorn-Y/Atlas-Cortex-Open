"""Field-level configuration changes; immutable input transcripts are never edited here."""
from __future__ import annotations

import ipaddress
import json
import math
import os
import socket
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from . import procedures, world_state as world
from .world_state import atomic_text, blocked, clean, connection, denies, norm

TABLES = {"rule": ("watchdog_rules", "id"), "procedure": ("memory_procedures", "key"),
          "entity": ("world_entities", "key")}
GROUP = {"rule": "rules", "procedure": "procedures", "entity": "entities"}
COMMON = {"scope": 20, "scope_value": 240, "created_under_model": 160, "code_anchor": 512,
          "locked": 1, "status": 24}
FIELDS = {
    "entity": {**COMMON, "name": 160, "kind": 80, "summary": 2000, "aliases": (40,160)},
    "procedure": {**COMMON, "title": 180, "summary": 1000, "workspace": 240, "command": 600,
                  "verify": 500, "meta": "object", "triggers": (30,120), "steps": (20,400), "pitfalls": (20,400)},
    "rule": {**COMMON, "title": 140, "category": 32, "when_trigger": 240, "rule_text": 800, "severity": 16},
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def scope_matches(row, workspace="", active_tools=None):
    domain, val = row["scope"], norm(row["scope_value"])
    if domain == "global":
        return not row.get("workspace") or norm(row["workspace"]) == norm(workspace)
    if domain == "workspace":
        return bool(val and val == norm(workspace))
    tools = [active_tools] if isinstance(active_tools, str) else (active_tools or [])
    return domain == "tool" and bool(val and val in {norm(tool) for tool in tools})


def _guard_scope(scope, value):
    if scope not in ("global","workspace","tool","agent") or (scope != "global" and not value):
        raise ValueError("a specific scope requires its exact value")


def insert_metadata(con, kind, key, payload, now):
    table, pk = TABLES[kind]
    workspace = payload.get("workspace", "") if kind == "procedure" else ""
    scope = clean(payload.get("scope", "workspace" if workspace else "global"), 20)
    value = clean(payload.get("scope_value", workspace if scope == "workspace" else ""), 240)
    _guard_scope(scope, value)
    if scope == "agent" and kind != "rule":
        raise ValueError("invalid scope")
    lock = payload.get("locked", False)
    if not isinstance(lock, bool):
        raise ValueError("locked must be boolean")
    con.execute(f"""UPDATE {table} SET scope=?,scope_value=?,created_under_model=?,code_anchor=?,locked=?,
                 updated_at=? WHERE {pk}=?""",
                (scope, value, clean(payload.get("created_under_model",""),160),
                 clean(payload.get("code_anchor",""),512), int(lock), now, key))


def record_tombstone(con, kind, key, deleted_at=None, source_device="", *, reason="", superseded_by="", enqueue=True):
    typ = "world_entity" if kind == "entity" else kind
    if deleted_at is None:
        previous = con.execute("SELECT reason,superseded_by FROM memory_tombstones WHERE target_type=? AND target_key=?",
                               (typ,key)).fetchone()
        if previous and tuple(previous) == (reason,superseded_by):
            return  # A retried local intent retains its first authoritative timestamp/receipt.
    ts = time.time() if deleted_at is None else float(deleted_at)
    if not math.isfinite(ts) or ts < 0:
        raise ValueError("invalid delete time")
    source = clean(source_device, 160) or con.execute("SELECT uid FROM harness_identity WHERE id=1").fetchone()[0]
    changed = con.execute("""INSERT INTO memory_tombstones
        (target_type,target_key,reason,superseded_by,created_at,kind,key,deleted_at,source_device)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(target_type,target_key) DO UPDATE SET reason=excluded.reason,
        superseded_by=excluded.superseded_by,deleted_at=excluded.deleted_at,source_device=excluded.source_device
        WHERE excluded.deleted_at>deleted_at""", (typ,key,reason,superseded_by,ts,kind,key,ts,source)).rowcount
    if enqueue and changed and kind in TABLES:
        con.execute("""INSERT INTO harness_pending_delete VALUES(?,?,?,?) ON CONFLICT(kind,key)
                    DO UPDATE SET deleted_at=excluded.deleted_at,source_device=excluded.source_device""",
                    (kind,key,ts,source))


def mark_restored(con, kind, key, now):
    con.execute("""INSERT INTO harness_restorations VALUES(?,?,?) ON CONFLICT(kind,key)
                   DO UPDATE SET restored_at=max(restored_at,excluded.restored_at)""", (kind,key,now))
    con.execute("DELETE FROM harness_pending_delete WHERE kind=? AND key=?",(kind,key))


def _revision(con, kind, key, now):
    tbl, pk = TABLES[kind]
    if kind == "rule":
        return
    proc = kind == "procedure"
    row = con.execute(f"SELECT * FROM {tbl} WHERE {pk}=?", (key,)).fetchone()
    obj = procedures._proc_from_row(row) if proc else world._card(row)
    hist = "memory_procedure_history" if proc else "world_entity_history"
    con.execute(f"INSERT INTO {hist}(key,version,changed_at,snapshot) VALUES(?,?,?,?)",
                (key,row["version"],now,_json(obj)))


def _patch(con, db, kind, key, fields, reason, *, at=None, project=True):
    tbl, pk = TABLES[kind]
    row = con.execute(f"SELECT * FROM {tbl} WHERE {pk}=?", (key,)).fetchone()
    if row is None:
        raise KeyError(key)
    denied, terms = denies(con)
    if (("world_entity" if kind == "entity" else kind),norm(key)) in denied:
        raise ValueError("revoked record")
    if not isinstance(fields, dict) or not set(fields).issubset(FIELDS[kind]):
        raise ValueError("unknown or protected patch field")
    updates, diff = {}, {}
    for name, value in fields.items():
        if value is None or value == [] or (isinstance(value, str) and not value.strip()):
            continue
        spec = FIELDS[kind][name]
        if spec == "object":
            from .dlp import redact_value
            if not isinstance(value,dict) or len(_json(value))>8000:
                raise ValueError("bounded metadata object required")
            col = "meta_json"
            before = json.loads(row[col])
            after = before | redact_value(value)
            stored = _json(after)
        elif isinstance(spec, tuple):
            values = procedures._clean_list(value, *spec)
            col, before, after = name + "_json", json.loads(row[name + "_json"]), values
            stored = _json(values)
        else:
            if name == "locked":
                if not isinstance(value,bool):
                    raise ValueError("locked must be boolean")
                stored = int(value)
            else:
                stored = clean(value, spec)
            col, before, after = name, row[name], stored
        if after == before:
            continue
        updates[col] = stored
        diff[name] = {"old": before, "new": after}
    if not diff:
        return {"ok": True, "changed": False, "diff": {}}
    merged = dict(row) | updates
    _guard_scope(merged["scope"], merged["scope_value"])
    if merged["scope"] == "agent" and kind != "rule":
        raise ValueError("invalid scope")
    valid = ("active","archived","muted","disabled","candidate","stale") if kind == "rule" else ("active","archived")
    if merged["status"] not in valid:
        raise ValueError("invalid status")
    if kind == "rule" and (merged["severity"] not in {"info","warn","critical"} or
                           merged["category"] not in {"rule","sop","reflection","redline"}):
        raise ValueError("invalid rule metadata")
    if blocked(" ".join(str(v) for v in updates.values()), terms):
        raise ValueError("patch references revoked content")
    now = time.time() if at is None else at
    updates["updated_at"] = now
    if "status" in updates:
        updates["archived_at"] = now if updates["status"] == "archived" else 0
    if kind != "rule":
        updates["version"] = row["version"] + 1
    con.execute(f"UPDATE {tbl} SET " + ",".join(f"{col}=?" for col in updates) + f" WHERE {pk}=?",
                (*updates.values(),key))
    con.execute("INSERT INTO harness_patch_history(kind,key,changed_at,reason,diff_json) VALUES(?,?,?,?,?)",
                (kind,key,now,clean(reason,500),_json(diff)))
    _revision(con,kind,key,now)
    if project and kind != "rule":
        (procedures if kind == "procedure" else world)._project(con,db)
    return {"ok":True,"changed":True,"diff":diff}


def patch_memory_record(db, kind: str, key: str, patch_fields: dict, reason: str = "") -> dict:
    if kind not in TABLES:
        raise ValueError("unknown record kind")
    with connection(db, write=True) as con:
        return _patch(con, db, kind, key, patch_fields, reason)


def _anchor_ok(value, root):
    if value.startswith("tcp://"):
        try:
            parts = urlsplit(value)
            host = parts.hostname or ""
            if host == "localhost":
                host = "127.0.0.1"
            addr = ipaddress.ip_address(host)
            if (not addr.is_loopback or parts.port in (None, 8765) or parts.username is not None or
                    parts.password is not None or parts.query or parts.fragment or parts.path):
                return False, "anchor outside approved loopback scope"
            with socket.create_connection((str(addr), parts.port), timeout=.2):
                return True, ""
        except (OSError,ValueError):
            return False, "loopback endpoint unavailable"
    try:
        candidate = Path(value)
        if candidate.anchor and not candidate.is_absolute():
            return False, "invalid path"
        if str(value).startswith(("\\\\","//")):
            return False, "network path not inspected"
        path = (root / candidate).resolve()
        if not path.is_relative_to(root):
            return False, "anchor outside configured root"
        return (True, "") if path.is_file() or path.is_dir() else (False, "path not found")
    except (OSError,ValueError,RuntimeError):
        return False, "anchor unavailable"


def run_anchor_health_check(db, base_dir: str | None = None) -> dict:
    root = Path(base_dir or db.db_path.parent).resolve()
    if not root.is_dir():
        raise ValueError("anchor base is not a directory")
    checked, stale, recovered = 0, [], []
    # Network/filesystem I/O outside SQLite write locks. Re-check identity when applying.
    with connection(db) as con:
        anchors = [(kind, dict(r)) for kind,(tbl,pk) in TABLES.items() for r in con.execute(
            f"SELECT {pk} AS k,code_anchor,stale_reason FROM {tbl} WHERE code_anchor<>'' AND status='active'")]
    for kind, row in anchors:
        checked += 1
        ok, reason = _anchor_ok(row["code_anchor"],root)
        tbl,pk = TABLES[kind]
        with connection(db,write=True) as con:
            changed = con.execute(f"""UPDATE {tbl} SET stale_reason=? WHERE {pk}=? AND code_anchor=?
                                  AND status='active' AND stale_reason<>?""",
                                  (reason,row["k"],row["code_anchor"],reason)).rowcount
        if not ok:
            stale.append({"kind":kind,"key":row["k"],"reason":reason})
        elif changed:
            recovered.append(row["k"])
    return {"ok":True,"checked":checked,"stale":stale,"recovered":recovered}


def run_ttl_decay(db, days: int = 30, now: float | None = None) -> dict:
    now = time.time() if now is None else float(now)
    if type(days) is not int or days < 1 or not math.isfinite(now):
        raise ValueError("invalid TTL window")
    cutoff = now - days * 86400
    items = []
    with connection(db,write=True) as con:
        for kind,(tbl,pk) in TABLES.items():
            rows = con.execute(f"""SELECT {pk} FROM {tbl} WHERE status='active' AND locked=0
                AND last_hit_at<? AND updated_at<? ORDER BY {pk}""", (cutoff,cutoff)).fetchall()
            for (key,) in rows:
                tomb_type = "world_entity" if kind=="entity" else kind
                if con.execute("SELECT 1 FROM memory_tombstones WHERE target_type=? AND target_key=?",(tomb_type,key)).fetchone():
                    continue
                _patch(con, db, kind, key, {"status":"archived"}, "inactivity TTL", at=now,project=False)
                items.append({"kind":kind,"key":key})
            if rows and kind != "rule":
                (procedures if kind == "procedure" else world)._project(con,db)
    return {"ok":True,"archived_count":len(items),"items":items}


# Only governed configuration is portable; access counters, revisions and raw conversations are not.
CONFIG = {
    "entity": ("key","name","kind","summary","aliases_json","meta_json"),
    "procedure": ("key","title","summary","triggers_json","command","steps_json","pitfalls_json","verify","workspace","meta_json"),
    "rule": ("id","title","category","when_trigger","rule_text","severity","source_type","source_key","superseded_by"),
}
for _kind in CONFIG:
    CONFIG[_kind] += ("scope","scope_value","code_anchor","created_under_model","locked","status","stale_reason")


def _payload(db, con):
    from .brief_compiler import compile_brief
    denied, terms = denies(con)
    visible = {"entity": {r["key"] for r in world._active(con)},
               "procedure": {r["key"] for r in procedures._active_procedures(con)}}
    payload = {"format": 1}
    for kind,(tbl,pk) in TABLES.items():
        rows = con.execute(f"SELECT {','.join(CONFIG[kind])} FROM {tbl} WHERE status='active' ORDER BY {pk}")
        payload[GROUP[kind]] = [dict(r) for r in rows if
            (kind == "rule" and ("rule",norm(r[pk])) not in denied and not blocked(_json(dict(r)),terms)) or
            (kind != "rule" and r[pk] in visible[kind])]
    payload["brief"] = compile_brief(db, _con=con)
    return payload


def capture_harness_payload(db) -> dict:
    with connection(db) as con:
        return _payload(db,con)


def export_harness_snapshot(db, out_dir: str | None = None, label: str = "") -> dict:
    label = clean(label,240)
    root = db.db_path.parent.resolve()
    target = (Path(out_dir) if out_dir else root / "snapshots").resolve()
    if not target.is_relative_to(root):
        raise ValueError("export directory outside Cortex export root")
    sid = uuid.uuid4().hex
    folder = target / sid
    with connection(db,write=True) as con:
        data = _payload(db,con)
        summary = {group:len(data[group]) for group in GROUP.values()}
        folder.mkdir(parents=True,exist_ok=False)
        try:
            for group in GROUP.values():
                atomic_text(folder / (group + ".json"), json.dumps(data[group],ensure_ascii=False,
                            indent=2,sort_keys=True) + "\n")
            atomic_text(folder / "brief.md", data["brief"]["compiled_markdown"])
            con.execute("INSERT INTO harness_snapshots VALUES(?,?,?,?,?,?)",
                        (sid,time.time(),label,_json(summary),_json(data),str(folder)))
        except Exception:
            for name in ("rules.json","entities.json","procedures.json","brief.md"):
                (folder / name).unlink(missing_ok=True)
            folder.rmdir()
            raise
    return {"ok":True,"snapshot_id":sid,"export_path":str(folder)}


def list_harness_snapshots(db, limit: int = 20) -> list[dict]:
    with connection(db) as con:
        return [dict(r) for r in con.execute("""SELECT snapshot_id,created_at,label,summary_json,git_export_path
                    FROM harness_snapshots ORDER BY created_at DESC,snapshot_id LIMIT ?""", (min(200,max(0,int(limit))),))]


def _load(con,sid):
    row = con.execute("SELECT payload_json FROM harness_snapshots WHERE snapshot_id=?", (sid,)).fetchone()
    if not row:
        raise KeyError(sid)
    return json.loads(row[0])


def diff_harness_snapshots(db, snap_a, snap_b):
    with connection(db) as con:
        left,right = _load(con,snap_a), _load(con,snap_b)
    changes = {}
    for kind,group in GROUP.items():
        pk = TABLES[kind][1]
        a,b = ({r[pk]:r for r in x[group]} for x in (left,right))
        changes[group] = {"added":sorted(b.keys()-a.keys()), "removed":sorted(a.keys()-b.keys()),
                          "changed":{k:{f:{"old":a[k].get(f),"new":b[k].get(f)} for f in sorted(b[k])
                                        if a[k].get(f) != b[k].get(f)} for k in sorted(a.keys() & b.keys())
                                     if a[k] != b[k]}}
    return {"ok":True,"changes":changes,"brief_changed":left["brief"] != right["brief"]}


def install_config(con, kind, row, stamp):
    """Install a validated Hub or locally stored snapshot, preserving local access and history."""
    tbl,pk = TABLES[kind]
    if not isinstance(row,dict) or set(row) != set(CONFIG[kind]) or not isinstance(row.get(pk),str):
        raise ValueError("incompatible harness record")
    key = row[pk]
    old = con.execute(f"SELECT * FROM {tbl} WHERE {pk}=?", (key,)).fetchone()
    changes = {k:v for k,v in row.items() if not old or old[k] != v}
    if not changes:
        if old["updated_at"] != stamp:
            con.execute(f"UPDATE {tbl} SET updated_at=? WHERE {pk}=?", (stamp,key))
        return
    changes["updated_at"] = stamp
    if kind != "rule":
        hist = "memory_procedure_history" if kind == "procedure" else "world_entity_history"
        changes["version"] = 1 + con.execute(f"SELECT COALESCE(MAX(version),0) FROM {hist} WHERE key=?", (key,)).fetchone()[0]
        if not old:
            changes["last_used_at" if kind == "procedure" else "last_mentioned_at"] = stamp
    elif not old:
        changes["created_at"] = stamp
        changes["valid_from"] = stamp
    changes["archived_at"] = stamp if row["status"] == "archived" else 0
    if old:
        con.execute(f"UPDATE {tbl} SET "+",".join(f"{c}=?" for c in changes)+f" WHERE {pk}=?",(*changes.values(),key))
    else:
        con.execute(f"INSERT INTO {tbl}({','.join(changes)}) VALUES({','.join('?' for _ in changes)})",
                    tuple(changes.values()))
    _revision(con,kind,key,stamp)


def rollback_harness_snapshot(db, snapshot_id: str) -> dict:
    if os.environ.get("ATLAS_CORTEX_HUB_URL"):
        raise ValueError("roll back on the authoritative Hub")
    counts = {}
    now = time.time()
    with connection(db,write=True) as con:
        data = _load(con,snapshot_id)
        # An explicit local Hub rollback is a new authoritative restoration. A stale replica cannot
        # trigger it. Independent fact/privacy revocations remain in force and abort the transaction.
        for kind,(tbl,pk) in TABLES.items():
            for row in data[GROUP[kind]]:
                key = row[pk]
                if con.execute("DELETE FROM memory_tombstones WHERE kind=? AND key=?", (kind,key)).rowcount:
                    mark_restored(con,kind,key,now)
        denied, terms = denies(con)
        for kind,(tbl,pk) in TABLES.items():
            group = GROUP[kind]
            restore = {r[pk]:r for r in data[group]}
            for key,r in restore.items():
                if (("world_entity" if kind=="entity" else kind),norm(key)) in denied or blocked(_json(r),terms):
                    raise ValueError("rollback conflicts with an explicit revocation; restore tombstone first")
            for existing in con.execute(f"SELECT {pk} FROM {tbl} WHERE status='active'").fetchall():
                if existing[0] not in restore:
                    con.execute(f"UPDATE {tbl} SET status='archived', archived_at=?, updated_at=? WHERE {pk}=?",
                                (now,now,existing[0]))
            for row in restore.values():
                install_config(con,kind,row,now)
            counts[group] = len(restore)
        for module in (world,procedures):
            module._project(con,db)
        # Historical artifact is exact; future on-demand briefs may include newer journals/habits.
        atomic_text(db.db_path.parent / "harness_brief.md",data["brief"]["compiled_markdown"])
    return {"ok":True,"restored_snapshot_id":snapshot_id,"counts":counts}
