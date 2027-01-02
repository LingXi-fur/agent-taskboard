"""Read-only per-agent statistics (``atb stats``).

Aggregates the same history ``atb log`` reads — status transitions recorded
in git, test runs under ``.taskboard/runs/`` and rework notes in sheet bodies —
into one line per agent: throughput, rework rate, cycle time and test health.

Everything here is read-only. The only git call is one ``git log -p`` over
``.taskboard/tasks`` (run with :func:`agent_taskboard.gitops.git_env`, so no
index lock is ever taken); status transitions are reconstructed from the diff
instead of one ``git log``/``git show`` pair per task, which keeps 200 tasks
well under half a second.

Tasks whose sheets were never committed (or whose status changes were never
committed) show up as "missing history": they are counted in the totals but
excluded from the cycle-time metrics, and the table footer says how many there
are. A missing metric prints ``—`` instead of failing.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import checks, gitops, usage
from .history import rework_count
from .sheet import STATUSES, Sheet

#: Statuses that count as "in progress" for the totals column.
ACTIVE_STATUSES = ("doing", "review", "rework")

_COMMIT_LINE_RE = re.compile(r"^__COMMIT__(?P<ct>\d+)$")
_DIFF_LINE_RE = re.compile(r"^diff --git a/(?P<a>\S+) b/(?P<b>\S+)$")
_HUNK_LINE_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<new_start>\d+)(?:,\d+)? @@")
_TASK_PATH_RE = re.compile(r"^\.taskboard/tasks/(?P<task>.+)\.md$")
_STATUS_LINE_RE = re.compile(r'^[+-]status = "(?P<status>[a-z]+)"$')


# --------------------------------------------------------------------------- #
# status transitions (one git call for the whole board)
# --------------------------------------------------------------------------- #

def _status_history(
    repo_root: Path,
) -> tuple[dict[str, list[tuple[float, str, str]]], dict[str, str]]:
    """Return ``({task: [(ts, from, to)], ...}, {task: last committed status})``.

    One ``git log --reverse -p --unified=0`` over ``.taskboard/tasks`` feeds
    both maps: every ``+status = "..."`` line either introduces a task (first
    appearance) or is a transition from the previously seen status. Merge
    commits can replay the same ``-old``/``+new`` pair against the first
    parent; because the "from" state is tracked separately, a repeated pair is
    detected and not recorded twice.
    """
    lines = gitops.log_lines([
        "--reverse", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv",
        "--no-renames", "--no-relative", "--src-prefix=a/", "--dst-prefix=b/",
        "-G", '^status = "', "--format=__COMMIT__%ct", "-p", "--", ".taskboard/tasks",
    ], repo_root)
    try:
        return _parse_transitions(lines)
    except gitops.GitError:
        return {}, {}


def _parse_transitions(lines):
    transitions: dict[str, list[tuple[float, str, str]]] = {}
    committed: dict[str, str] = {}

    timestamp: float | None = None
    task: str | None = None
    new_file = False
    new_fences = 0
    hunk_removed_status = False
    hunk_new_line = 0
    for line in lines:
        commit = _COMMIT_LINE_RE.match(line)
        if commit is not None:
            timestamp = float(commit.group("ct"))
            task = None
            new_file = False
            new_fences = 0
            hunk_removed_status = False
            hunk_new_line = 0
            continue
        diff = _DIFF_LINE_RE.match(line)
        if diff is not None:
            path = _TASK_PATH_RE.match(diff.group("a"))
            task = path.group("task") if path is not None else None
            new_file = False
            new_fences = 0
            hunk_removed_status = False
            hunk_new_line = 0
            continue
        if task is None or timestamp is None:
            continue
        if line.startswith("new file mode "):
            new_file = True
            new_fences = 0
            continue
        hunk = _HUNK_LINE_RE.match(line)
        if hunk is not None:
            hunk_removed_status = False
            hunk_new_line = int(hunk.group("new_start"))
            continue
        if new_file and line in ("++++", "+\ufeff+++"):
            new_fences += 1
            continue
        status = _STATUS_LINE_RE.match(line)
        if status is None:
            continue
        val = status.group("status")
        if val not in STATUSES:
            continue
        if line[0] == "-":
            hunk_removed_status = True
            continue
        # Only accept frontmatter status lines: inside a new file's +++ fence,
        # paired with a removed -status line in the same hunk, or a first-seen
        # frontmatter status near the top of an existing sheet.
        if new_file:
            if new_fences != 1:
                continue
        elif hunk_removed_status:
            hunk_removed_status = False
        elif not (committed.get(task) is None and 0 < hunk_new_line <= 25):
            continue
        previous = committed.get(task)
        if previous is not None and previous != val:
            transitions.setdefault(task, []).append((timestamp, previous, val))
        committed[task] = val
    return transitions, committed


# --------------------------------------------------------------------------- #
# per-task facts
# --------------------------------------------------------------------------- #

def _created_ts(sheet: Sheet) -> float | None:
    value = sheet.created
    if isinstance(value, datetime):
        try:
            dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        raw = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _last_test(repo_root: Path, task_id: str) -> tuple[float | None, int | None]:
    """Return ``(timestamp, exit_code)`` of the last recorded test run."""
    last = checks.last_test_record(repo_root, task_id)
    if last is None:
        return None, None
    exit_code = last.get("exit_code")
    stamp = str(last.get("timestamp", ""))
    if stamp.endswith("Z"):
        stamp = stamp[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp(), exit_code
    except (ValueError, OverflowError, OSError):
        return None, exit_code


def _utc_from_epoch(ts: float | None) -> datetime | None:
    if ts is None or isinstance(ts, bool):
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def collect_task_facts(repo_root: Path, sheets: list[Sheet]) -> list[dict[str, Any]]:
    """Gather the raw per-task numbers, all from read-only sources."""
    import stat

    transitions, committed = _status_history(repo_root)
    facts: list[dict[str, Any]] = []
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    for sheet in sheets:
        events = list(transitions.get(sheet.id, []))
        last_committed = committed.get(sheet.id)
        sheet_path = repo_root / ".taskboard" / "tasks" / f"{sheet.id}.md"
        if last_committed is not None and sheet.status != last_committed:
            try:
                info = sheet_path.lstat()
                if (
                    not stat.S_ISLNK(info.st_mode)
                    and stat.S_ISREG(info.st_mode)
                    and not getattr(info, "st_reparse_tag", 0)
                    and not (getattr(info, "st_file_attributes", 0) & reparse_flag)
                ):
                    # an uncommitted status change: mirror `atb log` and date it by
                    # the sheet's mtime so a finished-but-uncommitted task still counts
                    events.append((info.st_mtime, last_committed, sheet.status))
            except OSError:
                pass

        done_ts = next((ts for ts, _f, to in events if to == "done"), None)
        start_ts = next((ts for ts, _f, to in events if to == "doing"), None)
        reviews = [
            ts
            for ts, _f, to in events
            if to == "review" and (done_ts is None or ts <= done_ts)
        ]
        test_ts, test_exit = _last_test(repo_root, sheet.id)
        created = _created_ts(sheet)
        activity = [ts for ts, _f, _to in events]
        activity += [value for value in (test_ts, created) if value is not None]
        facts.append({
            "id": sheet.id,
            "agent": sheet.agent or "(unknown)",
            "status": sheet.status,
            "start_ts": start_ts,
            "done_ts": done_ts,
            "last_review_ts": reviews[-1] if reviews else None,
            "rework_count": rework_count(sheet),
            "last_test_exit": test_exit,
            "last_activity": max(activity) if activity else None,
            "has_history": bool(events),
        })
    return facts


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #

def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(0.9 * len(ordered)))
    return ordered[min(len(ordered), rank) - 1]


def _rate(part: int, total: int) -> float | None:
    return round(part / total, 4) if total else None


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def _session_in_window(session: Any, since: datetime) -> bool:
    """Match adapter ``since`` filtering when sharing a wider session scan."""
    ts = getattr(session, "last_active_at", None)
    if ts is None:
        ts = getattr(session, "started_at", None)
    if ts is None:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts >= since


def summarize(
    repo_root: Path,
    sheets: list[Sheet],
    *,
    since: float | None = None,
    agent: str | None = None,
    cfg=None,
    usage_sessions=None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate per-agent statistics; never raises on missing history.

    ``cfg`` enables the token metric: sessions are mapped to tasks exactly
    like ``atb sessions`` does and summed per task (tokens only, no money).
    Without ``cfg`` the metric is ``None`` — this keeps the benchmark and
    unit tests free of session-store scans.
    """
    facts = collect_task_facts(repo_root, sheets)
    if since is not None:
        # A task with no recorded activity at all cannot be dated; when a
        # --since cut is requested such tasks are left out rather than
        # silently counted as recent.
        facts = [
            fact
            for fact in facts
            if fact["last_activity"] is not None
            and fact["last_activity"] >= since
        ]
    if agent is not None:
        facts = [fact for fact in facts if fact["agent"] == agent]

    per_task_usage: dict[str, dict] = {}
    if cfg is not None:
        since_dt = _utc_from_epoch(since) if since is not None else None
        scan_since = since_dt if since_dt is not None else usage.scan_since(None, now=now)
        per_task_usage = usage.task_usage(
            repo_root, cfg, sheets, since=scan_since, usage_sessions=usage_sessions
        )

    groups: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        groups.setdefault(fact["agent"], []).append(fact)

    agents: list[dict[str, Any]] = []
    missing_total = 0
    for name in sorted(groups):
        tasks = groups[name]
        done = [fact for fact in tasks if fact["status"] == "done"]
        dropped = [fact for fact in tasks if fact["status"] == "dropped"]
        active = [fact for fact in tasks if fact["status"] in ACTIVE_STATUSES]
        reworked = [fact for fact in tasks if fact["rework_count"] > 0]
        cycles = [
            fact["done_ts"] - fact["start_ts"]
            for fact in done
            if fact["start_ts"] is not None
            and fact["done_ts"] is not None
            and fact["done_ts"] >= fact["start_ts"]
        ]
        waits = [
            fact["done_ts"] - fact["last_review_ts"]
            for fact in done
            if fact["last_review_ts"] is not None
            and fact["done_ts"] is not None
            and fact["done_ts"] >= fact["last_review_ts"]
        ]
        tested = [fact for fact in done if fact["last_test_exit"] is not None]
        failed = [fact for fact in tested if fact["last_test_exit"] != 0]
        token_values = []
        for fact in done:
            total = _usage_total(per_task_usage.get(fact["id"]))
            if total is not None:
                token_values.append(float(total))
        missing = [fact for fact in tasks if not fact["has_history"]]
        missing_total += len(missing)
        agents.append({
            "agent": name,
            "tasks": len(tasks),
            "done": len(done),
            "dropped": len(dropped),
            "active": len(active),
            "rework_rate": _rate(len(reworked), len(tasks)),
            "avg_rework_count": _mean(
                [float(fact["rework_count"]) for fact in tasks]
            ),
            "cycle_median_seconds": _median(cycles),
            "cycle_p90_seconds": _p90(cycles),
            "cycle_samples": len(cycles),
            "review_wait_median_seconds": _median(waits),
            "review_wait_samples": len(waits),
            "test_failure_rate": _rate(len(failed), len(tested)),
            "test_samples": len(tested),
            "avg_tokens_per_done_task": (
                round(sum(token_values) / len(token_values))
                if token_values else None
            ),
            "token_samples": len(token_values),
            "missing_history": len(missing),
        })

    since_iso_dt = _utc_from_epoch(since) if since is not None else None
    return {
        "since": since_iso_dt.isoformat() if since_iso_dt is not None else None,
        "agent_filter": agent,
        "agents": agents,
        "missing_history_total": missing_total,
    }


