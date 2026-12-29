"""Shared business logic for ``check``, ``status``, ``conflicts`` and ``review``.

These helpers compute the git-backed metrics (changed paths, violations,
ahead/behind, last test result) and the cross-task conflict pairing.  Pure
pieces (path intersection) are kept separate from the git calls so they stay
easy to reason about.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any

from . import config, gitops, scope
from .records import last_json_object
from .sheet import TASK_ID_RE, Sheet

ACTIVE_STATUSES = ("doing", "review", "rework")


class RegisteredWorktrees:
    """One Git registry snapshot per read-only operation."""

    def __init__(self, root: Path):
        self.root = root
        self.paths: set[Path] | None = None
        self.common: dict[Path, Path] = {}
        self.unversioned = False

    def set_entries(self, entries: list[dict[str, str]]) -> None:
        self.paths = {
            Path(entry["path"]).resolve()
            for entry in entries
            if not entry.get("bare") and not entry.get("prunable")
        }

    def _common(self, path: Path) -> Path:
        if path not in self.common:
            value = gitops._run(["rev-parse", "--git-common-dir"], cwd=path).stdout
            self.common[path] = (path / value.removesuffix("\n")).resolve(strict=True)
        return self.common[path]

    @gitops.per_worktree()
    def contains(self, path: Path) -> bool:
        try:
            if self.paths is None:
                self.paths = set()
                try:
                    entries = gitops.worktree_list(cwd=self.root)
                except (gitops.GitError, OSError):
                    entries = []
                if not entries:
                    # Plain, unversioned boards can describe in-tree paths.
                    # Never downgrade a damaged or inaccessible Git registry.
                    try:
                        (self.root / ".git").lstat()
                    except FileNotFoundError:
                        self.unversioned = True
                else:
                    self.set_entries(entries)
            if self.unversioned:
                return path.is_relative_to(self.root)
            return (path in self.paths and (path / ".git").exists()
                    and self._common(path) == self._common(self.root))
        except (gitops.GitError, OSError, RuntimeError, ValueError):
            return False


@gitops.per_worktree()
def require_task_worktree(repo_root: Path, worktree: Path, branch: str) -> None:
    """Reject nested directories, foreign repositories and changed checkouts."""
    registry = RegisteredWorktrees(repo_root)
    if not registry.contains(worktree.resolve()) or registry.unversioned:
        raise gitops.GitError("Restore the registered Git worktree for this repository")
    actual = gitops.current_branch(cwd=worktree)
    if actual != branch:
        raise gitops.GitError(f"Worktree expected branch {branch!r}, found {actual!r}")
    if not gitops.has_commits(worktree):
        raise gitops.GitError("Task worktree has an unborn HEAD")


def resolve_worktree(cfg: config.Config, sheet: Sheet, *, repo_root: Path | None = None) -> Path:
    root = repo_root if repo_root is not None else cfg.repo_root
    raw = sheet.extra.get("worktree")
    if isinstance(raw, str) and raw:
        path = Path(raw)
        return path if path.is_absolute() else (root / path).resolve()
    return config.resolve_worktree_root(cfg, repo_root=root) / sheet.id


def base_ref(
    cfg: config.Config, repo_root: Path, *, existing_branches: set[str] | None = None,
) -> str | None:
    """Return the shared local target ref, or None to use each task's recorded base."""
    if not cfg.target:
        return None
    exists = (
        gitops.branch_in_snapshot(cfg.target, existing_branches, repo_root)[0]
        if existing_branches is not None else gitops.branch_exists(cfg.target, cwd=repo_root)
    )
    return f"refs/heads/{cfg.target}" if exists else None


def snapshot_target_tip(target: str, branches: dict, root: Path) -> str:
    """Resolve a local target once. An empty string selects recorded task bases."""
    if not target:
        return ""
    exists, alias = gitops.branch_in_snapshot(target, branches, cwd=root)
    if not exists:
        return ""
    if alias:
        matches = [name for name in branches if name.lower() == target.lower()]
        if len(matches) != 1:
            return gitops.rev_parse(f"refs/heads/{target}", cwd=root)
        target = matches[0]
    return branches[target]["tip"]


