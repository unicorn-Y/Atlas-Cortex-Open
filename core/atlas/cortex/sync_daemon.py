"""Incremental source polling and durable one-way delivery of sanitized snapshots."""
from __future__ import annotations

import ipaddress
import json
import os
import queue
import socket
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .db import CortexDB, resolve_db_path
from .ingest import run_sync


class HubUnavailable(Exception):
    """Connection or service failure, never an authorization failure."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_hub_slots = threading.BoundedSemaphore(4)


def hub_json(path, payload):
    # urllib's timeout covers idle socket time, not a slowly streaming peer.
    # Bound caller latency and the number of in-flight reads/writes in either case.
    if not _hub_slots.acquire(blocking=False):
        raise HubUnavailable("hub transport busy")
    done = queue.Queue(maxsize=1)
    def send_once():
        try:
            done.put((True,_hub_request(path,payload)))
        except Exception as exc:
            done.put((False,exc))
        finally:
            _hub_slots.release()
    threading.Thread(target=send_once,daemon=True,name="cortex-hub-request").start()
    try:
        ok, value = done.get(timeout=2.5)
    except queue.Empty:
        raise HubUnavailable("hub deadline reached") from None
    if not ok:
        raise value
    return value


def _hub_request(path, payload):
    url = os.environ["ATLAS_CORTEX_HUB_URL"].rstrip("/")
    parsed = urlsplit(url)
    token = os.environ.get("ATLAS_CORTEX_HUB_TOKEN", "")
    host = parsed.hostname or ""
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.lower() == "localhost"
    if (not host or parsed.scheme not in {"http","https"} or parsed.username is not None or
        parsed.password is not None or parsed.query or parsed.fragment or
        (not local and (parsed.scheme != "https" or not token))):
        raise ValueError("hub requires credential-free URL and HTTPS with bearer authentication outside loopback")
    headers = {"Content-Type": "application/json", "Accept":"application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if api_token := os.environ.get("ATLAS_CORTEX_HUB_API_TOKEN"):
        headers["X-Atlas-Api-Token"] = api_token
    req = Request(url + path, data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers)
    # Do not send transcripts or credentials through ambient HTTP proxies.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req,timeout=2.5) as resp:
            raw = resp.read(16*1024*1024+1)
            if len(raw)>16*1024*1024:
                raise ValueError("hub reply exceeds limit")
            return json.loads(raw)
    except HTTPError as exc:
        if exc.code in (502,503,504):
            raise HubUnavailable("hub temporarily unavailable") from None
        raise ValueError(f"hub rejected request (HTTP {exc.code})") from None
    except (URLError, ConnectionError, socket.timeout) as exc:
        raise HubUnavailable("hub connection unavailable") from None


def _snapshot(db, sid):
    # One short read transaction guarantees a consistent revision, including sessions >2000 events.
    with db.conn:
        db.conn.execute("BEGIN")
        row = db.conn.execute("SELECT revision FROM cortex_outbox WHERE session_id=?", (sid,)).fetchone()
        if not row:
            return None, None
        obj = db.get_session_detail(sid, event_limit=2000)
        if not obj:
            return None, None
        events = obj["events"]
        while len(events)<obj["event_count"]:
            page = db.get_session_detail(sid, event_limit=2000, offset=len(events))["events"]
            if not page:
                raise ValueError("incomplete local snapshot")
            events.extend(page)
        return row[0], obj


def flush_outbox(db, stop=None, max_items=24):
    if not os.environ.get("ATLAS_CORTEX_HUB_URL"):
        return
    error, success = "", 0.
    with db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS cortex_retry(
            sid TEXT PRIMARY KEY, rev TEXT, attempts INTEGER, due REAL, reason TEXT)""")
        db.conn.execute("""DELETE FROM cortex_retry WHERE NOT EXISTS
            (SELECT 1 FROM cortex_outbox WHERE session_id=sid AND revision=rev)""")
    rows = db.conn.execute("""SELECT o.session_id,o.revision FROM cortex_outbox o
        LEFT JOIN cortex_retry r ON r.sid=o.session_id AND r.rev=o.revision
        WHERE r.due IS NULL OR r.due<=? ORDER BY
        row_number() OVER (PARTITION BY (r.sid IS NULL) ORDER BY r.due,o.rowid),
        (r.sid IS NOT NULL) LIMIT ?""",(time.time(),max_items)).fetchall()
    for row in rows:
        if stop is not None and stop.is_set():
            break
        try:
            revision = row[1]
            revision, item = _snapshot(db,row[0])
            if item is None:
                continue
            result = hub_json("/api/cortex/ingest/sessions", {"sessions":[item]})
            if not isinstance(result,dict) or result.get("ok") is not True or (
                result.get("sessions_ingested",0) + result.get("sessions_skipped",0) != 1):
                raise ValueError("hub did not acknowledge snapshot")
            receipts = result.get("receipts")
            if not isinstance(receipts,list) or len(receipts) != 1 or not isinstance(receipts[0],dict):
                raise ValueError("missing v2 snapshot receipt")
            receipt = receipts[0]
            if (receipt.get("session_id") != item["session_id"] or receipt.get("device_id") != item["device_id"] or
                    not isinstance(receipt.get("updated_at"), (float,int)) or not isinstance(receipt.get("event_count"),int)
                    or not receipt["updated_at"] >= item["updated_at"] or receipt["event_count"] < len(item["events"])):
                raise ValueError("hub snapshot identity or watermark mismatch")
            with db.conn:
                db.conn.execute("DELETE FROM cortex_outbox WHERE session_id=? AND revision=?", (row[0],revision))
            success = time.time()
        except (OSError,ValueError,HubUnavailable,TypeError) as exc:
            if isinstance(exc,(HubUnavailable,OSError)):
                error = "snapshot not acknowledged: transport"
                break
            reason = "rejected" if "hub rejected" in str(exc) else "receipt or snapshot mismatch"
            error = "snapshot not acknowledged: " + reason
            with db.conn:
                db.conn.execute("""INSERT INTO cortex_retry VALUES(?,?,1,?,?)
                    ON CONFLICT(sid) DO UPDATE SET rev=excluded.rev,
                    attempts=CASE WHEN rev=excluded.rev THEN attempts+1 ELSE 1 END,
                    due=CASE WHEN rev=excluded.rev THEN ?+min(3600,15 << min(attempts,8))
                        ELSE excluded.due END,reason=excluded.reason""",
                    (row[0],revision,time.time()+15,reason,time.time()))
    now = time.time()
    pending = db.conn.execute("SELECT count(*) FROM cortex_outbox").fetchone()[0]
    if not error and pending:
        retry = db.conn.execute("""SELECT reason FROM cortex_retry JOIN cortex_outbox
            ON sid=session_id AND rev=revision LIMIT 1""").fetchone()
        if retry:
            error = "snapshot not acknowledged: " + retry[0]
    with db.conn:
        db.conn.execute("""INSERT INTO sync_health(source_agent,hub_last_push_at,hub_last_error,hub_error_since,pending_push_count)
            VALUES('hub',?,?,?,?) ON CONFLICT(source_agent) DO UPDATE SET
            hub_last_push_at=CASE WHEN excluded.hub_last_push_at>0 THEN excluded.hub_last_push_at ELSE hub_last_push_at END,
            hub_error_since=CASE WHEN excluded.hub_last_error='' THEN 0 WHEN hub_error_since>0 AND excluded.hub_last_push_at=0
                THEN hub_error_since ELSE excluded.hub_error_since END,
            hub_last_error=excluded.hub_last_error,pending_push_count=excluded.pending_push_count""",
            (success,error,now if error else 0,pending))


