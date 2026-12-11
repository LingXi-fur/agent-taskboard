"""Clean up leftover worktrees and branches for ``done`` / ``dropped`` tasks."""

from __future__ import annotations

from fnmatch import fnmatch
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from . import checks, config, gitops, sheet as sheet_mod
from .errors import ConfigError, SheetError
from .sheet import Sheet

GC_STATUSES = ("done", "dropped")


def is_branch_merged(branch: str, target: str, cwd: str | Path) -> bool:
    """Return whether ``branch`` is an ancestor of ``target`` locally."""
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", branch, target],
        cwd=str(cwd),
        env=gitops.git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode == 0


def _describe_targets(has_worktree: bool, has_branch: bool) -> str:
    parts: list[str] = []
    if has_worktree:
        parts.append("worktree")
    if has_branch:
        parts.append("branch")
    return " and ".join(parts)


def evaluate_candidate(
    sheet: Sheet,
    cfg: config.Config,
    repo_root: Path,
    *,
    include_unmerged: bool = False,
) -> dict[str, Any]:
    """Classify one ``done`` or ``dropped`` task for garbage collection."""
    worktree_path = checks.resolve_worktree(cfg, sheet)
    has_worktree = worktree_path.exists()
    branch_name = sheet.branch or None
    has_branch = bool(
        branch_name and gitops.branch_exists(branch_name, cwd=repo_root)
    )

    worktree_str = str(worktree_path) if has_worktree else None
    branch_str = branch_name if has_branch else None

    if not has_worktree and not has_branch:
        return {
            "id": sheet.id,
            "status": sheet.status,
            "worktree": None,
            "branch": None,
            "action": "skip: missing",
            "reason": "worktree and branch already absent",
        }

    if has_worktree:
        try:
            dirty = gitops.uncommitted_files(worktree_path)
        except gitops.GitError as exc:
            return {
                "id": sheet.id,
                "status": sheet.status,
                "worktree": worktree_str,
                "branch": branch_str,
                "action": "skip: dirty",
                "reason": f"cannot inspect worktree status: {exc}",
            }
        if dirty:
            return {
                "id": sheet.id,
                "status": sheet.status,
                "worktree": worktree_str,
                "branch": branch_str,
                "action": "skip: dirty",
                "reason": f"worktree has {len(dirty)} uncommitted file(s)",
            }

    if has_branch and branch_name is not None:
        if not is_branch_merged(branch_name, cfg.target, repo_root):
            if include_unmerged and has_worktree:
                return {
                    "id": sheet.id,
                    "status": sheet.status,
                    "worktree": worktree_str,
                    "branch": branch_str,
                    "action": "remove-worktree",
                    "reason": (
                        f"clean worktree can be removed; unmerged branch {branch_name!r} "
                        "is kept (manual confirmation required)"
                    ),
                }
            return {
                "id": sheet.id,
                "status": sheet.status,
                "worktree": worktree_str,
                "branch": branch_str,
                "action": "skip: unmerged",
                "reason": (
                    f"branch {branch_name!r} is not merged into {cfg.target!r}; "
                    "kept (manual confirmation required)"
                ),
            }

    return {
        "id": sheet.id,
        "status": sheet.status,
        "worktree": worktree_str,
        "branch": branch_str,
        "action": "remove",
        "reason": f"ready to remove {_describe_targets(has_worktree, has_branch)}",
    }


def collect_candidates(
    sheets: list[Sheet],
    cfg: config.Config,
    repo_root: Path,
    *,
    task_ids: list[str] | None = None,
    include_unmerged: bool = False,
) -> list[dict[str, Any]]:
    """Collect ``done`` / ``dropped`` gc candidates in display order."""
    by_id = {sheet.id: sheet for sheet in sheets}
    if task_ids:
        selected: list[Sheet] = []
        seen: set[str] = set()
        for task_id in task_ids:
            if task_id in seen:
                continue
            seen.add(task_id)
            sheet = by_id[task_id]
            if sheet.status in GC_STATUSES:
                selected.append(sheet)
    else:
        selected = [sheet for sheet in sheets if sheet.status in GC_STATUSES]

    candidates: list[dict[str, Any]] = []
    for sheet in selected:
        item = evaluate_candidate(
            sheet, cfg, repo_root, include_unmerged=include_unmerged
        )
        if not task_ids and item["action"] == "skip: missing":
            continue
        candidates.append(item)
    return candidates