def snapshot_counts(entry: dict, target_tip: str, base: str, root: Path, count) -> tuple[int, int]:
    """Only reuse counts computed against the same immutable diff baseline."""
    if target_tip and entry.get("target_tip") == target_tip and "ahead" in entry:
        return entry["ahead"], entry["behind"]
    return count(target_tip or base, entry["tip"], cwd=root)


class CheckSnapshot:
    """Pinned evidence for a single check --all without test execution."""

    def __init__(self, root: Path, cfg: config.Config, entries: list[dict[str, str]], branches: dict):
        self.root = root
        self.branches = branches
        self.target = snapshot_target_tip(cfg.target, branches, root)
        self.registry = RegisteredWorktrees(root)
        self.registry.set_entries(entries)
        self.bases: dict[str, str | None] = {}
        self.ancestry: dict[tuple[str, str], bool] = {}

    def is_ancestor(self, base: str, tip: str) -> bool:
        pair = (base, tip)
        if pair not in self.ancestry:
            self.ancestry[pair] = gitops.is_ancestor(base, tip, self.root)
        return self.ancestry[pair]

    def prefetch_bases(self, bases) -> None:
        pending = [
            base
            for base in bases
            if isinstance(base, str)
            and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base)
            and base not in self.branches
            and base not in self.bases
        ]
        if not pending:
            return
        resolved = gitops.resolve_commits_batch(pending, cwd=self.root)
        self.bases.update(resolved)

    def verify_base(self, base: str) -> str | None:
        if not isinstance(base, str) or not base:
            return None
        if not base.startswith("refs/") and base not in ("HEAD", "@"):
            entry = self.branches.get(base)
            if entry is not None:
                return entry.get("tip")
        if base not in self.bases:
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
                batch = gitops.resolve_commits_batch([base], cwd=self.root)
                if base in batch:
                    self.bases[base] = batch[base]
                else:
                    self.bases[base] = gitops.resolve_target_commit(base, cwd=self.root)
            else:
                self.bases[base] = gitops.resolve_target_commit(base, cwd=self.root)
        return self.bases[base]

    def checkout_entries(self, worktree: Path, branch: str) -> list[tuple[str, list[str]]]:
        if not self.registry.contains(worktree.resolve()):
            raise gitops.GitError("Restore the registered Git worktree for this repository")
        entries, actual, oid = gitops.uncommitted_entries_and_branch(worktree, strict_paths=True)
        if isinstance(actual, gitops.GitError):
            raise actual
        if actual != branch:
            raise gitops.GitError(f"Worktree expected branch {branch!r}, found {actual!r}")
        if oid != self.branches.get(branch, {}).get("tip"):
            raise gitops.GitError("Task HEAD changed during check. Retry the check")
        return entries


def task_base_rev(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, existing_branches: set[str] | None = None,
) -> str:
    """Return the revision the task's committed changes start from.

    Uses the target branch: git's ``target...branch`` three-dot form diffs
    from ``merge-base(target, branch)``, so commits the task absorbed from
    the target (``atb sync``, fast-forward of the target) are not counted as
    task changes.  Falls back to the recorded ``sheet.base`` when the target
    branch cannot be resolved (e.g. it does not exist).
    """
    target = base_ref(cfg, repo_root, existing_branches=existing_branches)
    return cfg.target if target else sheet.base


def task_committed(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, base: str | None = None,
    existing_branches: set[str] | None = None,
) -> list[str]:
    if base is None:
        base = base_ref(cfg, repo_root, existing_branches=existing_branches) or sheet.base
    return gitops.changed_files(base, f"refs/heads/{sheet.branch}", cwd=repo_root)


