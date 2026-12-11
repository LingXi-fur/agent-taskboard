#!/usr/bin/env python3
"""Read-only health check for all built-in session-store adapters.

Inspects local session logs over the last N days (default: 30, plus a 7-day
recent view) and reports ONLY counts, token totals, skip-reason categories,
and unhandled field/event names — never message content, prompts, or paths.

Optionally cross-checks daily token totals against a sibling ``tokens``
repository (read-only subprocess, ``use_cache=False``) and flags every day
whose difference exceeds ``--threshold`` percent (default: 2.0%).

Usage::

    python3 scripts/adapter_checkup.py
    python3 scripts/adapter_checkup.py --days 30 --recent-days 7
    python3 scripts/adapter_checkup.py --tokens-repo /path/to/tokens
    python3 scripts/adapter_checkup.py --no-tokens --json
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_taskboard.adapters import (  # noqa: E402
    antigravity,
    base,
    claude_code,
    codex,
    gemini_cli,
    opencode,
)

ADAPTER_ORDER = (
    "antigravity",
    "gemini-cli",
    "opencode",
    "claude-code",
    "codex",
)

TOKENS_SOURCE_MAP = {
    "antigravity": "antigravity",
    "claude-code": "claude",
    "codex": "codex",
    "gemini-cli": "gemini",
    "opencode": "opencode",
}

# Known / handled fields per adapter (anything outside these sets is reported
# as an unhandled field or event type with its occurrence count).
_AG_HANDLED_STEP_META = frozenset({1, 4})
_AG_HANDLED_GEN_TOP = frozenset({1})
_AG_HANDLED_GEN_OUTER = frozenset({4, 19, 20})
_AG_HANDLED_GEN_USAGE = frozenset({2, 3, 5, 9, 10})  # 9/10 intentionally ignored sub-breakdowns of 3
_AG_HANDLED_GEN_KV = frozenset({"request_id", "last_step_index"})
_AG_HANDLED_TOOL_ARGS = frozenset(antigravity._EVIDENCE_KEYS)

_CC_HANDLED_TYPES = frozenset({"user", "assistant"})
_CC_HANDLED_USAGE = frozenset({
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
})
_CC_HANDLED_CONTENT = frozenset({"text", "tool_use", "tool_result"})

_CX_HANDLED_TYPES = frozenset({
    "session_meta",
    "turn_context",
    "event_msg",
    "token_usage_record",
    "response_item",
})
_CX_HANDLED_EVENT_MSG = frozenset({"token_count"})
_CX_HANDLED_RESPONSE_ITEM = frozenset({
    "message",
    "function_call",
    "custom_tool_call",
})
_CX_HANDLED_USAGE = frozenset({
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "total_tokens",
})

_GC_HANDLED_ROOT = frozenset({
    "sessionId",
    "startTime",
    "lastUpdated",
    "messages",
})
_GC_HANDLED_MSG_TYPES = frozenset({"user", "gemini"})
_GC_HANDLED_TOKENS = frozenset({"input", "output", "cached", "total"})

_OC_HANDLED_MSG_TYPES = frozenset({
    "user",
    "assistant",
    "compaction",
    "idle",
    "system",
    "synthetic",
    "model-switched",
})
_OC_HANDLED_DATA_KEYS = frozenset({
    "time",
    "content",
    "text",
    "tokens",
    "model",
})
_OC_HANDLED_TOKENS = frozenset({
    "input",
    "output",
    "reasoning",
    "cache",
    "cache_read",
    "cache_write",
    "cached",
    "total",
})
_OC_HANDLED_PART_TYPES = frozenset({"tool", "text", "reasoning"})


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _window_bounds(days: int, recent_days: int) -> dict[str, Any]:
    tz = _local_tz()
    today = datetime.now(tz).date()
    since_long_date = today - timedelta(days=max(1, days) - 1)
    since_recent_date = today - timedelta(days=max(1, recent_days) - 1)
    since_long_dt = (
        datetime.combine(since_long_date, datetime.min.time(), tzinfo=tz)
        .astimezone(timezone.utc)
    )
    since_recent_dt = (
        datetime.combine(since_recent_date, datetime.min.time(), tzinfo=tz)
        .astimezone(timezone.utc)
    )
    return {
        "tz": tz,
        "today": today.isoformat(),
        "since_long": since_long_date.isoformat(),
        "since_recent": since_recent_date.isoformat(),
        "since_long_dt": since_long_dt,
        "since_recent_dt": since_recent_dt,
    }


def _collect_daily_from_sessions(
    sessions: list[base.Session], bounds: dict[str, Any]
) -> dict[str, Any]:
    tz = bounds["tz"]
    since_long = bounds["since_long"]
    since_recent = bounds["since_recent"]
    until = bounds["today"]

    daily_events: dict[str, int] = defaultdict(int)
    daily_sessions: dict[str, int] = defaultdict(int)
    parsed_long = 0
    parsed_recent = 0
    no_usage_long = 0
    no_usage_recent = 0
    empty_cwd_long = 0

    for session in sessions:
        last_active = session.last_active_at
        if last_active is None:
            continue
        last_day = last_active.astimezone(tz).date().isoformat()
        in_long = last_active >= bounds["since_long_dt"]
        in_recent = last_active >= bounds["since_recent_dt"]
        if in_long:
            parsed_long += 1
            if not session.cwd:
                empty_cwd_long += 1
        if in_recent:
            parsed_recent += 1

        usage = session.resolved_usage()
        if usage:
            if since_long <= last_day <= until:
                daily_sessions[last_day] += int(usage.get("total") or 0)
        else:
            if in_long:
                no_usage_long += 1
            if in_recent:
                no_usage_recent += 1

        for event in session.resolved_events():
            if not event.usage or event.timestamp is None:
                continue
            day = event.timestamp.astimezone(tz).date().isoformat()
            if since_long <= day <= until:
                total = event.usage.get("total")
                if total is None:
                    total = sum(
                        int(event.usage.get(k) or 0)
                        for k in ("input", "output", "cache_read", "cache_write")
                    )
                daily_events[day] += int(total)

    return {
        "parsed_long": parsed_long,
        "parsed_recent": parsed_recent,
        "no_usage_long": no_usage_long,
        "no_usage_recent": no_usage_recent,
        "empty_cwd_long": empty_cwd_long,
        "daily_events": dict(sorted(daily_events.items())),
        "daily_sessions": dict(sorted(daily_sessions.items())),
        "events_total_long": sum(daily_events.values()),
        "events_total_recent": sum(
            v for d, v in daily_events.items() if d >= since_recent
        ),
    }


def _inspect_antigravity(bounds: dict[str, Any]) -> dict[str, Any]:
    adapter = antigravity.AntigravityAdapter()
    if not adapter.available():
        return {"available": False}

    since_long_ts = bounds["since_long_dt"].timestamp()
    since_recent_ts = bounds["since_recent_dt"].timestamp()

    discovered_long = 0
    discovered_recent = 0
    skipped_long: Counter[str] = Counter()
    skipped_recent: Counter[str] = Counter()
    unhandled: Counter[str] = Counter()

    for path in adapter._databases():
        try:
            stamp = antigravity._stamp(path)
        except OSError:
            skipped_long["stat_error"] += 1
            continue
        mtime_s = stamp.st_mtime_ns / 1_000_000_000
        if mtime_s < since_long_ts:
            continue
        in_recent = mtime_s >= since_recent_ts
        discovered_long += 1
        if in_recent:
            discovered_recent += 1

        try:
            con = antigravity._connect_ro(path)
        except sqlite3.Error:
            skipped_long["open_error"] += 1
            if in_recent:
                skipped_recent["open_error"] += 1
            continue
        try:
            step_rows = con.execute(
                "SELECT idx, metadata FROM steps ORDER BY idx"
            ).fetchall()
            gen_rows = con.execute(
                "SELECT idx, data FROM gen_metadata ORDER BY idx"
            ).fetchall()
        except sqlite3.Error:
            skipped_long["schema_or_query_error"] += 1
            if in_recent:
                skipped_recent["schema_or_query_error"] += 1
            continue
        finally:
            con.close()

        max_step_sec = 0
        for idx, meta in step_rows:
            if type(idx) is not int or not isinstance(meta, (bytes, bytearray)):
                continue
            try:
                for field, wire, val in antigravity._iter_fields(bytes(meta)):
                    if field not in _AG_HANDLED_STEP_META:
                        unhandled[f"step_meta.f{field}"] += 1
                    elif field == 1 and wire == antigravity._WIRE_BYTES:
                        for f2, w2, v2 in antigravity._iter_fields(val):
                            if f2 == 1 and w2 == antigravity._WIRE_VARINT and v2 > 0:
                                if v2 > max_step_sec:
                                    max_step_sec = v2
                                break
                    elif field == 4 and wire == antigravity._WIRE_BYTES:
                        for f2, w2, v2 in antigravity._iter_fields(val):
                            if f2 == 3 and w2 == antigravity._WIRE_BYTES:
                                try:
                                    args = json.loads(v2.decode("utf-8"))
                                except (UnicodeDecodeError, ValueError):
                                    args = None
                                if isinstance(args, dict):
                                    for key in args:
                                        if key not in _AG_HANDLED_TOOL_ARGS:
                                            unhandled[f"tool_arg.{key}"] += 1
            except antigravity._BadProtobuf:
                skipped_long["bad_step_protobuf"] += 1
                if in_recent:
                    skipped_recent["bad_step_protobuf"] += 1

        if max_step_sec == 0:
            skipped_long["no_timestamps"] += 1
            if in_recent:
                skipped_recent["no_timestamps"] += 1
            continue
        if max_step_sec < since_long_ts:
            skipped_long["older_than_window"] += 1
            if in_recent:
                skipped_recent["older_than_window"] += 1
            continue
        if in_recent and max_step_sec < since_recent_ts:
            skipped_recent["older_than_recent_window"] += 1

        for _idx, raw in gen_rows:
            if not isinstance(raw, (bytes, bytearray)):
                continue
            try:
                outer = None
                for field, wire, val in antigravity._iter_fields(bytes(raw)):
                    if field not in _AG_HANDLED_GEN_TOP:
                        unhandled[f"gen_top.f{field}"] += 1
                    elif field == 1 and wire == antigravity._WIRE_BYTES and outer is None:
                        outer = val
                if outer is None:
                    continue
                for field, wire, val in antigravity._iter_fields(outer):
                    if field not in _AG_HANDLED_GEN_OUTER:
                        unhandled[f"gen_outer.f{field}"] += 1
                    elif field == 4 and wire == antigravity._WIRE_BYTES:
                        for uf, _uw, _uv in antigravity._iter_fields(val):
                            if uf not in _AG_HANDLED_GEN_USAGE:
                                unhandled[f"gen_usage.f{uf}"] += 1
                    elif field == 20 and wire == antigravity._WIRE_BYTES:
                        key, _ = antigravity._kv_entry(val)
                        if key is not None and key not in _AG_HANDLED_GEN_KV:
                            unhandled[f"gen_kv.{key}"] += 1
            except antigravity._BadProtobuf:
                skipped_long["bad_gen_protobuf"] += 1
                if in_recent:
                    skipped_recent["bad_gen_protobuf"] += 1

    sessions = list(adapter.sessions(bounds["since_long_dt"]))
    summary = _collect_daily_from_sessions(sessions, bounds)
    return {
        "available": True,
        "discovered_long": discovered_long,
        "discovered_recent": discovered_recent,
        "skipped_long": dict(skipped_long),
        "skipped_recent": dict(skipped_recent),
        "unhandled_fields": dict(unhandled.most_common()),
        **summary,
    }


def _inspect_gemini_cli(bounds: dict[str, Any]) -> dict[str, Any]:
    adapter = gemini_cli.GeminiCliAdapter()
    if not adapter.available():
        return {"available": False}

    store = adapter.store()
    since_long_dt = bounds["since_long_dt"]
    since_recent_dt = bounds["since_recent_dt"]

    discovered_long = 0
    discovered_recent = 0
    skipped_long: Counter[str] = Counter()
    skipped_recent: Counter[str] = Counter()
    unhandled: Counter[str] = Counter()

    for path in sorted(store.rglob("chats/session-*.json")):
        try:
            st = path.stat()
        except OSError:
            skipped_long["stat_error"] += 1
            continue
        mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        if mtime < since_long_dt - timedelta(days=2):
            continue
        in_recent_mtime = mtime >= since_recent_dt
        if st.st_size > gemini_cli.MAX_CHAT_BYTES:
            discovered_long += 1
            skipped_long["oversize"] += 1
            if in_recent_mtime:
                discovered_recent += 1
                skipped_recent["oversize"] += 1
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError, ValueError):
            discovered_long += 1
            skipped_long["bad_json"] += 1
            if in_recent_mtime:
                discovered_recent += 1
                skipped_recent["bad_json"] += 1
            continue
        if not isinstance(data, dict):
            discovered_long += 1
            skipped_long["non_dict"] += 1
            continue
        last_dt = base.parse_iso(data.get("lastUpdated"))
        msgs = data.get("messages") if isinstance(data.get("messages"), list) else []
        if last_dt is None:
            for msg in reversed(msgs):
                if isinstance(msg, dict):
                    last_dt = base.parse_iso(msg.get("timestamp"))
                    if last_dt is not None:
                        break
        if last_dt is None:
            if mtime >= since_long_dt:
                discovered_long += 1
                skipped_long["no_timestamps"] += 1
            continue
        if last_dt < since_long_dt:
            continue
        discovered_long += 1
        if last_dt >= since_recent_dt:
            discovered_recent += 1

        for key in data:
            if key not in _GC_HANDLED_ROOT:
                unhandled[f"root.{key}"] += 1
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            mtype = str(msg.get("type") or "")
            if mtype and mtype not in _GC_HANDLED_MSG_TYPES:
                unhandled[f"msg_type.{mtype}"] += 1
            tk = msg.get("tokens")
            if isinstance(tk, dict):
                for key in tk:
                    if key not in _GC_HANDLED_TOKENS:
                        unhandled[f"tokens.{key}"] += 1

    sessions = list(adapter.sessions(since_long_dt))
    summary = _collect_daily_from_sessions(sessions, bounds)
    return {
        "available": True,
        "discovered_long": discovered_long,
        "discovered_recent": discovered_recent,
        "skipped_long": dict(skipped_long),
        "skipped_recent": dict(skipped_recent),
        "unhandled_fields": dict(unhandled.most_common()),
        **summary,
    }


def _inspect_opencode(bounds: dict[str, Any]) -> dict[str, Any]:
    adapter = opencode.OpenCodeAdapter()
    if not adapter.available():
        return {"available": False}

    db_path = adapter.db_path()
    since_long_ms = int(bounds["since_long_dt"].timestamp() * 1000)
    since_recent_ms = int(bounds["since_recent_dt"].timestamp() * 1000)

    discovered_long = 0
    discovered_recent = 0
    skipped_long: Counter[str] = Counter()
    skipped_recent: Counter[str] = Counter()
    unhandled: Counter[str] = Counter()

    uri = f"file:{db_path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        con.execute("PRAGMA query_only = 1")
        discovered_long = con.execute(
            "SELECT COUNT(*) FROM session_v2 WHERE time_updated >= ?",
            (since_long_ms,),
        ).fetchone()[0]
        discovered_recent = con.execute(
            "SELECT COUNT(*) FROM session_v2 WHERE time_updated >= ?",
            (since_recent_ms,),
        ).fetchone()[0]
        null_time = con.execute(
            "SELECT COUNT(*) FROM session_v2 WHERE time_updated IS NULL"
        ).fetchone()[0]
        if null_time:
            skipped_long["null_time_updated"] += null_time

        for msg_type, raw in con.execute(
            "SELECT type, data FROM session_message WHERE time_created >= ?",
            (since_long_ms,),
        ):
            mtype = str(msg_type or "")
            if mtype and mtype not in _OC_HANDLED_MSG_TYPES:
                unhandled[f"msg_type.{mtype}"] += 1
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                skipped_long["bad_message_json"] += 1
                continue
            if not isinstance(data, dict):
                continue
            for key in data:
                if key not in _OC_HANDLED_DATA_KEYS:
                    unhandled[f"data.{key}"] += 1
            tk = data.get("tokens")
            if isinstance(tk, dict):
                for key in tk:
                    if key not in _OC_HANDLED_TOKENS:
                        unhandled[f"tokens.{key}"] += 1
                cache = tk.get("cache")
                if isinstance(cache, dict):
                    for key in cache:
                        if key not in ("read", "write"):
                            unhandled[f"tokens.cache.{key}"] += 1
            content = data.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        ptype = str(part.get("type") or "")
                        if ptype and ptype not in _OC_HANDLED_PART_TYPES:
                            unhandled[f"content_part.{ptype}"] += 1

        if opencode._table_exists(con, "session_part"):
            for ptype, count in con.execute(
                """
                SELECT type, COUNT(*) FROM session_part
                WHERE time_created >= ? GROUP BY type
                """,
                (since_long_ms,),
            ):
                pt = str(ptype or "")
                if pt and pt not in _OC_HANDLED_PART_TYPES:
                    unhandled[f"session_part.{pt}"] += int(count)
    finally:
        con.close()

    sessions = list(adapter.sessions(bounds["since_long_dt"]))
    summary = _collect_daily_from_sessions(sessions, bounds)
    return {
        "available": True,
        "discovered_long": discovered_long,
        "discovered_recent": discovered_recent,
        "skipped_long": dict(skipped_long),
        "skipped_recent": dict(skipped_recent),
        "unhandled_fields": dict(unhandled.most_common()),
        **summary,
    }


def _tail_last_timestamp(path: Path) -> datetime | None:
    try:
        tail = base.read_tail(path)
    except (OSError, base.AdapterError):
        return None
    last_ts = None
    for obj in base.json_lines(tail):
        stamp = base.parse_iso(obj.get("timestamp"))
        if stamp is not None:
            last_ts = stamp
    return last_ts


def _inspect_claude_code(bounds: dict[str, Any]) -> dict[str, Any]:
    adapter = claude_code.ClaudeCodeAdapter()
    if not adapter.available():
        return {"available": False}

    store = adapter.store()
    since_long_dt = bounds["since_long_dt"]
    since_recent_dt = bounds["since_recent_dt"]
    now = base.utcnow()

    discovered_long = 0
    discovered_recent = 0
    skipped_long: Counter[str] = Counter()
    skipped_recent: Counter[str] = Counter()
    unhandled: Counter[str] = Counter()

    for path in sorted(store.rglob("*.jsonl")):
        if "subagents" in path.parts:
            continue
        subs = claude_code._subagent_files(path)
        try:
            st = claude_code._stamp(path, subs)
        except OSError:
            skipped_long["stat_error"] += 1
            continue
        mtime = datetime.fromtimestamp(st.st_mtime_ns / 1_000_000_000, tz=timezone.utc)
        if mtime < since_long_dt:
            continue
        in_recent = mtime >= since_recent_dt
        discovered_long += 1
        if in_recent:
            discovered_recent += 1

        sess = adapter._session_from_file(path, since_long_dt, now)
        if sess is None:
            last_ts = _tail_last_timestamp(path)
            reason = "no_tail_timestamp" if last_ts is None else "older_than_window"
            skipped_long[reason] += 1
            if in_recent:
                skipped_recent[reason] += 1
            continue
        if in_recent and (sess.last_active_at is None or sess.last_active_at < since_recent_dt):
            skipped_recent["older_than_recent_window"] += 1

        for scan_path in [path, *subs]:
            try:
                with scan_path.open("rb") as handle:
                    for raw in handle:
                        try:
                            obj = json.loads(raw)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            skipped_long["bad_json_line"] += 1
                            continue
                        if not isinstance(obj, dict):
                            continue
                        etype = str(obj.get("type") or "")
                        if etype and etype not in _CC_HANDLED_TYPES:
                            unhandled[f"event.{etype}"] += 1
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        usage = msg.get("usage")
                        if isinstance(usage, dict):
                            for key in usage:
                                if key not in _CC_HANDLED_USAGE:
                                    unhandled[f"usage.{key}"] += 1
                        content = msg.get("content")
                        if isinstance(content, list):
                            for block in content:
                                if isinstance(block, dict):
                                    btype = str(block.get("type") or "")
                                    if btype and btype not in _CC_HANDLED_CONTENT:
                                        unhandled[f"content.{btype}"] += 1
            except OSError:
                skipped_long["read_error"] += 1

    sessions = list(adapter.sessions(since_long_dt))
    summary = _collect_daily_from_sessions(sessions, bounds)
    return {
        "available": True,
        "discovered_long": discovered_long,
        "discovered_recent": discovered_recent,
        "skipped_long": dict(skipped_long),
        "skipped_recent": dict(skipped_recent),
        "unhandled_fields": dict(unhandled.most_common()),
        **summary,
    }


def _inspect_codex(bounds: dict[str, Any]) -> dict[str, Any]:
    adapter = codex.CodexAdapter()
    if not adapter.available():
        return {"available": False}

    since_long_dt = bounds["since_long_dt"]
    since_recent_dt = bounds["since_recent_dt"]
    now = base.utcnow()

    discovered_long = 0
    discovered_recent = 0
    skipped_long: Counter[str] = Counter()
    skipped_recent: Counter[str] = Counter()
    unhandled: Counter[str] = Counter()
    seen_inodes: set[tuple[int, int]] = set()

    for store in adapter._stores():
        if not store.is_dir():
            continue
        for path in sorted(store.rglob("rollout-*.jsonl*")):
            try:
                st = path.stat()
            except OSError:
                skipped_long["stat_error"] += 1
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen_inodes:
                continue
            seen_inodes.add(key)
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            if mtime < since_long_dt:
                continue
            in_recent = mtime >= since_recent_dt
            discovered_long += 1
            if in_recent:
                discovered_recent += 1

            sess = adapter._session_from_file(path, since_long_dt, now)
            if sess is None:
                last_ts = _tail_last_timestamp(path)
                reason = "no_tail_timestamp" if last_ts is None else "older_than_window"
                skipped_long[reason] += 1
                if in_recent:
                    skipped_recent[reason] += 1
                continue
            if in_recent and (sess.last_active_at is None or sess.last_active_at < since_recent_dt):
                skipped_recent["older_than_recent_window"] += 1

            for raw in base.iter_lines_bounded(path):
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                etype = str(obj.get("type") or "")
                if etype and etype not in _CX_HANDLED_TYPES:
                    unhandled[f"event.{etype}"] += 1
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                if etype == "event_msg":
                    ptype = str(payload.get("type") or "")
                    if ptype and ptype not in _CX_HANDLED_EVENT_MSG:
                        unhandled[f"event_msg.{ptype}"] += 1
                    if ptype == "token_count":
                        info = payload.get("info")
                        if isinstance(info, dict):
                            for sub in ("total_token_usage", "last_token_usage"):
                                u = info.get(sub)
                                if isinstance(u, dict):
                                    for uk in u:
                                        if uk not in _CX_HANDLED_USAGE:
                                            unhandled[f"usage.{uk}"] += 1
                elif etype == "token_usage_record":
                    for sub in ("thread_token_usage", "usage"):
                        u = payload.get(sub)
                        if isinstance(u, dict):
                            for uk in u:
                                if uk not in _CX_HANDLED_USAGE:
                                    unhandled[f"usage.{uk}"] += 1
                elif etype == "response_item":
                    ptype = str(payload.get("type") or "")
                    if ptype and ptype not in _CX_HANDLED_RESPONSE_ITEM:
                        unhandled[f"response_item.{ptype}"] += 1

    sessions = list(adapter.sessions(since_long_dt))
    summary = _collect_daily_from_sessions(sessions, bounds)
    return {
        "available": True,
        "discovered_long": discovered_long,
        "discovered_recent": discovered_recent,
        "skipped_long": dict(skipped_long),
        "skipped_recent": dict(skipped_recent),
        "unhandled_fields": dict(unhandled.most_common()),
        **summary,
    }


def _load_tokens_reference(
    tokens_repo: Path,
    selected_adapters: list[str],
    bounds: dict[str, Any],
) -> dict[str, Any]:
    """Run the sibling ``tokens`` repo read-only in a subprocess."""
    sources = [TOKENS_SOURCE_MAP[name] for name in selected_adapters]
    helper = r"""
