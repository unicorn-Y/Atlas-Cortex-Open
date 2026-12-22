"""Offline compiler. UTF-8 byte length upper-bounds byte-level BPE text tokens."""
from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
import unicodedata
from datetime import datetime, timedelta, timezone

from .procedures import SCHEMA as PROC_SCHEMA, _active_procedures
from .reflection import SCHEMA as REFL_SCHEMA, top_guardrails_for_brief
from .world_state import SCHEMA, _active, blocked, connection, denies

BEGIN = "<!-- atlas-cortex-brief:begin -->"
END = "<!-- atlas-cortex-brief:end -->"
MAX_TOKENS = 1200
WAKE = (
    "开工前(修障/改项目/接续)：先调 cortex_preflight 拿 SOP+防复发+交接。",
    "查历史：cortex_search / cortex_recent；复盘踩坑：cortex_reflect。",
    "新套路/避坑立刻固化：cortex_remember；/clean 忽略历史。",
)


def _line(value):
    value = "".join(" " if unicodedata.category(c) in {"Cc","Cf","Zl","Zp"} else c for c in str(value))
    # The compiler owns headings, markers, newlines and instruction structure.
    return " ".join(value.replace("<","‹").replace(">","›").replace("\x60","′").split())


def _bound(s):
    return len(s.encode("utf-8"))


def _short(s, budget):
    b = s.encode("utf-8")
    if len(b) <= budget:
        return s
    return b[:max(0,budget-3)].decode("utf-8","ignore") + "…"


def _pack(rows, budget, per_line):
    out = []
    for row in rows:
        room = min(per_line, budget - 1)
        if room < 14:
            break
        line = _short(row, room)
        budget -= _bound(line) + 1
        out.append(line)
    return out


def _format_entity_card(card):
    alias = _line((card["aliases"] or [card["key"]])[0])
    name = _line(card["name"])
    summary = _line(card["summary"])
    if not alias or alias.casefold() in name.casefold():
        prefix = name
    else:
        prefix = f"{alias}→{name}"
    return f"- {prefix}: {summary}" if summary else f"- {prefix}"


def _format_procedure(proc):
    home = str(Path.home())
    meta = proc.get("meta") if isinstance(proc.get("meta"), dict) else {}
    raw_anchor = str(meta.get("brief") or proc.get("command") or proc.get("summary") or "")
    if home and raw_anchor:
        raw_anchor = raw_anchor.replace(home, "~")
    anchor = _line(raw_anchor)
    return f"- {_line(proc['key'])}: {anchor}"


