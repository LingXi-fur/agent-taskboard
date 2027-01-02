"""Stable, read-only JSON export for other tools (``atb export --json``).

The export is a *contract*: within one ``schema`` version fields are only
ever added — never removed and never repurposed. A breaking change bumps
``schema``. See docs/export.md (English) and docs/export.zh-CN.md.

It is read-only: it never writes a session store and never touches
``.taskboard/``. Sessions are the same objects ``atb sessions`` shows, with
each tool's **native** session id, so another tool can join the two data
sets.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gitops, history, sessions, stale
from .adapters.base import USAGE_KEYS
from .sheet import Sheet

#: Bump only for a breaking change (see the module docstring).
SCHEMA_VERSION = 1

#: Scan every session when --max-days is not given.
_ALL_HISTORY = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _iso(value: Any) -> str | None:
    """Render a datetime / epoch seconds as a UTC ISO-8601 string."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            value = datetime.fromtimestamp(float(value), tz=timezone.utc)
        if not isinstance(value, datetime):
            return str(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return None


def _created(sheet: Sheet) -> str | None:
    value = sheet.created
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, str) and value:
        raw = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            return _iso(datetime.fromisoformat(raw))
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _created_ts(sheet: Sheet) -> float | None:
    value = sheet.created
    if isinstance(value, datetime):
        try:
            moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return moment.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str) and value:
        raw = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            moment = datetime.fromisoformat(raw)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return moment.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _merge_map(
    repo_root: Path, cfg: config.Config, sheets: list[Sheet] | None = None,
    *, branches: dict | None = None,
) -> dict[str, str]:
    if sheets is None:
        from .cli import _load_tasks

        sheets = _load_tasks(repo_root)
    merges = history.target_merges(repo_root, cfg, sheets, branches=branches)
    return {tid: sha for tid, (sha, _) in merges.items()}


def _run_last_ts(repo_root: Path, task_id: str) -> float | None:
    last = checks.last_test_record(repo_root, task_id)
    if not last:
        return None
    stamp = str(last.get("timestamp") or "")
    raw = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
    try:
        moment = datetime.fromisoformat(raw)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _windows(
    transitions: dict[str, list[tuple[float, str, str]]],
    sheets: list[Sheet],
) -> dict[str, tuple[float, float | None]]:
    """Per-task start→review (or done) windows, from committed transitions."""
    windows: dict[str, tuple[float, float | None]] = {}
    for sheet in sheets:
        events = transitions.get(sheet.id, [])
        start = next((ts for ts, _f, to in events if to == "doing"), None)
        if start is None:
            continue
        end = next(
            (ts for ts, _f, to in events if to == "review" and ts >= start),
            None,
        )
        if end is None:
            end = next(
                (ts for ts, _f, to in events if to == "done" and ts >= start),
                None,
            )
        windows[sheet.id] = (start, end)
    return windows


def _segment_session_info(segments: list) -> dict | None:
    best = best_end = None
    for segment in segments:
        end = segment.end or segment.session.last_active_at
        if end is not None and (best_end is None or end > best_end):
            best, best_end = segment, end
    if best is None:
        return None
    return {
        "end": best_end,
        "last_message": best.session.last_message or "",
        "last_message_role": best.session.last_message_role or "",
        "adapter": best.session.adapter,
        "session_id": best.session.id,
    }


def _segment_usage(segments: list) -> dict[str, int] | None:
    """Sum the usage of a task's session segments (None when none recorded)."""
    totals: dict[str, int] = {}
    present: set[str] = set()
    for segment in segments:
        if not isinstance(segment.usage, dict) or not segment.usage:
            continue
        for key in USAGE_KEYS:
            value = segment.usage.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))
                or value < 0
            ):
                continue
            totals[key] = totals.get(key, 0) + int(value)
            present.add(key)
    tokens = {key: totals[key] for key in USAGE_KEYS if key in present}
    return tokens or None


