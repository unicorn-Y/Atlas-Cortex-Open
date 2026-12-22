"""Standard JSON-RPC 2.0 MCP server over stdio for Atlas Cortex.

Starts in <100ms, never affected by HTTP proxy settings, and connects directly to
the unified SQLite WAL database (`data/cortex/cortex.sqlite`).
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from atlas.cortex.db import CortexDB, resolve_db_path
from atlas.cortex.experience import (
    EXPERIENCE_TOOLS, MCP_INSTRUCTIONS, handle_experience, search_with_experience,
)
from atlas.cortex.projects import HANDOFF_TOOLS, handle_handoff
from atlas.cortex.habits_sync import compile_habits_markdown, create_habit, list_habits
from atlas.cortex.journals import get_journal_for_date, list_journals_overview

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "cortex_search",
        "description": "Layered memory recall: prioritizes distilled procedures (SOPs/runbooks), world entities, active habits, and journal summaries first, then returns multi-term tokenized hits across all multi-device, multi-agent sessions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type":"string","description":"Prioritize hits in this workspace."},
                "query": {"type": "string", "description": "Natural keywords, workflow name, error message, file name, or topic (multi-word Chinese/English supported)."},
                "agent": {"type": "string", "default": "all", "description": "Optional filter: all | antigravity | codex | zcode | hermes | dsh | powershell"},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "cortex_get_session",
        "description": "Fetch full conversation messages and tool traces of a specific session_id returned by cortex_search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "limit": {"type": "integer", "default": 120, "minimum": 1, "maximum": 2000},
                "offset": {"type": "integer", "minimum": 0, "description": "Zero-based event offset."},
                "tail": {"type":"boolean","default":False},
                "around_seq": {"type": "integer", "description": "Center page on a search result, overriding offset."},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "cortex_get_journals",
        "description": "Read distilled daily memory journals. Omit date to list recent journals; pass YYYY-MM-DD to read one day (set detailed=true for full chronological archive).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD."},
                "detailed": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "cortex_get_habits",
        "description": "Get the user's active working habits and hard rules compiled for the calling agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "default": "codex"},
            },
        },
    },
    {
        "name": "cortex_propose_habit",
        "description": "Propose a newly discovered user habit/preference into the user's candidate approval queue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": ["communication", "coding", "environment", "security", "ui_taste"]},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "strength": {"type": "string", "enum": ["must", "prefer", "hint"], "default": "prefer"},
                "source_note": {"type": "string", "default": ""},
            },
            "required": ["category", "title", "content"],
        },
    },
]


def _tool(name, description, properties, required=()):
    return dict(name=name, description=description, inputSchema=dict(type="object", properties=properties, required=list(required)))


TOOLS += [
    _tool("cortex_recent","Recent active sessions and last dialogue or errors.", {
        "hours":{"type":"number","default":24}, "agent":{"type":"string","default":"all"},
        "workspace":{"type":"string"}, "limit":{"type":"integer","default":15},
        "tail_events":{"type":"integer","default":3}}),
    _tool("cortex_world_query","Look up current entities and matching reusable procedures by key, alias or description.", {
        "query":{"type":"string"}, "limit":{"type":"integer","default":8}}, ["query"]),
    _tool("cortex_get_profile","Read active profile sections or the compact brief.",{
        "mode":{"type":"string","enum":["full","brief"],"default":"full"}}),
    _tool("cortex_revoke_memory","Mark one identified memory as revoked.",{
        "target_type":{"type":"string","enum":["world_entity","procedure","open_loop","journal","habit","fact","profile"]},
        "target_key":{"type":"string"}, "reason":{"type":"string"}, "superseded_by":{"type":"string"}},
        ["target_type","target_key"]),
    _tool("cortex_remember","Consolidate a verified reusable procedure (SOP/script/pitfalls) or update a world entity so future sessions recall and execute it immediately.",{
        "kind":{"type":"string","enum":["procedure","world_entity"],"default":"procedure"},
        "key":{"type":"string","description":"Stable slug key, e.g. dot_dispatch or laptop_hub."},
        "title":{"type":"string","description":"Short readable title (for procedure) or name (for world_entity)."},
        "summary":{"type":"string","description":"Concise one-line summary of what it is or does."},
        "triggers":{"type":"array","items":{"type":"string"},"description":"Aliases or trigger phrases."},
        "command":{"type":"string","description":"Executable command or fixed script path (for procedure)."},
        "steps":{"type":"array","items":{"type":"string"},"description":"Ordered actionable steps (for procedure)."},
        "pitfalls":{"type":"array","items":{"type":"string"},"description":"Known pitfalls and exact workarounds (for procedure)."},
        "verify":{"type":"string","description":"Verification check (for procedure)."},
        "workspace":{"type":"string","description":"Optional workspace scope."},
        "resolves_pattern":{"type":"string","description":"Optional reflection pattern_key resolved by this procedure."},
        "entity_kind":{"type":"string","description":"Entity category when kind=world_entity (device|service|project|environment|other)."}},
        ["kind","key","summary"]),
    _tool("cortex_preflight","One-shot pre-task recall before coding, debugging, or multi-step work: returns matching SOPs (procedures), active recurring-mistake guardrails, past fix experiences, and compact handoff context in a single low-token call.",{
        "task":{"type":"string","description":"Brief description of the task or bug you are about to work on."},
        "workspace":{"type":"string","description":"Optional workspace/project root path, e.g. D:\\Atlas."},
        "limit":{"type":"integer","default":4,"minimum":1,"maximum":8}},
        ["task"]),
    _tool("cortex_reflect","Inspect recurring mistakes, repeated file thrashing, session bloat, ad-hoc script candidates, and user corrections across sessions — or mark a pattern resolved/dismissed.",{
        "workspace":{"type":"string","description":"Optional workspace filter."},
        "include_resolved":{"type":"boolean","default":False},
        "limit":{"type":"integer","default":12,"minimum":1,"maximum":50},
        "resolution_type":{"type":"string","enum":["tool","hook","sop"]},
        "resolve_pattern":{"type":"string","description":"Optional pattern_key to update status for."},
        "status":{"type":"string","enum":["active","resolved","dismissed"],"description":"New status when resolve_pattern is set."},
        "promoted_procedure":{"type":"string","description":"Optional procedure key that fixes this pattern."}}),
    _tool("cortex_watchdog_review_packet","Fetch or generate a CortexWatch review packet (red/yellow rule alerts, exact evidence quotes, objective fact sheet) for Antigravity or Codex deep reflection.",{
        "review_id":{"type":"string","description":"Existing review_id from CortexWatch (e.g. rev_xxxx)."},
        "session_id":{"type":"string","description":"Optional session_id to create a fresh review packet if review_id is omitted."}}),
    _tool("cortex_watchdog_submit_review","Submit deep root-cause reflection and ACE incremental delta patches (ADD/UPDATE/PRUNE) for a CortexWatch review_id into the user's approval queue.",{
        "review_id":{"type":"string","description":"Review ID returned by CortexWatch."},
        "reviewer_agent":{"type":"string","default":"antigravity","description":"Name of the strong reviewer agent (antigravity or codex)."},
        "root_cause":{"type":"string","description":"Root-cause diagnosis of why rules/memories were violated or missed."},
        "reflection_summary":{"type":"string","description":"Actionable reflection summary for future work."},
        "verdict":{"type":"string","enum":["ISSUE","NO_ISSUE","CANNOT_DETERMINE"]},
        "delta_patches":{"type":"array","items":{"type":"object"},"description":"List of {op: ADD|UPDATE|PRUNE, rule_id?, title?, category?, when_trigger?, rule_text?, code_anchor?, severity?, reason?}."}},
        ["review_id","root_cause","reflection_summary"]),
] + EXPERIENCE_TOOLS + [HANDOFF_TOOLS[1]]
from atlas.cortex.sync_daemon import HubUnavailable, ensure_fresh_sync, hub_json


_EXTRA = {t["name"]: t for t in [
    _tool("cortex_safe_shell", "Run local PowerShell 7 workspace checks: literal output, reads, hashes, directory listings, Git/Python diagnostics and &&. No arbitrary scripts or remote access.", {
        "operation": {"type":"string","enum":["version","cwd"]},
        "command": {"type":"string","maxLength":24576},
        "cwd": {"type":["string","null"],"description":"Existing directory within the server-authorized workspace."},
        "timeout": {"type":"integer","minimum":1,"maximum":120,"default":30}}),
    _tool("cortex_diag_env", "Inspect the local IPv4 TCP listener table and workspace environment without connecting.", {
        "ports":{"type":["array","null"],"items":{"type":"integer","minimum":1,"maximum":65535},"maxItems":16},
        "workspace":{"type":["string","null"],"description":"Existing directory within the server-authorized workspace."}}),
    _tool("cortex_weekly_audit","Prepare a DLP-redacted, evidence-backed weekly human review queue.",{
        "days":{"type":"integer"},"reviewer_family":{"type":"string"},"max_items":{"type":"integer","maximum":5}}),
    _tool("cortex_roi_report","Show aggregate weekly fault trends, usage and efficiency stop-loss suggestions.",{
        "days":{"type":"integer"}}),
]}
TOOLS += list(_EXTRA.values())
_SECOND_PAGE = set(_EXTRA) | {"cortex_watchdog_review_packet","cortex_watchdog_submit_review"}


def list_tool_page(cursor=None):
    if cursor is None:
        return {"tools":[t for t in TOOLS if t["name"] not in _SECOND_PAGE], "nextCursor":"watch-and-reliability"}
    if cursor == "watch-and-reliability":
        return {"tools":[t for t in TOOLS if t["name"] in _SECOND_PAGE]}
    raise ValueError("invalid tools cursor")


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def call_local_tool(db: CortexDB, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name in _EXTRA:
        from .guard_tools import safe_shell, diag_env
        from .triage import build_weekly_audit_packet, get_roi_and_efficiency_report
        handlers = {"cortex_safe_shell":safe_shell, "cortex_diag_env":diag_env,
                    "cortex_weekly_audit":lambda **kw: build_weekly_audit_packet(db, **kw),
                    "cortex_roi_report":lambda **kw: get_roi_and_efficiency_report(db, **kw)}
        if set(args) - set(_EXTRA[name]["inputSchema"]["properties"]):
            raise ValueError("unknown diagnostic arguments")
        return handlers[name](**args)
    if name in ("cortex_lookup_experience", "cortex_report_experience"):
        return handle_experience(db, name, args)
    if name in ("cortex_list_projects", "cortex_handoff"):
        return handle_handoff(db, name, args)
    if name == "cortex_preflight":
        from .reflection import preflight_brief
        ensure_fresh_sync(db)
        return preflight_brief(
            db,
            str(args.get("task") or ""),
            workspace=str(args.get("workspace") or ""),
            limit=int(args.get("limit") or 4),
        )
    if name == "cortex_reflect":
        from .reflection import get_reflection_report, update_pattern_status
        target_pat = str(args.get("resolve_pattern") or "").strip()
        if target_pat:
            updated = update_pattern_status(
                db,
                target_pat,
                str(args.get("status") or "resolved"),
                promoted_procedure=str(args.get("promoted_procedure") or ""),
                resolution_type=str(args.get("resolution_type") or "sop"),
            )
            return {"ok": True, "pattern": updated}
        ensure_fresh_sync(db)
        return get_reflection_report(
            db,
            workspace=str(args.get("workspace") or ""),
            include_resolved=bool(args.get("include_resolved", False)),
            limit=int(args.get("limit") or 12),
        )
    if name in {"cortex_search","cortex_recent"}:
        ensure_fresh_sync(db)
    if name == "cortex_recent":
        return db.get_recent_sessions(**args)
    if name == "cortex_world_query":
        from .procedures import query_procedures
        from .world_state import query_world_entities
        lim = int(args.get("limit", 8))
        return {
            "items": query_world_entities(db, args["query"], limit=lim),
            "procedures": query_procedures(db, args["query"], limit=min(5, lim)),
        }
    if name == "cortex_get_profile":
        if args.get("mode") == "brief":
            from .brief_compiler import compile_brief
            return compile_brief(db)
        from .living_profile import get_living_profile
        return get_living_profile(db)
    if name == "cortex_revoke_memory":
        return {"ok":True, "tombstone":db.add_tombstone(**args)}
    if name == "cortex_remember":
        kind = str(args.get("kind") or "procedure").strip()
        if kind == "procedure":
            from .procedures import upsert_procedure
            payload = {
                "key": args.get("key", ""),
                "title": args.get("title") or args.get("key", ""),
                "summary": args.get("summary", ""),
                "triggers": args.get("triggers") or [],
                "command": args.get("command") or "",
                "steps": args.get("steps") or [],
                "pitfalls": args.get("pitfalls") or [],
                "verify": args.get("verify") or "",
                "workspace": args.get("workspace") or "",
            }
            saved = upsert_procedure(db, payload)
            resolves_pat = str(args.get("resolves_pattern") or "").strip()
            if resolves_pat:
                try:
                    from .reflection import update_pattern_status
                    update_pattern_status(db, resolves_pat, "resolved", promoted_procedure=saved["key"])
                except (KeyError, ValueError):
                    pass
            try:
                from .habits_sync import sync_existing_managed_briefs
                sync_existing_managed_briefs(db)
            except Exception:
                pass
            return {"ok": True, "kind": "procedure", "item": saved}
        if kind == "world_entity":
            from .world_state import upsert_world_entity
            payload = {
                "key": args.get("key", ""),
                "name": args.get("title") or args.get("name") or args.get("key", ""),
                "kind": args.get("entity_kind") or "other",
                "summary": args.get("summary", ""),
                "aliases": args.get("triggers") or args.get("aliases") or [],
            }
            return {"ok": True, "kind": "world_entity", "item": upsert_world_entity(db, payload)}
        raise ValueError(f"Unsupported remember kind: {kind}")
    if name == "cortex_search":
        from .procedures import query_distilled_memory
        query, agent = str(args.get("query") or ""), str(args.get("agent") or "all")
        limit = int(args.get("limit") or 15)
        workspace = str(args.get("workspace") or "")
        if workspace:
            result = db.search_events(query, agent, limit, workspace=workspace)
            if query.strip() and agent in ("", "all"):
                from .experience import lookup
                result["experiences"] = lookup(db, query, 2, automatic=True)["items"]
        else:
            result = search_with_experience(db, query, agent, limit)
        if query.strip() and agent in ("", "all"):
            distilled = query_distilled_memory(db, query, workspace=workspace, limit=min(5, limit))
            return {
                "query": result.get("query", query),
                "elapsed_ms": result.get("elapsed_ms", 0.0),
                "matched_mode": result.get("matched_mode", "exact"),
                "query_terms": result.get("query_terms", []),
                "procedures": distilled["procedures"],
                "entities": distilled["entities"],
                "habits": distilled["habits"],
                "journals": distilled["journals"],
                "total": result.get("total", 0),
                "hits": result.get("hits", []),
                "experiences": result.get("experiences", []),
            }
        return result

    if name == "cortex_get_session":
        detail = db.get_session_detail(
            str(args.get("session_id") or ""), event_limit=int(args.get("limit") or 120),
            offset=int(args.get("offset") or 0), tail=bool(args.get("tail",False)), around_seq=args.get("around_seq"),
        )
        return detail or {"error": "session not found"}
    if name == "cortex_get_journals":
        d = str(args.get("date") or "").strip()
        if d:
            if db.is_revoked("journal",d):
                return {"date":d,"journal":None}
            res = get_journal_for_date(db, d)
            if not args.get("detailed") and res.get("journal"):
                res["journal"] = {k: v for k, v in res["journal"].items() if k != "detailed_narrative"}
            return res
        result = list_journals_overview(db, days_limit=30)
        result["entries"] = [e for e in result["entries"] if not db.is_revoked("journal",e["date"])]
        result["journal_count"] = sum(e["has_journal"] for e in result["entries"])
        result["active_days"] = len(result["entries"])
        return result
    if name == "cortex_get_habits":
        hdata = list_habits(db)
        active = [h for h in hdata["items"] if h["status"] == "active" and not db.is_revoked("habit",h["id"])]
        md = compile_habits_markdown(active, target_agent=str(args.get("agent") or "codex"))
        return {"active_count": len(active), "compiled_markdown": md}
    if name == "cortex_watchdog_review_packet":
        from . import watchdog
        rid = str(args.get("review_id") or "").strip()
        sid = str(args.get("session_id") or "").strip()
        if rid:
            snap = watchdog.get_dashboard_snapshot(db, active_hours=48)
            match = next((r for r in snap["reviews"] if r["id"] == rid), None)
            if not match:
                raise KeyError(f"review not found: {rid}")
            return {"ok": True, "review": match}
        if sid:
            return {"ok": True, "review": watchdog.create_review_packet(db, sid)}
        snap = watchdog.get_dashboard_snapshot(db, active_hours=48)
        return {"ok": True, "open_reviews": [r for r in snap["reviews"] if r["status"] in {"open", "submitted"}][:10]}
    if name == "cortex_watchdog_submit_review":
        from . import watchdog
        updated = watchdog.submit_review_result(
            db,
            str(args.get("review_id") or ""),
            reviewer_agent=str(args.get("reviewer_agent") or "antigravity"),
            root_cause=str(args.get("root_cause") or ""),
            reflection_summary=str(args.get("reflection_summary") or ""),
            delta_patches=list(args.get("delta_patches") or []),
            verdict=args.get("verdict"),
        )
        return {"ok": True, "review": updated}
    if name == "cortex_propose_habit":
        created = create_habit(
            db,
            {
                "category": str(args.get("category") or "communication"),
                "title": str(args.get("title") or ""),
                "content": str(args.get("content") or ""),
                "strength": str(args.get("strength") or "prefer"),
                "scope_agents": ["all"],
                "status": "candidate",
                "source": "ai_extracted",
                "source_note": str(args.get("source_note") or "由外部 Agent 经 MCP 提议"),
            },
        )
        return {"ok": True, "queued_candidate": created}
    raise KeyError(f"Unknown tool: {name}")


# Compatibility for callers of the v1 local helper and unlisted helper tools.
_handle_tool = call_local_tool
_READ_ONLY = {"cortex_recent","cortex_search","cortex_get_session","cortex_get_journals",
              "cortex_get_habits","cortex_world_query","cortex_get_profile","cortex_lookup_experience",
              "cortex_list_projects","cortex_handoff","cortex_preflight","cortex_reflect",
              "cortex_watchdog_review_packet","cortex_weekly_audit","cortex_roi_report"}


def _result(data,error=False):
    return {"content":[{"type":"text","text":json.dumps(data,ensure_ascii=False)}],"isError":error}


def mcp_tool_result(db, name, args, *, remote=False):
    try:
        if not isinstance(args,dict):
            raise ValueError("arguments must be an object")
        if name in {"cortex_safe_shell","cortex_diag_env"}:
            if remote is not True:
                # HTTP transport must not expose local shell or machine metadata.
                return _result({"ok":False,"error":"local stdio required"},True)
            data = call_local_tool(db,name,args)
            return _result(data, data.get("ok") is False)
        if remote and os.environ.get("ATLAS_CORTEX_HUB_URL"):
            # With pending local changes, recently interrupted work remains visible before the next push.
            pending = False
            if name in {"cortex_recent","cortex_search"}:
                ensure_fresh_sync(db)
                pending = bool(db.conn.execute("SELECT 1 FROM cortex_outbox LIMIT 1").fetchone())
            try:
                reply = hub_json("/mcp/cortex",{"jsonrpc":"2.0","id":1,"method":"tools/call",
                    "params":{"name":name,"arguments":args}})
                result = reply.get("result",{})
                if reply.get("id") != 1 or not isinstance(result.get("content"),list) or not isinstance(result.get("isError"),bool):
                    raise ValueError("invalid hub MCP response")
                if pending and not result["isError"]:
                    data = json.loads(result["content"][0]["text"])
                    local = call_local_tool(db,name,args)
                    key = "items" if name=="cortex_recent" else "hits"
                    rank = "updated_at" if key=="items" else "timestamp"
                    merged = {}
                    for hit in data[key]+local[key]:
                        k = ((hit["session_id"], hit.get("seq")) if hit.get("session_id")
                             else ("distilled", json.dumps(hit, sort_keys=True)))
                        if k not in merged or hit.get(rank,0)>=merged[k].get(rank,0):
                            merged[k] = hit
                    data[key] = sorted(merged.values(),key=lambda h:
                        (bool(args.get("workspace")) and args["workspace"]==h.get("workspace"),h.get(rank,0)),
                        reverse=True)[:max(1,min(100,int(args.get("limit",15))))]
                    data["total"] = len(data[key])
                    return _result(data)
                return result
            except HubUnavailable:
                is_read = name in _READ_ONLY and not (name == "cortex_reflect" and args.get("resolve_pattern"))
                if not is_read:
                    raise ValueError("hub write outcome unknown; not retried locally") from None
                local = call_local_tool(db,name,args)
                from .sync_daemon import offline_cache_metadata
                return _result({**local, **offline_cache_metadata(db), "degraded": True, "source": "local", "reason": "hub_unavailable"})
        return _result(call_local_tool(db,name,args))
    except Exception as exc:
        from .dlp import redact_text
        return _result({"ok":False,"error":redact_text(str(exc),300)},True)


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    from .db import collector_db
    db = CortexDB(resolve_db_path())
    if collector_db(db.db_path):
        os.environ.setdefault("ATLAS_CORTEX_HUB_URL", "http://127.0.0.1:18765")
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception:
                continue

            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            if method == "notifications/initialized" or req_id is None:
                continue
            if method == "initialize":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": req.get("params", {}).get("protocolVersion") or PROTOCOL_VERSION,
                            "capabilities": {"tools": {}},
                            "instructions": (
                                "Before starting coding, debugging, or multi-step tasks, call cortex_preflight once to get matching SOPs, recurring-mistake guardrails, past fixes, and handoff context. "
                                "Use cortex_search for layered memory recall and cortex_reflect to audit recurring errors or inefficient loops. "
                                "After solving a recurring pitfall or building a reusable workflow, call cortex_remember to consolidate it immediately. "
                                + MCP_INSTRUCTIONS
                            ),
                            "serverInfo": {"name": "atlas-cortex", "version": "2.2.0"},
                        },
                    }
                )
            elif method == "ping":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                try:
                    _send({"jsonrpc":"2.0","id":req_id,"result":list_tool_page(params.get("cursor"))})
                except ValueError as exc:
                    _send({"jsonrpc":"2.0","id":req_id,"error":{"code":-32602,"message":str(exc)}})
            elif method == "resources/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
            elif method == "prompts/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
            elif method == "tools/call":
                name = str(params.get("name") or "")
                args = params.get("arguments") or {}
                _send({"jsonrpc":"2.0","id":req_id,"result":mcp_tool_result(db,name,args,remote=True)})
            else:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
    finally:
        db.close()


if __name__ == "__main__":
    main()
