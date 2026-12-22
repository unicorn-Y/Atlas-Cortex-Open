"""Offline paired evaluation. No model, command, URL, or client-supplied code is executed.

A trusted local runner can supply evaluator(case, arm) -> trace, or stage one JSON
file per case under <db parent>/harness-eval-traces/<receipt_key>.json:
{"receipt_key": ..., "cohort": "<model+runner+config revision>", "trace": {"observed": {...}, "success": true,
 "llm_calls": 3, "tokens": 210}}. Use the receipt_key in missing_evidence.
Keys bind the complete case, harness content, snapshot, model and disabled rule.
Turn count means one model invocation (ab_eval.llm_calls), not a user message.
Use --ab-gate BEFORE AFTER or --sunset-audit MODEL to obtain missing keys.
Then supply locally measured receipts with --import-receipts FILE.jsonl on that same command.
Pass/fail is checked against the frozen expected observation, not the runner flag
alone. An unavailable or incomplete arm never authorizes promotion or retirement.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
import math
import os
import tempfile
from pathlib import Path
from statistics import mean, median

from atlas.evals.ab_eval import normalize_trace


def _digest(obj):
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _cases(cases):
    if cases is None:
        path = Path(__file__).with_name("golden_cases.json")
        cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    cases = list(cases)
    if not 1 <= len(cases) <= 1000:
        raise ValueError("one to 1000 cases required")
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("expected"), dict) or not case["expected"]:
            raise ValueError("case must specify structured expected observations")
        if not isinstance(case.get("id"), str) or not case["id"] or case["id"] in seen:
            raise ValueError("missing or duplicate case id")
        seen.add(case["id"])
    return cases


def _snapshot(db, snapshot_id):
    row = db.conn.execute("SELECT payload_json FROM harness_snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
    if not row:
        raise KeyError("unknown snapshot")
    return json.loads(row[0])


def _arm(snapshot_id, payload, model="", disabled=""):
    return {"snapshot_id": snapshot_id, "payload": payload, "model": model, "disabled_rule_id": disabled}


def _integer(value):
    return type(value) is int and 0 <= value <= 10**12


def _measure(db, cases, arm, evaluator):
    scores, missing = {}, []
    identity = {k: v for k, v in arm.items() if k != "payload"}
    identity["payload_digest"] = _digest(arm["payload"])
    for case in cases:
        key = _digest({"v": 1, "case": case, "arm": identity})
        try:
            if evaluator is None:
                path = Path(db.db_path).parent / "harness-eval-traces" / (key + ".json")
                if path.stat().st_size > 128 * 1024:
                    raise ValueError("receipt too large")
                receipt = json.loads(path.read_text(encoding="utf-8"))
                if receipt.get("receipt_key") != key:
                    raise ValueError("mismatched receipt")
                cohort = receipt.get("cohort")
                if not isinstance(cohort, str) or not cohort.strip() or len(cohort) > 200:
                    raise ValueError("missing measurement cohort")
                raw = receipt["trace"]
            else:
                raw = evaluator(deepcopy(case), deepcopy(arm))
                cohort = "supplied-evaluator"
            turns = raw.get("llm_calls", raw.get("turns"))
            tokens = raw.get("tokens")
            if tokens is None and all(_integer(raw.get(k)) for k in ("tokens_in", "tokens_out")):
                tokens = raw["tokens_in"] + raw["tokens_out"]
            if not (_integer(turns) and _integer(tokens) and isinstance(raw.get("observed"), dict)
                    and isinstance(raw.get("success"), bool)):
                raise ValueError("incomplete observations")
            # Follow ab_eval success/llm_calls conventions; measure actual token counts separately.
            trace = normalize_trace({**raw, "llm_calls": turns})
            observed = raw["observed"]
            passed = trace["success"] and all(k in observed and _digest(observed[k]) == _digest(v)
                                               for k, v in case["expected"].items())
            scores[case["id"]] = {"passed": passed, "turns": turns, "tokens": tokens, "cohort": cohort}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            missing.append({"case_id": case["id"], "receipt_key": key})
    return scores, missing


def _summary(scores):
    values = list(scores.values())
    return {"n": len(values), "pass_rate": mean(v["passed"] for v in values) if values else None,
            "median_turns": median(v["turns"] for v in values) if values else None,
            "avg_tokens": mean(v["tokens"] for v in values) if values else None}


def _inflates(before, after):
    return 5 * after > 6 * before and not math.isclose(5 * after, 6 * before)


def _compare(cases, left, right):
    base, cand = _summary(left), _summary(right)
    result = {"approved": False, "baseline": base, "candidate": cand, "bureaucracy_regression": None,
              "regressions": [], "reason": "missing_evidence"}
    if len(left) != len(cases) or len(right) != len(cases):
        return result
    cohorts = {v["cohort"] for scores in (left, right) for v in scores.values()}
    if len(cohorts) != 1:
        result["reason"] = "incomparable_measurement_cohorts"
        return result
    reg = result["regressions"]
    for key, a in left.items():
        b = right[key]
        if (a["passed"] and not b["passed"]) or any(_inflates(a[f], b[f]) for f in ("turns", "tokens")):
            reg.append({"case_id": key, "baseline": a, "candidate": b})
    delta_count = sum(v["passed"] for v in right.values()) - sum(v["passed"] for v in left.values())
    bureaucracy = (100 * delta_count < 2 * len(cases)
                   and any(_inflates(base[f], cand[f]) for f in ("median_turns", "avg_tokens")))
    reason = ("pass_rate_drop" if delta_count < 0 else "bureaucracy_regression" if bureaucracy
              else "no_passing_cases" if not cand["pass_rate"] else "passed")
    result.update(approved=reason == "passed", reason=reason, bureaucracy_regression=bureaucracy)
    return result


def run_harness_ab_gate(db, baseline_snapshot_id, candidate_snapshot_id, cases=None, evaluator=None):
    cases = _cases(cases)
    a, missing_a = _measure(db, cases, _arm(baseline_snapshot_id, _snapshot(db, baseline_snapshot_id)), evaluator)
    b, missing_b = _measure(db, cases, _arm(candidate_snapshot_id, _snapshot(db, candidate_snapshot_id)), evaluator)
    return {"ok": True, "evaluation_mode": "local_receipt_replay" if evaluator is None else "supplied_evaluator",
            "case_count": len(cases), "missing_evidence": {"baseline": missing_a, "candidate": missing_b},
            **_compare(cases, a, b)}


def run_model_sunset_audit(db, target_model, cases=None, evaluator=None):
    from .memory_hygiene import capture_harness_payload

    if not isinstance(target_model, str) or not target_model.strip():
        raise ValueError("nonempty target model required")
    target_model = target_model.strip()
    cases = _cases(cases)
    frozen = capture_harness_payload(db)
    # Both arms use the same raw harness. The runner must compile the brief
    # from that arm, never reuse a previously compiled prompt.
    frozen = dict(frozen)
    frozen.pop("brief", None)
    rules = [r for r in frozen["rules"] if r.get("status", "active") == "active"
             and r.get("created_under_model") and r["created_under_model"] != target_model]
    before, missing = _measure(db, cases, _arm("current", frozen, target_model), evaluator) if rules else ({}, [])
    candidates, audits = [], []
    for rule in sorted(rules, key=lambda r: r["id"]):
        # Removed only in the evaluator input. No mutation, even temporarily, of the live database.
        rid = rule["id"]
        overlay = deepcopy(frozen)
        overlay["rules"] = [r for r in overlay["rules"] if r["id"] != rid]
        alt, absent = _measure(db, cases, _arm("current", overlay, target_model, rid), evaluator)
        result = _compare(cases, before, alt)
        lost = any(before[k]["passed"] and not alt[k]["passed"] for k in alt if k in before)
        retire = (result["approved"] and not lost and result["candidate"]["avg_tokens"] < result["baseline"]["avg_tokens"])
        audits.append({"rule_id": rid, "retire": retire, "missing_evidence": absent, **result})
        if retire:
            candidates.append(rid)
    return {"ok": True, "model": target_model, "retire_candidates": candidates, "audits": audits,
            "baseline_missing_evidence": missing, "state_changed": False,
            "evaluation_mode": "local_receipt_replay" if evaluator is None else "supplied_evaluator"}


def _missing(result):
    absent = result.get("missing_evidence", {})
    if isinstance(absent, dict):
        return [m for items in absent.values() for m in items] + result.get("baseline_missing_evidence", []) + [
            m for audit in result.get("audits", []) for m in audit["missing_evidence"]]
    raise ValueError("invalid receipt plan")


def import_receipts(db, result, source):
    """Ingest only observations requested by this exact, trusted local plan; never overwrite receipts."""
    allowed = {m["receipt_key"]: m["case_id"] for m in _missing(result)}
    if source.stat().st_size > 8 * 1024**2:
        raise ValueError("receipt batch too large")
    pending = {}
    for line in source.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        if len(line.encode()) > 128 * 1024:
            raise ValueError("receipt too large")
        obj = json.loads(line)
        k = obj["receipt_key"]
        if k not in allowed or k in pending or obj.get("case_id") != allowed[k]:
            raise ValueError("unexpected or duplicate receipt binding")
        raw, cohort = obj.get("trace"), obj.get("cohort")
        if not isinstance(raw, dict) or not isinstance(cohort, str) or not 1 <= len(cohort.strip()) <= 200:
            raise ValueError("trace and fixed measurement cohort required")
        if (not isinstance(raw.get("observed"), dict) or type(raw.get("success")) is not bool or
                not _integer(raw.get("llm_calls", raw.get("turns"))) or not (_integer(raw.get("tokens"))
                or all(_integer(raw.get(f)) for f in ("tokens_in", "tokens_out")))):
            raise ValueError("incomplete measurement")
        pending[k] = line
    if not pending:
        raise ValueError("no receipts to import")
    directory = Path(db.db_path).parent / "harness-eval-traces"
    directory.mkdir(exist_ok=True)
    for key, line in pending.items():
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as fp:
            tmp = Path(fp.name)
            try:
                fp.write(line.encode())
            except BaseException:
                fp.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.link(tmp, directory / (key + ".json"))  # atomic publication, no replacement
        finally:
            tmp.unlink(missing_ok=True)
    return len(pending)


def main(argv=None):
    from .db import CortexDB

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--sunset-audit", metavar="TARGET_MODEL")
    action.add_argument("--ab-gate", nargs=2, metavar=("BEFORE", "AFTER"))
    parser.add_argument("--import-receipts", type=Path, help="trusted local JSONL; never accepted via REST")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error("an existing Cortex database is required")
    db = CortexDB(args.db, read_only=True)
    try:
        def evaluate():
            if args.ab_gate:
                return run_harness_ab_gate(db, *args.ab_gate)
            return run_model_sunset_audit(db, args.sunset_audit)
        result = evaluate()
        if args.import_receipts:
            try:
                written = import_receipts(db, result, args.import_receipts)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                parser.error(str(exc))
            result = evaluate()
            result["imported_receipts"] = written
        print(json.dumps(result, ensure_ascii=True))
        return 2 if _missing(result) or (args.ab_gate and not result["approved"]) else 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
