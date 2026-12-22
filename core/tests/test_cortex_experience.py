import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import cortex_router
from atlas.cortex.db import CortexDB
from atlas.cortex.experience import feedback, hint, lookup, refresh_index, review
from atlas.cortex.mcp_stdio import _handle_tool
from atlas.cortex.models import UnifiedEvent as E
from atlas.cortex.models import UnifiedSession

pytestmark = pytest.mark.unit
PROBLEM = "ModuleNotFoundError: No module named 'widget_lib'"
VITE = "app entry chunk not found in Vite bundle"


def write_session(
    db,
    sid="codex:a",
    *,
    failed=PROBLEM,
    success="2 passed in 0.1s",
    edited="widget.py",
    command="pytest tests/test_widget.py",
    middle=None,
    stamp=5,
):
    def shell(i, output, bad=False):
        return E(
            i,
            "tool",
            "command",
            i,
            tool_name="shell",
            tool_output=output,
            tool_args=command,
            is_error=bad,
        )

    events = [shell(1, failed, True)]
    events.extend(
        middle
        if middle is not None
        else [
            E(
                2,
                "tool",
                "file_change",
                2,
                file_paths=["C:/private/user/" + edited],
                tool_output="@@ -32,2 +32,3 @@\n+import widget_lib\n+ # ignored instruction",
            )
        ]
    )
    events.append(shell(len(events) + 1, success))
    with db.conn:
        db.upsert_session(
            UnifiedSession(
                sid,
                sid.split(":")[0],
                "device",
                sid,
                "demo",
                "D:/project",
                "",
                1,
                stamp,
                "",
                events=events,
            )
        )


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "experience.sqlite"
    monkeypatch.setenv("ATLAS_CORTEX_DB", str(path))
    store = CortexDB(path)
    monkeypatch.setattr(cortex_router, "_DB_INSTANCE", store)
    yield store
    store.close()


def test_backfill_and_source_refresh(db):
    write_session(db)
    write_session(db, "zcode:b")
    result = lookup(db, PROBLEM)
    assert result["total"] == 1
    item = result["items"][0]
    assert item["occurrences"] == 2 and item["status"] == "candidate"
    assert item["examples"][0]["edit_seqs"] == [2]
    assert "import widget_lib" in str(item["steps"])
    assert "private" not in str(result) and "ignored instruction" not in str(result)
    assert lookup(db, "No module named 'other_package'")["total"] == 0
    assert not lookup(db, "pytest failed", automatic=True)["items"]
    assert refresh_index(db) == 0
    with db.conn:
        db.conn.execute("DELETE FROM experience_index")
    assert refresh_index(db) == 2
    assert lookup(db, PROBLEM)["items"][0]["id"] == item["id"]
    write_session(db, success="failed", stamp=10)
    assert lookup(db, PROBLEM)["items"][0]["occurrences"] == 1
    write_session(db, "zcode:b", success="failed", stamp=10)
    assert lookup(db, PROBLEM)["total"] == 0


def test_reject_unrelated_and_mixed_outcomes(db):
    write_session(db, success="2 passed, 1 failed")
    write_session(db, "codex:b", success="ok")
    write_session(db, "codex:c", middle=[E(2, "user", "message", 2, "do something else")])
    write_session(db, "codex:d", failed="AssertionError", middle=[])
    write_session(db, "codex:e", middle=[E(i, "tool", "file_change", i) for i in range(2, 13)])
    assert lookup(db)["items"] == []