def task_ahead_behind(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, base: str | None = None,
    existing_branches: set[str] | None = None,
) -> tuple[int, int]:
    """Return ``(ahead, behind)`` of the task branch relative to the target."""
    if base is None:
        base = base_ref(cfg, repo_root, existing_branches=existing_branches) or sheet.base
    return gitops.rev_list_count(base, f"refs/heads/{sheet.branch}", cwd=repo_root)


@gitops.per_worktree()
def task_uncommitted(sheet: Sheet, cfg: config.Config) -> list[str]:
    worktree = resolve_worktree(cfg, sheet)
    if not worktree.exists():
        return []
    return gitops.uncommitted_files(worktree)


def task_changed_paths(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, base: str | None = None,
) -> list[str]:
    committed = task_committed(sheet, cfg, repo_root, base=base)
    return list(dict.fromkeys(committed + task_uncommitted(sheet, cfg)))


def scope_lines(
    root: Path, base: str, tip: str, sheet: Sheet, worktree: Path,
    paths: list[str], uncommitted: list[str], *, snapshot: CheckSnapshot | None,
    verified_entries: list[tuple[str, list[str]]] | None,
) -> dict[str, int]:
    """Use the same merge base as the scope diff, including local edits when verified."""
    try:
        if base.startswith("-"):
            return {}
        ancestor = gitops.unique_merge_base(gitops.local_branch_ref(base, root), tip, root)
        if not ancestor:
            return {}
        if set(paths).intersection(uncommitted):
            # Never annotate a different checkout's file, even in non-strict mode.
            if verified_entries is None:
                registry = snapshot.registry if snapshot else RegisteredWorktrees(root)
                if not registry.contains(worktree.resolve()):
                    return {}
                verified_entries, branch, oid = gitops.uncommitted_entries_and_branch(worktree, strict_paths=True)
                if branch != sheet.branch or oid != gitops.rev_parse(tip, cwd=root):
                    return {}
            ambiguous = {p for xy, names in verified_entries
                         if "U" in xy or "R" in xy or xy in ("AA", "DD", "??") for p in names}
            names = [p for p in paths if p not in ambiguous]
            return gitops.first_changed_lines(worktree, ancestor, None, names) if names else {}
        return gitops.first_changed_lines(root, ancestor, tip, paths)
    except (gitops.GitError, OSError, ValueError, RuntimeError):
        # Locations are optional. Keep every violation if inspection fails.
        return {}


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
    if not TASK_ID_RE.fullmatch(task_id):
        return None
    path = repo_root / ".taskboard" / "runs" / f"{task_id}.jsonl"
    return last_json_object(path)


def _failure_reason(record: dict) -> str | None:
    if record.get("home_writes"):
        return "tests wrote to isolated HOME"
    if record.get("exit_code") != 0 or record.get("passed") is False:
        return "last test run did not pass"
    return None


def last_test_result(repo_root: Path, task_id: str) -> str | None:
    """Return ``"ok"``, ``"fail"`` or ``None`` from the last run record."""
    record = last_test_record(repo_root, task_id)
    if record is None:
        return None
    return "fail" if _failure_reason(record) else "ok"


def effective_test_command(sheet: Sheet, cfg: config.Config) -> str:
    """Return the normalized effective test command for ``sheet`` under ``cfg``."""
    return (sheet.test or "").strip() or (cfg.test or "").strip()


