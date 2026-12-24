"""Shared business logic for ``check``, ``status``, ``conflicts`` and ``review``.

These helpers compute the git-backed metrics (changed paths, violations,
ahead/behind, last test result) and the cross-task conflict pairing.  Pure
pieces (path intersection) are kept separate from the git calls so they stay
easy to reason about.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import config, gitops, scope
from .sheet import Sheet

ACTIVE_STATUSES = ("doing", "review", "rework")


def resolve_worktree(cfg: config.Config, sheet: Sheet) -> Path:
    return config.resolve_worktree_root(cfg) / sheet.id


def task_base_rev(sheet: Sheet, cfg: config.Config, repo_root: Path) -> str:
    """Return the revision the task's committed changes start from.

    Uses the target branch: git's ``target...branch`` three-dot form diffs
    from ``merge-base(target, branch)``, so commits the task absorbed from
    the target (``atb sync``, fast-forward of the target) are not counted as
    task changes.  Falls back to the recorded ``sheet.base`` when the target
    branch cannot be resolved (e.g. it does not exist).
    """
    if cfg.target and gitops.branch_exists(cfg.target, cwd=repo_root):
        return cfg.target
    return sheet.base


def task_committed(sheet: Sheet, cfg: config.Config, repo_root: Path) -> list[str]:
    start = task_base_rev(sheet, cfg, repo_root)
    return gitops.changed_files(start, sheet.branch, cwd=repo_root)


def task_ahead_behind(
    sheet: Sheet, cfg: config.Config, repo_root: Path
) -> tuple[int, int]:
    """Return ``(ahead, behind)`` of the task branch relative to the target."""
    return gitops.rev_list_count(
        task_base_rev(sheet, cfg, repo_root), sheet.branch, cwd=repo_root
    )


def task_uncommitted(sheet: Sheet, cfg: config.Config) -> list[str]:
    worktree = resolve_worktree(cfg, sheet)
    if not worktree.exists():
        return []
    return gitops.uncommitted_files(worktree)


def task_changed_paths(sheet: Sheet, cfg: config.Config, repo_root: Path) -> list[str]:
    return list(dict.fromkeys(task_committed(sheet, cfg, repo_root) + task_uncommitted(sheet, cfg)))


def classify_violations(
    paths: list[str], allow: list[str], deny: list[str]
) -> tuple[list[str], list[str]]:
    """Return ``(denied, outside)`` paths for ``paths`` under ``allow``/``deny``."""
    classification = scope.classify(paths, allow, deny)
    denied = [p for p in paths if classification[p] == "denied"]
    outside = [p for p in paths if classification[p] == "outside"]
    return denied, outside


def last_test_record(repo_root: Path, task_id: str) -> dict | None:
    """Return the last ``check --test`` record, or ``None`` when absent."""
    path = repo_root / ".taskboard" / "runs" / f"{task_id}.jsonl"
    if not path.exists():
        return None
    last_line: str | None = None
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                last_line = line.strip()
    if last_line is None:
        return None
    try:
        record = json.loads(last_line)
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def last_test_result(repo_root: Path, task_id: str) -> str | None:
    """Return ``"ok"``, ``"fail"`` or ``None`` from the last run record."""
    record = last_test_record(repo_root, task_id)
    if record is None:
        return None
    return "ok" if record.get("exit_code") == 0 else "fail"


def record_overlap(
    result: dict, a: str, b: str, common: set[str], dirty: set[str], conflicts: list[str]
) -> None:
    """Git verifies committed tips only. Keep pending paths out of clean results."""
    if conflicts:
        result["conflicts"].append({"a": a, "b": b, "files": sorted(set(conflicts))})
    elif clean := common - dirty:
        result["mergeable"].append({"a": a, "b": b, "files": sorted(clean)})
    if pending := common & dirty:
        result["pending"].append({"a": a, "b": b, "files": sorted(pending)})


def compute_conflicts(
    active_sheets: list[Sheet], cfg: config.Config, repo_root: Path,
    *, changes: dict[str, tuple[list[str], list[str]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Compute conflict and overlap categories across active tasks.

    Returns ``{"conflicts": [...], "mergeable": [...], "pending": [...], "drift": [...],
    "errors": [...]}`` where ``conflicts`` entries are ``{"a", "b", "files"}``
    (real merge conflicts), ``mergeable`` entries are ``{"a", "b", "files"}``
    (committed overlap with clean auto-merge), "pending" entries are
    pairs with at least one overlapping uncommitted change, ``drift`` entries are
    ``{"task", "files"}`` (target moved files the task also touched after its
    baseline) and ``errors`` entries are ``{"tasks", "message"}`` for tasks or
    pairs whose state could not be determined (e.g. a deleted branch).
    """
    result: dict[str, list[dict[str, Any]]] = {
        "conflicts": [],
        "mergeable": [],
        "pending": [],
        "drift": [],
        "errors": [],
    }

    files_by_id: dict[str, set[str]] = {}
    dirty_by_id: dict[str, set[str]] = {}
    sheets_by_id: dict[str, Sheet] = {}
    for sheet in active_sheets:
        if not sheet.base or not sheet.branch:
            result["errors"].append(
                {"tasks": [sheet.id], "message": "task has no base/branch"}
            )
            continue
        try:
            if changes is not None and sheet.id in changes:
                committed, dirty = changes[sheet.id]
            else:
                committed = task_committed(sheet, cfg, repo_root)
                dirty = task_uncommitted(sheet, cfg)
            dirty_by_id[sheet.id] = set(dirty)
            files_by_id[sheet.id] = set(committed) | dirty_by_id[sheet.id]
        except gitops.GitError as exc:
            result["errors"].append({"tasks": [sheet.id], "message": str(exc)})
            continue
        sheets_by_id[sheet.id] = sheet

    ids = sorted(files_by_id)
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = ids[i], ids[j]
            common = files_by_id[a] & files_by_id[b]
            if not common:
                continue
            try:
                conflicts = gitops.merge_tree_conflicts(
                    sheets_by_id[a].branch, sheets_by_id[b].branch, cwd=repo_root
                )
            except gitops.GitError as exc:
                result["errors"].append({"tasks": [a, b], "message": str(exc)})
                continue
            record_overlap(result, a, b, common, dirty_by_id[a] | dirty_by_id[b], conflicts)

    try:
        target_head = gitops.rev_parse(cfg.target, cwd=repo_root)
    except gitops.GitError:
        target_head = None
    if target_head is not None:
        for sheet in active_sheets:
            if sheet.id not in files_by_id or not sheet.base:
                continue
            try:
                target_changed = gitops.changed_files(
                    sheet.base, target_head, cwd=repo_root
                )
            except gitops.GitError:
                continue
            drift = sorted(set(files_by_id[sheet.id]) & set(target_changed))
            if drift:
                result["drift"].append({"task": sheet.id, "files": drift})

    return result
