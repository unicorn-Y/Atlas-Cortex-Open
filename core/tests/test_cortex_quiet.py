import json
import platform
import os
from contextlib import closing
from .test_cortex_sync_and_mcp import db, session, hub, sd, mcp, CortexDB
from atlas.cortex import db as storage, ingest


def test_role_and_scan(db, monkeypatch, tmp_path):
    fake = tmp_path / "core/atlas/cortex/db.py"
    monkeypatch.setattr(storage, "__file__", str(fake))
    path = tmp_path / "data/cortex/cortex.sqlite"
    path.parent.mkdir(parents=True)
    assert not storage.collector_db(path)
    marker = path.with_name("collector-host")
    marker.write_text("other-device")
    assert not storage.collector_db(path)
    marker.write_text(platform.node())
    assert storage.collector_db(path) and not storage.collector_db(db.db_path)
    item = session()
    monkeypatch.setitem(ingest.ADAPTERS, "codex", lambda **kw: ("", iter([item]) if not kw["existing_updated"] else iter([])))
    with closing(CortexDB(path)) as local:
        assert ingest.run_sync(local, ["codex"])["ok"]
        assert local.conn.execute("select count(*) from cortex_outbox").fetchone()[0] == 1
        monkeypatch.setenv("ATLAS_CORTEX_HUB_URL", "http://localhost:8888")
        assert ingest.run_sync(local, ["codex"])["results"]["codex"]["sessions_synced"] == 0
        assert local.conn.execute("select count(*) from cortex_outbox").fetchone()[0] == 1
    import io
    monkeypatch.setattr(mcp.sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(mcp, "resolve_db_path", lambda: path)
    mcp.main()
    assert os.environ["ATLAS_CORTEX_HUB_URL"] == "http://localhost:8888"


def test_retry_fairness(db, monkeypatch):
    with hub() as (url, calls, failure):
        monkeypatch.setenv("ATLAS_CORTEX_HUB_URL", url)
        with db.conn:
            for i in range(6):
                item = session()
                item.session_id += str(i)
                item.native_id += str(i)
                db.upsert_session(item, enqueue_push=True)
        sd.flush_outbox(db, max_items=3)
        assert len(calls)==1
        failure[0] = False
        original = sd.hub_json
        def reject(path, data):
            if data["sessions"][0]["session_id"][-1] in "0123":
                raise ValueError("hub rejected request (HTTP 422)")
            return original(path, data)
        monkeypatch.setattr(sd, "hub_json", reject)
        sd.flush_outbox(db, max_items=3)
        assert db.conn.execute("select count(*) from cortex_retry").fetchone()[0]==3
        with closing(CortexDB(db.db_path)) as second:
            with second.conn:
                second.conn.execute("update cortex_retry set due=0")
            sd.flush_outbox(second, max_items=3)
            assert second.conn.execute("select max(attempts) from cortex_retry").fetchone()[0]==2
            assert second.conn.execute("select count(*) from cortex_outbox").fetchone()[0]==5
            sd.flush_outbox(second)
            assert second.get_sync_health()["items"][0]["pending_push_count"]==4
            with second.conn:
                second.conn.execute("update cortex_retry set due=0")
            monkeypatch.setattr(sd, "hub_json", original)
            sd.flush_outbox(second)
            assert second.get_sync_health()["items"][0]["pending_push_count"]==0


def test_degraded_read_and_revision(db, monkeypatch):
    with hub() as (url, calls, failure):
        monkeypatch.setenv("ATLAS_CORTEX_HUB_URL", url)
        reply = mcp.mcp_tool_result(db,"cortex_world_query",{"query":"demo"},remote=True)
        assert json.loads(reply["content"][0]["text"])["degraded"] is True
        failure[0] = False
        item = session()
        with db.conn:
            db.upsert_session(item, enqueue_push=True)
        original = sd.hub_json
        def changed(path, data):
            result = original(path, data)
            with db.conn:
                db.conn.execute("update cortex_outbox set revision='replacement'")
            return result
        monkeypatch.setattr(sd, "hub_json", changed)
        sd.flush_outbox(db)
        assert db.conn.execute("select revision from cortex_outbox").fetchone()[0]=="replacement"
import pytest
pytestmark = pytest.mark.unit


def test_pending_distilled(db, monkeypatch):
    monkeypatch.setenv("ATLAS_CORTEX_HUB_URL", "http://localhost")
    with db.conn:
        db.upsert_session(session(), enqueue_push=True)
    monkeypatch.setattr(mcp, "ensure_fresh_sync", lambda db: None)
    remote = {"entities":[{"key":"entity"}], "procedures":[{"key":"proc"}], "hits":[{"kind":"habit"}]}
    monkeypatch.setattr(mcp, "hub_json", lambda *a: {"id":1, "result":mcp._result(remote)})
    monkeypatch.setattr(mcp, "call_local_tool", lambda *a: {"hits":[{"session_id":"local"}]})
    data = json.loads(mcp.mcp_tool_result(db, "cortex_search", {"query":"demo"}, remote=True)["content"][0]["text"])
    assert data["entities"] == remote["entities"] and data["procedures"] == remote["procedures"]
    assert len(data["hits"]) == 2


def test_schedule_rotation(tmp_path):
    import shutil, sqlite3, subprocess, sys
    from pathlib import Path
    src = Path(__file__).resolve().parents[2]
    script = tmp_path / "scripts/cortex_daily_local.py"
    script.parent.mkdir()
    shutil.copyfile(src / "scripts" / script.name, script)
    db_path = tmp_path / "data/cortex/cortex.sqlite"
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("create table sessions(event_count integer)")
    out = db_path.parent / "daily-local-v1"
    out.mkdir()
    for i in range(5):
        (out / f"cortex-backup-2000-{i}.zip").touch()
    manual = db_path.parent / "manual.zip"
    manual.touch()
    env = dict(os.environ, PYTHONPATH=str(src / "core"))
    cmd = [sys.executable, str(script)]
    subprocess.run(cmd, env=env, check=True)
    state = out / "success.json"
    first = state.read_bytes()
    subprocess.run(cmd, env=env, check=True)
    assert state.read_bytes() == first
    assert len(list(out.glob("*.zip"))) == 5 and manual.exists()
    state.write_text('{"date":"2000-01-01"}')
    db_path.write_bytes(b"invalid sqlite data")
    assert subprocess.run(cmd, env=env, capture_output=True).returncode != 0
    assert json.loads(state.read_text())["date"] == "2000-01-01"
    assert (out / "failures.log").exists() and len(list(out.glob("*.zip"))) == 5

@pytest.mark.asyncio
@pytest.mark.parametrize('flag,allowed', [('1', False), ('', True)])
async def test_l2_off_and_disabled_memory(db,monkeypatch,flag,allowed):
    # Capture the real run-phase handoff to the engine, not a model response.
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from atlas.agent import run_phases
    from atlas.cortex.living_profile import update_profile_section
    from atlas.engine import AtlasRuntime
    update_profile_section(db,"work_patterns",content="SYNTHETIC_PROFILE_SENTINEL",locked=True)
    observed=[]
    async def capture(self,**kwargs):
        observed.append(kwargs)
        yield {"type":"atlas.result","result":{"final_response":"synthetic completion"}}
    monkeypatch.setattr(AtlasRuntime,"run_turn",capture)
    monkeypatch.setenv("ATLAS_CORTEX_L2", flag)
    for message,scope,worker,expected in (("continue","global",False,False),("/clean new","global",False,False),
                                          ("continue","project-only",False,False),("continue","global",True,False)):
        runtime=MagicMock()
        runtime.event_queue=asyncio.Queue()
        runtime.working_directory=""
        callbacks=MagicMock()
        callbacks.user_hook_callback=None
        request=run_phases.RunRequest(message=message,conversation_id="fixture",worker=worker)
        state=SimpleNamespace(request=request,callbacks=callbacks,runtime=runtime,initial_messages=[],
            context={"use_memories":allowed,"project_memory_scope":scope},history=[],message=message,plan=None,selected_config={})
        await run_phases._engine_turn(MagicMock(),state)
        last=observed[-1]
        assert ("SYNTHETIC_PROFILE_SENTINEL" in str(last["volatile_context"])) is expected
        assert "SYNTHETIC_PROFILE_SENTINEL" not in last["system_message"]