def summarize_with_budgets(
    repo_root: Path,
    cfg,
    sheets: list[Sheet],
    *,
    since: float | None = None,
    agent: str | None = None,
    include_tokens: bool = True,
    now: datetime | None = None,
    tz=None,
) -> tuple[dict[str, Any], list[dict]]:
    """Compute per-agent stats and token budgets sharing at most ONE session scan."""
    from . import budgets, config, sessions

    sessions_on = config.sessions_enabled(cfg)
    want_tokens = bool(include_tokens and sessions_on)
    configured, _budget_errors = config.configured_budgets(cfg)
    want_budgets = bool(configured and sessions_on)

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)

    if want_tokens and want_budgets:
        since_dt = _utc_from_epoch(since) if since is not None else None
        stats_since = since_dt if since_dt is not None else usage.scan_since(None, now=moment)
        _day_start, week_start = budgets.window_bounds(moment, tz)
        budget_since = week_start.astimezone(timezone.utc)
        combined_since = min(stats_since, budget_since)
        collected, _entries = sessions.collect_sessions(combined_since, None)
        stats_sessions = (
            collected
            if combined_since == stats_since
            else [s for s in collected if _session_in_window(s, stats_since)]
        )
        summary = summarize(
            repo_root,
            sheets,
            since=since,
            agent=agent,
            cfg=cfg,
            usage_sessions=stats_sessions,
            now=moment,
        )
        budget_entries = budgets.compute(
            cfg, now=moment, tz=tz, collected=collected
        )
        return summary, budget_entries

    summary = summarize(
        repo_root,
        sheets,
        since=since,
        agent=agent,
        cfg=cfg if want_tokens else None,
        now=moment,
    )
    budget_entries = (
        budgets.compute(cfg, now=moment, tz=tz)
        if configured
        else []
    )
    return summary, budget_entries


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #

def _usage_total(summary: dict | None) -> int | None:
    """Total tokens of one task's usage summary (None when nothing recorded)."""
    if not summary:
        return None
    if summary.get("total") is not None:
        return int(summary["total"])
    parts = [
        int(summary[key])
        for key in ("input", "output", "cache_read", "cache_write")
        if summary.get(key) is not None
    ]
    return sum(parts) if parts else None


def _fmt_tokens(value: float | None) -> str:
    if value is None:
        return "—"
    total = int(value)
    if total >= 1_000_000:
        return f"{total / 1_000_000:.1f}M"
    if total >= 1_000:
        return f"{total / 1_000:.0f}k"
    return str(total)


_BUDGET_TEXTS: dict[str, dict[str, str]] = {
    "zh": {
        "heading": "预算（token）",
        "day": "今日",
        "week": "本周",
        "of": "{used} / {limit}（{percent}%）",
        "no_data": "无数据（上限 {limit}）",
        "ok": "✓ 正常",
        "near": "◔ 接近上限",
        "over": "✗ 已超出",
        "no_data_status": "○ 无数据",
    },
    "en": {
        "heading": "Token budgets",
        "day": "today",
        "week": "this week",
        "of": "{used} / {limit} ({percent}%)",
        "no_data": "no data (limit {limit})",
        "ok": "✓ ok",
        "near": "◔ near limit",
        "over": "✗ over budget",
        "no_data_status": "○ no data",
    },
}