def apply_candidate(candidate: dict[str, Any], repo_root: Path) -> str | None:
    """Execute cleanup for one actionable candidate; return error message or None."""
    action = candidate["action"]
    if action not in ("remove", "remove-worktree"):
        return None

    worktree = candidate.get("worktree")
    if worktree:
        try:
            gitops.worktree_remove(worktree, cwd=repo_root)
        except gitops.GitError as exc:
            return f"worktree_remove failed: {exc}"

    branch = candidate.get("branch")
    if action == "remove" and branch:
        try:
            gitops.branch_delete(branch, cwd=repo_root)
        except gitops.GitError as exc:
            return f"branch_delete failed: {exc}"

    return None


def run_gc(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    task_ids: list[str] | None = None,
    apply: bool = False,
    include_unmerged: bool = False,
) -> tuple[dict[str, Any], int]:
    """Evaluate (and optionally apply) garbage collection across task sheets."""
    candidates = collect_candidates(
        sheets,
        cfg,
        repo_root,
        task_ids=task_ids,
        include_unmerged=include_unmerged,
    )
    errors: list[dict[str, str]] = []
    if apply:
        for item in candidates:
            if item["action"] not in ("remove", "remove-worktree"):
                item["result"] = "skipped"
                continue
            err = apply_candidate(item, repo_root)
            if err is not None:
                errors.append({"id": item["id"], "error": err})
                item["error"] = err
                item["result"] = "failed"
            else:
                item["result"] = "removed"

    result = {
        "apply": apply,
        "include_unmerged": include_unmerged,
        "candidates": candidates,
        "errors": errors,
    }
    if apply:
        result["summary"] = {
            outcome: sum(1 for item in candidates if item.get("result") == outcome)
            for outcome in ("removed", "skipped", "failed")
        }
    return result, (1 if errors else 0)


def render_gc(result: dict[str, Any]) -> str:
    """Render a human-readable summary of ``run_gc`` results."""
    candidates = result["candidates"]
    if not candidates:
        return "nothing to clean up (no done/dropped worktrees or branches found)"

    lines: list[str] = []
    for item in candidates:
        wt = item["worktree"] or "-"
        br = item["branch"] or "-"
        outcome = item.get("result")
        if outcome == "removed":
            what = (
                "removed worktree; branch kept"
                if item["action"] == "remove-worktree"
                else f"removed {_describe_targets(bool(item['worktree']), bool(item['branch']))}"
            )
            lines.append(f"{item['id']} [{item['status']}] {what} (worktree={wt}, branch={br})")
        elif outcome == "failed":
            lines.append(f"{item['id']} [{item['status']}] FAILED (worktree={wt}, branch={br})")
            lines.append(f"  error: {item['error']}")
        else:
            lines.append(
                f"{item['id']} [{item['status']}] -> {item['action']}: "
                f"{item['reason']} (worktree={wt}, branch={br})"
            )

    if result["apply"]:
        summary = result.get("summary", {})
        lines.append(
            f"removed {summary.get('removed', 0)}, skipped {summary.get('skipped', 0)}, "
            f"failed {summary.get('failed', 0)}"
        )
    else:
        lines.append("dry-run only; re-run with --apply to remove eligible items")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# foreign worktrees (not managed by an atb task)
# --------------------------------------------------------------------------- #

FOREIGN_CLASSES = (
    "main", "current", "merged", "unmerged", "tracked_dirty", "untracked",
    "locked", "detached", "prunable",
)


