import asyncio
import json
import socket
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import cortex_router
from atlas.cortex.db import CortexDB
from atlas.cortex.mcp_stdio import _handle_tool
from atlas.cortex.models import UnifiedSession, UnifiedEvent
from atlas.cortex.projects import auto_handoff, get_handoff, list_projects, set_focus

pytestmark = pytest.mark.unit
ROOT = "00000000-0000-4000-8000-000000000001"


def add(db, sid, user, path="", device=None, answer=None, start=1):
    agent, native = sid.split(":", 1)
    events = [UnifiedEvent(1, "user", "message", start, user),
              UnifiedEvent(2, "assistant", "reasoning", start + 1, "hidden-reasoning")]
    if answer:
        events.append(UnifiedEvent(3, "assistant", "message", start + 2, answer))
    db.upsert_session(UnifiedSession(sid, agent, device or socket.gethostname(),
                                     native, "Session " + native[:5], path, "", start,
                                     start + 2, "", events=events))
    db.conn.commit()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "unit.sqlite"
    monkeypatch.setenv("ATLAS_CORTEX_DB", str(path))
    db = CortexDB(path)
    monkeypatch.setattr(cortex_router, "_DB_INSTANCE", db)
    add(db, "codex:" + ROOT, "搭建统一记忆系统", r"\\?\C:\Users\a\Atlas", answer="完成第一步")
    add(db, "zcode:b", "下一次修改", "c:/users/a/atlas/", start=10, answer="按计划处理")
    add(db, "hermes:c", "另一个项目", "c:/users/a/atlas", device="unrelated", start=20)
    add(db, "antigravity:d", ROOT + "你接手这个会话", "outside-of-project", start=30)
    add(db, "codex:e", "不属于项目", r"C:\Users\a", start=40)
    yield db
    db.close()


def test_group_identity_and_evidence(db):
    items = list_projects(db)["items"]
    assert len(items) == 3
    path = next(p for p in items if p["kind"] == "workspace" and p["session_count"] == 2)
    result = get_handoff(db, path["project_id"])
    assert [c["session_id"] for c in result["timeline"]] == ["zcode:b", "codex:" + ROOT]
    assert "hidden-reasoning" not in str(result)
    assert "另一个项目" not in str(result)
    assert result["origin"]["text"] == "搭建统一记忆系统"
    assert result["timeline"][0]["reply"]["seq"] == 3
    assert "待核实" in result["handoff"]
    linked = get_handoff(db, query="记忆系统")
    assert set(linked["project"]["agents"]) == {"codex", "antigravity"}
    assert linked["timeline"][0]["reply"] is None
    assert "没有收录" in linked["handoff"]
    assert not list_projects(db, "hidden-reasoning")["items"]


def test_focus_switch_stale_and_scope(db):
    assert auto_handoff("继续搞吧") is None
    assert auto_handoff("今天几号", "C:/users/a/Atlas") is None
    by_path = auto_handoff("继续搞吧", "C:/users/a/Atlas")
    assert "下一次修改" in by_path["text"]
    assert "另一个项目" not in by_path["text"]
    assert auto_handoff("继续搞记忆系统")["refs"]
    topic = list_projects(db, "记忆系统")["items"][0]
    set_focus(db, topic["project_id"], "记忆系统", "下一步复测 password=abcdefghijklmno")
    assert "下一步复测" in auto_handoff("继续")["text"]
    assert "abcdefghijklmno" not in get_handoff(db)["handoff"]
    assert auto_handoff("继续", "D:/different") is None
    assert auto_handoff("继续做其他项目") is None
    with pytest.raises(ValueError):
        set_focus(db, "missing", "", "")
    assert get_handoff(db)["project"]["active"]
    set_focus(db, "", "", "")
    assert auto_handoff("继续") is None
    assert "下一步复测" in get_handoff(db, query="记忆系统")["project"]["note"]


def test_http_stdio_and_active(db):
    app = FastAPI()
    app.include_router(cortex_router.router)
    with TestClient(app, client=("127.0.0.1", 18181)) as client:
        items = client.get("/api/cortex/projects").json()["items"]
        assert items == _handle_tool(db, "cortex_list_projects", {})["items"]
        key = items[0]["project_id"]
        assert client.put("/api/cortex/focus", json={"project_id": key, "note": "核对"}).is_success
        request = {"method": "tools/call", "id": 1, "params": {"name": "cortex_handoff", "arguments": {}}}
        result = client.post("/mcp/cortex", json=request).json()["result"]
        got = json.loads(result["content"][0]["text"])
        assert got == _handle_tool(db, "cortex_handoff", {})
        assert got["handoff"] == client.get("/api/cortex/handoff").json()["handoff"]
        assert got["project"]["note"] == "核对"
        assert client.get("/api/cortex/handoff?project_id=bad").status_code == 404


def test_automatic_injection_respects_permissions_and_existing_chat(db, monkeypatch):
    from atlas.agent.run_phases import _merge_project_handoff
    from atlas.memory import library
    monkeypatch.setattr(library, "get_library", lambda: object())
    req = SimpleNamespace(message="继续搞吧", workspace="C:/users/a/Atlas", source="foreground")
    def run(history=None, **flags):
        context = dict(use_memories=True, project_memory_scope="global", turn_recall="existing")
        return asyncio.run(_merge_project_handoff({**context, **flags}, req, history or []))
    assert run()["turn_recall"].startswith("existing\n\nCortex")
    assert run()["library_refs"]
    assert run(use_memories=False)["turn_recall"] == "existing"
    assert run(project_memory_scope="project-only")["turn_recall"] == "existing"
    assert run([{"role": "assistant"}])["turn_recall"] == "existing"
    req.worker = True
    assert run()["turn_recall"] == "existing"


def test_continue_retains_previous_reply(db):
    sid = "zcode:b"
    events = [UnifiedEvent(i, role, "message", 40+i, text) for i, (role, text) in enumerate([
        ("user", "做项目主线"), ("assistant", "交接接口已接好"),
        ("user", "继续搞吧"), ("assistant", "我在核对")], 1)]
    db.upsert_session(UnifiedSession(sid, "zcode", socket.gethostname(), "b", "接力",
                                     "C:/users/a/Atlas", "", 40, 45, "", events=events))
    db.conn.commit()
    got = auto_handoff("继续", "C:/users/a/Atlas")
    assert "交接接口已接好" in got["text"]
    assert "cortex:zcode:b@2" in got["refs"]


def test_test_record_and_intermediate_edit(db):
    events = [UnifiedEvent(1, "user", "message", 10, "调用测试"),
              UnifiedEvent(2, "tool", "command", 11, tool_name="shell", tool_args="pytest unit",
                           tool_output="1 failed", is_error=True),
              UnifiedEvent(3, "tool", "file_change", 12, tool_name="edit"),
              UnifiedEvent(4, "tool", "command", 13, tool_name="shell", tool_args="pytest unit",
                           tool_output="12 passed in 4.5s"),
              UnifiedEvent(5, "assistant", "message", 14, "999 passed")]
    db.upsert_session(UnifiedSession("codex:qa", "codex", "localhost", "qa", "测试项目",
                                     "D:/qa", "", 10, 14, "", events=events))
    db.conn.commit()
    result = get_handoff(db, query="调用测试")
    assert result["lessons"][0]["edit_seqs"] == [3]
    assert result["test_evidence"]["seq"] == 4
    assert result["test_evidence"]["text"] == "12 passed"
    assert "测试摘要｜12 passed" in result["handoff"]