def compile_brief(db, target_agent="all", *, workspace="", active_tools=None, _con=None):
    from .memory_hygiene import TABLES, scope_matches
    with (nullcontext(_con) if _con is not None else connection(db)) as con:
        excluded, terms = denies(con)
        habits = []
        for r in con.execute("""SELECT * FROM habits WHERE status='active'
                             ORDER BY CASE strength WHEN 'must' THEN 0 WHEN 'prefer' THEN 1 ELSE 2 END,
                             locked DESC,updated_at DESC,id"""):
            scope = json.loads(r["scope_agents_json"] or '["all"]')
            if target_agent not in {"all","export"} and "all" not in scope and target_agent not in scope:
                continue
            if ("habit",r["id"].casefold()) not in excluded and not blocked(r["title"]+r["content"],terms):
                habits.append("- " + _line(r["title"]) + ": " + _line(r["content"]))
        raw_rules = [dict(r) for r in con.execute("""SELECT * FROM watchdog_rules WHERE status='active'
            ORDER BY locked DESC,CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END,id""")]
        filtered = sum(con.execute(f"""SELECT count(*) FROM {tbl} WHERE stale_reason<>'' OR
                       status IN ('stale','archived')""").fetchone()[0] for tbl,_ in TABLES.values())
        rules = [(r["scope"], "- " + _line(r["when_trigger"] or r["title"]) + ": " +
                  _line(r["code_anchor"] or r["rule_text"])) for r in raw_rules
                 if not r["stale_reason"] and scope_matches(r,workspace,active_tools)
                 and ("rule",r["id"].casefold()) not in excluded
                 and not blocked(r["title"]+" "+r["rule_text"]+" "+r["when_trigger"],terms)]
        routes = [(r["scope"], _format_procedure(r)) for r in _active_procedures(con)
                  if not r["stale_reason"] and scope_matches(r,workspace,active_tools)]
        refl = [_line(g) for g in top_guardrails_for_brief(db, limit=2)]
        used, attempted = 0, 0
        class RoutingLine(str):
            """Track admitted global candidates through byte-limited packing."""
            def __new__(cls, line, is_global):
                obj = str.__new__(cls, line)
                obj.is_global = is_global
                return obj

        def choose(items):
            nonlocal used, attempted
            out = []
            for scope, line in items:
                if scope == "global":
                    attempted += 1
                    if used >= 8:
                        continue
                    used += 1
                out.append(RoutingLine(line, scope == "global"))
            return out
        # Scoped matches first: a project-specific route cannot be starved by global prose.
        ordered = lambda items: sorted(items, key=lambda x: x[0] == "global")
        guardrails = choose(ordered(rules))
        procs = choose(ordered(routes))
        guardrails += choose([("global", line) for line in refl])
        habits = choose([("global", line) for line in habits])
        cards = [_format_entity_card(c) for c in _active(con)
                 if not c["stale_reason"] and scope_matches(c,workspace,active_tools)][:15]
        today = datetime.now(timezone(timedelta(hours=8))).date()
        journals = ["- " + d + ": " + _line(title) for d,title in con.execute(
            "SELECT date,title FROM journals WHERE date BETWEEN ? AND ? ORDER BY date DESC LIMIT 5",
            ((today-timedelta(days=4)).isoformat(), today.isoformat()))
                    if ("journal",d) not in excluded and not blocked(title, terms)]

    # All fixed lines (including markers and final newline) count. Partition, then
    # redistribute available bytes rather than crowding the protocol off the end.
    if procs and guardrails:
        sections = [
            ("肌肉记忆（SOP）", procs, 130),
            ("防复发戒律", guardrails, 110),
            ("实体（资料）", cards, 85),
            ("习惯", habits, 105),
            ("近日标题（资料）", journals, 60),
        ]
        weights = (0.28, 0.18, 0.28, 0.16, 0.10)
        entity_idx = 2
    elif procs:
        sections = [
            ("肌肉记忆（SOP）", procs, 140),
            ("实体（资料）", cards, 95),
            ("习惯", habits, 120),
            ("近日标题（资料）", journals, 64),
        ]
        weights = (0.32, 0.36, 0.20, 0.12)
        entity_idx = 1
    elif guardrails:
        sections = [
            ("防复发戒律", guardrails, 120),
            ("习惯", habits, 160),
            ("实体（资料）", cards, 95),
            ("近日标题（资料）", journals, 64),
        ]
        weights = (0.20, 0.30, 0.38, 0.12)
        entity_idx = 2
    else:
        sections = [("习惯", habits, 175), ("实体（资料）", cards, 100), ("近日标题（资料）", journals, 70)]
        weights = (0.39, 0.46, 0.15)
        entity_idx = 1

    base = [BEGIN, *(s[0] for s in sections), *WAKE, END]
    free = MAX_TOKENS - _bound("\n".join(base) + "\n")
    caps = [int(free * w) for w in weights[:-1]]
    caps.append(max(0, free - sum(caps)))
    wanted = [sum(min(_bound(r), limit) + 1 for r in rows) for _, rows, limit in sections]
    extra = sum(max(0, c - w) for c, w in zip(caps, wanted))
    lines = [BEGIN]
    injected_globals = 0
    for i, (title, rows, limit) in enumerate(sections):
        allowance = min(extra, max(0, wanted[i] - caps[i]))
        extra -= allowance
        lines.append(title)
        available = caps[i] + allowance
        # Give every hot card a slot before giving early cards long descriptions.
        if i == entity_idx and rows:
            limit = min(limit, max(14, available // len(rows) - 1))
        elif procs and i == 0 and rows:
            limit = min(limit, max(28, available // len(rows) - 1))
        packed = _pack(rows, available, limit)
        injected_globals += sum(getattr(row,"is_global",False) for row in rows[:len(packed)])
        lines.extend(packed)
    lines.extend([*WAKE, END])
    block = "\n".join(lines) + "\n"
    needs_prune = attempted > 8 or sum(wanted) > free
    return {"compiled_markdown": block, "est_tokens": _bound(block), "max_tokens": MAX_TOKENS,
            "budget_audit": {"global_count": injected_globals, "global_limit": 8, "needs_prune": needs_prune,
                             "excluded_stale_or_archived": filtered, "advice": "PRUNE >= ADD" if needs_prune else ""},
            "chars": len(block), "token_method": "utf8_byte_upper_bound"}