def _branch_heads(repo_root: Path, base: str | None) -> dict[str, dict] | None:
    if base is not None:
        try:
            return gitops.branch_snapshot(base, cwd=repo_root, ahead_behind=True)
        except (gitops.GitError, OSError, ValueError):
            pass  # Git before 2.41 lacks %(ahead-behind). Try just the tips.
    try:
        return gitops.branch_snapshot(cwd=repo_root)
    except (gitops.GitError, OSError, ValueError):
        return None


def build_export(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    since_ts: float | None = None,
    max_days: int | None = None,
    use_cache: bool = True,
) -> dict:
    """Build the schema-1 export payload (read-only over repo and stores)."""
    from . import cache as cache_mod

    repo_root = Path(repo_root)
    transitions, _committed = _transitions(repo_root)

    scan_since = _ALL_HISTORY
    if max_days is not None and max_days > 0:
        from datetime import timedelta
        from .errors import AtbError

        try:
            scan_since = datetime.now(timezone.utc) - timedelta(days=max_days)
        except (OverflowError, ValueError) as exc:
            raise AtbError(f"invalid --max-days {max_days!r}: out of range") from exc
    if not config.sessions_enabled(cfg):
        by_task = {}
        excluded = {"sessions": 0, "segments": 0, "usage": None}
    else:
        parse_cache = cache_mod.open_cache(enabled=use_cache)
        try:
            collected, _entries = sessions.collect_sessions(
                scan_since, None, cache=parse_cache
            )
            worktrees, branches = sessions.session_task_maps(cfg, sheets)
            windows = _windows(transitions, sheets)
            known_ids = {sheet.id for sheet in sheets}
            allowed_roots = sessions.evidence_roots(
                [repo_root] + [path for path, _id in worktrees]
            )
            evidence_cache: dict[str, bool | None] = {}
            by_task = sessions.task_segments(
                collected, worktrees, branches, windows, known_ids,
                repo_root=repo_root, allowed_roots=allowed_roots,
                path_cache=evidence_cache,
            )
            excluded = sessions.off_repo_time_window_exclusions(
                collected, worktrees, windows, known_ids, allowed_roots,
                path_cache=evidence_cache,
            )
        finally:
            if parse_cache is not None:
                if scan_since == _ALL_HISTORY:
                    parse_cache.finish()
                else:
                    parse_cache.flush()

    base = None
    if any(s.status == "doing" and s.branch for s in sheets):
        try:
            base = checks.base_ref(cfg, repo_root)
        except (gitops.GitError, OSError):
            pass  # Use each sheet's recorded base.
    branch_heads = _branch_heads(repo_root, base)
    merges = _merge_map(repo_root, cfg, sheets, branches=branch_heads or None)
    lower_branches = {name.lower() for name in branch_heads} if branch_heads is not None else None

    tasks: list[dict] = []
    for sheet in sorted(sheets, key=lambda item: item.id):
        task_transitions = transitions.get(sheet.id, [])
        created_ts = _created_ts(sheet)
        run_ts = _run_last_ts(repo_root, sheet.id)
        activity_times = [ts for ts, _f, _t in task_transitions]
        if created_ts is not None:
            activity_times.append(created_ts)
        if run_ts is not None:
            activity_times.append(run_ts)
        last_activity = max(activity_times) if activity_times else None
        if since_ts is not None and (
            last_activity is None or last_activity < since_ts
        ):
            continue

        done_ts = None
        for stamp, _from, to in task_transitions:
            if to == "done":
                done_ts = stamp
        segments = by_task.get(sheet.id, [])
        sessions_payload = [
            {
                "adapter": segment.session.adapter,
                "id": segment.session.id,
                "started_at": _iso(segment.session.started_at),
                "last_active_at": _iso(segment.session.last_active_at),
                "from": _iso(segment.start),
                "to": _iso(segment.end),
                "basis": segment.basis,
                "usage": segment.usage,
            }
            for segment in sorted(
                segments,
                key=lambda item: (
                    item.start is None,
                    item.start or datetime.min.replace(tzinfo=timezone.utc),
                    item.session.id,
                ),
            )
        ]
        merged = sheet.id in merges
        session_info = _segment_session_info(segments)
        branch_entry = branch_heads.get(sheet.branch) if branch_heads is not None else None
        uncommitted_paths: list[str] | None = None
        if sheet.status in checks.ACTIVE_STATUSES and sheet.branch:
            worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
            if worktree.exists():
                uncommitted_paths = (
                    list(dict.fromkeys(
                        path
                        for _status, paths in stale.uncommitted_entries(
                            sheet, cfg, repo_root=repo_root
                        )
                        for path in paths
                    ))
                    if (worktree / ".git").exists()
                    else []
                )
        case_only_miss = (
            branch_heads is not None
            and branch_entry is None
            and bool(sheet.branch)
            and lower_branches is not None
            and sheet.branch.lower() in lower_branches
        )
        file_ts = (
            stale.file_activity_at(
                sheet, cfg, repo_root,
                commit_ts=branch_entry.get("committer_time") if branch_entry else None,
                commit_resolved=branch_heads is not None and not case_only_miss,
                uncommitted_paths=uncommitted_paths,
            )
            if sheet.status in checks.ACTIVE_STATUSES
            else None
        )
        all_paths: list[str] = []
        ahead: int | None = None
        head_resolved = branch_heads is not None
        if sheet.branch:
            try:
                if branch_heads is not None:
                    has_branch, case_match = gitops.branch_in_snapshot(
                        sheet.branch, branch_heads, repo_root, _lower=lower_branches,
                    )
                    head_resolved = not case_match
                else:
                    has_branch = sheet.status == "doing" and gitops.branch_exists(sheet.branch, cwd=repo_root)
                if sheet.status == "doing" and has_branch:
                    start = base if base is not None else sheet.base
                    all_paths = checks.task_changed_paths(
                        sheet, cfg, repo_root, base=start, uncommitted=uncommitted_paths,
                    )
                    if base is not None and branch_entry is not None and "ahead" in branch_entry:
                        ahead = branch_entry["ahead"]
                    else:
                        ahead, _ = checks.task_ahead_behind(sheet, cfg, repo_root, base=start)
            except (gitops.GitError, OSError):
                # A branch may have disappeared since for-each-ref. Verify evidence live.
                branch_entry = None
                head_resolved = False
                all_paths = []
                ahead = None
        test_result: str | None = None
        if sheet.status in checks.ACTIVE_STATUSES:
            evidence = checks.evaluate_test_evidence(
                repo_root, cfg, sheet,
                current_head=branch_entry["tip"] if branch_entry is not None else None,
                head_resolved=head_resolved,
            )
            test_result = checks.test_status(evidence)
        activity_fields = stale.stale_fields(
            sheet, cfg, repo_root,
            file_ts=file_ts,
            session_info=session_info,
            ahead=ahead,
            test_result=test_result,
            all_paths=all_paths,
            uncommitted_paths=uncommitted_paths,
        )
        tasks.append({
            "id": sheet.id,
            "title": sheet.title,
            "agent": sheet.agent,
            "status": sheet.status,
            "branch": sheet.branch or None,
            "created": _created(sheet),
            "done_at": _iso(done_ts),
            "merged": merged,
            "merge_commit": merges.get(sheet.id),
            "rework_count": history.rework_count(sheet),
            "sessions": sessions_payload,
            "usage": _segment_usage(segments),
            **activity_fields,
        })

    return {
        "schema": SCHEMA_VERSION,
        "generated": _iso(datetime.now(timezone.utc)),
        "repo": str(repo_root),
        "target": cfg.target,
        "tasks": tasks,
        "excluded": {"off_repo_time_window": excluded},
    }


def _transitions(
    repo_root: Path,
) -> tuple[dict[str, list[tuple[float, str, str]]], dict[str, str]]:
    """Reuse the one-git-call status history from ``atb stats``."""
    from . import stats

    return stats._status_history(repo_root)
