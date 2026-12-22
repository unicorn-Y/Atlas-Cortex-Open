from __future__ import annotations

import os
import socket
import threading
import time
from typing import Any

from .adapters import ADAPTERS
from .db import CortexDB
from .dlp import redact_text

_SYNC_LOCK = threading.Lock()


def run_sync(
    db: CortexDB,
    agents: list[str] | None = None,
    days: int = 30,
    max_per_agent: int = 120,
    device_id: str | None = None,
) -> dict[str, Any]:
    """执行本机增量同步：只读取各源新产生/有更新的会话，绝不修改原始库。"""
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "同步正在进行中，请稍候"}

    t0 = time.perf_counter()
    dev = device_id or socket.gethostname() or "desktop-main"
    since_ts = (time.time() - days * 86400) if days > 0 else 0.0
    target_agents = agents or list(ADAPTERS.keys())
    summary: dict[str, Any] = {}

    try:
        for agent_name in target_agents:
            fn = ADAPTERS.get(agent_name)
            if not fn:
                continue
            a0 = time.perf_counter()
            added = 0
            ev_total = 0
            redacted_total = 0
            committed = (0, 0, 0)
            source_path = ""
            err_msg = ""
            try:
                existing = db.get_existing_updated_map(agent_name)
                source_path, gen = fn(
                    device_id=dev,
                    existing_updated=existing,
                    since_ts=since_ts,
                    max_sessions=max_per_agent,
                )
                for sess in gen:
                    try:
                        ec, rc = db.upsert_session(sess, enqueue_push=bool(os.environ.get("ATLAS_CORTEX_HUB_URL")))
                    except ValueError as exc:
                        if "another device" in str(exc):
                            continue
                        raise
                    if not ec:
                        continue
                    added += 1
                    ev_total += ec
                    redacted_total += rc
                    db.conn.commit()
                    committed = (added, ev_total, redacted_total)
                db.conn.commit()
                committed = (added, ev_total, redacted_total)
                db.update_watermark(agent_name, source_path=source_path, status="ok")
            except Exception as exc:
                db.conn.rollback()
                added, ev_total, redacted_total = committed
                err_msg = redact_text(str(exc), 300) or type(exc).__name__
                db.update_watermark(agent_name, source_path=source_path, status="error", last_error=err_msg)

            now = time.time()
            with db.conn:
                db.conn.execute("""INSERT INTO sync_health(source_agent,last_attempt_at,last_success_at,last_error,consecutive_failures)
                    VALUES(?,?,?,?,?) ON CONFLICT(source_agent) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,
                    last_success_at=CASE WHEN excluded.last_error='' THEN excluded.last_success_at ELSE sync_health.last_success_at END,
                    last_error=excluded.last_error,consecutive_failures=CASE WHEN excluded.last_error='' THEN 0
                        ELSE sync_health.consecutive_failures+1 END""", (agent_name,now,0 if err_msg else now,err_msg,int(bool(err_msg))))
            summary[agent_name] = {
                "sessions_synced": added,
                "events_synced": ev_total,
                "redactions": redacted_total,
                "elapsed_s": round(time.perf_counter() - a0, 2),
                "error": err_msg,
            }

        return {
            "ok": all(not result["error"] for result in summary.values()),
            "device_id": dev,
            "days": days,
            "max_per_agent": max_per_agent,
            "elapsed_s": round(time.perf_counter() - t0, 2),
            "results": summary,
            "stats": db.get_stats(),
        }
    finally:
        _SYNC_LOCK.release()
