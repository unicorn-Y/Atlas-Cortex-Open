"""Frozen fault-class contract, paired trace replay, counterfactuals and real in-process REST."""
import hashlib
import json
import secrets
import subprocess
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import cortex_router as router
from atlas.cortex import eval_gate as g, memory_hygiene as h, watchdog
from atlas.cortex.db import CortexDB
from atlas.origin_guard import OriginGuard

pytestmark = pytest.mark.unit


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "memory.sqlite"
    monkeypatch.setenv("ATLAS_CORTEX_DB", str(path))
    monkeypatch.delenv("ATLAS_CORTEX_HUB_URL", raising=False)
    instance = CortexDB(path)
    monkeypatch.setattr(router, "_DB_INSTANCE", instance)
    yield instance
    instance.close()


def capture(db, label):
    return h.export_harness_snapshot(db, label=label)["snapshot_id"]


def rule(db, key, model):
    return watchdog.upsert_rule(db, {"id": key, "title": key, "rule_text": "fixture guidance " + key,
                                    "created_under_model": model})


def trace(case, turns=5, tokens=100, ok=True):
    # A synthetic observed run for testing the scorer; never represented as a live model.
    return {"observed": dict(case["expected"]), "llm_calls": turns, "tokens": tokens, "success": ok}


def test_frozen_suite_and_missing_receipts_fail_closed(db):
    cases = g._cases(None)
    assert len(cases) == len({c["id"] for c in cases}) == 16
    assert all(c["description"] and c["input"] and c["expected"] for c in cases)
    baseline = capture(db, "before")
    rule(db, "new-rule", "fixture")
    candidate = capture(db, "after")
    r = g.run_harness_ab_gate(db, baseline, candidate)
    assert r["reason"] == "missing_evidence" and not r["approved"] and r["case_count"] == 16
    assert r["baseline"]["pass_rate"] is None
    assert len(r["missing_evidence"]["baseline"]) == len(r["missing_evidence"]["candidate"]) == 16
    receipt_dir = db.db_path.parent / "harness-eval-traces"
    expected = {c["id"]: c for c in cases}
    lines = []
    for miss in r["missing_evidence"].values():
        for m in miss:
            key, case = m["receipt_key"], expected[m["case_id"]]
            lines.append(json.dumps({"receipt_key":key, "case_id":case["id"], "cohort":"fixture-v1", "trace":trace(case)}))
    raw = db.db_path.parent / "measured-fixture.jsonl"
    raw.write_text("\n".join(lines), encoding="utf-8")
    cli = subprocess.run([sys.executable, "-m", "atlas.cortex.eval_gate", "--db", str(db.db_path),
                          "--ab-gate", baseline, candidate, "--import-receipts", str(raw)],
                         capture_output=True, text=True, timeout=20)
    assert cli.returncode == 0 and json.loads(cli.stdout)["imported_receipts"] == 32
    approved = g.run_harness_ab_gate(db, baseline, candidate)
    assert approved["approved"] and approved["candidate"] == {
        "n": 16, "pass_rate": 1, "median_turns": 5, "avg_tokens": 100}
    key = r["missing_evidence"]["candidate"][0]["receipt_key"]
    path = receipt_dir / (key + ".json")
    receipt = json.loads(path.read_text())
    receipt["cohort"] = "different-runner"
    path.write_text(json.dumps(receipt))
    assert g.run_harness_ab_gate(db, baseline, candidate)["reason"] == "incomparable_measurement_cohorts"
    # A wrong or copied receipt cannot fill the missing arm.
    key = r["missing_evidence"]["candidate"][0]["receipt_key"]
    (receipt_dir / (key + ".json")).write_text(json.dumps({"receipt_key": "other", "trace": trace(cases[0])}))
    assert not g.run_harness_ab_gate(db, baseline, candidate)["approved"]


@pytest.mark.parametrize("turns,tokens,lose,approved,reason", [
    (6, 120, False, True, "passed"),  # exactly +20% is not above the threshold
    (7, 100, False, False, "bureaucracy_regression"),
    (5, 121, False, False, "bureaucracy_regression"),
    (1, 10, True, False, "pass_rate_drop"),
])
def test_gate_quality_and_efficiency_thresholds(db, turns, tokens, lose, approved, reason):
    a = capture(db, "a")
    rule(db, "gate-fixture", "old")
    b = capture(db, "b")
    def run(case, arm):
        if arm["snapshot_id"] == a:
            return trace(case)
        t = trace(case, turns, tokens)
        if lose and case["id"] == "port-owner":
            t["observed"]["decision"] = "wrong"
        return t
    result = g.run_harness_ab_gate(db, a, b, evaluator=run)
    assert (result["approved"], result["reason"]) == (approved, reason)
    assert bool(result["regressions"]) == (not approved)


