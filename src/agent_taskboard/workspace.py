"""Multi-repository workspace support for ``atb serve --workspace`` and CLI helpers.

Reads a TOML workspace file (default ``~/.config/atb/workspace.toml``) listing
local repositories that share one console::

    [[repos]]
    name = "agent-taskboard"
    path = "~/code/agent-taskboard"

    [[repos]]
    name = "api-service"
    path = "/path/to/api-service"

Repository lookup from HTTP query parameters (``?repo=<name>``) resolves ONLY
by configured ``name`` — arbitrary filesystem paths are never accepted.
"""

from __future__ import annotations

import json
import os
import stat
import time
import tomllib
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gitops, render, stale, storage
from . import sheet as sheet_mod
from .errors import AtbError, ConfigError

_MAX_WORKSPACE_BYTES = 1024 * 1024

_ATTENTION_PRIORITY: dict[str, int] = {
    "conflict_error": 0,
    "conflict": 0,
    "stale": 1,
    "blocked": 2,
    "ready": 3,
}
_ATTENTION_LIMIT = 24
_DISCOVER_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".taskboard",
})


@dataclass(frozen=True)
class WorkspaceRepo:
    """One repository entry declared in a workspace TOML file."""

    name: str
    path: Path
    available: bool
    error: str | None = None


def expand_path(path: str | os.PathLike) -> Path:
    try:
        return Path(path).expanduser()
    except RuntimeError as exc:
        raise ConfigError(f"Cannot expand {path!s}. Use an absolute path without '~'.") from exc