@gitops.per_worktree()
def evaluate_test_evidence(
    repo_root: Path, cfg: config.Config, sheet: Sheet, *,
    current_head: str | None = None, uncommitted: list[str] | None = None,
    head_resolved: bool = False,
) -> dict[str, Any]:
    """Evaluate the latest run against the task tip, never the coordinator's HEAD.

    Current local edits are a separate readiness blocker. A run *made* with
    local edits cannot certify a clean commit even after those edits disappear.
    """
    record = last_test_record(repo_root, sheet.id)
    tested_head = record.get("head_sha") if record else None
    # A successful snapshot can also establish that a branch is missing.
    if current_head is None and not head_resolved and sheet.branch:
        try:
            current_head = gitops.rev_parse(f"refs/heads/{sheet.branch}", cwd=repo_root)
        except (gitops.GitError, OSError):
            pass
    commits_since = 0
    state = "passed"
    reason = None
    required = effective_test_command(sheet, cfg)
    recorded = record.get("command", "") if record else ""
    if not required:
        state, reason = "disabled", "no test command configured"
    elif record is None:
        state, reason = "missing", "no test run recorded"
    # Older records may omit the command or store an empty string.
    elif not isinstance(recorded, str) or recorded.strip() not in ("", required):
        state, reason = "stale", "test command changed since the last run"
    elif cfg.isolate_home and record.get("isolated") is not True:
        state, reason = "stale", "tests ran without HOME isolation"
    elif failure := _failure_reason(record):
        state, reason = "failed", failure
    elif not current_head:
        state, reason = "stale", "cannot verify the current task HEAD"
    elif "head_sha" in record and (
        not isinstance(tested_head, str)
        or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tested_head)
    ):
        state, reason = "stale", "invalid tested HEAD"
    elif "head_sha" in record and tested_head != current_head:
        state = "stale"
        reason = f"tests passed on {tested_head[:7]}, current HEAD is {current_head[:7]}"
        try:
            commits_since, _ = gitops.rev_list_count(tested_head, current_head, cwd=repo_root)
        except gitops.GitError:
            pass  # The old commit may no longer be reachable after a rebase.
        else:
            reason += f" ({commits_since} commit(s) since verification)"
    elif record.get("dirty"):
        state, reason = "stale", "tests ran with uncommitted changes"
        if uncommitted:
            reason += ", commit or discard local changes before retesting"
    elif "head_sha" not in record:
        try:
            stamp = datetime.fromisoformat(record["timestamp"])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if gitops.commit_time(current_head, cwd=repo_root) > stamp.timestamp() + 2:
                state = "stale"
                reason = f"current HEAD {current_head[:7]} is newer than the last test run"
        except (KeyError, TypeError, ValueError, OverflowError, OSError, gitops.GitError):
            state, reason = "stale", "cannot verify the legacy test timestamp"
    # Merge guards consume the policy decision. Keep the actual test result
    # distinct so a disabled check never displays as a successful test run.
    satisfied = state in ("passed", "disabled")
    return {
        "state": state, "passed": satisfied, "stale": state == "stale",
        "reason": reason, "next_step": None if satisfied else f"atb check {sheet.id} --test",
        "tested_head": tested_head if isinstance(tested_head, str) else None,
        "current_head": current_head, "commits_since": commits_since,
        "home_writes": bool(record and record.get("home_writes")), "record": record,
    }


def test_status(evidence: dict[str, Any]) -> str | None:
    """Compact result for the board and existing review/PR payloads."""
    return {
        "passed": "ok", "failed": "fail", "stale": "stale", "missing": None, "disabled": "disabled",
    }[evidence["state"]]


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


def _pending_ancestors(local: set[str], other: set[str]) -> set[str]:
    """File/directory collisions involving a local edit, at a slash boundary."""
    collisions = set()
    if not local or not other:
        return collisions
    for paths, candidates in ((local, other), (other, local)):
        for path in paths:
            while "/" in path:
                path = path.rsplit("/", 1)[0]
                if path in candidates:
                    collisions.add(path)
    return collisions