import json, sys
from collections import defaultdict
from tokens_cli import readers

payload = json.loads(sys.stdin.read())
since_long = payload["since_long"]
until = payload["until"]
out = {}
for src in payload["sources"]:
    report = {}
    try:
        recs = readers.read_all(sources=[src], use_cache=False, collection_report=report)
    except Exception as exc:
        out[src] = {"error": f"{type(exc).__name__}: {exc}", "report": report}
        continue
    daily = defaultdict(int)
    for rec in recs:
        day = rec.get("date")
        if day and since_long <= day <= until:
            daily[day] += int(rec.get("total") or 0)
    out[src] = {"daily": dict(sorted(daily.items())), "report": report}
print(json.dumps(out))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tokens_repo / "src")
    proc = subprocess.run(
        [sys.executable, "-c", helper],
        input=json.dumps({
            "sources": sources,
            "since_long": bounds["since_long"],
            "until": bounds["today"],
        }),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return {"_error": proc.stderr.strip() or f"exit code {proc.returncode}"}
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"_error": f"invalid JSON from tokens subprocess: {exc}"}


def _compare_daily(
    atb_daily: dict[str, int],
    tokens_daily: dict[str, int],
    *,
    since_recent: str,
    threshold_pct: float,
) -> dict[str, Any]:
    days = sorted(set(atb_daily) | set(tokens_daily))
    flagged: list[dict[str, Any]] = []
    for day in days:
        atb_val = atb_daily.get(day, 0)
        tok_val = tokens_daily.get(day, 0)
        if tok_val == 0 and atb_val == 0:
            continue
        if tok_val == 0:
            diff_pct = 100.0
        else:
            diff_pct = (atb_val - tok_val) / tok_val * 100.0
        if abs(diff_pct) > threshold_pct:
            flagged.append({
                "date": day,
                "atb_tokens": atb_val,
                "tokens_repo": tok_val,
                "diff": atb_val - tok_val,
                "diff_pct": round(diff_pct, 2),
                "recent": day >= since_recent,
            })

    tok_long = sum(tokens_daily.values())
    tok_recent = sum(v for d, v in tokens_daily.items() if d >= since_recent)
    atb_long = sum(atb_daily.values())
    atb_recent = sum(v for d, v in atb_daily.items() if d >= since_recent)

    def _pct(a: int, b: int) -> float:
        if b == 0:
            return 0.0 if a == 0 else 100.0
        return round((a - b) / b * 100.0, 2)

    return {
        "tokens_total_long": tok_long,
        "tokens_total_recent": tok_recent,
        "diff_pct_long": _pct(atb_long, tok_long),
        "diff_pct_recent": _pct(atb_recent, tok_recent),
        "flagged_days": flagged,
    }