def default_workspace_path() -> Path:
    """Return the default workspace config path (``~/.config/atb/workspace.toml``)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    try:
        base = Path(xdg) if xdg else Path(os.environ.get("HOME") or Path.home()) / ".config"
    except (RuntimeError, OSError) as exc:
        raise ConfigError(
            "Cannot locate HOME. Pass --file <path> to workspace status "
            "or --out <path> to workspace init."
        ) from exc
    return base / "atb" / "workspace.toml"


def _read_workspace_text(ws_path: Path, *, max_bytes: int | None = None) -> str:
    """Read a workspace TOML file safely (allows dotfile symlinks, rejects FIFOs/huge files)."""
    limit = _MAX_WORKSPACE_BYTES if max_bytes is None else max_bytes
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(ws_path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"workspace path is not a regular file: {ws_path}")
        handle = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"workspace file exceeds {limit} bytes: {ws_path}")
    return data.decode("utf-8")


def _inspect_repo(name: str, raw_path: str, base_dir: Path) -> WorkspaceRepo:
    try:
        expanded = expand_path(raw_path)
        resolved = (base_dir / expanded).resolve() if not expanded.is_absolute() else expanded.resolve()
        is_dir = resolved.is_dir()
    except (OSError, RuntimeError, ValueError, ConfigError):
        return WorkspaceRepo(name=name, path=Path(raw_path), available=False, error="cannot resolve directory")
    if not is_dir:
        return WorkspaceRepo(name=name, path=resolved, available=False, error="directory not found")
    try:
        looks_bare = (
            (resolved / "HEAD").is_file()
            and (resolved / "objects").is_dir()
            and not (resolved / ".git").exists()
        )
    except (OSError, RuntimeError, ValueError):
        return WorkspaceRepo(name=name, path=resolved, available=False, error="cannot inspect directory")
    if looks_bare:
        try:
            with gitops.per_worktree():
                bare = gitops._run(["rev-parse", "--is-bare-repository"], cwd=resolved, check=False)
        except (gitops.GitError, OSError):
            return WorkspaceRepo(name=name, path=resolved, available=False, error="cannot inspect git repository")
        if bare.stdout.strip() == "true":
            return WorkspaceRepo(name, resolved, False, "bare Git storage has no checkout")
    try:
        kind = config.checkout_kind(resolved)
    except (OSError, RuntimeError, ValueError):
        return WorkspaceRepo(name=name, path=resolved, available=False, error="cannot inspect git repository")
    if kind == "invalid":
        return WorkspaceRepo(name, resolved, False, "invalid Git checkout metadata")
    if kind == "linked":
        coordinator = config.linked_coordinator_root(resolved)
        if coordinator is not None and _is_initialized_repo(coordinator):
            resolved = coordinator
        else:
            try:
                resolved = config.find_board_root(resolved)
            except (AtbError, OSError, RuntimeError):
                return WorkspaceRepo(name, resolved, False, "cannot resolve coordinator board")
    if not _is_initialized_repo(resolved):
        return WorkspaceRepo(
            name=name,
            path=resolved,
            available=False,
            error="missing .taskboard/config.toml (run 'atb init')",
        )
    return WorkspaceRepo(name=name, path=resolved, available=True, error=None)


def load_workspace(path: str | os.PathLike) -> list[WorkspaceRepo]:
    """Parse a workspace TOML file and validate each declared repository."""
    try:
        ws_path = expand_path(path).resolve()
        is_file = ws_path.is_file()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"cannot resolve workspace file {path}: {exc}") from exc
    if not is_file:
        raise ConfigError(f"workspace file not found: {ws_path}")
    try:
        data = tomllib.loads(_read_workspace_text(ws_path))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError) as exc:
        raise ConfigError(f"invalid workspace file {ws_path}: {exc}") from exc

    raw_repos = data.get("repos")
    if raw_repos is None:
        raise ConfigError(f"workspace file {ws_path} has no [[repos]] entries")

    entries: list[tuple[str, str]] = []
    if isinstance(raw_repos, list):
        for idx, item in enumerate(raw_repos, start=1):
            if not isinstance(item, dict):
                raise ConfigError(f"workspace repos[{idx}] must be a table")
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ConfigError(f"workspace repos[{idx}] is missing a valid 'path'")
            raw_name = item.get("name")
            name = (
                raw_name.strip()
                if isinstance(raw_name, str) and raw_name.strip()
                else expand_path(raw_path).name
            )
            entries.append((name, raw_path.strip()))
    elif isinstance(raw_repos, dict):
        for name, item in raw_repos.items():
            if isinstance(item, str):
                raw_path = item
            elif isinstance(item, dict) and isinstance(item.get("path"), str):
                raw_path = item["path"]
            else:
                raise ConfigError(f"workspace repos.{name} must provide a 'path' string")
            if not raw_path.strip():
                raise ConfigError(f"workspace repos.{name} path must not be empty")
            entries.append((str(name).strip(), raw_path.strip()))
    else:
        raise ConfigError(f"workspace 'repos' in {ws_path} must be an array of tables or table")

    if not entries:
        raise ConfigError(f"workspace file {ws_path} defines 0 repositories")

    seen: dict[str, Path] = {}
    boards: set[Path] = set()
    repos: list[WorkspaceRepo] = []
    for name, raw_path in entries:
        repo = _inspect_repo(name, raw_path, ws_path.parent)
        if not name or (name in seen and (not repo.available or seen[name] != repo.path)):
            raise ConfigError(f"duplicate or empty workspace repo name: {name!r}")
        seen[name] = repo.path
        if repo.available:
            if repo.path in boards:
                continue  # Keep the first configured name for this coordinator.
            boards.add(repo.path)
        repos.append(repo)
    return repos


def resolve_repo(
    repos: list[WorkspaceRepo], requested: str | None
) -> WorkspaceRepo | None:
    """Resolve ``requested`` repo name against ``repos`` (or pick first available)."""
    if not repos:
        return None
    if requested:
        for repo in repos:
            if repo.name == requested:
                return repo
        return None
    for repo in repos:
        if repo.available:
            return repo
    return repos[0]


# --------------------------------------------------------------------------- #
# Workspace TOML rendering & repository discovery
# --------------------------------------------------------------------------- #

def _toml_str(value: str) -> str:
    """Encode ``value`` as a valid TOML 1.0 basic string literal."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def render_workspace_toml(entries: list[tuple[str, Path]]) -> str:
    """Render a valid TOML workspace file from ``(name, path)`` pairs.

    Validates that at least one repository is present, every name is non-empty
    and unique, and every path is non-empty. Output round-trips cleanly through
    :func:`load_workspace`.
    """
    if not entries:
        raise ConfigError("workspace must define at least one repository")

    seen: set[str] = set()
    blocks: list[str] = []
    for raw_name, raw_path in entries:
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(
                f"workspace repo name must be a non-empty string: {raw_name!r}"
            )
        name = raw_name.strip()
        if name in seen:
            raise ConfigError(f"duplicate workspace repo name: {name!r}")
        seen.add(name)

        if not isinstance(raw_path, (str, os.PathLike)):
            raise ConfigError(f"workspace repo {name!r} is missing a valid path")
        path_str = os.fspath(raw_path)
        if not isinstance(path_str, str) or not path_str.strip():
            raise ConfigError(f"workspace repo {name!r} is missing a valid path")
        path_clean = path_str.strip()

        blocks.append(
            f"[[repos]]\nname = {_toml_str(name)}\npath = {_toml_str(path_clean)}"
        )

    return "\n\n".join(blocks) + "\n"


