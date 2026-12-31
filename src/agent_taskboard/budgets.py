"""Per-agent token budgets (tokens only — atb never prices anything).

A session is attributed to the local calendar day / week of its **last
activity**: a long-running session counts in the day it finished, it is not
split across days. "Today" and "this week" use the local timezone; weeks
start on Monday.

Only agents with a configured budget appear. "No data" (no session with a
recorded usage in that window) is ``None``, which renders as “无数据” —
never as zero.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo

from . import config, sessions

#: A budget is "near" from 80% and "over" at 100% of the limit.
NEAR_RATIO = 0.8
OVER_RATIO = 1.0

STATUSES = ("ok", "near", "over", "no_data")


_ALIASES = {
    "claude-code": "claude", "gemini-cli": "gemini", "codex-cli": "codex",
    "open-code": "opencode", "agy": "antigravity",
}


def _agent_key(name: str) -> str:
    return _ALIASES.get(name, name)


def _nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    if value < 0:
        return None
    return int(value)


def session_tokens(session) -> int | None:
    """Total tokens of one session (None when the store recorded nothing)."""
    resolver = getattr(session, "resolved_usage", None)
    usage = resolver() if callable(resolver) else getattr(session, "usage", None)
    if not usage or not isinstance(usage, dict):
        return None
    total = _nonneg_int(usage.get("total"))
    if total is not None:
        return total
    parts = [
        num
        for key in ("input", "output", "cache_read", "cache_write")
        if (num := _nonneg_int(usage.get(key))) is not None
    ]
    return sum(parts) if parts else None


def window_bounds(
    now: datetime, tz: tzinfo | None = None
) -> tuple[datetime, datetime]:
    """Return ``(day_start, week_start)`` as aware local datetimes.

    The week starts on Monday; both bounds are local midnights.
    """
    aware = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
    local = aware.astimezone(tz) if tz is not None else aware.astimezone()
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = day_start - timedelta(days=day_start.weekday())
    return day_start, week_start


def _ratio(used: int | None, limit: int | None) -> float | None:
    if used is None or not limit:
        return None
    return round(used / limit, 4)


def _scope_status(ratio: float | None) -> str:
    if ratio is None:
        return "no_data"
    if ratio >= OVER_RATIO:
        return "over"
    if ratio >= NEAR_RATIO:
        return "near"
    return "ok"


def _worst(statuses: list[str]) -> str:
    for status in ("over", "near", "ok"):
        if status in statuses:
            return status
    return "no_data"


def compute(
    cfg: config.Config,
    *,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    collected=None,
) -> list[dict]:
    """Budgets for every configured agent.

    ``now``/``tz`` exist for deterministic tests. ``collected`` lets a caller
    pass already-collected sessions; otherwise the adapters are scanned from
    the start of the current week.
    """
    budgets, _errors = config.configured_budgets(cfg)
    if not budgets:
        return []
    moment = now or datetime.now(timezone.utc)
    day_start, week_start = window_bounds(moment, tz)

    if not config.sessions_enabled(cfg):
        collected = ()
    elif collected is None:
        collected, _entries = sessions.collect_sessions(
            week_start.astimezone(timezone.utc), None
        )

    tracked = {_agent_key(name) for name in budgets}
    observations: dict[tuple[str, str | int], tuple[datetime, int]] = {}
    for index, session in enumerate(collected):
        last = getattr(session, "last_active_at", None)
        if last is None:
            continue
        aware_last = last.replace(tzinfo=timezone.utc) if last.tzinfo is None else last
        try:
            local_last = aware_last.astimezone(tz) if tz is not None else aware_last.astimezone()
        except (ValueError, OverflowError, OSError):
            continue
        if local_last < week_start:
            continue
        agent = _agent_key(session.adapter)
        if agent not in tracked:
            continue
        value = session_tokens(session)
        if value is None:
            continue
        # Aliases may report the same session at different times. Prefer the
        # latest reading, breaking timestamp ties by cumulative token count.
        identity = (agent, getattr(session, "id", None) or index)
        reading = (local_last, value)
        if identity not in observations or reading > observations[identity]:
            observations[identity] = reading

    day_totals: dict[str, int] = {}
    week_totals: dict[str, int] = {}
    for (agent, _), (local_last, value) in observations.items():
        week_totals[agent] = week_totals.get(agent, 0) + value
        if local_last >= day_start:
            day_totals[agent] = day_totals.get(agent, 0) + value

    entries: list[dict] = []
    for agent in sorted(budgets):
        budget = budgets[agent]
        key = _agent_key(agent)
        used_today = day_totals.get(key)
        used_week = week_totals.get(key)
        day_ratio = _ratio(used_today, budget.tokens_per_day)
        week_ratio = _ratio(used_week, budget.tokens_per_week)
        day_status = _scope_status(day_ratio)
        week_status = _scope_status(week_ratio)
        entries.append({
            "agent": agent,
            "tokens_per_day": budget.tokens_per_day,
            "tokens_per_week": budget.tokens_per_week,
            "used_today": used_today,
            "used_week": used_week,
            "day_ratio": day_ratio,
            "week_ratio": week_ratio,
            "day_status": day_status,
            "week_status": week_status,
            "status": _worst([day_status, week_status]),
        })
    return entries