def run_checkup(
    *,
    days: int = 30,
    recent_days: int = 7,
    adapters_filter: list[str] | None = None,
    tokens_repo: Path | None = None,
    threshold_pct: float = 2.0,
) -> dict[str, Any]:
    bounds = _window_bounds(days, recent_days)
    selected = list(adapters_filter) if adapters_filter else list(ADAPTER_ORDER)
    inspectors = {
        "antigravity": _inspect_antigravity,
        "gemini-cli": _inspect_gemini_cli,
        "opencode": _inspect_opencode,
        "claude-code": _inspect_claude_code,
        "codex": _inspect_codex,
    }

    tokens_ref: dict[str, Any] = {}
    if tokens_repo is not None and (tokens_repo / "src" / "tokens_cli").is_dir():
        tokens_ref = _load_tokens_reference(tokens_repo, selected, bounds)

    results: dict[str, Any] = {}
    for name in selected:
        info = inspectors[name](bounds)
        if info.get("available") and tokens_ref and "_error" not in tokens_ref:
            src_key = TOKENS_SOURCE_MAP[name]
            ref_entry = tokens_ref.get(src_key, {})
            if "daily" in ref_entry:
                info["tokens_comparison"] = _compare_daily(
                    info["daily_events"],
                    ref_entry["daily"],
                    since_recent=bounds["since_recent"],
                    threshold_pct=threshold_pct,
                )
            elif "error" in ref_entry:
                info["tokens_comparison"] = {"error": ref_entry["error"]}
        results[name] = info

    return {
        "window_days": days,
        "recent_days": recent_days,
        "since_long": bounds["since_long"],
        "since_recent": bounds["since_recent"],
        "until": bounds["today"],
        "threshold_pct": threshold_pct,
        "tokens_repo_used": bool(tokens_ref and "_error" not in tokens_ref),
        "tokens_error": tokens_ref.get("_error"),
        "adapters": results,
    }