def _is_linked_worktree(directory: Path) -> bool:
    return config.checkout_kind(directory) == "linked"


def _is_initialized_repo(directory: Path) -> bool:
    board_dir = directory / ".taskboard"
    try:
        if storage._is_linked(board_dir) or not board_dir.is_dir():
            return False
        cfg_path = board_dir / "config.toml"
        return not storage._is_linked(cfg_path) and cfg_path.is_file()
    except OSError:
        return False


def discover_repos(
    roots: list[Path], *, max_depth: int = 2
) -> list[tuple[str, Path]]:
    """Walk ``roots`` up to ``max_depth`` to find initialized taskboard repos.

    Skips ``.git``, ``node_modules``, ``.venv``, ``venv``, ``__pycache__``,
    linked git worktrees, and symlinked subdirectories. Deduplicates shared
    directory basenames by appending ``-2``, ``-3``, ... and returns sorted
    ``(name, path)`` pairs.
    """
    if max_depth < 0:
        raise ConfigError("max_depth must be non-negative")

    found_paths: set[Path] = set()
    visited_min_depth: dict[Path, int] = {}

    for raw_root in roots:
        try:
            root = expand_path(raw_root).resolve()
        except (OSError, RuntimeError):
            continue
        if not root.is_dir():
            continue

        queue: deque[tuple[Path, int]] = deque([(root, 0)])
        while queue:
            current, depth = queue.popleft()
            prev_depth = visited_min_depth.get(current)
            if prev_depth is not None and prev_depth <= depth:
                continue
            visited_min_depth[current] = depth

            if config.checkout_kind(current) in ("linked", "invalid"):
                continue

            if _is_initialized_repo(current):
                found_paths.add(current)
                continue

            if depth >= max_depth:
                continue

            try:
                children = sorted(current.iterdir(), key=lambda p: p.name)
            except OSError:
                continue

            for child in children:
                if child.name in _DISCOVER_SKIP_DIRS:
                    continue
                try:
                    if storage._is_linked(child) or not child.is_dir():
                        continue
                except OSError:
                    continue
                queue.append((child, depth + 1))

    sorted_paths = sorted(found_paths, key=lambda p: (p.name, str(p)))
    counts: dict[str, int] = {}
    for path in sorted_paths:
        base = path.name or "repo"
        counts[base] = counts.get(base, 0) + 1

    used: set[str] = {name for name, count in counts.items() if count == 1}
    assigned: list[tuple[str, Path]] = []
    for path in sorted_paths:
        base = path.name or "repo"
        if counts[base] == 1:
            assigned.append((base, path))
            continue
        if base not in used:
            candidate = base
        else:
            suffix = 2
            while f"{base}-{suffix}" in used:
                suffix += 1
            candidate = f"{base}-{suffix}"
        used.add(candidate)
        assigned.append((candidate, path))

    assigned.sort(key=lambda item: (item[0], str(item[1])))
    return assigned


# --------------------------------------------------------------------------- #
# Multi-repository workspace command-center summary
# --------------------------------------------------------------------------- #