_scan_lock = threading.Lock()
_active = {}


def _scan(db, min_interval_sec=5., max_sessions=120):
    # A single SQLite clock covers separate stdio, REST and daemon processes.
    now = time.time()
    with db.conn:
        changed = db.conn.execute("""INSERT INTO cortex_scan_clock VALUES(1,?) ON CONFLICT(singleton)
            DO UPDATE SET started=excluded.started WHERE started<=? OR started>?""",
            (now, now-min_interval_sec, now)).rowcount
    if changed:
        return run_sync(db,max_per_agent=max_sessions)
    return {"debounced":True}


def ensure_fresh_sync(db, min_interval_sec=5.0, budget_ms=800):
    """The waiting reader never shares a connection with a slow file parser."""
    path = str(Path(db.db_path).resolve())
    with _scan_lock:
        thread = _active.get(path)
        if thread is None:
            def worker():
                try:
                    with closing(CortexDB(path)) as conn:
                        _scan(conn,min_interval_sec,max_sessions=8)
                except Exception:
                    # The prior snapshot is still safe to read even during a migration/lock.
                    pass
                finally:
                    with _scan_lock:
                        _active.pop(path,None)
            thread = threading.Thread(target=worker,daemon=True,name="cortex-fresh")
            _active[path] = thread
            thread.start()
    thread.join(max(0,budget_ms)/1000)
    return {"completed":not thread.is_alive()}


