"""Cortex read/write and cross-agent recall using only temporary storage."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import cortex_router
from atlas.cortex.db import CortexDB
from atlas.cortex.ingest import ADAPTERS, run_sync
from atlas.cortex.mcp_stdio import _handle_tool
from atlas.cortex.models import UnifiedEvent, UnifiedSession
from atlas.cortex.recall import open_cortex_ref, search_memory

pytestmark = pytest.mark.unit
DAY = 1797696000  # 2026-12-20 00:00 UTC+8


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "cortex.sqlite"
    monkeypatch.setenv("ATLAS_CORTEX_DB", str(path))
    store = CortexDB(path)
    monkeypatch.setattr(cortex_router, "_DB_INSTANCE", store)
    yield store
    store.close()


def session(events, sid="antigravity:test", updated=DAY + 3000):
    return UnifiedSession(sid, sid.split(":")[0], "pc", sid, "demo", "project", "",
                          DAY - 1, updated, "", events=events)


def msg(i, text="消息", role="user"):
    return UnifiedEvent(i, role, "message", DAY + i, text)


def test_day_buckets_and_roles(db):
    db.upsert_session(session([msg(-1), msg(1), msg(2, "<total_tokens>3")], "zcode:test"))
    db.upsert_session(session([msg(5, "任务")], "zcode:sess_subagent_example"))
    result = db.get_daily_timeline(agent="zcode", query="demo")
    assert result["total_sessions"] == 2
    assert [(d["date"], d["event_count"], d["turn_count"]) for d in result["days"]] == [
        ("2026-12-20", 3, 1), ("2026-12-19", 1, 1)]
    assert db.search_events("total_tokens")["hits"] == []
    assert db.get_session_detail("zcode:sess_subagent_example")["events"][0]["role"] == "agent"


def test_pagination_and_mcp(db):
    sid = "antigravity:test"
    db.upsert_session(session([msg(i * 2) for i in range(1, 2010)]))
    db.conn.commit()
    app = FastAPI()
    app.include_router(cortex_router.router)
    args = {"session_id": sid, "limit": 5, "around_seq": 4016}
    with TestClient(app, client=("127.0.0.1", 18181)) as client:
        resp = client.get("/api/cortex/sessions/antigravity%3Atest?limit=5&offset=2005")
        assert resp.status_code == 200
        expected = resp.json()["session"]
        rpc = client.post("/mcp/cortex", json={
            "id": 2, "method": "tools/call",
            "params": {"name": "cortex_get_session", "arguments": args},
        }).json()
        assert json.loads(rpc["result"]["content"][0]["text"]) == expected
        assert _handle_tool(db, "cortex_get_session", args) == expected
        assert not expected["has_more"] and expected["events"][-1]["seq"] == 4018
        assert db.get_session_detail(sid, event_limit=5)["has_more"]


def test_recall_bridge_and_source_filter(db):
    db.upsert_session(session([msg(1, "记忆系统"), msg(2, "记忆系统", "assistant"),
                               UnifiedEvent(3, "tool", "tool_call", DAY + 3, tool_output="记忆系统")]))
    db.conn.commit()
    memory = SimpleNamespace(search=lambda *args: [{"kind": "fact"}])
    found = search_memory(memory, "反重力做的那个记忆系统", 3, False, None)
    assert [item["kind"] for item in found] == ["fact", "cortex"]
    assert found[1]["role"] == "user"
    assert [item["role"] for item in open_cortex_ref(found[1]["ref"], 2)["messages"]] == ["user", "assistant"]
    assert search_memory(memory, "记忆系统", 2, False, ["memory"]) == [{"kind": "fact"}]
    assert not open_cortex_ref("cortex:bad", 1)["ok"]
    assert db.search_events("记忆系统", agent="codex")["total"] == 0


def test_full_payload_and_stale_snapshot(db):
    text = "开始" + "字" * 18000 + "结束"
    event = msg(1, text)
    event.tool_args = json.dumps({"api_key": "fake_placeholder_value"})
    event.tool_output = "长" * 7200 + "password=abcdefghijklmno"
    db.upsert_session(session([event, msg(2)]))
    assert db.upsert_session(session([msg(1)], updated=DAY + 5000)) == (0, 0)
    assert db.upsert_session(session([msg(1), msg(2)], updated=DAY)) == (0, 0)
    saved = db.get_session_detail("antigravity:test")["events"][0]
    assert saved["text_content"] == text
    assert json.loads(saved["tool_args"])["api_key"] == "[REDACTED:SECRET]"
    assert len(saved["tool_output"]) > 7200 and "abcdefghijklmno" not in saved["tool_output"]


def test_failed_sync_rolls_back_only_failed_session(db, monkeypatch):
    def broken():
        yield session([msg(1)])
        yield session([msg(2)], sid="antigravity:failed")

    original = db.upsert_session
    def interrupted(item, **kwargs):
        result = original(item, **kwargs)
        if item.session_id == "antigravity:failed":
            raise ValueError("interrupted")
        return result
    monkeypatch.setattr(db, "upsert_session", interrupted)

    monkeypatch.setitem(ADAPTERS, "demo", lambda **kw: ("", broken()))
    result = run_sync(db, agents=["demo"])
    assert not result["ok"] and result["results"]["demo"]["sessions_synced"] == 1
    assert result["results"]["demo"]["error"] == "interrupted"
    assert db.get_session_detail("antigravity:test") is not None
    assert db.get_session_detail("antigravity:failed") is None

def test_nonlocal_unauthorized(db, monkeypatch):
    monkeypatch.delenv("ATLAS_CORTEX_HUB_TOKEN", raising=False)
    app = FastAPI()
    app.include_router(cortex_router.router)
    with TestClient(app, client=("192.0.2.1", 18181)) as client:
        assert client.post("/mcp/cortex", json={"id": 1, "method": "tools/list"}).status_code == 403
