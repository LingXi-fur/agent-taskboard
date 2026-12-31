"""Shared "latest activity" and conservative stale-task rules (T050).

Latest activity = max(file/commit activity, latest session-segment end).
Only ``doing`` tasks can be stale, and only when idle strictly exceeds
``config.stale_hours`` and no uncommitted file is growing. A reason is
returned only from fixed, checkable rules; otherwise it stays empty.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import checks, gitops

REASON_CONFLICT = "conflict markers in worktree"
REASON_QUESTION = "last session message is an agent question"
REASON_NO_CHECK = "commits exist but no check --test record"


def iso_utc(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _dt_to_utc_timestamp(value: datetime | None) -> float | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).timestamp()
    return value.timestamp()


@gitops.per_worktree()
def uncommitted_entries(
    sheet, cfg, *, repo_root: Path | None = None
) -> list[tuple[str, list[str]]]:
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not worktree.exists() or not (worktree / ".git").exists():
        return []
    try:
        return gitops.uncommitted_entries(worktree)
    except (gitops.GitError, OSError):
        return []


def file_activity_at(
    sheet,
    cfg,
    repo_root: Path,
    *,
    commit_ts: float | None = None,
    uncommitted_paths: list[str] | None = None,
) -> float | None:
    """Latest commit/uncommitted-file/worktree-creation time, or ``None``."""
    if not sheet.branch:
        return None
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not worktree.exists():
        return None
    try:
        if commit_ts is None:
            commit_ts = gitops.commit_time(sheet.branch, cwd=repo_root)
    except (gitops.GitError, OSError):
        commit_ts = None
    activity = commit_ts
    if uncommitted_paths is None:
        uncommitted = [
            path for _status, paths in uncommitted_entries(sheet, cfg, repo_root=repo_root)
            for path in paths
        ]
    else:
        uncommitted = uncommitted_paths
    latest = gitops.latest_mtime(worktree, uncommitted)
    if latest is not None:
        activity = max(activity or 0.0, latest)
    try:
        git_mtime = (worktree / ".git").stat().st_mtime
        activity = max(activity or 0.0, git_mtime)
    except OSError:
        pass
    return activity


def _latest_uncommitted_mtime(entries: list[tuple[str, list[str]]],
                              worktree: Path) -> float | None:
    latest = None
    for _status, paths in entries:
        mtime = gitops.latest_mtime(worktree, paths)
        if mtime is not None and (latest is None or mtime > latest):
            latest = mtime
    return latest


def find_conflict_markers(worktree: Path, paths: list[str]) -> str | None:
    """Return the first changed path containing a git conflict marker block."""
    limit = 256 * 1024
    for relative in paths:
        target = worktree / relative
        if not target.is_file() or target.is_symlink():
            continue
        try:
            with target.open("rb") as fh:
                raw = fh.read(limit)
            data = raw.decode("utf-8", errors="ignore")
        except OSError:
            continue
        stage = 0  # 0: none, 1: saw <<<<<<<, 2: saw =======
        for line in data.splitlines():
            if line.startswith("<<<<<<< "):
                stage = 1
            elif stage == 1 and line.rstrip("\r") == "=======":
                stage = 2
            elif stage == 2 and line.startswith(">>>>>>> "):
                return relative
    return None


def stale_reason(
    sheet,
    cfg,
    repo_root: Path,
    *,
    all_paths: list[str],
    ahead: int | None,
    test_result: str | None,
    session_info: dict | None,
) -> str | None:
    """Return a fixed reason only when the evidence is unambiguous."""
    worktree = checks.resolve_worktree(cfg, sheet)
    if worktree.exists():
        conflict = find_conflict_markers(worktree, all_paths)
        if conflict:
            return f"{REASON_CONFLICT}: {conflict}"
    if session_info:
        message = (session_info.get("last_message") or "").rstrip()
        if (session_info.get("last_message_role") == "assistant"
                and message.endswith(("?", "？"))):
            return REASON_QUESTION
    if ahead and test_result is None:
        return REASON_NO_CHECK
    return None


def stale_fields(
    sheet,
    cfg,
    repo_root: Path,
    *,
    file_ts: float | None,
    session_info: dict | None,
    ahead: int | None,
    test_result: str | None,
    all_paths: list[str],
    uncommitted_paths: list[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute the additive status/export fields for one task."""
    now = time.time() if now is None else now
    session_ts = None
    if session_info and session_info.get("end") is not None:
        session_ts = _dt_to_utc_timestamp(session_info["end"])
    candidates = [ts for ts in (file_ts, session_ts) if ts is not None]
    latest = max(candidates) if candidates else None
    idle = max(0, int(now - latest)) if latest is not None else None
    stale = False
    reason = None
    if sheet.status == "doing" and idle is not None:
        threshold = int(getattr(cfg, "stale_hours", 3)) * 3600
        if idle > threshold:
            worktree = checks.resolve_worktree(cfg, sheet)
            growing = None
            if worktree.exists():
                if uncommitted_paths is not None:
                    growing = gitops.latest_mtime(worktree, uncommitted_paths)
                else:
                    growing = _latest_uncommitted_mtime(
                        uncommitted_entries(sheet, cfg), worktree)
            if growing is None or growing <= now - threshold:
                stale = True
                reason = stale_reason(
                    sheet, cfg, repo_root,
                    all_paths=all_paths, ahead=ahead,
                    test_result=test_result, session_info=session_info,
                )
    return {
        "file_activity_at": iso_utc(file_ts),
        "session_activity_at": iso_utc(session_ts),
        "stale": stale,
        "stale_reason": reason,
    }
