"""Governance regression suite. All stores, anchors, interfaces and transports are synthetic."""
import json
import socket
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from atlas.cortex import brief_compiler as brief, memory_hygiene as h, procedures as sop
from atlas.cortex import sync_daemon as sync, world_state as world
from atlas.cortex.db import CortexDB, SCHEMA_SQL

pytestmark = pytest.mark.unit


@pytest.fixture
def db(tmp_path,monkeypatch):
    monkeypatch.delenv("ATLAS_CORTEX_HUB_URL",raising=False)
    monkeypatch.delenv("ATLAS_CORTEX_SQLITE_VEC",raising=False)
    with closing(CortexDB(tmp_path / "store" / "fixture.sqlite")) as database:
        yield database


def proc(db,key="plan",**kwargs):
    return sop.upsert_procedure(db, {"key":key,"title":key.upper(),"summary":"fixture instructions",
                                     "command":"do-check","steps":["prepare","inspect"], **kwargs})


def entity(db,key="node",**kwargs):
    return world.upsert_world_entity(db,{"key":key,"name":key.upper(),"summary":"fixture entity",**kwargs})


def rule(db,key="rail",**kw):
    row = dict(id=key,title=key,rule_text="fixture route",updated_at=time.time(),**kw)
    with db.conn:
        db.conn.execute("INSERT INTO watchdog_rules("+",".join(row)+") VALUES("+",".join("?" for _ in row)+")",
                        tuple(row.values()))


def test_legacy_migration_idempotent_backfill(tmp_path):
    dbpath = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(dbpath)) as conn:
        conn.executescript(SCHEMA_SQL + sop.SCHEMA)
        conn.execute("""INSERT INTO memory_procedures(key,title,summary,workspace,last_used_at)
                    VALUES('old','Old','unchanged','scope-a',123)""")
        conn.execute("""INSERT INTO memory_tombstones(target_type,target_key,created_at)
                    VALUES('world_entity','gone',42)""")
        conn.commit()
    for _ in range(2):
        with closing(CortexDB(dbpath)) as db:
            row = db.conn.execute("SELECT * FROM memory_procedures").fetchone()
            assert (row["scope"],row["scope_value"],row["updated_at"],row["summary"]) == ("workspace","scope-a",123,"unchanged")
            t, = db.list_tombstones()
            assert (t["kind"],t["key"],t["deleted_at"]) == ("entity","gone",42)
            assert t["source_device"]
            assert db.conn.execute("SELECT count(*) FROM harness_changes").fetchone()[0] == 2


def test_patch_incremental_noop_and_raw_immutable(db):
    proc(db,created_under_model="model-a")
    before = [tuple(r) for r in db.conn.execute("SELECT * FROM events")]
    result = h.patch_memory_record(db,"procedure","plan",{"summary":"step updated","command":"","steps":[]}, "test")
    assert result["diff"] == {"summary":{"old":"fixture instructions","new":"step updated"}}
    old = sop.procedure_history(db,"plan")
    assert len(old)==2 and old[0]["steps"]==["prepare","inspect"] and old[0]["command"]=="do-check"
    assert old[0]["created_under_model"] == "model-a" and old[1]["summary"]=="fixture instructions"
    assert h.patch_memory_record(db,"procedure","plan",{"summary":"step updated","title":None})["changed"] is False
    assert sop.upsert_procedure(db,{"key":"plan","summary":"step updated"})["version"]==2
    assert len(sop.procedure_history(db,"plan"))==2
    assert db.conn.execute("SELECT count(*) FROM harness_patch_history").fetchone()[0]==1
    assert [tuple(r) for r in db.conn.execute("SELECT * FROM events")] == before
    rule(db)
    h.patch_memory_record(db,"rule","rail",{"scope":"tool","scope_value":"reader"})
    assert db.conn.execute("SELECT scope_value FROM watchdog_rules").fetchone()[0]=="reader"
    entity(db)
    assert h.patch_memory_record(db,"entity","node",{"aliases":["alpha"]})["changed"]
    with pytest.raises(ValueError):
        h.patch_memory_record(db,"entity","node",{"version":4})


def test_anchor_missing_recovery_and_local_ephemeral_endpoint(db,tmp_path):
    folder = tmp_path / "anchors"
    folder.mkdir()
    entity(db,code_anchor="manual.md")
    proc(db,code_anchor=".")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        sock.listen()
        port = sock.getsockname()[1]
        rule(db,code_anchor=f"tcp://127.0.0.1:{port}")
        a = h.run_anchor_health_check(db,str(folder))
        assert a["checked"] == 3 and [i["key"] for i in a["stale"]] == ["node"]
        (folder/"manual.md").write_text("fixture",encoding="utf8")
        b = h.run_anchor_health_check(db,str(folder))
        assert b["recovered"] == ["node"] and b["stale"] == []
    assert [i["key"] for i in h.run_anchor_health_check(db,str(folder))["stale"]] == ["rail"]


