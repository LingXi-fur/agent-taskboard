"""Shared "latest activity" and conservative stale-task rules (T050).

Latest activity = max(file/commit activity, latest session-segment end).
Only ``doing`` tasks can be stale, and only when idle strictly exceeds
``config.stale_hours`` and no uncommitted file is growing. A reason is
returned only from fixed, checkable rules; otherwise it stays empty.
"""

from __future__ import annotations

import math
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

from . import checks, gitops

REASON_CONFLICT = "conflict markers in worktree"
REASON_QUESTION = "last session message is an agent question"
REASON_NO_CHECK = "commits exist but no check --test record"


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_reparse_tag", 0)
        or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    )


def iso_utc(timestamp: float | None) -> str | None:
    if timestamp is None or isinstance(timestamp, bool):
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _dt_to_utc_timestamp(value: datetime | None) -> float | None:
    if value is None:
        return None
    try:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).timestamp()
        return value.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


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
    commit_resolved: bool = False,
    uncommitted_paths: list[str] | None = None,
) -> float | None:
    """Latest commit/uncommitted-file/worktree-creation time, or ``None``."""
    if not sheet.branch:
        return None
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not worktree.exists():
        return None
    try:
        if commit_ts is None and not commit_resolved:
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


def _read_bounded_worktree_file(
    worktree: Path, resolved_worktree: Path, relative: str, limit: int
) -> bytes | None:
    if (
        not isinstance(relative, str)
        or not relative
        or "\x00" in relative
        or "\\" in relative
        or relative.startswith("/")
        or PureWindowsPath(relative).drive
    ):
        return None
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    current = worktree
    try:
        for segment in parts[:-1]:
            current = current / segment
            info = os.lstat(current)
            if (
                stat.S_ISLNK(info.st_mode)
                or _is_reparse(info)
                or not stat.S_ISDIR(info.st_mode)
            ):
                return None
        target = current / parts[-1]
        before = os.lstat(target)
        if (
            stat.S_ISLNK(before.st_mode)
            or _is_reparse(before)
            or not stat.S_ISREG(before.st_mode)
        ):
            return None
        if not target.resolve().is_relative_to(resolved_worktree):
            return None
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(target, flags)
    except (OSError, ValueError, RuntimeError):
        return None
    try:
        after = os.fstat(fd)
        if (
            _is_reparse(after)
            or not stat.S_ISREG(after.st_mode)
            or not os.path.samestat(before, after)
        ):
            return None
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def find_conflict_markers(worktree: Path, paths: list[str]) -> str | None:
    """Return the first changed path containing a git conflict marker block."""
    limit = 256 * 1024
    try:
        wt_info = os.lstat(worktree)
        if (
            stat.S_ISLNK(wt_info.st_mode)
            or _is_reparse(wt_info)
            or not stat.S_ISDIR(wt_info.st_mode)
        ):
            return None
        resolved_worktree = worktree.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    for relative in paths:
        raw = _read_bounded_worktree_file(worktree, resolved_worktree, relative, limit)
        if raw is None:
            continue
        data = raw.decode("utf-8", errors="ignore")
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
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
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


def _finite_timestamp(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return float(value)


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
    now_ts = time.time() if now is None else _finite_timestamp(now)
    if now_ts is None:
        now_ts = time.time()
    clean_file_ts = _finite_timestamp(file_ts)
    session_ts = None
    if session_info and session_info.get("end") is not None:
        session_ts = _finite_timestamp(_dt_to_utc_timestamp(session_info["end"]))
    candidates = [ts for ts in (clean_file_ts, session_ts) if ts is not None]
    latest = max(candidates) if candidates else None
    idle = max(0, int(now_ts - latest)) if latest is not None else None
    stale = False
    reason = None
    if sheet.status == "doing" and idle is not None:
        threshold = int(getattr(cfg, "stale_hours", 3)) * 3600
        if idle > threshold:
            worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
            growing = None
            if worktree.exists():
                if uncommitted_paths is not None:
                    growing = gitops.latest_mtime(worktree, uncommitted_paths)
                else:
                    growing = _latest_uncommitted_mtime(
                        uncommitted_entries(sheet, cfg, repo_root=repo_root), worktree)
            if growing is None or growing <= now_ts - threshold:
                stale = True
                reason = stale_reason(
                    sheet, cfg, repo_root,
                    all_paths=all_paths, ahead=ahead,
                    test_result=test_result, session_info=session_info,
                )
    return {
        "file_activity_at": iso_utc(clean_file_ts),
        "session_activity_at": iso_utc(session_ts),
        "stale": stale,
        "stale_reason": reason,
    }