def compute_conflicts(
    active_sheets: list[Sheet], cfg: config.Config, repo_root: Path,
    *, changes: dict[str, tuple[list[str], list[str]]] | None = None,
    focus: str | None = None, branches: dict | None = None,
    target_tip: str | None = None, target_error: str | None = None,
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
    tips: dict[str, str] = {}
    # A caller supplying all path sets can compare refs directly. Board
    # requests also supply the snapshot used for their diffs, so batch those
    # pinned commits without a second for-each-ref.
    if branches is None and (changes is None or any(s.id not in changes for s in active_sheets)):
        try:
            branches = gitops.branch_snapshot(cfg.target, cwd=repo_root)
        except (gitops.GitError, OSError):
            # A failed enumeration says nothing about individual refs.
            branches = None
    if target_tip is None and branches is not None:
        target_tip = snapshot_target_tip(cfg.target, branches, repo_root)
    for sheet in active_sheets:
        if not sheet.base or not sheet.branch:
            result["errors"].append(
                {"tasks": [sheet.id], "message": "task has no base/branch"}
            )
            continue
        try:
            if branches is not None and sheet.branch not in branches:
                raise gitops.GitError(f"branch {sheet.branch!r} does not exist")
            tip = branches[sheet.branch]["tip"] if branches is not None else f"refs/heads/{sheet.branch}"
            if changes is not None and sheet.id in changes:
                committed, dirty = changes[sheet.id]
            elif target_error:
                raise gitops.GitError(target_error)
            else:
                start = target_tip if target_tip is not None else base_ref(cfg, repo_root)
                committed = gitops.changed_files(start or sheet.base, tip, cwd=repo_root)
                dirty = task_uncommitted(sheet, cfg)
            dirty_by_id[sheet.id] = set(dirty)
            files_by_id[sheet.id] = set(committed) | dirty_by_id[sheet.id]
        except (gitops.GitError, OSError) as exc:
            result["errors"].append({"tasks": [sheet.id], "message": str(exc)})
            continue
        tips[sheet.id] = tip

    # As in scan, even disjoint paths can conflict (renames, file vs directory).
    # Batch distinct tips; Git can only verify committed changes.
    ids = sorted(tips)

    def task_pairs():
        if focus is None:
            yield from combinations(ids, 2)
        elif focus in tips:
            for peer in ids:
                if peer != focus:
                    yield min(peer, focus), max(peer, focus)

    probes = {(tips[a], tips[b]) for a, b in task_pairs() if tips[a] != tips[b]}
    if branches is not None:
        verdicts = gitops.merge_tree_pairs(sorted(probes), repo_root)
    else:
        verdicts = {}
        for pair in sorted(probes):
            try:
                verdicts[pair] = gitops.merge_tree_conflicts(*pair, cwd=repo_root)
            except gitops.GitError as exc:
                verdicts[pair] = exc
    for a, b in task_pairs():
        conflicts = verdicts.get((tips[a], tips[b]), [])
        if isinstance(conflicts, gitops.GitError):
            result["errors"].append({"tasks": [a, b], "message": str(conflicts)})
            continue
        local_a, local_b = dirty_by_id[a], dirty_by_id[b]
        paths_a, paths_b = files_by_id[a], files_by_id[b]
        if tips[a] == tips[b]:
            paths_a, paths_b = local_a, local_b
        pending = _pending_ancestors(local_a, paths_b) | _pending_ancestors(local_b, paths_a)
        common = (paths_a & paths_b) | pending
        record_overlap(result, a, b, common, local_a | local_b | pending, conflicts)

    try:
        target_head = target_tip if target_tip is not None else gitops.rev_parse(cfg.target, cwd=repo_root)
    except gitops.GitError:
        target_head = None
    if target_head:
        by_base: dict[str, set[str]] = {}
        for sheet in active_sheets:
            if focus is not None and sheet.id != focus:
                continue
            if not files_by_id.get(sheet.id) or not sheet.base or sheet.base == target_head:
                continue
            try:
                if sheet.base not in by_base:
                    by_base[sheet.base] = set(gitops.changed_files(sheet.base, target_head, cwd=repo_root))
            except gitops.GitError:
                continue
            drift = sorted(files_by_id[sheet.id] & by_base[sheet.base])
            if drift:
                result["drift"].append({"task": sheet.id, "files": drift})

    return result