def test_ttl_preserves_locked_and_recently_hit_or_updated(db):
    now = 100*86400.
    for key in ("cold","warm","edited","pinned"):
        proc(db,key,locked=key=="pinned")
    entity(db)
    rule(db)
    with db.conn:
        for tbl,_ in h.TABLES.values():
            db.conn.execute(f"UPDATE {tbl} SET updated_at=1,last_hit_at=0")
        db.conn.execute("UPDATE memory_procedures SET last_hit_at=? WHERE key='warm'",(now,))
        db.conn.execute("UPDATE memory_procedures SET updated_at=? WHERE key='edited'",(now,))
    result = h.run_ttl_decay(db,now=now)
    assert {r["key"] for r in result["items"]}=={"cold","rail","node"} and result["archived_count"]==3
    assert h.run_ttl_decay(db,now=now)["archived_count"]==0
    assert db.conn.execute("SELECT archived_at FROM memory_procedures WHERE key='cold'").fetchone()[0]==now
    assert sop.procedure_history(db,"cold")[0]["status"]=="archived"
    assert [r["key"] for r in sop.list_procedures(db)] and not world.list_world_entities(db)
    assert "cold:" not in brief.compile_brief(db)["compiled_markdown"]


def test_brief_budget_scope_stale_prune(db):
    for i in range(12):
        rule(db,"global"+str(i))
    proc(db,"workspace-route",scope="workspace",scope_value="project-a")
    proc(db,"tool-route",scope="tool",scope_value="reader")
    entity(db,"foreign",scope="workspace",scope_value="project-b")
    entity(db,"old",code_anchor="absent")
    h.run_anchor_health_check(db)
    res = brief.compile_brief(db,workspace="project-a",active_tools=["reader"])
    assert len(res["compiled_markdown"].encode())==res["est_tokens"]<=1200
    assert res["budget_audit"] == {"global_count":8,"global_limit":8,"needs_prune":True,
                                  "excluded_stale_or_archived":1,"advice":"PRUNE >= ADD"}
    assert all(v in res["compiled_markdown"] for v in ("tool-route","workspace-route"))
    assert "FOREIGN" not in res["compiled_markdown"] and "OLD" not in res["compiled_markdown"]
    other = brief.compile_brief(db,workspace="project-b")["compiled_markdown"]
    assert "workspace-route" not in other and "tool-route" not in other and "FOREIGN" in other


def test_snapshot_deterministic_diff_rollback(db):
    proc(db)
    entity(db)
    rule(db)
    a = h.export_harness_snapshot(db,label="before")
    aa = h.export_harness_snapshot(db,label="same")
    for f in ("brief.md","rules.json","entities.json","procedures.json"):
        assert (Path(a["export_path"])/f).read_bytes()==(Path(aa["export_path"])/f).read_bytes()
    h.patch_memory_record(db,"procedure","plan",{"summary":"edited"})
    entity(db,"new")
    b = h.export_harness_snapshot(db,label="after")
    diff = h.diff_harness_snapshots(db,a["snapshot_id"],b["snapshot_id"])
    assert diff["changes"]["entities"]["added"]==["new"]
    assert diff["changes"]["procedures"]["changed"]["plan"]["summary"]["new"]=="edited"
    assert h.list_harness_snapshots(db,1)[0]["label"]=="after"
    assert h.rollback_harness_snapshot(db,a["snapshot_id"])["counts"]=={"entities":1,"rules":1,"procedures":1}
    assert sop.list_procedures(db)[0]["summary"] == "fixture instructions"
    assert [r["key"] for r in world.list_world_entities(db)]==["node"]
    assert len(sop.procedure_history(db,"plan"))==3
    sop.revoke_procedure(db,"plan")
    assert h.rollback_harness_snapshot(db,a["snapshot_id"])["ok"]
    assert (db.db_path.parent/"harness_brief.md").read_bytes() == (Path(a["export_path"])/"brief.md").read_bytes()
    db.add_tombstone("fact","fixture entity")
    with pytest.raises(ValueError,match="revocation"):
        h.rollback_harness_snapshot(db,a["snapshot_id"])


