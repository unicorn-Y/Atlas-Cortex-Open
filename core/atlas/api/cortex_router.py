"""FastAPI REST (`/api/cortex/*`) + Streamable-HTTP MCP (`/mcp/cortex`) for Atlas Cortex unified memory."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import secrets
import time
from datetime import datetime, timedelta
import threading
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pathlib import Path

from atlas.cortex import dream_engine, living_profile, open_loops, procedures, reflection, watchdog, world_state
from atlas.cortex.mcp_stdio import mcp_tool_result
from atlas.cortex.sync_daemon import ensure_fresh_sync
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from atlas.cortex.db import CortexDB, resolve_db_path
from atlas.cortex.experience import (
    MCP_INSTRUCTIONS,
)
from atlas.cortex.experience import lookup, refresh_index, review
from atlas.cortex.projects import get_handoff, list_projects, set_focus
from atlas.cortex.habits_sync import (
    apply_sync,
    create_habit,
    delete_habit,
    get_habit_history,
    list_habits,
    preview_sync,
    update_habit,
)
from atlas.cortex.ingest import run_sync
from atlas.cortex.journals import (
    TZ_CN, generate_journal_with_llm,
    get_journal_for_date,
    list_journals_overview,
    upsert_journal,
)
from atlas.cortex.models import UnifiedEvent, UnifiedSession

router = APIRouter(tags=["cortex"])

_DB_LOCK = threading.Lock()
_DB_INSTANCE: CortexDB | None = None
MCP_PROTOCOL_VERSION = "2024-11-05"


def get_cortex_db() -> CortexDB:
    global _DB_INSTANCE
    if _DB_INSTANCE is None:
        _DB_INSTANCE = CortexDB(resolve_db_path())
    return _DB_INSTANCE


def _allow_hub(request: Request) -> None:
    # OriginGuard still authenticates the transport. Never infer the peer from
    # a header or follow a client-provided callback URL.
    try:
        local = bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
    except ValueError:
        local = False
    token = os.environ.get("ATLAS_CORTEX_HUB_TOKEN", "")
    if local and not token:
        return
    expected = ("Bearer " + token).encode()
    if not token or not secrets.compare_digest(request.headers.get("authorization", "").encode(), expected):
        raise HTTPException(403, "Hub authentication required")


def _invoke(fn, *args, **kwargs):
    with _DB_LOCK:
        try:
            return fn(get_cortex_db(), *args, **kwargs)
        except KeyError as exc:
            raise HTTPException(404, "记录不存在") from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, "字段或状态无效") from exc


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _ScopedMemory(_Body):
    scope: Literal["global", "workspace", "tool"] = "global"
    scope_value: str = Field(default="", max_length=240)
    created_under_model: str = Field(default="", max_length=160)
    code_anchor: str = Field(default="", max_length=500)


class Entity(_ScopedMemory):
    key: str = Field(min_length=1, max_length=160)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    kind: str = Field(default="other", max_length=80)
    aliases: list[str] = Field(default_factory=list, max_length=40)
    summary: str = Field(default="", max_length=2000)


class ProcedureBody(_ScopedMemory):
    key: str = Field(min_length=1, max_length=160)
    title: str = Field(min_length=1, max_length=180)
    summary: str = Field(min_length=1, max_length=1000)
    triggers: list[str] = Field(default_factory=list, max_length=30)
    command: str = Field(default="", max_length=600)
    steps: list[str] = Field(default_factory=list, max_length=20)
    pitfalls: list[str] = Field(default_factory=list, max_length=20)
    verify: str = Field(default="", max_length=500)
    workspace: str = Field(default="", max_length=240)
    status: Literal["active", "archived"] = "active"


class Section(_Body):
    key: Literal["work_patterns", "life_vignettes", "thinking_style", "active_loops"]
    content: str | None = Field(default=None, max_length=16000)
    locked: bool | None = None


class Loop(_Body):
    text: str = Field(min_length=1, max_length=2000)
    source_date: str = Field(default="", max_length=10)


class StateChange(_Body):
    id: str = Field(min_length=1, max_length=150)
    status: str = Field(min_length=1, max_length=20)


class Revoke(_Body):
    target_type: str = Field(min_length=1, max_length=60)
    target_key: str = Field(min_length=1, max_length=300)
    reason: str = Field(default="", max_length=1000)
    superseded_by: str = Field(default="", max_length=300)


@router.get("/api/cortex/recent")
def recent(hours: int = Query(24, ge=1, le=8760), agent: str = "all", workspace: str = "",
           limit: int = Query(15, ge=1, le=100), tail_events: int = Query(3, ge=0, le=30)):
    with _DB_LOCK:
        db = get_cortex_db()
        ensure_fresh_sync(db)
        return db.get_recent_sessions(hours, agent, workspace, limit, tail_events)


@router.get("/api/cortex/sync/health")
def sync_health(request: Request):
    with _DB_LOCK:
        db = get_cortex_db()
        health = db.get_sync_health()
        notices = []
        if getattr(request.app.state, "cortex_sync_start_error", ""):
            notices.append({"key": "daemon", "reason": "后台同步未能启动", "action": "sync"})
        for row in health["items"]:
            agent = row["source_agent"]
            if row.get("consecutive_failures", 0) >= 2:
                err = (row.get("last_error") or "").casefold()
                if "permission" in err:
                    cause = "无权读取来源"
                elif "locked" in err:
                    cause = "来源数据库被占用"
                elif any(word in err for word in ("json", "expecting", "malformed", "parse")):
                    cause = "来源记录解析失败"
                else:
                    cause = "读取或处理来源记录失败"
                notices.append({"key": "sync:" + agent, "reason": f"{agent}：{cause}（连续 {row['consecutive_failures']} 次）", "action": "sync"})
            since = row.get("hub_error_since")
            if row.get("hub_last_error") and since and time.time() - since > 600:
                notices.append({"key": "hub:" + agent, "reason": "主脑超过 10 分钟未确认增量，仍有数据待补推", "action": "sync"})
        yesterday = (datetime.now(TZ_CN).date() - timedelta(days=1)).isoformat()
        has_jf = db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cortex_journal_failures'"
        ).fetchone()
        if has_jf and db.conn.execute("SELECT 1 FROM cortex_journal_failures WHERE day=?", (yesterday,)).fetchone():
            notices.append({"key": "journal:" + yesterday, "reason": "昨日日记生成失败", "action": "journal", "day": yesterday})
        daemon = getattr(request.app.state, "cortex_sync_daemon", None)
        daemon_running = bool(daemon and getattr(daemon, "thread", None) and daemon.thread.is_alive())
        autostart_entries = _detect_autostart_entries()
        runtime = {
            "mode": "spoke" if os.environ.get("ATLAS_CORTEX_HUB_URL") else "hub",
            "daemon_running": daemon_running,
            "interval_sec": int(getattr(daemon, "interval", 60)) if daemon else 60,
            "autostart_configured": len(autostart_entries) > 0,
            "autostart_entries": autostart_entries,
        }
        return {"ok": True, **health, "notices": notices, "runtime": runtime}


def _detect_autostart_entries() -> list[str]:
    try:
        import winreg
        found: list[str] = []
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            idx = 0
            while True:
                try:
                    name, _, _ = winreg.EnumValue(key, idx)
                    if str(name).startswith("AtlasCortex"):
                        found.append(str(name))
                    idx += 1
                except OSError:
                    break
        return sorted(found)
    except Exception:
        return []


def _journal_health(day: str, failed: bool):
    if day not in {datetime.now(TZ_CN).date().isoformat(), (datetime.now(TZ_CN).date() - timedelta(days=1)).isoformat()}:
        return
    with _DB_LOCK, get_cortex_db().conn as c:
        c.execute("CREATE TABLE IF NOT EXISTS cortex_journal_failures(day TEXT PRIMARY KEY)")
        c.execute("DELETE FROM cortex_journal_failures WHERE day < ?", ((datetime.now(TZ_CN).date()-timedelta(days=1)).isoformat(),))
        c.execute("INSERT OR IGNORE INTO cortex_journal_failures(day) VALUES (?)" if failed
                  else "DELETE FROM cortex_journal_failures WHERE day=?", (day,))


@router.post("/api/cortex/sync/retry")
def retry_sync(request: Request):
    state = request.app.state
    if getattr(state, "cortex_sync_start_error", ""):
        with _DB_LOCK:
            if getattr(state, "cortex_sync_start_error", ""):
                from atlas.cortex.sync_daemon import CortexSyncDaemon
                try:
                    state.cortex_sync_daemon = CortexSyncDaemon().start()
                    state.cortex_sync_start_error = ""
                except (RuntimeError, OSError) as exc:
                    raise HTTPException(503, "后台同步未能启动") from exc
    daemon = getattr(state, "cortex_sync_daemon", None)
    if daemon is None:
        raise HTTPException(503, "后台同步未启用")
    daemon.run_once()
    return sync_health(request)


@router.post("/api/cortex/sync/sanitize-metadata")
def sanitize_metadata():
    with _DB_LOCK:
        return {"ok": True, "sanitized": get_cortex_db().sanitize_existing_metadata()}


@router.get("/api/cortex/world-state")
def list_entities():
    return {"items": _invoke(world_state.list_world_entities)}


@router.put("/api/cortex/world-state")
@router.post("/api/cortex/world-state")
def upsert_entity(body: Entity):
    return _invoke(world_state.upsert_world_entity, body.model_dump(exclude_unset=True))


@router.delete("/api/cortex/world-state")
def revoke_entity(key: str = Query(min_length=1, max_length=160)):
    return _invoke(world_state.revoke_world_entity, key)


@router.get("/api/cortex/world-state/query")
def search_entities(q: str = Query(max_length=1000), limit: int = Query(8, ge=1, le=100)):
    return {"items": _invoke(world_state.query_world_entities, q, limit)}


@router.get("/api/cortex/world-state/{key:path}/history")
def entity_history(key: str):
    return {"items": _invoke(world_state.world_entity_history, key)}


@router.get("/api/cortex/procedures")
def list_procedures_api(workspace: str = Query(default="")):
    return {"items": _invoke(procedures.list_procedures, workspace)}


@router.put("/api/cortex/procedures")
@router.post("/api/cortex/procedures")
def upsert_procedure_api(body: ProcedureBody):
    return _invoke(procedures.upsert_procedure, body.model_dump(exclude_unset=True))


@router.delete("/api/cortex/procedures")
def revoke_procedure_api(key: str = Query(min_length=1, max_length=160)):
    return _invoke(procedures.revoke_procedure, key)


@router.get("/api/cortex/procedures/query")
def search_procedures_api(q: str = Query(max_length=1000), limit: int = Query(5, ge=1, le=50)):
    return {"items": _invoke(procedures.query_procedures, q, limit)}


@router.get("/api/cortex/procedures/{key:path}/history")
def procedure_history_api(key: str):
    return {"items": _invoke(procedures.procedure_history, key)}


@router.get("/api/cortex/profile")
def get_profile():
    return _invoke(living_profile.get_living_profile)


@router.put("/api/cortex/profile")
def put_profile(body: Section):
    return _invoke(living_profile.update_profile_section, body.key, content=body.content, locked=body.locked)


@router.post("/api/cortex/profile/synthesize")
def synthesize_profile(body: dict[str, Any] = Body(default_factory=dict)):
    llm_cfg = body.get("llm_config") if isinstance(body, dict) else None
    return _invoke(living_profile.synthesize_living_profile, llm_config=llm_cfg)


@router.get("/api/cortex/open-loops")
def list_loops(status: str | None = None):
    return {"items": _invoke(open_loops.list_open_loops, status=status)}


@router.post("/api/cortex/open-loops")
def add_loop(body: Loop):
    return _invoke(open_loops.add_open_loop, body.text, source_date=body.source_date)


@router.patch("/api/cortex/open-loops")
def update_loop(body: StateChange):
    return _invoke(open_loops.update_open_loop, body.id, body.status)


@router.get("/api/cortex/dreams")
def list_dreams(status: str | None = None):
    return {"items": _invoke(dream_engine.list_dreams, status=status)}


@router.post("/api/cortex/dreams")
def dream(body: dict[str, Any] = Body(default_factory=dict)):
    llm_cfg = body.get("llm_config") if isinstance(body, dict) else None
    return {"item": _invoke(dream_engine.generate_dream, llm_config=llm_cfg)}


@router.patch("/api/cortex/dreams")
def update_dream(body: StateChange):
    return _invoke(dream_engine.update_dream, body.id, body.status)


@router.get("/api/cortex/tombstones")
def tombstones():
    with _DB_LOCK:
        return {"items": get_cortex_db().list_tombstones()}


@router.post("/api/cortex/tombstones")
def revoke(body: Revoke):
    return _invoke(CortexDB.add_tombstone, **body.model_dump())


@router.delete("/api/cortex/tombstones")
def restore(id: int = Query(ge=1)):
    if not _invoke(CortexDB.restore_tombstone, id):
        raise HTTPException(404, "记录不存在")
    return {"ok": True}


@router.post("/api/cortex/backup")
def cortex_cold_backup(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    from atlas.cortex.cold_backup import create_cold_backup
    keep = int(body.get("keep_local", 14)) if isinstance(body, dict) else 14
    dry_run = bool(body.get("dry_run", False)) if isinstance(body, dict) else False
    with _DB_LOCK:
        db = get_cortex_db()
        return create_cold_backup(db.db_path, keep_local=keep, dry_run=dry_run)


# ------------------------------------------------------------------ REST API (/api/cortex/*)
@router.get("/api/cortex/health")
@router.get("/api/cortex/stats")
def cortex_health() -> dict[str, Any]:
    with _DB_LOCK:
        data = get_cortex_db().get_stats()
    return {"ok": True, **data}


@router.get("/api/cortex/experiences")
def cortex_experiences(q: str = Query("", max_length=6000), limit: int = Query(30, ge=1, le=200),
                       include_disabled: bool = False) -> dict[str, Any]:
    with _DB_LOCK:
        db = get_cortex_db()
        refresh_index(db)
        return lookup(db, q, limit, include_disabled=include_disabled)


@router.post("/api/cortex/experiences/search")
def cortex_experience_search(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    # Pasted diagnostics can include private paths. Keep them out of access-log URLs.
    q = body.get("query", "")
    offset = body.get("offset", 0)
    if not isinstance(q, str) or len(q)>100000 or type(offset) is not int or offset<0:
        raise HTTPException(status_code=400, detail="请缩短报错内容或检查分页")
    with _DB_LOCK:
        db = get_cortex_db()
        refresh_index(db)
        return lookup(db, q, 40, include_disabled=True, offset=offset)


@router.put("/api/cortex/experiences/{exp_id}")
def cortex_experience_review(exp_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    with _DB_LOCK:
        try:
            return review(get_cortex_db(), exp_id, body.get("status"), body.get("steps"))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="经验已不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/cortex/projects")
def cortex_projects(q: str = Query("", max_length=96)) -> dict[str, Any]:
    with _DB_LOCK:
        return list_projects(get_cortex_db(), q)


@router.get("/api/cortex/handoff")
def cortex_handoff(project_id: str = "", q: str = Query("", max_length=96),
                   limit: int = Query(24, ge=1, le=60)) -> dict[str, Any]:
    with _DB_LOCK:
        result = get_handoff(get_cortex_db(), project_id, q, limit)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.put("/api/cortex/focus")
def cortex_focus(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if not isinstance(body.get("project_id"), str):
        raise HTTPException(status_code=400, detail="需要主线标识")
    with _DB_LOCK:
        try:
            return set_focus(get_cortex_db(), body["project_id"], str(body.get("query") or ""),
                             str(body.get("note") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/cortex/sessions")
def cortex_sessions(
    agent: str = Query(default="all"),
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=300),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    with _DB_LOCK:
        data = get_cortex_db().list_sessions(agent=agent, query=q, limit=limit, offset=offset)
    return {"ok": True, **data}


@router.get("/api/cortex/sessions/{session_id:path}")
def cortex_session_detail(
    session_id: str,
    limit: int = Query(default=600, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    around_seq: int | None = Query(default=None),
    tail: bool = False,
) -> dict[str, Any]:
    with _DB_LOCK:
        detail = get_cortex_db().get_session_detail(session_id, event_limit=limit, offset=offset, around_seq=around_seq, tail=tail)
    if not detail:
        raise HTTPException(status_code=404, detail="session not found")
    return {"ok": True, "session": detail}


@router.get("/api/cortex/search")
def cortex_search(
    q: str = Query(default=""),
    agent: str = Query(default="all"),
    limit: int = Query(default=40, ge=1, le=100),
) -> dict[str, Any]:
    with _DB_LOCK:
        db = get_cortex_db()
        ensure_fresh_sync(db)
        res = db.search_events(query=q, agent=agent, limit=limit)
        distilled = procedures.query_distilled_memory(db, q, limit=min(5, limit)) if (q.strip() and agent in ("", "all")) else {}
    return {"ok": True, **distilled, **res}


@router.get("/api/cortex/timeline/daily")
def cortex_daily_timeline(
    agent: str = Query(default="all"),
    q: str = Query(default=""),
    days: int = Query(default=120, ge=1, le=365),
) -> dict[str, Any]:
    with _DB_LOCK:
        res = get_cortex_db().get_daily_timeline(agent=agent, query=q, days_limit=days)
    return {"ok": True, **res}


@router.post("/api/cortex/sync")
async def cortex_sync(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    days = int(body.get("days", 45))
    max_per_agent = int(body.get("max_per_agent", 120))
    agents = body.get("agents")

    def _run() -> dict[str, Any]:
        with _DB_LOCK:
            return run_sync(get_cortex_db(), agents=agents, days=days, max_per_agent=max_per_agent)

    return await asyncio.to_thread(_run)


@router.post("/api/cortex/ingest/sessions")
def cortex_ingest_remote_sessions(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """接收外部设备（如台式主机）增量推送的标准化会话批次，汇聚进唯一主脑。"""
    _allow_hub(request)
    raw_sessions = body.get("sessions", [])
    if not isinstance(raw_sessions, list):
        raise HTTPException(status_code=400, detail="sessions must be a list")

    if len(raw_sessions) > 100 or any(not isinstance(x, dict) or
            not all(isinstance(x.get(k), str) and x[k] for k in ("session_id", "source_agent")) or
            not isinstance(x.get("events", []), list) or
            any(not isinstance(e, dict) for e in x.get("events", [])) for x in raw_sessions):
        raise HTTPException(422, "Invalid session batch")
    ingested = 0
    receipts = []
    events_total = 0
    redactions_total = 0
    with _DB_LOCK:
        db = get_cortex_db()
        with db.conn:
            for item in raw_sessions:
                evs = [
                    UnifiedEvent(
                        seq=int(e.get("seq", idx)),
                        role=str(e.get("role", "assistant")),
                        event_type=str(e.get("event_type", "message")),
                        timestamp=float(e.get("timestamp", 0)),
                        text_content=str(e.get("text_content", "")),
                        tool_name=str(e.get("tool_name", "")),
                        tool_args=str(e.get("tool_args", "")),
                        tool_output=str(e.get("tool_output", "")),
                        file_paths=list(e.get("file_paths") or []),
                        model=str(e.get("model", "")),
                        tokens=int(e.get("tokens", 0)),
                        is_error=bool(e.get("is_error", False)),
                    )
                    for idx, e in enumerate(item.get("events") or [], 1)
                ]
                sess = UnifiedSession(
                    session_id=str(item["session_id"]),
                    source_agent=str(item["source_agent"]),
                    device_id=str(item.get("device_id") or "remote-node"),
                    native_id=str(item.get("native_id") or item["session_id"]),
                    title=str(item.get("title") or "(未命名会话)"),
                    workspace=str(item.get("workspace") or ""),
                    model=str(item.get("model") or ""),
                    started_at=float(item.get("started_at") or 0),
                    updated_at=float(item.get("updated_at") or 0),
                    source_path=str(item.get("source_path") or ""),
                    tokens_in=int(item.get("tokens_in") or 0),
                    tokens_out=int(item.get("tokens_out") or 0),
                    raw_meta=dict(item.get("raw_meta") or {}),
                    events=evs,
                )
                ec, rc = db.upsert_session(sess)
                stored = db.conn.execute(
                    "SELECT session_id,device_id,updated_at,event_count FROM sessions WHERE session_id=?",
                    (sess.session_id,),
                ).fetchone()
                if stored is not None:
                    receipts.append(dict(stored))
                ingested += int(ec > 0)
                events_total += ec
                redactions_total += rc
    if ingested > 0:
        ingested_sids = [r["session_id"] for r in receipts if r.get("session_id")][:3]
        watchdog.EVENT_BUS.publish("sessions_ingested", {"session_ids": ingested_sids, "events": events_total})
        if not os.getenv("ATLAS_CORTEX_HUB_URL"):
            def _bg_watch(sids: list[str]) -> None:
                for sid in sids:
                    try:
                        with _DB_LOCK:
                            watchdog.evaluate_session(get_cortex_db(), sid, force=False)
                    except Exception:
                        pass
            threading.Thread(target=_bg_watch, args=(ingested_sids,), daemon=True, name="cortex-watchdog-ingest").start()
    return {
        "ok": True,
        "receipts": receipts,
        "sessions_ingested": ingested,
        "sessions_skipped": len(raw_sessions) - ingested,
        "events_ingested": events_total,
        "redactions": redactions_total,
    }


# ------------------------------------------------------------------ Journals
@router.get("/api/cortex/journals")
def cortex_journals_list(days: int = Query(default=120, ge=1, le=365)) -> dict[str, Any]:
    with _DB_LOCK:
        res = list_journals_overview(get_cortex_db(), days_limit=days)
    return {"ok": True, **res}


@router.get("/api/cortex/journals/{date_str}")
def cortex_journal_detail(date_str: str) -> dict[str, Any]:
    with _DB_LOCK:
        res = get_journal_for_date(get_cortex_db(), date_str)
    return {"ok": True, **res}


@router.put("/api/cortex/journals/{date_str}")
def cortex_journal_save(date_str: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    body["date"] = date_str
    with _DB_LOCK:
        res = upsert_journal(get_cortex_db(), body)
    return {"ok": True, **res}


@router.post("/api/cortex/journals/{date_str}/generate")
async def cortex_journal_generate(date_str: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        with _DB_LOCK:
            return generate_journal_with_llm(
                get_cortex_db(),
                date_str=date_str,
                base_url=str(body.get("base_url") or ""),
                api_key=str(body.get("api_key") or ""),
                model=str(body.get("model") or ""),
            )

    try:
        res = await asyncio.to_thread(_run)
        _journal_health(date_str, False)
        return {"ok": True, **res}
    except ValueError as exc:
        _journal_health(date_str, True)
        raise HTTPException(400, "无法生成日记，请检查模型配置与日期") from exc
    except Exception as exc:
        _journal_health(date_str, True)
        raise HTTPException(500, "日记生成失败，请检查模型连接") from exc


# ------------------------------------------------------------------ Reflections & Preflight
@router.get("/api/cortex/reflections")
def cortex_reflections_list(
    workspace: str = "",
    include_resolved: bool = False,
    limit: int = Query(12, ge=1, le=50),
) -> dict[str, Any]:
    return _invoke(
        reflection.get_reflection_report,
        workspace=workspace,
        include_resolved=include_resolved,
        limit=limit,
    )


@router.put("/api/cortex/reflections/{pattern_key:path}")
def cortex_reflections_update(pattern_key: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    status = str(body.get("status") or "").strip()
    promoted = str(body.get("promoted_procedure") or "").strip()
    updated = _invoke(
        reflection.update_pattern_status,
        pattern_key,
        status,
        promoted_procedure=promoted,
        **({"resolution_type": body["resolution_type"]} if "resolution_type" in body else {}),
    )
    return {"ok": True, "pattern": updated}


@router.post("/api/cortex/preflight")
def cortex_preflight_endpoint(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    task = str(body.get("task") or "").strip()
    workspace = str(body.get("workspace") or "").strip()
    limit = int(body.get("limit") or 4)
    return _invoke(reflection.preflight_brief, task, workspace=workspace, limit=limit)


# ------------------------------------------------------------------ CortexWatch (Real-time Watchdog & Rule LED Wall)
@router.get("/api/cortex/watchdog/snapshot")
def cortex_watchdog_snapshot(active_hours: float = Query(12.0, ge=0.5, le=168.0)) -> dict[str, Any]:
    with _DB_LOCK:
        db = get_cortex_db()
        ensure_fresh_sync(db)
        return watchdog.get_dashboard_snapshot(db, active_hours=active_hours)


@router.get("/api/cortex/watchdog/config")
def cortex_watchdog_get_config() -> dict[str, Any]:
    return {"ok": True, "config": _invoke(watchdog.get_config)}


@router.put("/api/cortex/watchdog/config")
def cortex_watchdog_put_config(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    updated = _invoke(watchdog.update_config, body)
    return {"ok": True, "config": updated}


@router.get("/api/cortex/watchdog/rules")
def cortex_watchdog_list_rules(
    status: str = Query("all"),
    category: str = Query("all"),
    q: str = Query(""),
) -> dict[str, Any]:
    items = _invoke(watchdog.list_rules, status=status, category=category, q=q)
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/api/cortex/watchdog/rules")
def cortex_watchdog_upsert_rule(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    saved = _invoke(watchdog.upsert_rule, body)
    return {"ok": True, "rule": saved}


@router.put("/api/cortex/watchdog/rules/{rule_id:path}")
def cortex_watchdog_update_rule(rule_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = dict(body)
    payload["id"] = rule_id
    saved = _invoke(watchdog.upsert_rule, payload)
    return {"ok": True, "rule": saved}


@router.delete("/api/cortex/watchdog/rules/{rule_id:path}")
def cortex_watchdog_delete_rule(rule_id: str) -> dict[str, Any]:
    ok = _invoke(watchdog.delete_rule, rule_id)
    if not ok:
        raise HTTPException(404, "规则不存在")
    return {"ok": True, "deleted": rule_id}


@router.post("/api/cortex/watchdog/rules/seed")
def cortex_watchdog_seed_rules() -> dict[str, Any]:
    res = _invoke(watchdog.seed_rules_from_cortex)
    return {"ok": True, **res}


@router.post("/api/cortex/watchdog/evaluate/{session_id:path}")
async def cortex_watchdog_evaluate_session(
    session_id: str,
    body: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    force = bool(body.get("force", True)) if isinstance(body, dict) else True

    def _run() -> dict[str, Any]:
        with _DB_LOCK:
            return watchdog.evaluate_session(get_cortex_db(), session_id, force=force)

    try:
        return await asyncio.to_thread(_run)
    except KeyError as exc:
        raise HTTPException(404, "会话不存在") from exc
    except Exception as exc:
        raise HTTPException(500, str(exc)[:300]) from exc


@router.post("/api/cortex/watchdog/scan")
async def cortex_watchdog_scan(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    max_sessions = int(body.get("max_sessions", 3)) if isinstance(body, dict) else 3

    def _run() -> dict[str, Any]:
        with _DB_LOCK:
            db = get_cortex_db()
            ensure_fresh_sync(db)
            return watchdog.scan_active_sessions(db, max_sessions=max(1, min(10, max_sessions)))

    return await asyncio.to_thread(_run)


@router.post("/api/cortex/watchdog/sessions/{session_id:path}/refresh")
def cortex_watchdog_refresh_brain(session_id: str) -> dict[str, Any]:
    updated = _invoke(watchdog.refresh_session_brain, session_id)
    return {"ok": True, "session": updated}


@router.post("/api/cortex/watchdog/alerts/{alert_id}/feedback")
def cortex_watchdog_alert_feedback(alert_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    fb = str(body.get("feedback") or "none").strip()
    updated = _invoke(watchdog.mark_alert_feedback, alert_id, fb)
    return {"ok": True, "alert": updated}


@router.post("/api/cortex/watchdog/reviews")
def cortex_watchdog_create_review(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    sid = str(body.get("session_id") or "").strip()
    if not sid:
        raise HTTPException(400, "缺少 session_id")
    created = _invoke(watchdog.create_review_packet, sid)
    return {"ok": True, "review": created}


@router.post("/api/cortex/watchdog/reviews/{review_id}/submit")
def cortex_watchdog_submit_review(review_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    updated = _invoke(
        watchdog.submit_review_result,
        review_id,
        reviewer_agent=str(body.get("reviewer_agent") or "antigravity"),
        root_cause=str(body.get("root_cause") or ""),
        reflection_summary=str(body.get("reflection_summary") or ""),
        delta_patches=list(body.get("delta_patches") or []),
        **({"verdict": body["verdict"]} if "verdict" in body else {}),
    )
    return {"ok": True, "review": updated}


@router.post("/api/cortex/watchdog/reviews/{review_id}/apply")
def cortex_watchdog_apply_review(review_id: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    indices = body.get("patch_indices") if isinstance(body, dict) else None
    return _invoke(watchdog.apply_review_patches, review_id, patch_indices=indices)


@router.websocket("/api/cortex/watchdog/ws")
async def cortex_watchdog_ws(ws: WebSocket) -> None:
    await ws.accept()
    sub = watchdog.EVENT_BUS.subscribe()
    try:
        with _DB_LOCK:
            snap = watchdog.get_dashboard_snapshot(get_cortex_db(), active_hours=12.0)
        await ws.send_json({"type": "hello", "snapshot": snap})
        while True:
            try:
                msg = await asyncio.to_thread(sub.get, True, 15.0)
                await ws.send_json(msg)
            except Exception:
                # Heartbeat ping
                await ws.send_json({"type": "heartbeat", "ts": time.time()})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        watchdog.EVENT_BUS.unsubscribe(sub)


def _cortex_watch_renderer_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "apps" / "cortex-watch" / "renderer"


@router.get("/cortex-watch")
def cortex_watch_redirect():
    return RedirectResponse(url="/cortex-watch/", status_code=307)


@router.get("/cortex-watch/")
@router.get("/cortex-watch/{asset_path:path}")
def cortex_watch_static(asset_path: str = "index.html"):
    base = _cortex_watch_renderer_dir().resolve()
    rel = (asset_path or "index.html").lstrip("/")
    target = (base / rel).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise HTTPException(403, "Forbidden") from exc
    if not target.is_file():
        target = base / "index.html"
    if not target.is_file():
        raise HTTPException(404, "CortexWatch UI not found")
    return FileResponse(target)


# ------------------------------------------------------------------ Habits
@router.get("/api/cortex/habits")
def cortex_habits_list() -> dict[str, Any]:
    with _DB_LOCK:
        res = list_habits(get_cortex_db())
    return {"ok": True, **res}


@router.post("/api/cortex/habits")
def cortex_habits_create(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        with _DB_LOCK:
            created = create_habit(get_cortex_db(), body)
        return {"ok": True, "habit": created}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/cortex/brief/preview")
@router.get("/api/cortex/habits/sync/preview")
def cortex_habits_sync_preview() -> dict[str, Any]:
    with _DB_LOCK:
        res = preview_sync(get_cortex_db())
    return {"ok": True, **res}


@router.post("/api/cortex/brief/apply")
@router.post("/api/cortex/habits/sync/apply")
def cortex_habits_sync_apply(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    selected = body.get("agents") or []
    if not isinstance(selected, list) or not selected:
        raise HTTPException(status_code=400, detail="请至少勾选一个同步目标")
    with _DB_LOCK:
        return apply_sync(get_cortex_db(), [str(x) for x in selected])


@router.get("/api/cortex/habits/{habit_id}/history")
def cortex_habit_history(habit_id: str) -> dict[str, Any]:
    with _DB_LOCK:
        hist = get_habit_history(get_cortex_db(), habit_id)
    return {"ok": True, "habit_id": habit_id, "history": hist}


@router.put("/api/cortex/habits/{habit_id}")
def cortex_habits_update(habit_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        with _DB_LOCK:
            updated = update_habit(get_cortex_db(), habit_id, body)
        return {"ok": True, "habit": updated}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/cortex/habits/{habit_id}")
def cortex_habits_delete(habit_id: str) -> dict[str, Any]:
    with _DB_LOCK:
        ok = delete_habit(get_cortex_db(), habit_id)
    if not ok:
        raise HTTPException(status_code=404, detail="habit not found")
    return {"ok": True, "deleted": habit_id}


# ------------------------------------------------------------------ Streamable-HTTP MCP (/mcp/cortex)
def _rpc_ok(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


def _rpc_err(req_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


@router.post("/mcp/cortex")
async def cortex_mcp_endpoint(request: Request) -> JSONResponse:
    _allow_hub(request)
    try:
        payload = await request.json()
    except ValueError:
        return _rpc_err(None, -32700, "Invalid JSON")
    if not isinstance(payload, dict) or not isinstance(payload.get("params") or {}, dict):
        return _rpc_err(None, -32600, "Invalid request")
    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    if method == "initialize":
        return _rpc_ok(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "instructions": MCP_INSTRUCTIONS,
                "serverInfo": {"name": "atlas-cortex", "version": "1.0.0"},
            },
        )

    if method == "notifications/initialized":
        return JSONResponse({}, status_code=202)

    if method == "tools/list":
        from atlas.cortex.mcp_stdio import list_tool_page
        try:
            return _rpc_ok(req_id, list_tool_page(params.get("cursor")))
        except ValueError:
            return _rpc_err(req_id, -32602, "Invalid tools cursor")

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(args, dict):
            return _rpc_err(req_id, -32602, "Invalid tool parameters")

        def call():
            with _DB_LOCK:
                return mcp_tool_result(get_cortex_db(), name, args, remote=False)

        return _rpc_ok(req_id, await asyncio.to_thread(call))

    return _rpc_err(req_id, -32601, f"Method not found: {method}")


# Reliability endpoints inherit OriginGuard and also enforce the existing Hub trust boundary.
# Only fixed server operations are exposed: no path, URL, evaluator or executable arguments.
class WeeklyAudit(_Body):
    days: int = Field(default=7, ge=1, le=90)
    reviewer_family: str = Field(default="cross", min_length=1, max_length=80)
    max_items: int = Field(default=5, ge=1, le=5)


class DemoteNoisy(_Body):
    fp_threshold: int = Field(default=3, ge=1, le=10000)
    fp_rate: float = Field(default=0.5, gt=0, le=1)


class MemoryPatch(_Body):
    kind: Literal["procedure", "entity", "rule"]
    key: str = Field(min_length=1, max_length=240)
    patch_fields: dict[str, Any] = Field(min_length=1, max_length=24)
    reason: str = Field(default="", max_length=500)


class Decay(_Body):
    days: int = Field(default=30, ge=1, le=3650)


class SnapshotLabel(_Body):
    label: str = Field(default="", max_length=160)


class CompareSnapshots(_Body):
    baseline_snapshot_id: str = Field(min_length=1, max_length=160)
    candidate_snapshot_id: str = Field(min_length=1, max_length=160)


class Sunset(_Body):
    target_model: str = Field(min_length=1, max_length=160)


@router.get("/api/cortex/triage")
def cortex_triage(request: Request, days: int = Query(7, ge=1, le=90), limit: int = Query(20, ge=1, le=100)):
    from atlas.cortex.triage import triage_sessions

    _allow_hub(request)
    return _invoke(triage_sessions, days=days, limit=limit)


@router.post("/api/cortex/audit/weekly")
def cortex_weekly(request: Request, body: WeeklyAudit = Body(default_factory=WeeklyAudit)):
    from atlas.cortex.triage import build_weekly_audit_packet

    _allow_hub(request)
    return _invoke(build_weekly_audit_packet, **body.model_dump())


@router.get("/api/cortex/roi/report")
def cortex_roi(request: Request, days: int = Query(28, ge=1, le=365)):
    from atlas.cortex.triage import get_roi_and_efficiency_report

    _allow_hub(request)
    return _invoke(get_roi_and_efficiency_report, days=days)


@router.post("/api/cortex/watchdog/rules/demote-noisy")
def cortex_demote(request: Request, body: DemoteNoisy = Body(default_factory=DemoteNoisy)):
    _allow_hub(request)
    return _invoke(watchdog.auto_demote_noisy_rules, **body.model_dump())


@router.post("/api/cortex/hygiene/patch")
def cortex_patch_record(request: Request, body: MemoryPatch):
    from atlas.cortex.memory_hygiene import patch_memory_record

    _allow_hub(request)
    return _invoke(patch_memory_record, **body.model_dump())


@router.post("/api/cortex/hygiene/check-anchors")
def cortex_check_anchors(request: Request, body: _Body = Body(default_factory=_Body)):
    from atlas.cortex.memory_hygiene import run_anchor_health_check

    _allow_hub(request)
    return _invoke(run_anchor_health_check)


@router.post("/api/cortex/hygiene/ttl-decay")
def cortex_ttl_decay(request: Request, body: Decay = Body(default_factory=Decay)):
    from atlas.cortex.memory_hygiene import run_ttl_decay

    _allow_hub(request)
    return _invoke(run_ttl_decay, **body.model_dump())


@router.get("/api/cortex/snapshots")
def cortex_list_snapshots(request: Request, limit: int = Query(20, ge=1, le=100)):
    from atlas.cortex.memory_hygiene import list_harness_snapshots

    _allow_hub(request)
    return {"items": _invoke(list_harness_snapshots, limit=limit)}


@router.post("/api/cortex/snapshots/export")
def cortex_export_snapshot(request: Request, body: SnapshotLabel = Body(default_factory=SnapshotLabel)):
    from atlas.cortex.memory_hygiene import export_harness_snapshot

    _allow_hub(request)
    return _invoke(export_harness_snapshot, label=body.label)


@router.post("/api/cortex/snapshots/{snapshot_id}/rollback")
def cortex_rollback(request: Request, snapshot_id: str, body: _Body = Body(default_factory=_Body)):
    from atlas.cortex.memory_hygiene import rollback_harness_snapshot

    _allow_hub(request)
    return _invoke(rollback_harness_snapshot, snapshot_id)


@router.post("/api/cortex/eval/ab-gate")
def cortex_eval_gate(request: Request, body: CompareSnapshots):
    from atlas.cortex.eval_gate import run_harness_ab_gate

    _allow_hub(request)
    return _invoke(run_harness_ab_gate, **body.model_dump())


@router.post("/api/cortex/eval/sunset-audit")
def cortex_sunset(request: Request, body: Sunset):
    from atlas.cortex.eval_gate import run_model_sunset_audit

    _allow_hub(request)
    return _invoke(run_model_sunset_audit, target_model=body.target_model)


@router.post("/api/cortex/sync/harness")
def cortex_hub_harness(request: Request, body: dict[str, Any] = Body(...)):
    from atlas.cortex.sync_daemon import exchange_harness_delta

    _allow_hub(request)
    return _invoke(exchange_harness_delta, body)