def render_budgets(entries: list[dict], *, lang: str = "zh") -> str:
    """Render the per-agent token budget section ('' when none configured)."""
    if not entries:
        return ""
    texts = _BUDGET_TEXTS.get(lang, _BUDGET_TEXTS["zh"])
    lines = [f"## {texts['heading']}", ""]
    separator = ": " if lang == "en" else "："
    for entry in entries:
        parts: list[str] = []
        for label, used_key, limit_key, ratio_key, status_key in (
            (texts["day"], "used_today", "tokens_per_day", "day_ratio",
             "day_status"),
            (texts["week"], "used_week", "tokens_per_week", "week_ratio",
             "week_status"),
        ):
            limit = entry.get(limit_key)
            if limit is None:
                continue
            used = entry.get(used_key)
            if used is None:
                parts.append(
                    f"{label} {texts['no_data'].format(limit=_fmt_tokens(limit))}"
                    f" {texts['no_data_status']}"
                )
                continue
            ratio = entry.get(ratio_key)
            percent = f"{ratio * 100:.0f}" if ratio is not None else "?"
            status = entry.get(status_key) or "no_data"
            parts.append(
                f"{label} "
                + texts["of"].format(
                    used=_fmt_tokens(used), limit=_fmt_tokens(limit),
                    percent=percent,
                )
                + " "
                + texts.get(status, status)
            )
        lines.append(f"- {entry['agent']}{separator}" + " · ".join(parts))
    return "\n".join(lines)