def test_two_point_improvement_and_malformed_observations(db):
    a = capture(db, "a")
    rule(db, "gain-fixture", "old")
    b = capture(db, "b")
    cases = [{"id": str(i), "expected": {"wanted": True}} for i in range(50)]
    def run(c, arm):
        return trace(c, 9, 500) if arm["snapshot_id"] == b else trace(c, ok=c["id"] != "0")
    assert g.run_harness_ab_gate(db, a, b, cases, run)["approved"]
    incomplete = g.run_harness_ab_gate(db, a, b, cases[:1], lambda *args: {"success": True})
    assert not incomplete["approved"] and incomplete["reason"] == "missing_evidence"
    with pytest.raises(ValueError):
        g.run_harness_ab_gate(db, a, b, [cases[0], cases[0]], run)


def test_sunset_uses_independent_overlay_and_preserves_database(db):
    for key, model in (("redundant", "old"), ("necessary", "old"), ("keep-current", "new"), ("untagged", "")):
        rule(db, key, model)
    before = [tuple(row) for row in db.conn.execute("SELECT * FROM watchdog_rules ORDER BY id")]
    seen = set()
    def run(case, arm):
        ids = {r["id"] for r in arm["payload"]["rules"]}
        disabled = arm["disabled_rule_id"]
        assert arm["model"] == "new" and "brief" not in arm["payload"]
        assert ("necessary" in ids) == (disabled != "necessary")
        assert ("redundant" in ids) == (disabled != "redundant")
        seen.add(disabled)
        return trace(case, tokens=80 if disabled else 100, ok=disabled != "necessary")
    r = g.run_model_sunset_audit(db, "new", evaluator=run)
    assert r["retire_candidates"] == ["redundant"] and not r["state_changed"]
    assert seen == {"", "redundant", "necessary"}
    assert before == [tuple(row) for row in db.conn.execute("SELECT * FROM watchdog_rules ORDER BY id")]
    cli = subprocess.run([sys.executable, "-m", "atlas.cortex.eval_gate", "--db", str(db.db_path),
                          "--sunset-audit", "new"], capture_output=True, text=True, timeout=20)
    assert cli.returncode == 2 and json.loads(cli.stdout)["retire_candidates"] == []


NEW_ROUTES = {
    "GET /api/cortex/triage", "POST /api/cortex/audit/weekly", "GET /api/cortex/roi/report",
    "POST /api/cortex/watchdog/rules/demote-noisy", "POST /api/cortex/hygiene/patch",
    "POST /api/cortex/hygiene/check-anchors", "POST /api/cortex/hygiene/ttl-decay",
    "GET /api/cortex/snapshots", "POST /api/cortex/snapshots/export",
    "POST /api/cortex/snapshots/{snapshot_id}/rollback", "POST /api/cortex/eval/ab-gate",
    "POST /api/cortex/eval/sunset-audit", "POST /api/cortex/sync/harness",
}


def test_exact_original_route_contract_78_http_plus_websocket():
    observed = set()
    for r in router.router.routes:
        for verb in getattr(r, "methods", None) or ["WEBSOCKET"]:
            observed.add(verb + " " + r.path)
    assert NEW_ROUTES <= observed
    prior = sorted(observed - NEW_ROUTES)
    assert len(prior) == 79
    assert hashlib.sha256("\n".join(prior).encode()).hexdigest() == (
        "656f337f80b64b0f0d1dfd1192502b40016902d6359864fcb5bfbbfcf23b2ed6")