def _git_text(args: list[str], cwd: str | Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=gitops.git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def detect_default_branch(repo_root: str | Path) -> str | None:
    """Return the repository's default branch, without assuming ``main``.

    Tries the remote HEAD first, then local ``main`` / ``master``, then the
    first branch checked out by ``git worktree list``. Returns ``None`` when
    the repository has no commits or no branch at all.
    """
    proc = _git_text(
        ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        repo_root,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        remote = proc.stdout.strip()
        local = remote.split("/", 1)[1] if "/" in remote else remote
        if gitops.branch_exists(local, cwd=repo_root):
            return local
        return remote
    for name in ("main", "master"):
        if gitops.branch_exists(name, cwd=repo_root):
            return name
    for entry in gitops.worktree_list(cwd=repo_root):
        if entry.get("branch"):
            return entry["branch"]
    return None


def _ignored_untracked(path: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        directory = pattern.rstrip("/")
        if fnmatch(path, pattern) or path == directory or path.startswith(
                directory + "/"):
            return True
    return False


def _foreign_entry(
    entry: dict[str, str],
    *,
    repo_root: Path,
    target: str,
    main_path: Path,
    current_path: Path,
    ignore_untracked: list[str],
) -> dict[str, Any]:
    path = Path(entry["path"]).resolve()
    branch = entry.get("branch")
    detached = entry.get("detached") == "true"
    locked = entry.get("locked") == "true"
    prunable = entry.get("prunable") == "true" or not path.exists()

    tracked_dirty = 0
    untracked: list[str] = []
    ignored: list[str] = []
    if not prunable:
        try:
            entries = gitops.uncommitted_entries(path)
        except gitops.GitError as exc:
            prunable = True
            entries = []
            status_error = str(exc)
        else:
            status_error = None
        for status, paths in entries:
            if status.startswith("??"):
                untracked.extend(paths)
            else:
                tracked_dirty += len(paths)
    else:
        status_error = None

    unignored = [item for item in untracked
                 if not _ignored_untracked(item, ignore_untracked)]
    ignored = [item for item in untracked
               if _ignored_untracked(item, ignore_untracked)]

    merged = bool(branch and is_branch_merged(branch, target, repo_root))

    if path == main_path:
        classification = "main"
        action = "skip: main"
        reason = "main worktree is never removed"
    elif path == current_path or path in current_path.parents:
        classification = "current"
        action = "skip: current"
        reason = "current worktree is never removed"
    elif prunable:
        classification = "prunable"
        action = "skip: prunable"
        reason = "worktree directory is missing (prunable)"
    elif locked:
        classification = "locked"
        action = "skip: locked"
        reason = "worktree is locked"
    elif detached:
        classification = "detached"
        action = "skip: detached"
        reason = "detached HEAD has no branch to verify"
    elif tracked_dirty:
        classification = "tracked_dirty"
        action = "skip: dirty"
        reason = f"{tracked_dirty} tracked change(s) are uncommitted"
    elif unignored:
        classification = "untracked"
        action = "skip: untracked"
        sample = ", ".join(unignored[:3])
        more = "" if len(unignored) <= 3 else " …"
        reason = (
            f"{len(unignored)} untracked file(s) are not ignored "
            f"(e.g. {sample}{more})"
        )
    elif not merged:
        classification = "unmerged"
        action = "skip: unmerged"
        reason = f"branch {branch!r} is not merged into {target!r}"
    else:
        classification = "merged"
        action = "remove"
        reason = "branch is merged, clean, and only ignored untracked files remain"

    item: dict[str, Any] = {
        "path": str(path),
        "branch": branch,
        "head": entry.get("head"),
        "classification": classification,
        "action": action,
        "reason": reason,
        "locked": locked,
        "detached": detached,
        "prunable": prunable,
        "tracked_dirty": tracked_dirty,
        "untracked_count": len(untracked),
        "untracked": untracked[:5],
        "ignored_untracked_count": len(ignored),
        "merged": merged,
    }
    if status_error:
        item["status_error"] = status_error
    return item


def _atb_managed_worktrees(main_path: Path) -> tuple[set[Path], set[str]]:
    """Return ``(paths, branches)`` managed by ``.taskboard`` sheets, if any."""
    taskboard = main_path / ".taskboard"
    tasks_dir = taskboard / "tasks"
    if not (taskboard / "config.toml").is_file() or not tasks_dir.is_dir():
        return set(), set()
    try:
        cfg = config.load_config(main_path)
    except (ConfigError, OSError):
        return set(), set()
    managed_paths: set[Path] = set()
    managed_branches: set[str] = set()
    for sheet_path in sorted(tasks_dir.glob("*.md")):
        try:
            task = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
        except (SheetError, OSError):
            continue
        managed_paths.add(checks.resolve_worktree(cfg, task).resolve())
        if task.branch:
            managed_branches.add(task.branch)
    return managed_paths, managed_branches


def collect_foreign_worktrees(
    repo_root: str | Path,
    target: str,
    *,
    ignore_untracked: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Inspect worktrees not managed by an atb task sheet."""
    repo_root = Path(repo_root).resolve()
    entries = gitops.worktree_list(cwd=repo_root)
    if not entries:
        return []
    main_path = Path(entries[0]["path"]).resolve()
    current_path = Path(os.getcwd()).resolve()
    managed_paths, managed_branches = _atb_managed_worktrees(main_path)
    patterns = list(ignore_untracked or [])
    items: list[dict[str, Any]] = []
    for entry in entries:
        entry_path = Path(entry["path"]).resolve()
        branch = entry.get("branch")
        if entry_path != main_path and (
            entry_path in managed_paths
            or (branch and branch in managed_branches)
        ):
            continue
        items.append(
            _foreign_entry(
                entry,
                repo_root=repo_root,
                target=target,
                main_path=main_path,
                current_path=current_path,
                ignore_untracked=patterns,
            )
        )
    return items


def _discard_ignored_untracked(
    path: str | Path, ignore_untracked: list[str]
) -> str | None:
    """Delete only the untracked paths the caller explicitly allowed.

    ``git worktree remove`` (without ``--force``) refuses any untracked file,
    so these paths must go first. Tracked files are never touched here.
    """
    if not ignore_untracked:
        return None
    root = Path(path)
    try:
        entries = gitops.uncommitted_entries(root)
    except gitops.GitError:
        return None
    for status, paths in entries:
        if not status.startswith("??"):
            continue
        for relative in paths:
            if not _ignored_untracked(relative, ignore_untracked):
                continue
            target = root / relative
            try:
                if target.is_symlink() or not target.is_dir():
                    target.unlink()
                else:
                    shutil.rmtree(target)
            except OSError as exc:
                return f"cannot delete ignored untracked {relative!r}: {exc}"
    return None


def apply_foreign_worktree(
    item: dict[str, Any],
    repo_root: str | Path,
    *,
    ignore_untracked: list[str] | None = None,
) -> str | None:
    """Remove one eligible foreign worktree and its merged branch."""
    if item["action"] != "remove":
        return None
    path = item["path"]
    patterns = list(ignore_untracked or [])
    err = _discard_ignored_untracked(path, patterns)
    if err is not None:
        return err
    try:
        gitops.worktree_remove(path, cwd=repo_root)
    except gitops.GitError as exc:
        return f"worktree_remove failed: {exc}"
    branch = item.get("branch")
    if branch:
        try:
            gitops.branch_delete(branch, cwd=repo_root)
        except gitops.GitError as exc:
            return f"branch_delete failed: {exc}"
    return None


def run_foreign_gc(
    repo_root: str | Path,
    target: str,
    *,
    ignore_untracked: list[str] | None = None,
    apply: bool = False,
) -> tuple[dict[str, Any], int]:
    """Evaluate (and optionally apply) foreign-worktree cleanup."""
    items = collect_foreign_worktrees(
        repo_root, target, ignore_untracked=ignore_untracked)
    errors: list[dict[str, str]] = []
    if apply:
        for item in items:
            if item["action"] != "remove":
                item["result"] = "skipped"
                continue
            err = apply_foreign_worktree(
                item, repo_root, ignore_untracked=ignore_untracked)
            if err is not None:
                errors.append({"path": item["path"], "error": err})
                item["error"] = err
                item["result"] = "failed"
            else:
                item["result"] = "removed"

    by_classification = {name: 0 for name in FOREIGN_CLASSES}
    for item in items:
        by_classification[item["classification"]] += 1
    summary: dict[str, Any] = {
        "total": len(items),
        "removable": sum(1 for item in items if item["action"] == "remove"),
        "by_classification": by_classification,
    }
    if apply:
        summary["removed"] = sum(
            1 for item in items if item.get("result") == "removed")
        summary["failed"] = sum(
            1 for item in items if item.get("result") == "failed")
    return {
        "mode": "foreign",
        "repo": str(repo_root),
        "target": target,
        "ignore_untracked": list(ignore_untracked or []),
        "apply": apply,
        "worktrees": items,
        "errors": errors,
        "summary": summary,
    }, (1 if errors else 0)


def render_foreign_gc(result: dict[str, Any]) -> str:
    """Render a human-readable foreign-worktree table and summary."""
    items = result["worktrees"]
    lines = [
        f"foreign worktrees (repo={result['repo']}, target={result['target']})",
        "path\tbranch\tclass\taction",
    ]
    for item in items:
        outcome = item.get("result")
        action = item["action"]
        if outcome == "removed":
            action = "removed"
        elif outcome == "failed":
            action = "FAILED"
        lines.append(
            f"{item['path']}\t{item['branch'] or '-'}\t"
            f"{item['classification']}\t{action}"
        )
        if action.startswith("skip") or action == "FAILED":
            lines.append(f"  reason: {item['reason']}")
        if item.get("error"):
            lines.append(f"  error: {item['error']}")
    summary = result["summary"]
    counts = ", ".join(
        f"{name}={count}"
        for name, count in summary["by_classification"].items()
    )
    lines.append(
        f"total {summary['total']}; removable {summary['removable']}; {counts}"
    )
    if result["apply"]:
        lines.append(
            f"removed {summary.get('removed', 0)}, failed {summary.get('failed', 0)}"
        )
    return "\n".join(lines)
