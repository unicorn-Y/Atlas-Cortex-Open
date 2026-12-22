"""Synthetic local transcripts only; real sqlite/FTS5, stdio and bounded loopback HTTP."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atlas.cortex.db import CortexDB
from atlas.cortex.dlp import PendingCalls, fold_output
from atlas.cortex.models import UnifiedSession, UnifiedEvent
from atlas.cortex import mcp_stdio as mcp, sync_daemon as sd


@pytest.fixture
def db(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME",str(home))
    monkeypatch.setenv("USERPROFILE",str(home))
    monkeypatch.delenv("ATLAS_CORTEX_HUB_URL",raising=False)
    with closing(CortexDB(tmp_path/"memory.sqlite")) as memory:
        monkeypatch.setenv("ATLAS_CORTEX_DB",str(memory.db_path))
        yield memory


def session(events=None):
    t = time.time()
    return UnifiedSession("codex:fixture","codex","fixture-device","fixture","fixture","fixture-ws","",
        t,t,"fixture.json",events=events or [UnifiedEvent(i,"user","message",t,str(i)) for i in range(1,9)])


def test_dlp_and_migration(db):
    secret = "sk-" + "x"*31
    item = session([UnifiedEvent(1,"tool","tool_call",time.time(),secret,"normal",secret,secret,[secret])])
    item.title = item.workspace = item.source_path = "folder/" + secret
    item.raw_meta = {"nested":[secret], "password":"ordinary-sensitive-value"}
    item.events[0].role = item.events[0].event_type = secret
    with db.conn:
        c,n = db.upsert_session(item)
    assert c == 1 and n >= 6 and secret not in json.dumps(db.get_session_detail(item.session_id))
    assert "ordinary-sensitive-value" not in json.dumps(db.get_session_detail(item.session_id))
    assert not db.search_events(secret)["hits"]
    with db.conn:
        db.conn.execute("UPDATE sessions SET title=?,workspace=?,source_path=?", (secret,secret,secret))
        db.conn.execute("UPDATE events_fts SET title=?", (secret,))
    assert db.sanitize_existing_metadata() == 1 and db.sanitize_existing_metadata() == 0
    assert secret not in db.conn.execute("SELECT title FROM events_fts").fetchone()[0]


@pytest.mark.parametrize("name",["mcp__atlas_cortex__journal","atlas-cortex.query","cortex_recent","server.cortex_get_profile"])
def test_echo_fts_and_non_cortex_tool(db,name):
    old = "SYNTHETIC_DIARY_NEVER_INDEX"
    item = session([UnifiedEvent(1,"tool","tool_result",1.,old,name,tool_output=old),
                    UnifiedEvent(2,"tool","tool_result",2.,tool_name="neocortex_search",tool_output="retain fixture")])
    with db.conn:
        db.upsert_session(item)
    data = db.get_session_detail(item.session_id)["events"]
    assert old not in json.dumps(data) and not db.search_events(old)["hits"]
    assert data[0]["tool_output"].startswith("[atlas-cortex recall omitted:")
    assert data[1]["tool_output"] == "retain fixture"


def test_interleaved_outputs():
    calls = PendingCalls()
    calls.add("a","cortex_recent")
    calls.add("b","normal_tool")
    assert calls.result("b",None) == "normal_tool"
    assert fold_output(calls.result("a",None),"old text").endswith(", 8 chars]")
    calls.add(None,"normal_tool")
    calls.add(None,"cortex_recent")
    assert "omitted" in fold_output(calls.result(None,None),"unknown")
    assert fold_output(calls.result(None,"normal_tool"),"ordinary named result") == "ordinary named result"


def test_actual_antigravity_parser(db):
    from atlas.cortex.adapters.antigravity import collect_antigravity
    p = Path.home()/".gemini"/"antigravity"/"brain"/"fixture"/".system_generated"/"logs"/"transcript.jsonl"
    p.parent.mkdir(parents=True)
    source = [{"type":"PLANNER_RESPONSE","tool_calls":[{"name":"cortex_get_journals","id":"a"},{"name":"normal","id":"b"}]},
              {"type":"GENERIC","tool_call_id":"b","content":"ordinary result content"},
              {"type":"GENERIC","tool_call_id":"a","content":"SYNTHETIC_DIARY_ECHO_TEXT"}]
    p.write_text("\n".join(map(json.dumps,source)),encoding="utf8")
    _, sessions = collect_antigravity("fixture",{})
    evs = list(sessions)[0].events
    assert evs[-2].tool_output == "ordinary result content" and "omitted" in evs[-1].tool_output


def test_tail_paging(db):
    with db.conn:
        db.upsert_session(session())
    def vals(off):
        return [r["seq"] for r in db.get_session_detail("codex:fixture",3,tail=True,offset=off)["events"]]
    assert [vals(x) for x in (0,3,6,9)] == [[6,7,8],[3,4,5],[1,2],[]]


def test_tombstone_idempotent_and_restore(db):
    row = db.add_tombstone("fact","fixture fact","obsolete")
    assert db.add_tombstone("fact","fixture fact","revised")["id"] == row["id"]
    assert db.is_revoked("fact","fixture fact") and len(db.list_tombstones()) == 1
    assert db.restore_tombstone(row["id"]) and not db.restore_tombstone(row["id"])
    assert not db.is_revoked("fact","fixture fact")


def test_stdio_queries_a_fresh_real_source(db):
    path = Path.home()/"AppData/Roaming/Microsoft/Windows/PowerShell/PSReadLine/ConsoleHost_history.txt"
    path.parent.mkdir(parents=True)
    path.write_text("Get-SyntheticFixture\n",encoding="utf8")
    calls = [{"jsonrpc":"2.0","id":1,"method":"tools/list"}]
    for i,(tool,args) in enumerate([("cortex_recent",{}),("cortex_search",{"query":"Get-SyntheticFixture"})],2):
        calls.append({"jsonrpc":"2.0","id":i,"method":"tools/call","params":{"name":tool,"arguments":args}})
    proc = subprocess.run([sys.executable,"-m","atlas.cortex.mcp_stdio"],text=True,encoding="utf8",
        input="\n".join(map(json.dumps,calls)),capture_output=True,timeout=10,check=True)
    replies = list(map(json.loads,proc.stdout.splitlines()))
    tool_names = {t["name"] for t in replies[0]["result"]["tools"]}
    assert len(tool_names) == 15
    assert {"cortex_preflight", "cortex_reflect", "cortex_lookup_experience", "cortex_handoff"} <= tool_names
    recent,search = (json.loads(r["result"]["content"][0]["text"]) for r in replies[1:])
    assert recent["items"][0]["source_agent"] == "powershell"
    assert search["hits"][0]["session_id"] == recent["items"][0]["session_id"]


def test_budget_keeps_previous_snapshot_responsive(db,monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(sd,"run_sync",lambda *a,**kw:gate.wait(2))
    start = time.monotonic()
    try:
        assert sd.ensure_fresh_sync(db,budget_ms=40) == {"completed":False}
        assert time.monotonic()-start < .5
    finally:
        gate.set()
        sd.ensure_fresh_sync(db,budget_ms=1000)


@contextmanager
def hub():
    calls = []
    fail = [True]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_POST(self):
            calls.append((self.path,json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(503 if fail[0] else 200)
            self.end_headers()
            snap = (calls[-1][1].get("sessions") or [{}])[0]
            receipt = {k:snap.get(k) for k in ("session_id","device_id","updated_at","event_count")}
            self.wfile.write(json.dumps({"ok":True,"sessions_ingested":1,"sessions_skipped":0,
                "receipts":[receipt]}).encode())
    server = ThreadingHTTPServer(("127.0.0.1",0),Handler)
    t = threading.Thread(target=server.serve_forever,daemon=True)
    t.start()
    try:
        yield "http://127.0.0.1:"+str(server.server_port),calls,fail
    finally:
        server.shutdown()
        server.server_close()
        t.join()


def test_reconnect_replays_only_newest_sanitized_snapshot(db,monkeypatch):
    secret = "sk-" + "x"*33
    item = session()
    item.workspace = secret
    with hub() as (url,calls,fail):
        monkeypatch.setenv("ATLAS_CORTEX_HUB_URL",url)
        with db.conn:
            db.upsert_session(item,enqueue_push=True)
        sd.flush_outbox(db)
        r = db.get_sync_health()["items"][0]
        assert r["hub_error_since"]>0 and r["pending_push_count"] == 1
        item.updated_at += 1
        item.events.append(UnifiedEvent(9,"user","message",item.updated_at,"latest"))
        with db.conn:
            db.upsert_session(item,enqueue_push=True)
        fail[0] = False
        sd.flush_outbox(db)
        sd.flush_outbox(db)
        assert len(calls)==2 and calls[-1][1]["sessions"][0]["events"][-1]["text_content"] == "latest"
        assert secret not in json.dumps(calls)
        r = db.get_sync_health()["items"][0]
        assert r["pending_push_count"] == 0 and r["hub_error_since"] == 0


def test_down_hub_read_falls_back_write_never_retries(db,monkeypatch):
    with db.conn:
        db.upsert_session(session())
    with hub() as (url,calls,_):
        monkeypatch.setenv("ATLAS_CORTEX_HUB_URL",url)
        result = mcp.mcp_tool_result(db,"cortex_recent",{},remote=True)
        assert not result["isError"] and "codex:fixture" in result["content"][0]["text"]
        write = mcp.mcp_tool_result(db,"cortex_revoke_memory",{"target_type":"fact","target_key":"fixture"},remote=True)
        assert len(calls) == 2 and write["isError"] and not db.list_tombstones()


def test_nonlocal_plaintext_and_url_credentials_rejected(monkeypatch):
    for bad in ("http://fixture.invalid","https://u:p@fixture.invalid","https://fixture.invalid?key=q"):
        monkeypatch.setenv("ATLAS_CORTEX_HUB_URL",bad)
        with pytest.raises(ValueError):
            sd.hub_json("/mcp/cortex",{})


def test_parser_health_reports_and_recovers(db):
    from atlas.cortex.ingest import run_sync
    p = Path.home()/".gemini"/"antigravity"/"brain"/"fix"/".system_generated"/"logs"/"transcript.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("invalid synthetic line\n",encoding="utf8")
    for i in (1,2):
        assert not run_sync(db,agents=["antigravity"])["ok"]
        assert db.get_sync_health()["items"][0]["consecutive_failures"] == i
    p.write_text(json.dumps({"type":"USER_INPUT","content":"repair fixture"})+"\n",encoding="utf8")
    assert run_sync(db,agents=["antigravity"])["ok"]
    assert db.get_sync_health()["items"][0]["consecutive_failures"] == 0


def test_nightly_once_only_local(db,monkeypatch):
    from datetime import datetime
    night = datetime(2026,1,1,3)
    monkeypatch.setenv("ATLAS_CORTEX_HUB_URL","http://localhost")
    assert not sd.run_nightly(db,night)
    monkeypatch.delenv("ATLAS_CORTEX_HUB_URL")
    assert sd.run_nightly(db,night) and not sd.run_nightly(db,night)
    assert not sd.run_nightly(db,datetime(2026,1,2,12))


def test_redirect_does_not_follow_or_fallback(db,monkeypatch):
    calls=[]
    class H(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_POST(self):
            calls.append(self.path)
            self.send_response(307)
            self.send_header("Location","/other")
            self.end_headers()
    server = ThreadingHTTPServer(("127.0.0.1",0),H)
    worker = threading.Thread(target=server.serve_forever,daemon=True)
    worker.start()
    try:
        monkeypatch.setenv("ATLAS_CORTEX_HUB_URL","http://127.0.0.1:"+str(server.server_port))
        res=mcp.mcp_tool_result(db,"cortex_get_session",{"session_id":"unused"},remote=True)
        assert res["isError"] and calls==["/mcp/cortex"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_workspace_weighted_before_limit(db):
    s=session([UnifiedEvent(1,"user","message",time.time(),"shared fixture")])
    with db.conn:
        db.upsert_session(s)
        s.session_id="codex:newer"
        s.workspace="different"
        s.events[0].timestamp+=100
        db.upsert_session(s)
    res=mcp.call_local_tool(db,"cortex_search",{"query":"shared fixture","workspace":"fixture-ws","limit":1})
    assert res["hits"][0]["session_id"]=="codex:fixture"


def test_microdeadline_on_stalled_transport(db,monkeypatch):
    wait = threading.Event()
    seen = []
    def stall(path,payload):
        seen.append(path)
        wait.wait(4)
        return {"ok":True}
    monkeypatch.setattr(sd,"_hub_request",stall)
    monkeypatch.setenv("ATLAS_CORTEX_HUB_URL","http://localhost")
    t0 = time.monotonic()
    try:
        resp = mcp.mcp_tool_result(db,"cortex_revoke_memory",{"target_type":"fact","target_key":"test"},remote=True)
        assert resp["isError"] and "outcome unknown" in resp["content"][0]["text"]
        assert time.monotonic()-t0 < 3.2 and len(seen) == 1 and not db.list_tombstones()
    finally:
        wait.set()


def test_acknowledgement_must_match_persisted_identity(db,monkeypatch):
    item=session()
    with db.conn:
        db.upsert_session(item,enqueue_push=True)
    monkeypatch.setenv("ATLAS_CORTEX_HUB_URL","http://localhost")
    bad={"session_id":item.session_id,"device_id":"different","updated_at":item.updated_at,"event_count":8}
    monkeypatch.setattr(sd,"hub_json",lambda *args:{"ok":True,"sessions_skipped":1,"sessions_ingested":0,"receipts":[bad]})
    sd.flush_outbox(db)
    assert db.get_sync_health()["items"][0]["pending_push_count"]==1
    bad.update(device_id=item.device_id, updated_at=item.updated_at-1)
    sd.flush_outbox(db)
    assert db.get_sync_health()["items"][0]["pending_push_count"]==1
    with pytest.raises(ValueError,match="another device"),db.conn:
        other=session()
        other.device_id="different"
        db.upsert_session(other)


@pytest.fixture
def api(db,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from atlas.api import cortex_router as router
    from atlas.origin_guard import OriginGuard
    app=FastAPI()
    app.add_middleware(OriginGuard,extra_origins=lambda:())
    app.include_router(router.router)
    monkeypatch.setattr(router,"_DB_INSTANCE",db)
    monkeypatch.setenv("ATLAS_API_TOKEN","fixture-origin")
    with TestClient(app,client=("127.0.0.1",18181),headers={"X-Atlas-Api-Token":"fixture-origin"}) as client:
        yield client


def test_http_stdio_wire_contract_all_nine(db,api):
    with db.conn:
        db.upsert_session(session())
        ing = db.conn.execute("SELECT ingested_at FROM sessions WHERE session_id='codex:fixture'").fetchone()[0]
        db.conn.execute(
            "INSERT OR REPLACE INTO experience_index(session_id,ingested_at,version) VALUES('codex:fixture',?,4)",
            (ing,),
        )
        db.conn.execute(
            "INSERT OR REPLACE INTO experience_cases(session_id,exp_id,failure_seq,success_seq,occurred_at,payload) "
            "VALUES('codex:fixture','exp-wire-1',1,2,1.0,'{\"id\":\"exp-wire-1\",\"problem\":\"demo\",\"environment\":\"py\",\"steps\":[\"s\"],\"verification\":\"v\",\"edit_seqs\":[],\"result\":\"ok\"}')"
        )
    args={
        "cortex_remember":{"kind":"procedure","key":"wire_contract_sop","title":"wire sop","summary":"run wire contract","triggers":["wire_contract"]},
        "cortex_recent":{}, "cortex_search":{"query":"absent-fixture"},
        "cortex_get_session":{"session_id":"codex:fixture","tail":True,"limit":2},
        "cortex_get_journals":{}, "cortex_get_habits":{},
        "cortex_propose_habit":{"title":"fixture preference","category":"coding","content":"fixture outcome"},
        "cortex_world_query":{"query":"fixture absent"}, "cortex_get_profile":{"mode":"brief"},
        "cortex_revoke_memory":{"target_type":"fact","target_key":"fixture retired"},
        "cortex_preflight":{"task":"fixture preflight"},
        "cortex_reflect":{},
        "cortex_lookup_experience":{"query":"fixture absent"},
        "cortex_report_experience":{"id":"exp-wire-1","run_id":"wire-1","helpful":True},
        "cortex_handoff":{"query":"fixture"},
    }
    calls=[{"id":1,"jsonrpc":"2.0","method":"tools/list"}]+[
        {"id":i,"jsonrpc":"2.0","method":"tools/call","params":{"name":k,"arguments":v}}
        for i,(k,v) in enumerate(args.items(),2)]
    wire=subprocess.run([sys.executable,"-m","atlas.cortex.mcp_stdio"],input="\n".join(map(json.dumps,calls)),
                        capture_output=True,check=True,text=True,encoding="utf8",timeout=15)
    local=list(map(json.loads,wire.stdout.splitlines()))
    http=[api.post("/mcp/cortex",json=call).json() for call in calls]
    assert local[0]==http[0]
    assert {t["name"] for t in local[0]["result"]["tools"]}==set(args)
    for a,b in zip(local[1:],http[1:]):
        assert a["result"]["isError"] is False and b["result"]["isError"] is False
        first,second=(json.loads(v["result"]["content"][0]["text"]) for v in (a,b))
        # Timing and separately created candidate IDs are not transport differences.
        for v in (first,second):
            v.pop("elapsed_ms",None)
            if "queued_candidate" in v:
                habit=v["queued_candidate"]
                assert habit["id"]
                for field in ("id","created_at","updated_at"):
                    habit.pop(field,None)
            if v.get("kind") == "procedure" and isinstance(v.get("item"), dict):
                for field in ("version", "last_used_at"):
                    v["item"].pop(field, None)
        assert first==second


def test_hub_http_authenticated_verified_receipt(db,api,monkeypatch):
    from dataclasses import asdict
    monkeypatch.setenv("ATLAS_CORTEX_HUB_TOKEN","fixture-hub")
    item=session()
    body={"sessions":[asdict(item)]}
    endpoint="/api/cortex/ingest/sessions"
    assert api.post(endpoint,json=body).status_code==403
    assert api.post(endpoint,json=body,headers={"Authorization":"Bearer wrong"}).status_code==403
    assert api.post(endpoint,json=body,headers={"Authorization":"Bearer fixture-hub","X-Atlas-Api-Token":"",
                                              "Origin":"https://cross-site.invalid","Sec-Fetch-Site":"cross-site"}).status_code==403
    auth={"Authorization":"Bearer fixture-hub"}
    ack=api.post(endpoint,json=body,headers=auth).json()
    assert ack["receipts"]==[{"session_id":item.session_id,"device_id":item.device_id,
                              "updated_at":item.updated_at,"event_count":len(item.events)}]
    body["sessions"][0]["updated_at"]-=10
    body["sessions"][0]["events"].pop()
    old=api.post(endpoint,json=body,headers=auth).json()
    assert old["sessions_skipped"]==1 and old["receipts"]==ack["receipts"]
    assert db.conn.execute("SELECT count(*) FROM cortex_outbox").fetchone()[0]==0


def test_quiet_health_boundaries(db,api):
    url="/api/cortex/sync/health"
    assert api.get(url).json()["notices"]==[]
    now=time.time()
    with db.conn:
        db.conn.execute("""INSERT INTO sync_health(source_agent,consecutive_failures,hub_last_error,hub_error_since)
            VALUES('fixture',1,'fixture offline',?)""",(now-599,))
    assert api.get(url).json()["notices"]==[]
    with db.conn:
        db.conn.execute("UPDATE sync_health SET consecutive_failures=2,hub_error_since=?",(now-601,))
    assert {n["key"] for n in api.get(url).json()["notices"]}=={"sync:fixture","hub:fixture"}
    with db.conn:
        db.conn.execute("UPDATE sync_health SET consecutive_failures=0,hub_last_error='',hub_error_since=0")
    assert api.get(url).json()["notices"]==[]


def test_world_profile_loops_routes(db,api):
    root="/api/cortex/"
    world=root+"world-state"
    assert api.post(world,json={"key":"fixture","name":"Fixture","aliases":["另一台电脑"]}).json()["version"]==1
    assert api.put(world,json={"key":"fixture","summary":"alternate device"}).json()["version"]==2
    assert api.get(world+"/query",params={"q":"去另一台电脑看看"}).json()["items"][0]["key"]=="fixture"
    assert [r["version"] for r in api.get(world+"/fixture/history").json()["items"]]==[2,1]
    assert api.delete(world,params={"key":"fixture"}).is_success
    tomb=api.get(root+"tombstones").json()["items"][0]
    assert not api.get(world).json()["items"]
    assert api.delete(root+"tombstones",params={"id":tomb["id"]}).is_success
    assert api.get(world).json()["items"][0]["key"]=="fixture"
    prof=root+"profile"
    assert api.put(prof,json={"key":"work_patterns","content":"synthetic owner edit","locked":True}).is_success
    sections=api.post(prof+"/synthesize").json()["sections"]
    assert next(r for r in sections if r["key"]=="work_patterns")["content"]=="synthetic owner edit"
    loop=api.post(root+"open-loops",json={"text":"fixture unfinished"}).json()
    assert api.patch(root+"open-loops",json={"id":loop["id"],"status":"done"}).json()["status"]=="done"
    assert api.post(root+"dreams").json()=={"item":None}


@pytest.mark.asyncio
async def test_atlas_turn_l2_permission_and_clean(db,monkeypatch):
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
    monkeypatch.setenv("ATLAS_CORTEX_L2","1")
    for message,scope,worker,expected in (("continue","global",False,True),("/clean new","global",False,False),
                                          ("continue","project-only",False,False),("continue","global",True,False)):
        runtime=MagicMock()
        runtime.event_queue=asyncio.Queue()
        runtime.working_directory=""
        callbacks=MagicMock()
        callbacks.user_hook_callback=None
        request=run_phases.RunRequest(message=message,conversation_id="fixture",worker=worker)
        state=SimpleNamespace(request=request,callbacks=callbacks,runtime=runtime,initial_messages=[],
            context={"use_memories":True,"project_memory_scope":scope},history=[],message=message,plan=None,selected_config={})
        await run_phases._engine_turn(MagicMock(),state)
        last=observed[-1]
        assert ("SYNTHETIC_PROFILE_SENTINEL" in str(last["volatile_context"])) is expected
        assert "SYNTHETIC_PROFILE_SENTINEL" not in last["system_message"]
