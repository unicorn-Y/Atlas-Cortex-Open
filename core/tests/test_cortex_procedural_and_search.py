"""Regression tests for multi-term tokenized search, procedural memory, layered recall, and MCP consolidation."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import cortex_router
from atlas.cortex import brief_compiler, mcp_stdio, procedures, world_state
from atlas.cortex.db import CortexDB
from atlas.cortex.models import UnifiedEvent, UnifiedSession


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_CORTEX_HUB_URL", raising=False)
    with closing(CortexDB(tmp_path / "cortex.sqlite")) as memory:
        monkeypatch.setenv("ATLAS_CORTEX_DB", str(memory.db_path))
        yield memory


def _make_session(sid: str, title: str, texts: list[str], *, workspace: str = "D:/Atlas", ts_offset: float = 0.0):
    base = time.time() + ts_offset
    events = [
        UnifiedEvent(i + 1, "user" if i % 2 == 0 else "assistant", "message", base + i, txt)
        for i, txt in enumerate(texts)
    ]
    return UnifiedSession(
        session_id=sid,
        source_agent="antigravity",
        device_id="host",
        native_id=sid,
        title=title,
        workspace=workspace,
        model="test-model",
        started_at=base,
        updated_at=base + len(texts),
        source_path="synthetic.jsonl",
        events=events,
    )


def test_multiterm_tokenized_and_or_search_and_diversity(db):
    with db.conn:
        db.upsert_session(
            _make_session(
                "antigravity:s-dot",
                "Dot 派活记录",
                [
                    "帮我给 Dot 写份任务书并派活，经笔记本 CDP 9222 切到 dot 页签上传附件。",
                    "已通过 dispatch_dot.py 上传并发送给 Dot。",
                ],
                ts_offset=-100,
            )
        )
        db.upsert_session(
            _make_session(
                "antigravity:s-atlas",
                "Atlas 架构梳理",
                [
                    "Atlas 前端采用 Electron + React，路由在 AppContent.tsx，后端 web 端口 8765。",
                    "组件和界面页面放在 frontend/src/renderer/pages。",
                ],
                ts_offset=-50,
            )
        )
        # Flood one session with many mentions to verify session diversity cap
        db.upsert_session(
            _make_session(
                "antigravity:s-flood",
                "Dot 刷屏会话",
                [f"第 {i} 条关于 Dot 派活的重复讨论" for i in range(6)],
                ts_offset=0,
            )
        )

    # Previously 0 hits because "派活 Dot" was quoted as a strict contiguous FTS phrase
    r1 = db.search_events("派活 Dot", limit=5)
    assert r1["total"] >= 2
    assert r1["matched_mode"] in ("tokenized_and", "tokenized_and_plus_or")
    sids = [h["session_id"] for h in r1["hits"]]
    assert "antigravity:s-dot" in sids[:4]
    assert sids[:4].count("antigravity:s-flood") <= 2

    # CJK/ASCII joined token without space
    r2 = db.search_events("Dot派活", limit=5)
    assert r2["total"] >= 2
    assert set(r2["query_terms"]) >= {"Dot", "派活"}

    # Broad multi-keyword query that cannot all appear in one message -> coverage-ranked OR fallback
    r3 = db.search_events("Atlas 前端 组件 界面 架构 web 8765 electron", limit=5)
    assert r3["total"] >= 1
    assert r3["hits"][0]["session_id"] == "antigravity:s-atlas"
    assert r3["matched_mode"] in ("tokenized_or", "tokenized_and_plus_or")


def test_procedure_lifecycle_hebbian_rank_dlp_and_tombstone(db):
    secret = "sk-" + "z" * 30
    p1 = procedures.upsert_procedure(
        db,
        {
            "key": "dot_dispatch",
            "title": "Dot 派活标准流程",
            "summary": f"通过固定脚本派发任务书给 Dot（不要泄露 {secret}）",
            "triggers": ["Dot", "派活", "交给dot"],
            "command": r"python ~\.gemini\tools\dispatch_dot.py --brief task.md",
            "steps": ["起草任务书", "运行 dispatch_dot.py"],
            "pitfalls": ["不要走 PowerShell 管道传中文脚本", "不要误连 Tailscale"],
            "verify": "ATTACHED_OK: True",
        },
    )
    assert p1["version"] == 1
    assert secret not in p1["summary"]
    assert (db.db_path.parent / "procedures.md").is_file()
    assert "Dot 派活标准流程" in (db.db_path.parent / "procedures.md").read_text(encoding="utf-8")

    # Recall increments use_count (Hebbian reinforcement)
    hits = procedures.query_procedures(db, "交给dot干活", limit=3)
    assert hits and hits[0]["key"] == "dot_dispatch"
    assert hits[0]["use_count"] == 1

    # Update increments version and preserves history
    p2 = procedures.upsert_procedure(
        db, {"key": "dot_dispatch", "title": "Dot 派活标准流程 v2", "summary": "更新摘要"}
    )
    assert p2["version"] == 2
    assert [h["version"] for h in procedures.procedure_history(db, "dot_dispatch")] == [2, 1]

    # Brief includes SOP section within 1200-byte strict budget
    b = brief_compiler.compile_brief(db, "antigravity")
    assert b["est_tokens"] <= 1200
    assert "肌肉记忆（SOP）" in b["compiled_markdown"]
    assert "dot_dispatch" in b["compiled_markdown"]

    # Revoke blocks recall and resurrection
    procedures.revoke_procedure(db, "dot_dispatch", reason="retired")
    assert procedures.query_procedures(db, "派活 Dot") == []
    with pytest.raises(ValueError):
        procedures.upsert_procedure(db, {"key": "dot_dispatch", "title": "复活", "summary": "禁止"})


def test_mcp_layered_recall_and_remember_e2e(db):
    world_state.upsert_world_entity(
        db,
        {
            "key": "dot_subagent_workflow",
            "name": "Dot 三子代理派活机制",
            "kind": "service",
            "aliases": ["Dot", "派活"],
            "summary": "经笔记本 CDP 9222 上传附件派发",
        },
    )
    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "cortex_remember",
                "arguments": {
                    "kind": "procedure",
                    "key": "dot_dispatch",
                    "title": "Dot 派活",
                    "summary": "用 dispatch_dot.py 派发任务书",
                    "triggers": ["Dot", "派活", "交给dot"],
                    "command": "python dispatch_dot.py --brief task.md",
                    "pitfalls": ["禁止 GBK 管道传中文"],
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "cortex_search", "arguments": {"query": "派活 Dot", "limit": 5}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "cortex_world_query", "arguments": {"query": "Dot"}},
        },
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "atlas.cortex.mcp_stdio"],
        input="\n".join(map(json.dumps, calls)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert "cortex_remember" in replies[0]["result"]["instructions"]
    rem = json.loads(replies[1]["result"]["content"][0]["text"])
    assert rem["ok"] is True and rem["item"]["key"] == "dot_dispatch"

    search_res = json.loads(replies[2]["result"]["content"][0]["text"])
    assert search_res["procedures"][0]["key"] == "dot_dispatch"
    assert search_res["entities"][0]["key"] == "dot_subagent_workflow"

    world_res = json.loads(replies[3]["result"]["content"][0]["text"])
    assert world_res["items"][0]["key"] == "dot_subagent_workflow"
    assert world_res["procedures"][0]["key"] == "dot_dispatch"


def test_rest_api_procedures_and_layered_search(db, monkeypatch):
    monkeypatch.setattr(cortex_router, "_DB_INSTANCE", db)
    app = FastAPI()
    app.include_router(cortex_router.router)
    with TestClient(app) as client:
        r = client.post(
            "/api/cortex/procedures",
            json={
                "key": "laptop_ssh",
                "title": "连笔记本 SSH",
                "summary": "使用 ssh laptop 快速探测",
                "triggers": ["笔记本", "SSH"],
                "command": "ssh -o ConnectTimeout=6 laptop echo OK",
            },
        )
        assert r.status_code == 200 and r.json()["key"] == "laptop_ssh"

        listed = client.get("/api/cortex/procedures").json()
        assert any(p["key"] == "laptop_ssh" for p in listed["items"])

        searched = client.get("/api/cortex/search", params={"q": "连笔记本 SSH"}).json()
        assert searched["ok"] is True
        assert searched["procedures"][0]["key"] == "laptop_ssh"