def run_nightly(db, local_time=None):
    """Offline only; the hub/standalone host runs each local night, never the spoke."""
    from datetime import datetime
    clock = local_time or datetime.now().astimezone()
    if os.getenv("ATLAS_CORTEX_HUB_URL") or clock.hour >= 6:
        return False
    now = time.time()
    day = clock.date().isoformat()
    with db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS cortex_nightly(day TEXT PRIMARY KEY,
            attempted REAL NOT NULL, complete INTEGER NOT NULL DEFAULT 0)""")
        changed = db.conn.execute("""INSERT INTO cortex_nightly(day,attempted) VALUES(?,?)
            ON CONFLICT(day) DO UPDATE SET attempted=excluded.attempted
            WHERE complete=0 AND attempted<?""",(day,now,now-3600)).rowcount
    if not changed:
        return False
    from .dream_engine import generate_dream
    from .experience import refresh_index
    from .living_profile import synthesize_living_profile
    from .reflection import refresh_reflections
    from .memory_hygiene import run_ttl_decay
    run_ttl_decay(db)
    refresh_index(db)
    refresh_reflections(db)
    generate_dream(db)
    synthesize_living_profile(db)
    try:
        from .habits_sync import sync_existing_managed_briefs
        sync_existing_managed_briefs(db)
    except Exception:
        pass
    if os.getenv("ATLAS_CORTEX_AUTO_BACKUP") == "1":
        try:
            from .cold_backup import create_cold_backup
            create_cold_backup(db.db_path)
        except Exception:
            pass
    with db.conn:
        db.conn.execute("UPDATE cortex_nightly SET complete=1 WHERE day=?",(day,))
    return True


class CortexSyncDaemon:
    def __init__(self,db_path=None,interval_sec=60.0):
        self.db_path = db_path or resolve_db_path()
        self.interval = max(1.,float(interval_sec))
        self._stop = threading.Event()
        self.thread = None

    def run_once(self):
        with closing(CortexDB(self.db_path)) as db:
            result = _scan(db,min_interval_sec=0.)
            flush_outbox(db,self._stop)
            return {"sync":result,"health":db.get_sync_health(),"harness":sync_harness_delta(db)}

    def run(self):
        while not self._stop.is_set():
            try:
                with closing(CortexDB(self.db_path)) as db:
                    _scan(db)
                    flush_outbox(db,self._stop)
                    sync_harness_delta(db)
                    try:
                        from .reflection import refresh_reflections
                        refresh_reflections(db, limit_sessions=20)
                    except Exception:
                        pass
                    if not os.getenv("ATLAS_CORTEX_HUB_URL"):
                        try:
                            from .watchdog import scan_active_sessions
                            scan_active_sessions(db, max_sessions=2)
                        except Exception:
                            pass
                    run_nightly(db)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("Cortex sync cycle failed: %s",type(exc).__name__)
            if self._stop.wait(self.interval):
                break

    def start(self):
        if not self.thread or not self.thread.is_alive():
            self._stop.clear()
            self.thread = threading.Thread(target=self.run,daemon=True,name="cortex-sync")
            self.thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self.thread:
            self.thread.join(timeout=3.0)


def offline_cache_metadata(db):
    """Identify the last acknowledged Hub revision, or explicitly label a local-only cache."""
    with db.conn:
        row = db.conn.execute("SELECT epoch,cursor FROM harness_spoke_state WHERE id=1").fetchone()
        if row:
            revision = f"{row[0]}:{row[1]}"
        else:
            row = db.conn.execute("SELECT snapshot_id FROM harness_snapshots ORDER BY created_at DESC LIMIT 1").fetchone()
            if row:
                revision = row[0]
            else:
                uid = db.conn.execute("SELECT uid FROM harness_identity WHERE id=1").fetchone()[0]
                seq = db.conn.execute("SELECT COALESCE(MAX(seq),0) FROM harness_changes").fetchone()[0]
                revision = f"local:{uid}:{seq}"
    return {"degraded":True,"cache_snapshot_id":revision,"stale_warning":"Hub unavailable; cached state may be stale"}


def _configuration_state(con, kind, key):
    from .memory_hygiene import CONFIG, TABLES
    tomb = con.execute("""SELECT deleted_at,source_device FROM memory_tombstones WHERE kind=? AND key=?""",
                       (kind,key)).fetchone()
    if tomb:
        return {"kind":kind,"key":key,"deleted_at":tomb[0],"source_device":tomb[1]}
    tbl,pk = TABLES[kind]
    row = con.execute(f"SELECT * FROM {tbl} WHERE {pk}=?", (key,)).fetchone()
    if not row:
        return {"kind":kind,"key":key,"absent":True}
    return {"kind":kind,"key":key,"updated_at":row["updated_at"],"record":{c:row[c] for c in CONFIG[kind]}}


def exchange_harness_delta(db, body):
    """Called only behind the ingest endpoint's existing Hub authentication.
    The spoke may propose a deletion, never a rule/body update. Hub serializes decisions.
    """
    import math
    from .dlp import redact_value
    from .memory_hygiene import TABLES, record_tombstone
    from .world_state import connection
    if os.environ.get("ATLAS_CORTEX_HUB_URL"):
        raise ValueError("spoke cannot arbitrate")
    if not isinstance(body,dict) or set(body) - {"epoch","cursor","deletes","verify"}:
        raise ValueError("invalid harness delta")
    cursor,epoch,deletes = body.get("cursor",0),body.get("epoch",""),body.get("deletes",[])
    if type(cursor) is not int or cursor < 0 or not isinstance(epoch,str) or not isinstance(deletes,list) or len(deletes)>64:
        raise ValueError("invalid cursor or deletion batch")
    verify = body.get("verify",[])
    if not isinstance(verify,list) or len(verify)>128 or any(
            not isinstance(v,dict) or set(v)!={"kind","key"} or v["kind"] not in TABLES
            or not isinstance(v["key"],str) or not 0<len(v["key"])<=2048 for v in verify):
        raise ValueError("invalid verification keys")
    with connection(db,write=True) as con:
        uid = con.execute("SELECT uid FROM harness_identity WHERE id=1").fetchone()[0]
        if (epoch != uid and (epoch or cursor)) or cursor>con.execute("SELECT coalesce(max(seq),0) FROM harness_changes").fetchone()[0]:
            raise ValueError("Hub identity or revision changed; explicit re-pair required")
        receipts = []
        for d in deletes:
            if (not isinstance(d,dict) or set(d)!={"kind","key","source_device","deleted_at"} or
                    d["kind"] not in TABLES or not isinstance(d["key"],str) or not 0<len(d["key"])<=2048 or
                    not isinstance(d["source_device"],str) or not 0<len(d["source_device"])<=160 or
                    type(d["deleted_at"]) not in (int,float) or not math.isfinite(d["deleted_at"]) or
                    d["deleted_at"] <= 0 or d["deleted_at"] > time.time()+60):
                raise ValueError("invalid deletion intent")
            kind,key,ts = d["kind"],d["key"],d["deleted_at"]
            state = _configuration_state(con,kind,key)
            restored = con.execute("SELECT restored_at FROM harness_restorations WHERE kind=? AND key=?",(kind,key)).fetchone()
            if ts >= max(state.get("updated_at",0),state.get("deleted_at",0)) and (not restored or ts>restored[0]):
                record_tombstone(con,kind,key,ts,d["source_device"],enqueue=False)
                if kind == "rule":
                    con.execute("DELETE FROM watchdog_rules WHERE id=?", (key,))
            receipts.append({"intent":d,"state":_configuration_state(con,kind,key)})
        rows = con.execute("SELECT seq,kind,key FROM harness_changes WHERE seq>? ORDER BY seq LIMIT 128", (cursor,)).fetchall()
        end = rows[-1][0] if rows else cursor
        changes = [_configuration_state(con,kind,key) for kind,key in dict.fromkeys((r[1],r[2]) for r in rows)]
        return redact_value({"ok":True,"epoch":uid,"from_cursor":cursor,"cursor":end,
                             "changes":changes,"receipts":receipts,
                             "verified":[_configuration_state(con,v["kind"],v["key"]) for v in verify],
                             "more":bool(con.execute(
                                "SELECT 1 FROM harness_changes WHERE seq>? LIMIT 1",(end,)).fetchone())})


def sync_harness_delta(db, *, transport=None):
    """Apply exactly one ordered page and acknowledge accepted local intents atomically."""
    from .memory_hygiene import TABLES, install_config, record_tombstone
    from .world_state import connection
    if transport is None and not os.environ.get("ATLAS_CORTEX_HUB_URL"):
        return {"ok":True,"role":"hub","degraded":False}
    with connection(db) as con:
        pair = con.execute("SELECT epoch,cursor FROM harness_spoke_state WHERE id=1").fetchone()
        epoch,cursor = tuple(pair) if pair else ("",0)
        pending = [dict(r) for r in con.execute("SELECT * FROM harness_pending_delete ORDER BY kind,key LIMIT 64")]
        verify = [dict(r) for r in con.execute("SELECT * FROM harness_verify_dirty ORDER BY kind,key LIMIT 128")]
    try:
        reply = (transport or hub_json)("/api/cortex/sync/harness",{"epoch":epoch,"cursor":cursor,"deletes":pending,"verify":verify})
    except HubUnavailable:
        return {"ok":False,**offline_cache_metadata(db)}
    if (not isinstance(reply,dict) or reply.get("ok") is not True or not isinstance(reply.get("epoch"),str)
            or not reply["epoch"] or (epoch and reply["epoch"]!=epoch) or reply.get("from_cursor")!=cursor
            or type(reply.get("cursor")) is not int or reply["cursor"]<cursor
            or not isinstance(reply.get("changes"),list) or len(reply["changes"])>128
            or not isinstance(reply.get("receipts"),list) or len(reply["receipts"])!=len(pending)
            or not isinstance(reply.get("verified"),list) or len(reply["verified"])!=len(verify)):
        raise ValueError("invalid Hub delta receipt")
    with connection(db,write=True) as con:
        current = con.execute("SELECT epoch,cursor FROM harness_spoke_state WHERE id=1").fetchone()
        if (tuple(current) if current else ("",0)) != (epoch,cursor):
            return {"ok":True,"advanced_elsewhere":True,"degraded":False}
        states = list(reply["changes"])
        for v,st in zip(verify,reply["verified"]):
            if not isinstance(st,dict) or (st.get("kind"),st.get("key"))!=(v["kind"],v["key"]):
                raise ValueError("verification key mismatch")
            states.append(st)
        for sent,ack in zip(pending,reply["receipts"]):
            if not isinstance(ack,dict) or ack.get("intent") != sent or not isinstance(ack.get("state"),dict):
                raise ValueError("invalid deletion receipt")
            state = ack["state"]
            if (state.get("kind"),state.get("key")) != (sent["kind"],sent["key"]):
                raise ValueError("mismatched deletion receipt")
            con.execute("DELETE FROM harness_pending_delete WHERE kind=? AND key=? AND deleted_at=? AND source_device=?",
                        (sent["kind"],sent["key"],sent["deleted_at"],sent["source_device"]))
            states.append(state)
        for st in states:
            if not isinstance(st,dict) or st.get("kind") not in TABLES or not isinstance(st.get("key"),str):
                raise ValueError("invalid Hub record")
            kind,key = st["kind"],st["key"]
            if con.execute("SELECT 1 FROM harness_pending_delete WHERE kind=? AND key=?", (kind,key)).fetchone():
                continue  # Keep a newer unacknowledged local deletion masked until the next page.
            tbl,pk = TABLES[kind]
            if "deleted_at" in st:
                record_tombstone(con,kind,key,st["deleted_at"],st["source_device"],enqueue=False)
                if kind=="rule":
                    con.execute("DELETE FROM watchdog_rules WHERE id=?", (key,))
                con.execute("DELETE FROM harness_verify_dirty WHERE kind=? AND key=?", (kind,key))
                continue
            con.execute("DELETE FROM memory_tombstones WHERE kind=? AND key=?",(kind,key))
            if st.get("absent") is True:
                con.execute(f"UPDATE {tbl} SET status='archived' WHERE {pk}=?", (key,))
            elif isinstance(st.get("record"),dict) and st["record"].get(pk) == key:
                install_config(con,kind,st["record"],float(st["updated_at"]))
            else:
                raise ValueError("incomplete Hub record")
            con.execute("DELETE FROM harness_verify_dirty WHERE kind=? AND key=?", (kind,key))
        con.execute("INSERT INTO harness_spoke_state VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET epoch=excluded.epoch,cursor=excluded.cursor",
                    (reply["epoch"],reply["cursor"]))
    if states:
        db._refresh_projections()
    return {"ok":True,"degraded":False,"cache_snapshot_id":f"{reply['epoch']}:{reply['cursor']}",
            "more":bool(reply.get("more"))}


if __name__ == "__main__":
    try:
        CortexSyncDaemon().run()
    except KeyboardInterrupt:
        pass