def test_real_guarded_rest_roundtrip(db, monkeypatch):
    app = FastAPI()
    app.add_middleware(OriginGuard, extra_origins=lambda: ())
    app.include_router(router.router)
    transport, hub = secrets.token_hex(12), secrets.token_hex(12)
    monkeypatch.setenv("ATLAS_API_TOKEN", transport)
    monkeypatch.setenv("ATLAS_CORTEX_HUB_TOKEN", hub)
    base = "/api/cortex"
    with TestClient(app, client=("127.0.0.1", 18181), headers={"X-Atlas-Api-Token": transport}) as client:
        assert client.get(base + "/triage").status_code == 403
        assert client.post(base + "/sync/harness", json={}).status_code == 403
        client.headers.update({"Authorization": "Bearer " + hub})
        assert client.get(base + "/triage").json()["flagged"] == []
        assert client.post(base + "/audit/weekly", json={}).json()["redacted"]
        assert "weekly_trends" in client.get(base + "/roi/report").json()
        assert client.post(base + "/watchdog/rules/demote-noisy", json={}).json()["count"] == 0
        saved = client.post(base + "/world-state", json={"key":"demo","name":"Demo", "summary":"before"})
        assert saved.status_code == 200
        original = client.post(base + "/snapshots/export", json={"label":"before"}).json()["snapshot_id"]
        body = {"kind":"entity", "key":"demo", "patch_fields":{"summary":"after"}, "reason":"fixture"}
        assert client.post(base + "/hygiene/patch", json=body).json()["changed"]
        assert client.post(base + "/hygiene/check-anchors", json={}).json()["ok"]
        assert client.post(base + "/hygiene/ttl-decay", json={}).json()["archived_count"] == 0
        changed = client.post(base + "/snapshots/export", json={"label":"after"}).json()["snapshot_id"]
        assert len(client.get(base + "/snapshots").json()["items"]) == 2
        pair = {"baseline_snapshot_id":original, "candidate_snapshot_id":changed}
        assert not client.post(base + "/eval/ab-gate", json=pair).json()["approved"]
        assert client.post(base + "/eval/sunset-audit", json={"target_model":"new"}).json()["retire_candidates"] == []
        assert client.post(base + "/snapshots/" + original + "/rollback", json={}).json()["restored_snapshot_id"] == original
        assert db.conn.execute("SELECT summary FROM world_entities WHERE key='demo'").fetchone()[0] == "before"
        assert client.post(base + "/snapshots/export", json={"out_dir":"unowned"}).status_code == 422
        assert client.post(base + "/hygiene/check-anchors", json={"base_dir":"unowned"}).status_code == 422
        assert client.post(base + "/eval/ab-gate", json={**pair, "evaluator":"untrusted"}).status_code == 422
        assert client.post(base + "/snapshots/unknown/rollback", json={}).status_code in (404, 422)



def test_real_authenticated_hub_replica_and_paged_mcp(db, monkeypatch, tmp_path):
    from contextlib import closing
    from atlas.cortex import sync_daemon, world_state
    app = FastAPI()
    app.add_middleware(OriginGuard, extra_origins=lambda: ())
    app.include_router(router.router)
    token, hub = secrets.token_hex(12), secrets.token_hex(12)
    monkeypatch.setenv("ATLAS_API_TOKEN", token)
    monkeypatch.setenv("ATLAS_CORTEX_HUB_TOKEN", hub)
    auth = {"X-Atlas-Api-Token": token, "Authorization": "Bearer " + hub}
    with TestClient(app, client=("127.0.0.1", 18333), headers=auth) as client:
        world_state.upsert_world_entity(db, {"key":"fixture-node", "name":"Fixture"})
        def transport(path, body):
            resp = client.post(path, json=body)
            resp.raise_for_status()
            return resp.json()
        with closing(CortexDB(tmp_path / "spoke" / "cache.sqlite")) as spoke:
            assert not sync_daemon.sync_harness_delta(spoke, transport=transport)["degraded"]
            assert world_state.list_world_entities(spoke)[0]["key"] == "fixture-node"
            world_state.revoke_world_entity(spoke, "fixture-node")
            assert not sync_daemon.sync_harness_delta(spoke, transport=transport)["degraded"]
            assert not world_state.list_world_entities(db) and not world_state.list_world_entities(spoke)
        assert client.post("/api/cortex/sync/harness",json={"records":[]}).status_code == 422
        def rpc(method, params):
            return client.post("/mcp/cortex",json={"jsonrpc":"2.0","method":method,"id":3,"params":params}).json()
        first = rpc("tools/list", {})["result"]
        page = rpc("tools/list", {"cursor":first["nextCursor"]})["result"]
        again = rpc("tools/list", {"cursor":first["nextCursor"]})["result"]
        assert page == again and "nextCursor" not in page
        assert len(first["tools"]) == 15 and len({t["name"] for t in first["tools"] + page["tools"]}) == 21
        assert rpc("tools/list", {"cursor":"unknown"})["error"]["code"] == -32602
        assert not rpc("tools/call", {"name":"cortex_weekly_audit","arguments":{}})["result"]["isError"]
        assert rpc("tools/call", {"name":"cortex_safe_shell","arguments":{"operation":"version"}})["result"]["isError"]