def _fmt_pct(rate: float | None) -> str:
    return "—" if rate is None else f"{rate * 100:.0f}%"


def _fmt_number(value: float | None) -> str:
    return "—" if value is None else f"{value:g}"


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    value = float(seconds)
    if value < 60:
        return f"{value:.0f}s"
    if value < 3600:
        return f"{value / 60:.0f}m"
    if value < 48 * 3600:
        return f"{value / 3600:.1f}h"
    return f"{value / 86400:.1f}d"


_TEXTS: dict[str, dict[str, Any]] = {
    "zh": {
        "title": "按 Agent 统计",
        "headers": (
            "agent", "done", "dropped", "进行中", "返工率",
            "平均返工", "周期中位", "周期P90", "审查等待中位", "测试失败率",
            "平均token/任务",
        ),
        "missing": "注：{count} 个任务缺少状态历史，未计入周期统计。",
        "missing_none": "注：无缺少历史的任务。",
        "no_tasks": "（没有任务）",
        "no_data": "（无数据）",
    },
    "en": {
        "title": "Per-agent statistics",
        "headers": (
            "agent", "done", "dropped", "active", "rework rate",
            "avg reworks", "cycle median", "cycle P90", "review wait median",
            "test failures", "avg tokens/task",
        ),
        "missing": "Note: {count} task(s) have no status history and are "
                   "excluded from cycle times.",
        "missing_none": "Note: no tasks are missing history.",
        "no_tasks": "(no tasks)",
        "no_data": "(no data)",
    },
}


def render_stats(summary: dict[str, Any], *, lang: str = "zh") -> str:
    """Render the summarize() payload as a fixed-width table."""
    texts = _TEXTS.get(lang, _TEXTS["zh"])
    lines: list[str] = [texts["title"]]
    agents = summary["agents"]
    if not agents:
        lines.append(texts["no_tasks"])
    else:
        rows = []
        for entry in agents:
            rows.append([
                entry["agent"],
                str(entry["done"]),
                str(entry["dropped"]),
                str(entry["active"]),
                _fmt_pct(entry["rework_rate"]),
                _fmt_number(entry["avg_rework_count"]),
                _fmt_duration(entry["cycle_median_seconds"]),
                _fmt_duration(entry["cycle_p90_seconds"]),
                _fmt_duration(entry["review_wait_median_seconds"]),
                _fmt_pct(entry["test_failure_rate"]),
                _fmt_tokens(entry["avg_tokens_per_done_task"]),
            ])
        widths = [
            max(len(header), *(len(row[index]) for row in rows))
            for index, header in enumerate(texts["headers"])
        ]
        header_line = "  ".join(
            header.ljust(widths[index])
            for index, header in enumerate(texts["headers"])
        )
        lines.append(header_line)
        for row in rows:
            lines.append(
                "  ".join(
                    cell.ljust(widths[index]) for index, cell in enumerate(row)
                )
            )
    missing = summary.get("missing_history_total", 0)
    lines.append(
        texts["missing"].format(count=missing)
        if missing
        else texts["missing_none"]
    )
    return "\n".join(lines)