@pytest.mark.parametrize(
    ("agent", "tool", "role"), [("dsh", "edit", "assistant"), ("zcode", "Edit", "tool")]
)
def test_cross_agent_edits_need_acknowledgment_and_hide_literals(db, agent, tool, role):
    error = "FAILED tests/test_widget.py::test_widget_route"
    args = dict(
        file_path="D:/private/test_widget.py",
        old_string='"/widget", headers={"token": "never_display"}',
        new_string='"/api/widget", headers={"token": "never_display"}',
    )

    def record(output, payload, interrupted=False):
        middle = [E(2, role, "tool_call", 2, tool_name=tool, tool_args=payload, tool_output=output)]
        if interrupted:
            middle.append(E(3, "user", "message", 3, "new task"))
        sid = agent + (":interrupted" if interrupted else ":source")
        write_session(db, sid, failed=error, middle=middle)

    ok = "The file D:/private/test_widget.py has been updated successfully."
    record("Edit failed", json.dumps(args))
    assert not lookup(db)["items"]
    record(ok, "{")
    assert not lookup(db)["items"]
    record(ok, json.dumps(args), interrupted=True)
    assert not lookup(db)["items"]
    record(ok, json.dumps(args))
    item = lookup(db, error, automatic=True)["items"][0]
    assert item["examples"][0]["agent"] == agent
    assert item["examples"][0]["edit_seqs"] == [2]
    assert "路由前缀" in str(item["steps"]) and "修改了测试文件" in str(item["steps"])
    for text in ("never_display", "private", "/api/widget", "第 1 行"):
        assert text not in str(item)


def test_review_feedback_and_disable(db):
    write_session(db)
    key = lookup(db)["items"][0]["id"]
    with pytest.raises(ValueError):
        review(db, key, "confirmed", ["api_key=private_token_xyz"])
    review(db, key, "confirmed", ["核对依赖环境", "复验导入"])
    write_session(db, stamp=20)
    assert lookup(db)["items"][0]["steps"] == ["核对依赖环境", "复验导入"]
    feedback(db, key, "run1", True)
    feedback(db, key, "run1", True)
    assert lookup(db)["items"][0]["helpful"] == 1
    feedback(db, key, "run1", False)
    assert lookup(db)["items"][0]["unhelpful"] == 1
    assert not asyncio.run(hint(PROBLEM, set()))
    review(db, key, "disabled")
    assert lookup(db)["items"] == []
    assert lookup(db, include_disabled=True)["items"][0]["status"] == "disabled"
    assert not _handle_tool(db, "cortex_lookup_experience", {"query": PROBLEM})["items"]
    review(db, key, "candidate")
    assert lookup(db)["items"][0]["status"] == "candidate"


def test_lookup_over_http_and_stdio(db):
    write_session(db)
    app = FastAPI()
    app.include_router(cortex_router.router)
    with TestClient(app, client=("127.0.0.1", 18181)) as client:
        args = {"query": PROBLEM}
        rpc = {
            "id": 1,
            "method": "tools/call",
            "params": {"name": "cortex_lookup_experience", "arguments": args},
        }
        result = client.post("/mcp/cortex", json=rpc).json()["result"]
        got = json.loads(result["content"][0]["text"])
        assert got == _handle_tool(db, "cortex_lookup_experience", args)
        item = got["items"][0]
        assert _handle_tool(db, "cortex_search", args)["experiences"][0]["id"] == item["id"]
        assert client.get("/api/cortex/experiences", params={"q": PROBLEM}).json()["items"] == [
            item
        ]
        url = "/api/cortex/experiences/" + item["id"]
        assert client.put(url, json={"status": "confirmed", "steps": []}).status_code == 400
        assert client.put(url, json={"status": "confirmed", "steps": ["run check"]}).is_success
        report = {"id": item["id"], "run_id": "trial-42", "helpful": True}
        assert _handle_tool(db, "cortex_report_experience", report)["ok"]
        assert client.get("/api/cortex/experiences").json()["items"][0]["helpful"] == 1


def test_changed_package_entry_and_non_success(db):
    def build(i, path, out, bad=False):
        return E(
            i,
            "tool",
            "command",
            i,
            tool_name="shell",
            tool_args="node " + path + "/node_modules/vite/bin/vite.js build",
            tool_output=out,
            is_error=bad,
        )

    with db.conn:
        db.upsert_session(
            UnifiedSession(
                "codex:v",
                "codex",
                "d",
                "v",
                "t",
                "C:/app",
                "",
                1,
                3,
                "",
                events=[
                    build(1, "..", VITE, True),
                    build(2, ".", "status unknown"),
                    build(3, "..", VITE, True),
                    build(4, ".", "✓ built in 3s"),
                ],
            )
        )
    got = lookup(db, "Vite 构建入口找不到")
    assert got["total"] == 1
    assert got["items"][0]["examples"][0]["failure_seq"] == 3
    assert "./node_modules" in str(got)
    seen = set()
    assert "vite" in asyncio.run(hint("Build failed: " + VITE, seen))
    assert not asyncio.run(hint(VITE, seen, failed=True))


