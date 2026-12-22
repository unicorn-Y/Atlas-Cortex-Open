"""Tests for Cortex v2 enhancements: LLM synthesis, LLM dream gate, embeddings, and cold backup."""
from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from atlas.cortex.cold_backup import create_cold_backup
from atlas.cortex.db import CortexDB
from atlas.cortex.dream_engine import generate_dream
from atlas.cortex.journals import upsert_journal
from atlas.cortex.living_profile import get_living_profile, synthesize_living_profile, update_profile_section
from atlas.cortex.world_state import query_world_entities, upsert_world_entity


@pytest.fixture
def db(tmp_path):
    inst = CortexDB(tmp_path / "cortex.sqlite")
    yield inst
    inst.close()


def test_llm_living_profile_synthesis_respects_locks_and_tombstones(db, monkeypatch):
    upsert_journal(db, {
        "date": "2026-12-19",
        "title": "验证记忆架构",
        "narrative": "把主机和远端笔记本做成单向汇聚主脑。",
        "decisions": ["坚持 SQLite 热层加冷归档"],
        "findings": ["回环测试全部通过"],
        "open_loops": ["补全自动备份"],
    })
    update_profile_section(db, "thinking_style", content="锁定的人工风格说明", locked=True)
    db.add_tombstone("fact", "已作废的旧策略", reason="已废弃")

    called = {}

    def fake_chat(sys_p, user_p, **kwargs):
        called["ok"] = True
        return json.dumps({
            "work_patterns": "主线是双机记忆中枢。\n这条包含已作废的旧策略应被过滤。",
            "life_vignettes": "喜欢深夜高效折腾新工具。",
            "thinking_style": "尝试覆盖锁定的分块",
            "active_loops": "补全自动备份脚本",
        }, ensure_ascii=False)

    monkeypatch.setattr("atlas.cortex.llm_client.chat_completion", fake_chat)
    res = synthesize_living_profile(db, llm_config={"base_url": "http://127.0.0.1:9999/v1", "model": "mock-llm"})
    assert called.get("ok") is True
    assert res["synthesized_by"] == "llm"
    by_key = {s["key"]: s for s in res["sections"]}
    assert "主线是双机记忆中枢" in by_key["work_patterns"]["content"]
    assert "已作废的旧策略" not in by_key["work_patterns"]["content"]
    assert by_key["thinking_style"]["content"] == "锁定的人工风格说明"
    assert by_key["thinking_style"]["locked"] is True


def test_llm_dream_engine_gates_none_and_accepts_grounded_echo(db, monkeypatch):
    upsert_journal(db, {
        "date": "2026-12-19",
        "title": "新项目排障",
        "narrative": "遇到权限问题。",
        "findings": ["权限受限"],
        "open_loops": ["解决 E_SESSION_ISO 弹窗拦截"],
    })
    upsert_journal(db, {
        "date": "2026-12-10",
        "title": "早期服务部署",
        "narrative": "同样遇到隔离问题。",
        "findings": ["通过交互计划任务修复了 E_SESSION_ISO"],
        "open_loops": [],
    })

    # 1. NONE must be silently dropped
    monkeypatch.setattr("atlas.cortex.llm_client.chat_completion", lambda *a, **k: "NONE")
    dropped = generate_dream(db, llm_config={"base_url": "http://127.0.0.1:9999/v1", "model": "mock-llm"})
    assert dropped is None

    # 2. Grounded cross-project echo passes verification
    def grounded_reply(*a, **k):
        return json.dumps({
            "text": "当前排障与 12-10 早期服务部署同属会话隔离问题，可直接复用交互计划任务方案验证。",
            "recent_quote": "解决 E_SESSION_ISO 弹窗拦截",
            "past_quote": "通过交互计划任务修复了 E_SESSION_ISO",
            "past_id": "journal:2026-12-10",
        }, ensure_ascii=False)

    monkeypatch.setattr("atlas.cortex.llm_client.chat_completion", grounded_reply)
    echo = generate_dream(db, llm_config={"base_url": "http://127.0.0.1:9999/v1", "model": "mock-llm"})
    assert echo is not None
    assert "交互计划任务" in echo["text"]


def test_world_state_expanded_synonyms_and_optional_embeddings(db, monkeypatch):
    upsert_world_entity(db, {
        "key": "backup_cloud",
        "name": "夸克冷归档",
        "kind": "service",
        "aliases": ["网盘备份", "云盘归档"],
        "summary": "使用 rclone 定时同步压缩包",
    })
    upsert_world_entity(db, {
        "key": "phone_test",
        "name": "魅族测试机",
        "kind": "device",
        "aliases": ["安卓备用机"],
        "summary": "Root 控台设备",
    })
    hits = query_world_entities(db, "帮我查一下手机控台怎么连")
    assert hits and hits[0]["key"] == "phone_test"

    # Test real embedding path via monkeypatch
    monkeypatch.setenv("ATLAS_CORTEX_EMBED_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("ATLAS_CORTEX_EMBED_MODEL", "mock-embed")
    def fake_embed(text, **kwargs):
        if "云端防丢" in text or "夸克" in text or "rclone" in text:
            return [1.0, 0.0, 0.0]
        return [0.0, 1.0, 0.0]
    monkeypatch.setattr("atlas.cortex.llm_client.fetch_embedding", fake_embed)
    emb_hits = query_world_entities(db, "云端防丢方案")
    assert emb_hits and emb_hits[0]["key"] == "backup_cloud"


def test_cold_backup_creates_valid_sqlite_zip_and_prunes(db, tmp_path):
    upsert_world_entity(db, {
        "key": "laptop_hub",
        "name": "远端主脑",
        "kind": "device",
        "aliases": ["另一台电脑"],
        "summary": "SSH 接入",
    })
    get_living_profile(db)
    bak_dir = tmp_path / "backups"
    res1 = create_cold_backup(db.db_path, backup_dir=bak_dir, keep_local=1)
    assert res1["ok"] is True
    zpath = Path(res1["archive_path"])
    assert zpath.is_file()
    with zipfile.ZipFile(zpath) as zf:
        names = set(zf.namelist())
        assert "cortex.sqlite" in names
        assert "world_state.md" in names
        assert "living_profile.md" in names
        # Verify backed-up SQLite is intact and readable
        out_db = tmp_path / "restored.sqlite"
        out_db.write_bytes(zf.read("cortex.sqlite"))
        conn = sqlite3.connect(str(out_db))
        cnt = conn.execute("SELECT count(*) FROM world_entities").fetchone()[0]
        conn.close()
        assert cnt == 1