def _format_idle(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _format_file_list(files: list[str], *, limit: int = 3) -> str:
    cleaned = [item for item in files if item]
    if not cleaned:
        return ""
    if len(cleaned) <= limit:
        return ", ".join(cleaned)
    shown = ", ".join(cleaned[:limit])
    return f"{shown} (+{len(cleaned) - limit} more)"


def _load_repo_sheets(repo_root: Path) -> list[sheet_mod.Sheet]:
    board_dir = repo_root / ".taskboard"
    tasks_dir = board_dir / "tasks"
    sheets: list[sheet_mod.Sheet] = []
    try:
        if storage._is_linked(board_dir) or storage._is_linked(tasks_dir) or not tasks_dir.is_dir():
            return sheets
        resolved_repo = repo_root.resolve()
        resolved_root = tasks_dir.resolve()
        entries = sorted(
            (p for p in tasks_dir.iterdir() if p.suffix.lower() == ".md"),
            key=lambda p: (p.name.casefold(), p.suffix != ".md", p.name),
        )
    except (OSError, RuntimeError):
        return sheets
    if not resolved_root.is_relative_to(resolved_repo):
        return sheets
    seen_ids: set[str] = set()
    for path in entries:
        try:
            if storage._is_linked(path) or not path.is_file():
                continue
            if not path.resolve().is_relative_to(resolved_root):
                continue
            raw_bytes = storage._read_regular_bytes(path)
            parsed = sheet_mod.parse(raw_bytes.decode("utf-8"))
        except (AtbError, UnicodeDecodeError, OSError, RuntimeError, RecursionError):
            continue
        if parsed.id != path.stem or parsed.id in seen_ids:
            continue
        seen_ids.add(parsed.id)
        sheets.append(parsed)
    return sheets


def _branch_snapshot(cfg: config.Config, repo_root: Path) -> dict[str, dict]:
    try:
        return gitops.branch_snapshot(cfg.target, cwd=repo_root, ahead_behind=True)
    except gitops.GitError:
        return gitops.branch_snapshot(cfg.target, cwd=repo_root, ahead_behind=False)


def _file_activity_timestamp(
    worktree: Path,
    branch: str,
    repo_root: Path,
    uncommitted_paths: list[str],
    *,
    commit_ts: float | None = None,
) -> float | None:
    if commit_ts is None:
        try:
            commit_ts = gitops.commit_time(f"refs/heads/{branch}", cwd=repo_root)
        except (gitops.GitError, OSError):
            commit_ts = None
    activity = commit_ts
    latest = gitops.latest_mtime(worktree, uncommitted_paths)
    if latest is not None:
        activity = max(activity or 0.0, latest)
    try:
        git_mtime = (worktree / ".git").stat().st_mtime
        activity = max(activity or 0.0, git_mtime)
    except OSError:
        pass
    return activity


def _empty_repo_summary(
    name: str, *, available: bool, error: str | None
) -> dict[str, Any]:
    return {
        "name": name,
        "available": available,
        "error": error,
        "active": 0,
        "doing": 0,
        "review": 0,
        "rework": 0,
        "todo": 0,
        "done": 0,
        "dropped": 0,
        "total": 0,
        "ready": 0,
        "blocked": 0,
        "stale": 0,
        "conflicts": 0,
    }


def _inspect_repo_summary(
    repo: WorkspaceRepo, *, now: float
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not repo.path.is_dir():
        return (
            _empty_repo_summary(
                repo.name, available=False, error="directory not found"
            ),
            [],
        )
    if not _is_initialized_repo(repo.path):
        return (
            _empty_repo_summary(
                repo.name,
                available=False,
                error="missing .taskboard/config.toml (run 'atb init')",
            ),
            [],
        )

    cfg = config.load_config(repo.path)
    sheets = _load_repo_sheets(repo.path)
    entry = _empty_repo_summary(repo.name, available=True, error=None)
    entry["total"] = len(sheets)
    for item in sheets:
        if item.status in entry:
            entry[item.status] += 1
    entry["active"] = entry["doing"] + entry["review"] + entry["rework"]

    active_sheets = [s for s in sheets if s.status in checks.ACTIVE_STATUSES]
    if not active_sheets:
        return entry, []

    for attempt in range(2):
        branches = _branch_snapshot(cfg, repo.path)
        snapshot = checks.snapshot_target_merges(
            cfg, branches, repo.path, active_sheets, live_reviews_only=True,
        )
        # Discard all counters and attention entries from a superseded pass.
        summary = entry.copy()
        attention, reviews = _inspect_active_tasks(
            repo, cfg, active_sheets, summary, now, snapshot.branches, snapshot.target_tip, snapshot.merges,
        )
        if not reviews:
            break
        target_changed, moved = snapshot.changed_refs(cfg.target, repo.path, reviewed=reviews)
        if snapshot.target_tip and not target_changed and not moved:
            break
        if not attempt and (target_changed or moved):
            continue
        invalid_target = target_changed or not snapshot.target_tip
        moved_ids = {s.id for s in active_sheets if s.branch in moved}
        affected = reviews.keys() if invalid_target else reviews.keys() & moved_ids
        message = ("target" if invalid_target else "task") + " branch moved or unavailable while checking review"
        summary["target_merge_error"] = message
        attention = [
            a for a in attention if a["kind"] != "conflict" or (
                a["task"] not in moved_ids and a["peer"] not in moved_ids
                and (a["peer"] or not invalid_target)
            )
        ]
        summary["conflicts"] = sum(a["kind"] == "conflict" for a in attention)
        for item in attention:
            if item["task"] in affected and item["kind"] in ("ready", "blocked"):
                if item["kind"] == "ready":
                    summary["ready"] -= 1
                    summary["blocked"] += 1
                item.update(kind="blocked", detail="doctor_fail")
        for name in ([cfg.target] if invalid_target else sorted(affected)):
            attention.append({
                "repo": repo.name, "kind": "conflict_error", "task": name,
                "peer": None, "title": "", "agent": "", "detail": message,
            })
        break
    return summary, attention


def _inspect_active_tasks(
    repo: WorkspaceRepo, cfg: config.Config, active_sheets: list[sheet_mod.Sheet],
    entry: dict[str, Any], now: float, branches: dict, target_tip: str,
    target_merges: dict[str, list[str] | gitops.GitError],
) -> tuple[list[dict[str, Any]], checks.ReviewedCheckouts]:
    repo_attention: list[dict[str, Any]] = []
    reviews = {}
    changes: dict[str, tuple[list[str], list[str]]] = {}
    for item in active_sheets:
        branch_entry = branches.get(item.branch) if item.branch else None
        evidence = checks.evaluate_test_evidence(
            repo.path, cfg, item, current_head=branch_entry["tip"] if branch_entry else None,
            head_resolved=True,
        )
        test_result = checks.test_status(evidence)

        if not item.branch:
            if item.status == "review":
                _, blockers, _ = render.evaluate_readiness(
                    task_id=item.id,
                    test_result=test_result,
                    missing_reason="no branch set",
                    lang="en",
                )
                entry["blocked"] += 1
                repo_attention.append({
                    "repo": repo.name,
                    "kind": "blocked",
                    "task": item.id,
                    "peer": None,
                    "title": item.title,
                    "agent": item.agent,
                    "detail": blockers[0]["code"] if blockers else "missing_branch",
                })
            continue

        worktree = checks.resolve_worktree(cfg, item)
        if branch_entry is None or not worktree.exists():
            if item.status == "review":
                _, blockers, _ = render.evaluate_readiness(
                    task_id=item.id,
                    test_result=test_result,
                    missing_reason="branch or worktree missing",
                    lang="en",
                )
                entry["blocked"] += 1
                repo_attention.append({
                    "repo": repo.name,
                    "kind": "blocked",
                    "task": item.id,
                    "peer": None,
                    "title": item.title,
                    "agent": item.agent,
                    "detail": blockers[0]["code"] if blockers else "missing_branch",
                })
            continue

        try:
            ahead, _behind = checks.snapshot_counts(
                branch_entry, target_tip, item.base, repo.path, gitops.rev_list_count,
            )

            uncommitted_entries, actual_branch, initial = checks.board_checkout(worktree, item, branch_entry, repo.path)
            uncommitted_paths = [
                path for _st, paths in uncommitted_entries for path in paths
            ]
            committed = checks.snapshot_committed(branch_entry, target_tip, item.base, ahead, repo.path)
            changes[item.id] = (committed, uncommitted_paths)
            all_paths = list(dict.fromkeys(committed + uncommitted_paths))
            denied, outside = checks.classify_violations(
                all_paths, item.allow, item.deny
            )

            activity = _file_activity_timestamp(
                worktree,
                item.branch,
                repo.path,
                uncommitted_paths,
                commit_ts=branch_entry.get("committer_time"),
            )
            stale_info = stale.stale_fields(
                item,
                cfg,
                repo.path,
                file_ts=activity,
                session_info=None,
                ahead=ahead,
                test_result=test_result,
                all_paths=all_paths,
                uncommitted_paths=uncommitted_paths,
                now=now,
            )
            if stale_info["stale"]:
                entry["stale"] += 1
                reason = stale_info.get("stale_reason")
                if not reason:
                    idle_sec = (
                        max(0, int(now - activity)) if activity is not None else 0
                    )
                    reason = f"idle {_format_idle(idle_sec)}"
                repo_attention.append({
                    "repo": repo.name,
                    "kind": "stale",
                    "task": item.id,
                    "peer": None,
                    "title": item.title,
                    "agent": item.agent,
                    "detail": reason,
                })

            if item.status == "review":
                reviews[item.id] = (item.branch, worktree if actual_branch == item.branch else None, initial)
                target_conflicts, target_merge_error, doctor_fails = checks.review_checks(
                    item, cfg, repo.path, actual_branch, target_merges.get(item.branch),
                    target_tip=target_tip, task_tip=branch_entry["tip"],
                )
                ready, blockers, _warnings = render.evaluate_readiness(
                    task_id=item.id,
                    denied=denied,
                    outside=outside,
                    uncommitted=uncommitted_paths,
                    test_result=test_result,
                    target=cfg.target,
                    target_conflicts=target_conflicts,
                    target_merge_error=target_merge_error,
                    doctor_fails=doctor_fails,
                    lang="en",
                )
                if ready:
                    entry["ready"] += 1
                    repo_attention.append({
                        "repo": repo.name,
                        "kind": "ready",
                        "task": item.id,
                        "peer": None,
                        "title": item.title,
                        "agent": item.agent,
                        "detail": "ready to merge",
                    })
                else:
                    entry["blocked"] += 1
                    first_code = blockers[0]["code"] if blockers else "blocked"
                    repo_attention.append({
                        "repo": repo.name,
                        "kind": "blocked",
                        "task": item.id,
                        "peer": None,
                        "title": item.title,
                        "agent": item.agent,
                        "detail": first_code,
                    })
        except (gitops.GitError, OSError):
            if item.status == "review":
                entry["blocked"] += 1
                repo_attention.append({
                    "repo": repo.name,
                    "kind": "blocked",
                    "task": item.id,
                    "peer": None,
                    "title": item.title,
                    "agent": item.agent,
                    "detail": "missing_branch",
                })

    conflict_info = checks.compute_conflicts(
        active_sheets, cfg, repo.path, changes=changes, branches=branches, target_tip=target_tip,
    )
    real_conflicts = conflict_info["conflicts"]
    drift_entries = conflict_info["drift"]
    entry["conflicts"] = len(real_conflicts) + len(drift_entries)
    sheets_by_id = {s.id: s for s in active_sheets}

    for conflict in real_conflicts:
        task_id = conflict["a"]
        peer_id = conflict["b"]
        sheet_a = sheets_by_id.get(task_id)
        files_text = _format_file_list(conflict.get("files") or [])
        repo_attention.append({
            "repo": repo.name,
            "kind": "conflict",
            "task": task_id,
            "peer": peer_id,
            "title": sheet_a.title if sheet_a else "",
            "agent": sheet_a.agent if sheet_a else "",
            "detail": files_text or "merge conflict",
        })

    for drift in drift_entries:
        task_id = drift["task"]
        sheet_t = sheets_by_id.get(task_id)
        files_text = _format_file_list(drift.get("files") or [])
        repo_attention.append({
            "repo": repo.name,
            "kind": "conflict",
            "task": task_id,
            "peer": None,
            "title": sheet_t.title if sheet_t else "",
            "agent": sheet_t.agent if sheet_t else "",
            "detail": f"target drift: {files_text}" if files_text else "target drift",
        })

    return repo_attention, reviews


def collect_workspace_summary(
    repos: list[WorkspaceRepo],
    active_name: str | None = None,
) -> dict[str, Any]:
    """Collect a cross-repository command-center summary for ``repos``.

    Per-repository errors are caught and isolated so a broken or unavailable
    repository never breaks the workspace payload.
    """
    now = time.time()
    items: list[dict[str, Any]] = []
    attention: list[dict[str, Any]] = []

    boards: set[Path] = set()
    for repo in repos:
        if not repo.available:
            items.append(
                _empty_repo_summary(repo.name, available=False, error=repo.error)
            )
            continue
        try:
            # Callers may supply WorkspaceRepo directly, bypassing load_workspace.
            repo = _inspect_repo(repo.name, str(repo.path), Path.cwd())
            if not repo.available:
                items.append(_empty_repo_summary(repo.name, available=False, error=repo.error))
                continue
            if repo.path in boards:
                continue
            boards.add(repo.path)
            entry, repo_attention = _inspect_repo_summary(repo, now=now)
        except Exception as exc:  # noqa: BLE001 — isolate broken repos cleanly
            msg = (
                str(exc)
                if isinstance(exc, AtbError) and str(exc)
                else "failed to inspect repository"
            )
            items.append(
                _empty_repo_summary(repo.name, available=False, error=msg)
            )
            continue
        items.append(entry)
        if entry["available"]:
            attention.extend(repo_attention)

    attention.sort(
        key=lambda item: (
            _ATTENTION_PRIORITY.get(item["kind"], 99),
            0 if item.get("peer") else 1,
            item["repo"],
            item["task"],
            item.get("peer") or "",
        )
    )
    attention = attention[:_ATTENTION_LIMIT]

    totals = {
        "repos": len(items),
        "available": sum(1 for item in items if item["available"]),
        "active": sum(item["active"] for item in items if item["available"]),
        "review": sum(item["review"] for item in items if item["available"]),
        "ready": sum(item["ready"] for item in items if item["available"]),
        "blocked": sum(item["blocked"] for item in items if item["available"]),
        "stale": sum(item["stale"] for item in items if item["available"]),
        "conflicts": sum(item["conflicts"] for item in items if item["available"]),
        "total": sum(item["total"] for item in items if item["available"]),
    }
    if any(item.get("target_merge_error") for item in items):
        totals["conflicts_incomplete"] = True

    return {
        "enabled": bool(repos),
        "active": active_name,
        "repos": items,
        "attention": attention,
        "totals": totals,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def render_workspace_status(
    summary: dict[str, Any], *, lang: str = "en"
) -> str:
    """Render a crisp CLI summary table for ``atb workspace status``."""
    zh = str(lang).lower().startswith("zh")
    repos = list(summary.get("repos") or [])
    totals = summary.get("totals") or {}
    attention = list(summary.get("attention") or [])

    if not repos:
        return "工作区没有配置任何仓库" if zh else "no repositories configured in workspace"

    lines: list[str] = []
    if zh:
        lines.append(
            f"工作区概览：{totals.get('available', 0)}/{totals.get('repos', len(repos))} 仓库可用"
            f" · 进行中 {totals.get('active', 0)} · 待验收 {totals.get('review', 0)}"
            f" · 可合并 {totals.get('ready', 0)} · 阻塞 {totals.get('blocked', 0)}"
            f" · 卡住 {totals.get('stale', 0)} · 冲突 {totals.get('conflicts', 0)}"
        )
    else:
        lines.append(
            f"Workspace: {totals.get('available', 0)}/{totals.get('repos', len(repos))} repos available"
            f" · active {totals.get('active', 0)} · review {totals.get('review', 0)}"
            f" · ready {totals.get('ready', 0)} · blocked {totals.get('blocked', 0)}"
            f" · stale {totals.get('stale', 0)} · conflicts {totals.get('conflicts', 0)}"
        )

    if totals.get("conflicts_incomplete"):
        lines[-1] += "（目标冲突未核实）" if zh else " (target conflicts unverified)"

    for repo in repos:
        name = repo.get("name", "?")
        if not repo.get("available"):
            err = repo.get("error") or ("不可用" if zh else "unavailable")
            lines.append(f"  [!] {name}: {err}")
            continue
        flags: list[str] = []
        if repo.get("target_merge_error"):
            flags.append("目标冲突未核实" if zh else "target conflicts unverified")
        if repo.get("conflicts"):
            flags.append(f"conflicts={repo['conflicts']}")
        if repo.get("stale"):
            flags.append(f"stale={repo['stale']}")
        if repo.get("blocked"):
            flags.append(f"blocked={repo['blocked']}")
        if repo.get("ready"):
            flags.append(f"ready={repo['ready']}")
        flag_str = f"  [{', '.join(flags)}]" if flags else ""
        lines.append(
            f"  {name}: active={repo.get('active', 0)} review={repo.get('review', 0)} "
            f"todo={repo.get('todo', 0)} done={repo.get('done', 0)}{flag_str}"
        )

    if attention:
        lines.append("")
        lines.append("跨仓库关注队列：" if zh else "Cross-repo attention queue:")
        for item in attention:
            peer = f" ↔ {item['peer']}" if item.get("peer") else ""
            detail = f" — {item['detail']}" if item.get("detail") else ""
            title = f" {item['title']}" if item.get("title") else ""
            lines.append(
                f"  [{item.get('kind', '?').upper()}] {item.get('repo', '?')}:{item.get('task', '?')}"
                f"{peer}{title}{detail}"
            )
    return "\n".join(lines)