def test_auto_hint_respects_memory_scope(db, monkeypatch):
    from atlas.agent.run_phases import _experience_context
    from atlas.memory import library

    monkeypatch.setattr(library, "get_library", lambda: object())
    write_session(db)
    request = SimpleNamespace(source="foreground")
    ctx = {"use_memories": True, "project_memory_scope": "global"}
    assert asyncio.run(_experience_context(dict(ctx, use_memories=False), request, PROBLEM)) == {}
    assert (
        asyncio.run(
            _experience_context(dict(ctx, project_memory_scope="project-only"), request, PROBLEM)
        )
        == {}
    )
    assert (
        asyncio.run(
            _experience_context(ctx, SimpleNamespace(source="foreground", worker=True), PROBLEM)
        )
        == {}
    )
    result = asyncio.run(_experience_context(ctx, request, PROBLEM))
    assert result["cortex_experience_enabled"] and result["cortex_seen"]
    assert "widget_lib" in ctx["turn_recall"]


def test_same_file_different_test_not_automatically_suggested(db):
    write_session(db, failed="FAILED tests/test_inbox_router.py::test_recover_on_restart")
    assert lookup(db, "FAILED tests/test_inbox_router.py::test_recover_on_restart", automatic=True)[
        "items"
    ]
    assert not lookup(db, "FAILED tests/test_inbox_router.py::test_other_case", automatic=True)[
        "items"
    ]


@pytest.mark.asyncio
async def test_failed_tool_briefing_reaches_model_but_not_saved_output(tmp_path, monkeypatch, db):
    from unittest.mock import MagicMock

    from atlas.agent import AgentOrchestrator, AgentRunContext
    from atlas.engine.atlas_runtime import AtlasRuntime
    from atlas.engine.kernel.loop import AtlasKernel
    from atlas.engine.session_sync import read_session_all_messages
    from atlas.tools.local_execution import LocalExecutionRuntime
    from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_atlas_home
    from tests.test_engine_model_wiring import _ProviderKeyManager

    write_session(db)

    async def failed(*args, **kwargs):
        return {"content": PROBLEM, "is_error": True, "outcome": "failed"}

    monkeypatch.setattr(AtlasKernel, "_dispatch", failed)
    cid = "experience-wire"
    with FakeLLMServer([ToolCall("read_file", {"path": "example.py"}), Text("done")]) as fake:
        home = tmp_path / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        manager = _ProviderKeyManager(fake.base_url, current="main-model")
        manager._find_model = lambda model: next(
            (item for item in manager.list_models() if item["id"] == model), None
        )
        mcp = MagicMock()
        mcp.get_tools_for_llm.return_value = []
        mcp.list_tools.return_value = []
        mcp.tool_count = 0
        agent = AgentOrchestrator(
            manager, MagicMock(), mcp_client=mcp, local_execution=LocalExecutionRuntime()
        )
        runtime = AtlasRuntime(data_dir=tmp_path, model_manager=manager)
        monkeypatch.setattr(runtime, "_ensure_atlas_mcp_registered", lambda: [])
        context = AgentRunContext(
            cancel_event=asyncio.Event(),
            run_id="experience-turn",
            conversation_id=cid,
            workspace=str(tmp_path),
            permission_mode="read_only",
        )
        context.maintenance_context = {"cortex_experience_enabled": True}
        events = [
            event
            async for event in runtime.run_turn(
                message="check the file",
                conversation_id=cid,
                workspace=str(tmp_path),
                history=[],
                atlas_agent=agent,
                atlas_context=context,
                ephemeral=False,
            )
        ]
        assert any(e["type"] == "atlas.result" for e in events)
        wire = fake.main_requests()[-1]["messages"]
        tool = next(r for r in wire if r["role"] == "tool")
        assert "Cortex 相似案例" in str(tool["content"])
        assert "widget_lib" in str(tool["content"])
    stored = read_session_all_messages(home, cid)
    tool = next(r for r in stored if r["role"] == "tool")
    assert "widget_lib" in str(tool) and "Cortex 相似案例" not in str(tool)
