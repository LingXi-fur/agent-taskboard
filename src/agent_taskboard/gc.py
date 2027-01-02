"""Clean up leftover worktrees and branches for ``done`` / ``dropped`` tasks."""

from __future__ import annotations

from fnmatch import fnmatch
import errno
import os
import stat
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any

from . import checks, config, gitops, sheet as sheet_mod
from .errors import ConfigError, SheetError
from .gitops import _same_directory
from .sheet import Sheet

GC_STATUSES = ("done", "dropped")


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_reparse_tag", 0)
        or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    )


def _is_valid_worktree_dir(path: Path) -> bool:
    """True only when ``path`` and its ``.git`` marker are plain non-linked entries."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
        return False
    try:
        git_info = (path / ".git").lstat()
    except OSError:
        return False
    if stat.S_ISLNK(git_info.st_mode) or _is_reparse(git_info):
        return False
    return stat.S_ISREG(git_info.st_mode) or stat.S_ISDIR(git_info.st_mode)


def is_branch_merged(branch: str, target: str, cwd: str | Path) -> bool:
    """Return whether ``branch`` is an ancestor of ``target`` locally."""
    if not isinstance(branch, str) or not branch or "\0" in branch or branch.startswith("-"):
        return False
    target_oid = gitops.resolve_target_commit(target, cwd)
    if target_oid is None:
        return False
    try:
        proc = _git_text(["merge-base", "--is-ancestor", f"refs/heads/{branch}", target_oid], cwd)
    except OSError:
        return False
    return proc.returncode == 0


class _Candidate(dict):
    """Plain dict JSON payload carrying the sheet's declared branch for revalidation."""

    __slots__ = ("sheet_branch",)

    def __init__(self, payload: dict[str, Any], *, sheet_branch: str | None = None):
        super().__init__(payload)
        self.sheet_branch = sheet_branch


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
    existing_branches: set[str] | None = None,
    lower_branches: set[str] | None = None,
    merged_branches: set[str] | None = None,
) -> dict[str, Any]:
    """Classify one ``done`` or ``dropped`` task for garbage collection."""
    worktree_path = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    has_worktree = os.path.lexists(worktree_path)
    branch_name = sheet.branch or None
    has_branch = case_match = False
    if branch_name:
        if existing_branches is None:
            has_branch = gitops.branch_exists(branch_name, cwd=repo_root)
        else:
            has_branch, case_match = gitops.branch_in_snapshot(
                branch_name, existing_branches, repo_root, _lower=lower_branches,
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
        if not _is_valid_worktree_dir(worktree_path):
            return {
                "id": sheet.id,
                "status": sheet.status,
                "worktree": worktree_str,
                "branch": branch_str,
                "action": "skip: dirty",
                "reason": "worktree path is not a valid git worktree",
            }
        try:
            with gitops.per_worktree():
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
        merged = (branch_name in merged_branches if merged_branches is not None and not case_match
                  else is_branch_merged(branch_name, cfg.target, repo_root))
        if not merged:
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

    return _Candidate(
        {
            "id": sheet.id,
            "status": sheet.status,
            "worktree": worktree_str,
            "branch": branch_str,
            "action": "remove",
            "reason": f"ready to remove {_describe_targets(has_worktree, has_branch)}",
        },
        sheet_branch=branch_name,
    )


def collect_candidates(
    sheets: list[Sheet],
    cfg: config.Config,
    repo_root: Path,
    *,
    task_ids: list[str] | None = None,
    include_unmerged: bool = False,
    existing_branches: set[str] | None = None,
    lower_branches: set[str] | None = None,
    merged_branches: set[str] | None = None,
    snapshot_attempted: bool = False,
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

    # Doctor may already have tried and failed to read the snapshot.
    if selected and existing_branches is None and not snapshot_attempted:
        existing_branches = gitops.local_branch_names(cwd=repo_root)
    if selected and existing_branches is not None and lower_branches is None:
        lower_branches = {name.lower() for name in existing_branches}
    if merged_branches is None and existing_branches and any(
        sheet.branch in existing_branches for sheet in selected
    ):
        merged_branches = gitops.merged_branches(cfg.target, cwd=repo_root)

    candidates: list[dict[str, Any]] = []
    for sheet in selected:
        item = evaluate_candidate(
            sheet, cfg, repo_root, include_unmerged=include_unmerged,
            existing_branches=existing_branches, lower_branches=lower_branches,
            merged_branches=merged_branches,
        )
        if not task_ids and item["action"] == "skip: missing":
            continue
        candidates.append(item)
    return candidates


def _resolve_apply_target(
    target: str | None, repo_root: str | Path, *, prefer_config: bool
) -> str | None:
    if target is not None:
        return target
    if prefer_config:
        try:
            loaded = config.load_config(Path(repo_root))
            if loaded.target:
                return loaded.target
        except (ConfigError, OSError):
            pass
    return detect_default_branch(repo_root)


def _is_commit_merged(oid: str, target: str, cwd: str | Path) -> bool:
    if not oid or "\x00" in oid or oid.startswith("-"):
        return False
    target_oid = gitops.resolve_target_commit(target, cwd=cwd)
    if target_oid is None:
        return False
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", oid, target_oid],
        cwd=str(cwd),
        env=gitops.git_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode == 0


def _check_merged(branch: str | None, target: str | None, repo_root: str | Path) -> str | None:
    if not branch:
        return None
    if target is None:
        return f"cannot verify merge status of branch {branch!r}: target branch unknown"
    if not is_branch_merged(branch, target, repo_root):
        return f"branch {branch!r} is no longer merged into {target!r}"
    return None


def _check_worktree_ancestry(
    worktree: str | Path,
    branch: str | None,
    target: str | None,
    repo_root: str | Path,
    *,
    sheet_branch: str | None = None,
    require_branch_match: bool = False,
) -> str | None:
    """Re-verify branch and checked-out HEAD ancestry right before removal."""
    if error := _check_merged(branch, target, repo_root):
        return error
    if (
        sheet_branch
        and sheet_branch != branch
        and gitops.branch_exists(sheet_branch, cwd=repo_root)
    ):
        if error := _check_merged(sheet_branch, target, repo_root):
            return error
    try:
        with gitops.per_worktree():
            live_branch = gitops.current_branch(cwd=worktree)
    except (gitops.GitError, OSError) as exc:
        return f"cannot inspect worktree branch: {exc}"
    if require_branch_match and branch and live_branch != branch:
        return f"worktree branch changed from {branch!r} to {live_branch!r}"
    if live_branch and live_branch != "HEAD":
        if live_branch != branch:
            if error := _check_merged(live_branch, target, repo_root):
                return error
    else:
        if target is None:
            return "cannot verify merge status of detached worktree: target branch unknown"
        try:
            with gitops.per_worktree():
                head_oid = gitops.rev_parse("HEAD", cwd=worktree)
        except (gitops.GitError, OSError) as exc:
            return f"cannot inspect worktree HEAD: {exc}"
        if not _is_commit_merged(head_oid, target, repo_root):
            return f"worktree HEAD {head_oid[:7]!r} is not merged into {target!r}"
    return None


def _delete_merged_branch(branch: str, target: str | None, repo_root: str | Path) -> str | None:
    # The branch can move even while Git removes a large checkout.
    if error := _check_merged(branch, target, repo_root):
        return error
    try:
        gitops.branch_delete(branch, cwd=repo_root)
    except (gitops.GitError, OSError) as exc:
        return f"branch_delete failed: {exc}"
    return None


def apply_candidate(
    candidate: dict[str, Any],
    repo_root: Path,
    *,
    target: str | None = None,
    sheet_branch: str | None = None,
    invoking_root: Path | None = None,
) -> str | None:
    """Execute cleanup for one actionable candidate; return error message or None."""
    action = candidate["action"]
    if action not in ("remove", "remove-worktree"):
        return None

    effective_target = (
        _resolve_apply_target(target, repo_root, prefer_config=True)
        if action == "remove"
        else target
    )
    branch = candidate.get("branch") if action == "remove" else None
    if action == "remove" and sheet_branch is None:
        sheet_branch = getattr(candidate, "sheet_branch", None)
    if action == "remove" and sheet_branch is None and not branch:
        task_id = candidate.get("id")
        if (
            isinstance(task_id, str)
            and task_id
            and "/" not in task_id
            and "\\" not in task_id
            and task_id not in (".", "..")
        ):
            task_file = Path(repo_root) / ".taskboard" / "tasks" / f"{task_id}.md"
            if not task_file.is_symlink() and task_file.is_file():
                try:
                    sheet_branch = sheet_mod.parse(task_file.read_text(encoding="utf-8")).branch or None
                except (SheetError, OSError, UnicodeDecodeError):
                    pass
    worktree = candidate.get("worktree")
    if worktree:
        wt_path = Path(worktree)
        if not wt_path.is_absolute():
            wt_path = Path(repo_root) / wt_path
        invoker = invoking_root or repo_root
        if not _is_valid_worktree_dir(wt_path):
            return f"worktree {worktree!r} is not a valid git worktree"
        if _same_directory(invoker, wt_path) or _contains_cwd(wt_path, Path.cwd()):
            return "refusing to remove the invoking checkout"
        try:
            with gitops.per_worktree():
                if gitops.uncommitted_files(wt_path):
                    return f"worktree {worktree!r} has uncommitted changes"
        except (gitops.GitError, OSError) as exc:
            return f"cannot inspect worktree status: {exc}"
        if action == "remove":
            if error := _check_worktree_ancestry(
                wt_path, branch, effective_target, repo_root, sheet_branch=sheet_branch
            ):
                return error
        if _same_directory(invoker, wt_path) or _contains_cwd(wt_path, Path.cwd()):
            return "refusing to remove the invoking checkout"
        try:
            gitops.worktree_remove(wt_path, cwd=repo_root)
        except (gitops.GitError, OSError) as exc:
            return f"worktree_remove failed: {exc}"

    return _delete_merged_branch(branch, effective_target, repo_root) if branch else None


def run_gc(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    task_ids: list[str] | None = None,
    apply: bool = False,
    include_unmerged: bool = False,
    invoking_root: Path | None = None,
) -> tuple[dict[str, Any], int]:
    """Evaluate (and optionally apply) garbage collection across task sheets."""
    candidates = collect_candidates(
        sheets,
        cfg,
        repo_root,
        task_ids=task_ids,
        include_unmerged=include_unmerged,
    )
    sheet_by_id = {sheet.id: sheet for sheet in sheets}
    errors: list[dict[str, str]] = []
    if apply:
        for item in candidates:
            if item["action"] not in ("remove", "remove-worktree"):
                item["result"] = "skipped"
                continue
            sheet = sheet_by_id.get(item["id"])
            err = apply_candidate(
                item,
                repo_root,
                target=cfg.target,
                invoking_root=invoking_root,
                sheet_branch=(sheet.branch if sheet is not None else None),
            )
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
        stdin=subprocess.DEVNULL,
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
    existing_branches = gitops.local_branch_names(cwd=repo_root)
    for name in ("main", "master"):
        if (gitops.branch_in_snapshot(name, existing_branches, repo_root)[0] if existing_branches is not None
                else gitops.branch_exists(name, cwd=repo_root)):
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


def _contains_cwd(path: Path, cwd: Path) -> bool:
    # --repo may point elsewhere and cwd may be nested below a checkout.
    # Pass the existing cwd ancestor first so missing candidates do not trigger
    # the missing-invoker fail-closed branch in _same_directory().
    return any(_same_directory(parent, path) for parent in (cwd, *cwd.parents))


def _foreign_entry(
    entry: dict[str, str],
    *,
    repo_root: Path,
    target: str,
    main_path: Path,
    current_path: Path,
    ignore_untracked: list[str],
    merged_branches: set[str] | None = None,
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
            with gitops.per_worktree():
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

    merged = bool(branch and (
        branch in merged_branches if merged_branches is not None
        else is_branch_merged(branch, target, repo_root)
    ))

    if path == main_path:
        classification = "main"
        action = "skip: main"
        reason = "main worktree is never removed"
    elif prunable:
        classification = "prunable"
        action = "skip: prunable"
        reason = "worktree directory is missing (prunable)"
    elif _contains_cwd(path, current_path):
        classification = "current"
        action = "skip: current"
        reason = "current worktree is never removed"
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


def _load_managed_board(board_root: Path) -> tuple[bool, set[Path], set[str]]:
    """Return ``(valid_board, paths, branches)`` for ``board_root``."""
    try:
        raw = config.read_board_config(board_root)
    except (ConfigError, OSError):
        return False, set(), set()
    if raw is None:
        return False, set(), set()
    try:
        cfg = config.parse_config(board_root, raw)
    except (ConfigError, OSError):
        return False, set(), set()
    tasks_dir = board_root / ".taskboard" / "tasks"
    if tasks_dir.is_symlink():
        return False, set(), set()
    if not tasks_dir.is_dir():
        return True, set(), set()
    managed_paths: set[Path] = set()
    managed_branches: set[str] = set()
    for sheet_path in sorted(tasks_dir.glob("*.md")):
        if sheet_path.is_symlink():
            continue
        try:
            task = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
        except (SheetError, OSError):
            continue
        managed_paths.add(checks.resolve_worktree(cfg, task).resolve())
        if task.branch:
            managed_branches.add(task.branch)
    return True, managed_paths, managed_branches


def _atb_managed_worktrees(board_root: Path) -> tuple[set[Path], set[str]]:
    """Return ``(paths, branches)`` managed by ``.taskboard`` sheets, if any."""
    _, managed_paths, managed_branches = _load_managed_board(board_root)
    return managed_paths, managed_branches


def _all_managed_worktrees(
    repo_root: Path, entries: list[dict[str, str]],
) -> tuple[set[Path], set[str]]:
    """Collect managed paths/branches from the main board, or standalone linked boards."""
    main_path = Path(entries[0]["path"]).resolve()
    if not entries[0].get("bare"):
        valid, main_paths, main_branches = _load_managed_board(main_path)
        if valid:
            return main_paths, main_branches

    seen: set[Path] = {main_path}
    candidates = [repo_root.resolve()]
    candidates.extend(Path(entry["path"]).resolve() for entry in entries[1:])
    managed_paths: set[Path] = set()
    managed_branches: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        valid, paths, branches = _load_managed_board(candidate)
        if valid:
            managed_paths.update(paths)
            managed_branches.update(branches)
    return managed_paths, managed_branches


def _same_managed_path(a: Path, b: Path) -> bool:
    if a == b:
        return True
    if a.exists() and b.exists():
        return _same_directory(a, b)
    return False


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
    managed_paths, managed_branches = _all_managed_worktrees(repo_root, entries)
    merged_branches = gitops.merged_branches(target, cwd=repo_root)
    patterns = list(ignore_untracked or [])
    items: list[dict[str, Any]] = []
    for entry in entries:
        entry_path = Path(entry["path"]).resolve()
        branch = entry.get("branch")
        if entry_path != main_path and (
            any(_same_managed_path(entry_path, managed) for managed in managed_paths)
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
                merged_branches=merged_branches,
            )
        )
    return items


_USE_DIR_FD = (
    os.open in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.rmdir in os.supports_dir_fd
    and os.lstat in os.supports_dir_fd
    and os.listdir in os.supports_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def _safe_relative_parts(relative: str) -> tuple[str, ...] | None:
    if not isinstance(relative, str) or "\x00" in relative or "\\" in relative:
        return None
    cleaned = relative.rstrip("/")
    if not cleaned or cleaned.startswith("/") or PureWindowsPath(cleaned).drive:
        return None
    parts = tuple(cleaned.split("/"))
    if any(part in ("", ".", "..") for part in parts) or parts[0].lower() == ".git":
        return None
    return parts


def _rmtree_dir_fd(parent_fd: int, name: str) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    child_fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        for entry_name in os.listdir(child_fd):
            info = os.lstat(entry_name, dir_fd=child_fd)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                os.unlink(entry_name, dir_fd=child_fd)
            else:
                _rmtree_dir_fd(child_fd, entry_name)
    finally:
        os.close(child_fd)
    os.rmdir(name, dir_fd=parent_fd)


def _remove_leaf_dir_fd(root_fd: int, parts: tuple[str, ...]) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    opened: list[int] = []
    cur_fd = root_fd
    try:
        for part in parts[:-1]:
            cur_fd = os.open(part, flags, dir_fd=cur_fd)
            opened.append(cur_fd)
        leaf = parts[-1]
        info = os.lstat(leaf, dir_fd=cur_fd)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            os.unlink(leaf, dir_fd=cur_fd)
        else:
            _rmtree_dir_fd(cur_fd, leaf)
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _unlink_or_chmod(target: Path, *, allow_chmod: bool = True) -> None:
    try:
        os.unlink(target)
    except PermissionError:
        if os.name != "nt" or not allow_chmod:
            raise
        os.chmod(target, stat.S_IWRITE)
        os.unlink(target)


def _rmdir_or_chmod(target: Path, *, allow_chmod: bool = True) -> None:
    try:
        os.rmdir(target)
    except PermissionError:
        if os.name != "nt" or not allow_chmod:
            raise
        os.chmod(target, stat.S_IWRITE)
        os.rmdir(target)


def _rmtree_checked(directory: Path) -> None:
    for entry_name in os.listdir(directory):
        child = directory / entry_name
        info = child.lstat()
        is_link = stat.S_ISLNK(info.st_mode) or _is_reparse(info)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            _unlink_or_chmod(child, allow_chmod=not is_link)
        elif _is_reparse(info):
            _rmdir_or_chmod(child, allow_chmod=False)
        else:
            _rmtree_checked(child)
    _rmdir_or_chmod(directory, allow_chmod=True)


def _remove_leaf_checked(root_dir: Path, parts: tuple[str, ...]) -> None:
    cur = root_dir
    for part in parts[:-1]:
        cur = cur / part
        info = cur.lstat()
        if stat.S_ISLNK(info.st_mode) or _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f"refusing to traverse linked or non-directory parent: {part!r}")
    target = cur / parts[-1]
    info = target.lstat()
    is_link = stat.S_ISLNK(info.st_mode) or _is_reparse(info)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        _unlink_or_chmod(target, allow_chmod=not is_link)
    elif _is_reparse(info):
        _rmdir_or_chmod(target, allow_chmod=False)
    else:
        _rmtree_checked(target)


def _discard_ignored_untracked(
    path: str | Path,
    ignore_untracked: list[str],
    *,
    before_delete: Any = None,
) -> tuple[str | None, int]:
    """Delete only the untracked paths the caller explicitly allowed.

    ``git worktree remove`` (without ``--force``) refuses any untracked file,
    so these paths must go first. Tracked files are never touched here.
    """
    root = Path(path)
    try:
        initial_stat = root.lstat()
    except OSError as exc:
        return f"cannot stat worktree root {str(root)!r}: {exc}", 0
    if (
        stat.S_ISLNK(initial_stat.st_mode)
        or _is_reparse(initial_stat)
        or not stat.S_ISDIR(initial_stat.st_mode)
        or (before_delete is None and not _is_valid_worktree_dir(root))
    ):
        return f"worktree {str(root)!r} is not a valid git worktree", 0
    try:
        with gitops.per_worktree():
            entries = gitops.uncommitted_entries(root)
    except (gitops.GitError, OSError) as exc:
        return f"cannot inspect worktree status: {exc}", 0
    # Validate the entire fresh status before deleting even the first allowed file.
    allowed: list[tuple[str, tuple[str, ...]]] = []
    for status, paths in entries:
        if status != "??":
            return f"worktree {str(root)!r} has uncommitted tracked changes", 0
        for relative in paths:
            if not _ignored_untracked(relative, ignore_untracked):
                return f"worktree has a non-ignored untracked file {relative!r}", 0
            parts = _safe_relative_parts(relative)
            if parts is None:
                return f"refusing unsafe ignored untracked path {relative!r}", 0
            allowed.append((relative, parts))
    if allowed and before_delete is not None:
        if err := before_delete():
            return err, 0
    if not allowed:
        return None, 0
    if not _is_valid_worktree_dir(root):
        return f"worktree {str(root)!r} is not a valid git worktree", 0
    root_fd: int | None = None
    if _USE_DIR_FD:
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fd_stat = os.fstat(root_fd)
            if not stat.S_ISDIR(fd_stat.st_mode) or not os.path.samestat(initial_stat, fd_stat):
                os.close(root_fd)
                root_fd = None
                return f"worktree root changed during cleanup: {str(root)!r}", 0
        except OSError as exc:
            if root_fd is not None:
                os.close(root_fd)
                root_fd = None
            if exc.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EINVAL):
                return f"cannot open worktree root {str(root)!r}: {exc}", 0
    if root_fd is None:
        try:
            fresh_stat = root.lstat()
        except OSError as exc:
            return f"cannot stat worktree root {str(root)!r}: {exc}", 0
        if (
            stat.S_ISLNK(fresh_stat.st_mode)
            or _is_reparse(fresh_stat)
            or not stat.S_ISDIR(fresh_stat.st_mode)
            or not os.path.samestat(initial_stat, fresh_stat)
        ):
            return f"worktree root changed during cleanup: {str(root)!r}", 0
    removed = 0
    try:
        for relative, parts in allowed:
            try:
                if root_fd is not None:
                    _remove_leaf_dir_fd(root_fd, parts)
                else:
                    _remove_leaf_checked(root, parts)
                removed += 1
            except OSError as exc:
                return f"cannot delete ignored untracked {relative!r}: {exc}", removed
    finally:
        if root_fd is not None:
            os.close(root_fd)
    return None, removed


def apply_foreign_worktree(
    item: dict[str, Any],
    repo_root: str | Path,
    *,
    target: str | None = None,
    ignore_untracked: list[str] | None = None,
) -> str | None:
    """Remove one eligible foreign worktree and its merged branch."""
    if item["action"] != "remove":
        return None
    path = item["path"]
    branch = item.get("branch")
    effective_target = _resolve_apply_target(target, repo_root, prefer_config=False)
    patterns = list(ignore_untracked or [])
    def _check_fresh_ownership() -> str | None:
        if _contains_cwd(Path(path), Path.cwd()):
            return "refusing to remove the invoking checkout"
        entries = gitops.worktree_list(cwd=repo_root)
        if not entries:
            return "cannot verify registered worktrees"
        target_path = Path(path).resolve()
        fresh = next(
            (e for e in entries if _same_managed_path(target_path, Path(e["path"]).resolve())),
            None,
        )
        if fresh is None:
            return "worktree is no longer registered"
        live_branch = fresh.get("branch")
        if branch and live_branch != branch:
            return f"worktree branch changed from {branch!r} to {live_branch!r}"
        managed_paths, managed_branches = _all_managed_worktrees(Path(repo_root), entries)
        if (
            any(_same_managed_path(target_path, managed) for managed in managed_paths)
            or (branch and branch in managed_branches)
            or (live_branch and live_branch in managed_branches)
        ):
            return "worktree is managed by an atb task sheet"
        return None

    if err := _check_fresh_ownership():
        return err
    err, _ = _discard_ignored_untracked(
        path,
        patterns,
        before_delete=lambda: (
            _check_worktree_ancestry(
                path, branch, effective_target, repo_root, require_branch_match=True
            )
            or _check_fresh_ownership()
        ),
    )
    if err is not None:
        return err
    if error := _check_worktree_ancestry(
        path, branch, effective_target, repo_root, require_branch_match=True
    ):
        return error
    if err := _check_fresh_ownership():
        return err
    try:
        gitops.worktree_remove(path, cwd=repo_root)
    except (gitops.GitError, OSError) as exc:
        return f"worktree_remove failed: {exc}"
    return _delete_merged_branch(branch, effective_target, repo_root) if branch else None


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
                item, repo_root, target=target, ignore_untracked=ignore_untracked)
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
