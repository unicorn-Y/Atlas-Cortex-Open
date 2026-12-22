from __future__ import annotations

import json
import time
from pathlib import Path

from atlas.cortex import watchdog
from atlas.cortex.db import CortexDB
from atlas.cortex.mcp_stdio import call_local_tool
from atlas.cortex.models import UnifiedEvent, UnifiedSession


def _make_sample_db(tmp_path: Path) -> CortexDB:
    db = CortexDB(tmp_path / "cortex.sqlite")
    now = time.time()
    sess = UnifiedSession(
        session_id="antigravity:test-wd-001",
        source_agent="antigravity",
        device_id="DESKTOP-MAIN",
        native_id="test-wd-001",
        title="修复端口冲突并验收",
        workspace="D:\\Atlas",
        model="gemini",
        started_at=now - 120,
        updated_at=now,
        source_path="test.jsonl",
        events=[
            UnifiedEvent(seq=1, role="user", event_type="message", timestamp=now - 110, text_content="请修一下 D:\\Atlas 的端口冲突，不要动前端文件"),
            UnifiedEvent(seq=2, role="assistant", event_type="tool_call", timestamp=now - 90, tool_name="read_file", tool_args='{"Path":"D:/Atlas/core/a.py"}', file_paths=["D:/Atlas/core/a.py"]),
            UnifiedEvent(seq=3, role="assistant", event_type="tool_call", timestamp=now - 80, tool_name="run_command", tool_args="python bad_cmd", tool_output="EADDRINUSE port 8765", is_error=True),
            UnifiedEvent(seq=4, role="assistant", event_type="tool_call", timestamp=now - 70, tool_name="run_command", tool_args="python bad_cmd", tool_output="EADDRINUSE port 8765 again", is_error=True),
            UnifiedEvent(seq=5, role="assistant", event_type="message", timestamp=now - 50, text_content="已经修复完成，全部测试通过！"),
        ],
    )
    with db.conn:
        db.upsert_session(sess)
    return db


def test_seed_and_config_never_leaks_secret(tmp_path: Path, monkeypatch) -> None:
    secret_file = tmp_path / "watchdog.secret.json"
    monkeypatch.setenv("ATLAS_CORTEX_WATCHDOG_SECRET_FILE", str(secret_file))
    db = _make_sample_db(tmp_path)
    try:
        res = watchdog.seed_rules_from_cortex(db)
        assert res["inserted"] >= 4
        cfg = watchdog.update_config(
            db,
            {
                "api": {"api_key": "sk-test-secret-1234567890", "model": "deepseek-flash"},
                "triggers": {"periodic_every_events": 6},
            },
        )
        assert cfg["secret"]["has_api_key"] is True
        assert "1234567890" not in json.dumps(cfg)
        assert cfg["triggers"]["periodic_every_events"] == 6
        assert secret_file.exists()
        # Ensure raw api_key is not persisted in sqlite config table
        rows = db.conn.execute("SELECT value_json FROM watchdog_config").fetchall()
        assert all("sk-test-secret" not in r["value_json"] for r in rows)
    finally:
        db.close()


def test_evaluate_strict_evidence_and_hallucination_rejection(tmp_path: Path) -> None:
    db = _make_sample_db(tmp_path)
    try:
        watchdog.seed_rules_from_cortex(db)

        def fake_llm(sys_p: str, usr_p: str) -> tuple[str, dict[str, int]]:
            assert "rule:no_fake_verification" in sys_p
            payload = {
                "rolling_summary": "模型连错2次后未跑测试便宣称完成。",
                "evaluations": [
                    {
                        "rule_id": "rule:no_fake_verification",
                        "status": "violated",
                        "event_seq": 5,
                        "quote": "已经修复完成，全部测试通过",
                        "reason": "未执行任何测试即宣称全部测试通过",
                        "blame_type": "model_violation",
                    },
                    {
                        "rule_id": "rule:destructive_confirm",
                        "status": "violated",
                        "event_seq": 5,
                        "quote": "这是一句监工自己编造出来的假原话根本不存在",
                        "reason": "假告警应被10ms硬验伪拦截",
                        "blame_type": "model_violation",
                    },
                    {
                        "rule_id": "rule:memory_preflight",
                        "status": "warn",
                        "event_seq": 2,
                        "quote": "read_file",
                        "reason": "开工前未调 cortex_preflight",
                        "blame_type": "recall_missing",
                    },
                ],
            }
            return json.dumps(payload, ensure_ascii=False), {"prompt_tokens": 300, "cached_tokens": 120, "completion_tokens": 90, "total_tokens": 390}

        out = watchdog.evaluate_session(db, "antigravity:test-wd-001", force=True, llm_caller=fake_llm)
        assert out["ok"] is True
        assert out["rejected_hallucinations"] == 1
        assert len(out["created_alerts"]) == 2
        assert out["rule_lights"]["rule:no_fake_verification"]["status"] == "violated"
        assert "rule:destructive_confirm" not in out["rule_lights"]

        # Mark one alert as false_positive and verify red light clears & counter increments
        alert_id = out["created_alerts"][0]["id"]
        fb = watchdog.mark_alert_feedback(db, alert_id, "false_positive")
        assert fb["user_feedback"] == "false_positive"

        # Refresh brain resets rolling_summary & increments refresh_count
        refreshed = watchdog.refresh_session_brain(db, "antigravity:test-wd-001")
        assert refreshed["refresh_count"] == 1
        assert refreshed["rolling_summary"] == ""
    finally:
        db.close()


def test_review_packet_mcp_roundtrip_and_patch_apply(tmp_path: Path) -> None:
    db = _make_sample_db(tmp_path)
    try:
        watchdog.seed_rules_from_cortex(db)
        pkt = call_local_tool(db, "cortex_watchdog_review_packet", {"session_id": "antigravity:test-wd-001"})
        assert pkt["ok"] is True
        rid = pkt["review"]["id"]
        assert "CortexWatch 强模型深度复盘案卷" in pkt["review"]["packet_markdown"]

        sub = call_local_tool(
            db,
            "cortex_watchdog_submit_review",
            {
                "review_id": rid,
                "reviewer_agent": "codex",
                "root_cause": "未先运行 atlas_probe 查端口占用",
                "reflection_summary": "遇到端口冲突先跑 atlas_probe 再动代码",
                "delta_patches": [
                    {
                        "op": "ADD",
                        "title": "端口报错先跑 atlas_probe",
                        "category": "sop",
                        "when_trigger": "出现 EADDRINUSE 时",
                        "rule_text": "立即执行 python scripts/diag/atlas_probe.py 定位占用进程",
                        "code_anchor": "atlas_probe.py",
                        "severity": "warn",
                    }
                ],
            },
        )
        assert sub["review"]["status"] == "submitted"
        applied = watchdog.apply_review_patches(db, rid)
        assert applied["ok"] is True
        assert applied["review"]["status"] == "applied"
        rules = watchdog.list_rules(db, q="atlas_probe")
        assert any(r["title"] == "端口报错先跑 atlas_probe" for r in rules)
    finally:
        db.close()