def _fmt_counter(items: dict[str, int], *, limit: int = 8) -> str:
    if not items:
        return "-"
    pairs = list(items.items())[:limit]
    text = ", ".join(f"{k}({v})" for k, v in pairs)
    if len(items) > limit:
        text += f" (+{len(items) - limit} more)"
    return text


def print_report(report: dict[str, Any]) -> None:
    days = report["window_days"]
    recent = report["recent_days"]
    print(
        f"Adapter Checkup ({report['since_long']} .. {report['until']}, "
        f"{days}d / recent {recent}d from {report['since_recent']})"
    )
    if report.get("tokens_error"):
        print(f"tokens reference error: {report['tokens_error']}")
    print()
    header = (
        f"{'Adapter':<12} | {'Disc/Parse(' + str(days) + 'd)':>15} | "
        f"{'Disc/Parse(' + str(recent) + 'd)':>14} | "
        f"{'Skip(' + str(days) + 'd)':>9} | {'Diff(' + str(days) + 'd)':>9} | "
        f"{'Diff(' + str(recent) + 'd)':>8} | {'Flagged>' + str(report['threshold_pct']) + '%':>12}"
    )
    print(header)
    print("-" * len(header))
    for name, info in report["adapters"].items():
        if not info.get("available"):
            print(f"{name:<12} | {'unavailable':>15} |")
            continue
        disc_l = f"{info['discovered_long']}/{info['parsed_long']}"
        disc_r = f"{info['discovered_recent']}/{info['parsed_recent']}"
        skip_l = sum(info["skipped_long"].values())
        comp = info.get("tokens_comparison") or {}
        if "diff_pct_long" in comp:
            diff_l = f"{comp['diff_pct_long']:+.2f}%"
            diff_r = f"{comp['diff_pct_recent']:+.2f}%"
            flagged_n = str(len(comp["flagged_days"]))
        else:
            diff_l = diff_r = flagged_n = "n/a"
        print(
            f"{name:<12} | {disc_l:>15} | {disc_r:>14} | {skip_l:>9} | "
            f"{diff_l:>9} | {diff_r:>8} | {flagged_n:>12}"
        )

    print()
    for name, info in report["adapters"].items():
        if not info.get("available"):
            continue
        print(f"[{name}]")
        print(
            f"  tokens ({days}d/{recent}d): "
            f"atb={info['events_total_long']:,} / {info['events_total_recent']:,}"
        )
        comp = info.get("tokens_comparison") or {}
        if "tokens_total_long" in comp:
            print(
                f"  tokens_repo ({days}d/{recent}d): "
                f"{comp['tokens_total_long']:,} / {comp['tokens_total_recent']:,} "
                f"(diff {comp['diff_pct_long']:+.2f}% / {comp['diff_pct_recent']:+.2f}%)"
            )
        print(f"  skipped ({days}d): {_fmt_counter(info['skipped_long'])}")
        print(f"  skipped ({recent}d): {_fmt_counter(info['skipped_recent'])}")
        print(
            f"  unhandled fields ({days}d): "
            f"{_fmt_counter(info['unhandled_fields'], limit=16)}"
        )
        if comp.get("flagged_days"):
            print(f"  flagged days (|diff| > {report['threshold_pct']}%):")
            for row in comp["flagged_days"]:
                tag = " [7d]" if row["recent"] else ""
                print(
                    f"    {row['date']}: atb={row['atb_tokens']:,} "
                    f"tokens={row['tokens_repo']:,} "
                    f"diff={row['diff']:+,} ({row['diff_pct']:+.2f}%){tag}"
                )
        print()