def test_hub_clocks_durable_tombstone_offline_and_replay(db,tmp_path):
    proc(db)
    entity(db)
    rule(db)
    transport = lambda _path, body: sync.exchange_harness_delta(db,body)
    with closing(CortexDB(tmp_path / "replica" / "replica.sqlite")) as spoke:
        result = sync.sync_harness_delta(spoke,transport=transport)
        assert not result["degraded"] and len(sop.list_procedures(spoke))==1
        h.patch_memory_record(spoke,"procedure","plan",{"title":"replica edit"})
        sync.sync_harness_delta(spoke,transport=transport)
        assert sop.list_procedures(spoke)[0]["title"]=="PLAN"
        h.patch_memory_record(db,"procedure","plan",{"title":"authority"})
        sync.sync_harness_delta(spoke,transport=transport)
        assert sop.list_procedures(spoke)[0]["title"]=="authority"
        world.revoke_world_entity(spoke,"node")
        sync.sync_harness_delta(spoke,transport=transport)
        assert not world.list_world_entities(db)
        assert not world.list_world_entities(spoke)
        with pytest.raises(ValueError):
            entity(spoke)
        sop.revoke_procedure(db,"plan")
        online = sync.sync_harness_delta(spoke,transport=transport)
        assert not sop.list_procedures(spoke) and db.list_tombstones()[0]["source_device"]
        assert not sync.sync_harness_delta(spoke,transport=transport)["more"]
        def unavailable(*_):
            raise sync.HubUnavailable()
        offline = sync.sync_harness_delta(spoke,transport=unavailable)
        assert offline["degraded"] and offline["stale_warning"] and offline["cache_snapshot_id"]==online["cache_snapshot_id"]
        def denied(*_):
            raise ValueError("not authorized")
        with pytest.raises(ValueError,match="not authorized"):
            sync.sync_harness_delta(spoke,transport=denied)


def test_raw_evidence_survives_ingest_correction_and_memory_patch(db):
    from atlas.cortex.models import UnifiedEvent, UnifiedSession
    sid = "codex:fixture"
    session = UnifiedSession(sid,"codex","fixture-device","native","Case","proj","model",1,2,"",
                             events=[UnifiedEvent(0,"user","message",1,"original"),
                                     UnifiedEvent(1,"assistant","message",2,"stable")])
    with db.conn:
        db.upsert_session(session)
    first = [dict(r) for r in db.conn.execute("SELECT * FROM events ORDER BY seq")]
    proc(db)
    h.patch_memory_record(db,"procedure","plan",{"summary":"revised"})
    with db.conn:
        db.upsert_session(session)
    assert [dict(r) for r in db.conn.execute("SELECT * FROM events ORDER BY seq")] == first
    session.updated_at = 3
    session.events[0].text_content = "corrected by source"
    with db.conn:
        db.upsert_session(session)
    after = [dict(r) for r in db.conn.execute("SELECT * FROM events ORDER BY seq")]
    assert after[1]==first[1] and after[0]["text_content"]=="corrected by source"
    old, = db.conn.execute("SELECT event_json FROM harness_event_history")
    assert json.loads(old[0])["text_content"]=="original"
    assert db.conn.execute("SELECT count(*) FROM events_fts WHERE text_content='original'").fetchone()[0]==0
    with db.conn:
        db.upsert_session(session)
    assert db.conn.execute("SELECT count(*) FROM harness_event_history").fetchone()[0]==1


def test_authoritative_rollback_beats_delayed_deletion(db,tmp_path):
    proc(db)
    snap = h.export_harness_snapshot(db)
    tomb = sop.revoke_procedure(db,"plan")
    intent = {k:tomb[k] for k in ("kind","key","deleted_at","source_device")}
    h.rollback_harness_snapshot(db,snap["snapshot_id"])
    retry = sync.exchange_harness_delta(db,{"deletes":[intent]})
    assert "record" in retry["receipts"][0]["state"]
    assert not db.list_tombstones() and sop.list_procedures(db)[0]["key"]=="plan"
    with closing(CortexDB(tmp_path/"spoke"/"cache.sqlite")) as spoke:
        transport = lambda _path, body: sync.exchange_harness_delta(db,body)
        sync.sync_harness_delta(spoke,transport=transport)
        leaked = sync.exchange_harness_delta(db,{"cursor":0})
        before = sop.list_procedures(spoke)
        with pytest.raises(ValueError,match="receipt"):
            sync.sync_harness_delta(spoke,transport=lambda *_: leaked)
        assert sop.list_procedures(spoke)==before
        assert h.capture_harness_payload(spoke)["procedures"][0]["key"]=="plan"


def test_local_revoke_retries_keep_first_receipt_and_explicit_newer_hub_stamp_wins(db):
    first = db.add_tombstone("fact","portable fixture","owner")
    assert db.add_tombstone("fact","portable fixture","owner") == first
    proc(db)
    p = sop.revoke_procedure(db,"plan","retire")
    assert sop.revoke_procedure(db,"plan","retire") == p
    with db.conn:
        h.record_tombstone(db.conn,"procedure","plan",p["deleted_at"]+1,"hub-fixture",enqueue=False)
    assert next(r for r in db.list_tombstones() if r["kind"]=="procedure")["deleted_at"] == p["deleted_at"]+1