def _default_tokens_repo() -> Path | None:
    env = os.environ.get("ATB_TOKENS_REPO")
    if env:
        return Path(env)
    for candidate in (
        ROOT.parent / "tokens",
        ROOT.parent.parent / "tokens",
        Path.home() / "代码" / "tokens",
    ):
        if (candidate / "src" / "tokens_cli").is_dir():
            return candidate
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only adapter checkup (counts and field names only)."
    )
    parser.add_argument("--days", type=int, default=30, help="Long window in days (default: 30)")
    parser.add_argument(
        "--recent-days", type=int, default=7, help="Recent window in days (default: 7)"
    )
    parser.add_argument(
        "--adapter",
        action="append",
        choices=list(ADAPTER_ORDER),
        help="Check only selected adapter(s); repeatable",
    )
    parser.add_argument(
        "--tokens-repo",
        type=Path,
        default=None,
        help="Path to sibling tokens repo for daily token cross-check",
    )
    parser.add_argument(
        "--no-tokens",
        action="store_true",
        help="Skip cross-check against the tokens repo",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=2.0,
        help="Flag days whose absolute percentage difference exceeds this value (default: 2.0)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    tokens_repo = None if args.no_tokens else (args.tokens_repo or _default_tokens_repo())
    report = run_checkup(
        days=args.days,
        recent_days=args.recent_days,
        adapters_filter=args.adapter,
        tokens_repo=tokens_repo,
        threshold_pct=args.threshold,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
