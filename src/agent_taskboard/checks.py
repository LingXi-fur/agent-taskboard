"""Shared business logic for ``check``, ``status``, ``conflicts`` and ``review``.

These helpers compute the git-backed metrics (changed paths, violations,
ahead/behind, last test result) and the cross-task conflict pairing.  Pure
pieces (path intersection) are kept separate from the git calls so they stay
easy to reason about.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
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
            kind, common, _gitdir = config._checkout_info(path)
            if kind in ("main", "linked", "separate") and common is not None:
                self.common[path] = common
            else:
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
    if cfg.target.startswith("refs/heads/"):
        names = gitops.local_branch_candidates(cfg.target, allow_full_ref=True)
        if existing_branches is not None:
            matches = [name for name in names if gitops.branch_in_snapshot(name, existing_branches, repo_root)[0]]
            return f"refs/heads/{matches[0]}" if len(matches) == 1 else None
        ref = gitops.unique_branch_ref(names, gitops.local_branch_refs(names, cwd=repo_root))
        return f"refs/heads/{ref[0]}" if ref else None
    exists = (
        gitops.branch_in_snapshot(cfg.target, existing_branches, repo_root)[0]
        if existing_branches is not None else gitops.branch_exists(cfg.target, cwd=repo_root)
    )
    return f"refs/heads/{cfg.target}" if exists else None


def _snapshot_branch_refs(
    names: tuple[str, ...], branches: dict[str, dict], cwd: Path,
) -> dict[str, tuple[str, str] | None]:
    """Pin a local branch to the snapshot. Only Git can confirm a case alias."""
    refs: dict[str, tuple[str, str] | None] = {}
    for branch in names:
        canonical = branch
        if branch not in branches:
            lower = branch.lower()
            if not any(key.lower() == lower for key in branches):
                continue
            ref = gitops.local_branch_refs([branch], cwd=cwd).get(branch)
            if not ref or ref[0] not in branches:
                continue
            canonical = ref[0]
        # Keep the original tip in sync with its counts and commit time.
        refs[branch] = canonical, branches[canonical]["tip"]
    return refs


def resolve_snapshot_local_branch(
    name: str, branches: dict[str, dict], cwd: Path, *, allow_full_ref: bool = True,
) -> tuple[str, str] | None:
    names = gitops.local_branch_candidates(name, allow_full_ref=allow_full_ref)
    return gitops.unique_branch_ref(names, _snapshot_branch_refs(names, branches, cwd))


def resolve_target_for_readiness(target: str, root: Path, *, branches: dict | None = None) -> str:
    """Return a pinned local tip or an empty string. Never treat ambiguity as absence."""
    names = gitops.local_branch_candidates(target, allow_full_ref=True)
    refs = (_snapshot_branch_refs(names, branches, root) if branches is not None
            else gitops.local_branch_refs(names, cwd=root))
    ref = gitops.unique_branch_ref(names, refs)
    if ref:
        return ref[1]
    if any(refs.values()):
        raise gitops.GitError(f"ambiguous target branch {target!r}")
    return ""


def snapshot_target_tip(target: str, branches: dict, root: Path) -> str:
    """Resolve a local target once. An empty string selects recorded task bases."""
    if not target:
        return ""
    if target.startswith("refs/heads/"):
        return resolve_target_for_readiness(target, root, branches=branches)
    exists, alias = gitops.branch_in_snapshot(target, branches, cwd=root)
    if not exists:
        return ""
    if alias:
        matches = [name for name in branches if name.lower() == target.lower()]
        if len(matches) != 1:
            return gitops.rev_parse(f"refs/heads/{target}", cwd=root)
        target = matches[0]
    return branches[target]["tip"]


@dataclass(frozen=True)
class CheckoutIdentity:
    directory: tuple[int, int]
    common: Path
    gitdir: Path
    admin: tuple[int, int]
    head_branch: str | None


def _directory_id(path: Path) -> tuple[int, int]:
    info = os.stat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(str(path))
    return info.st_dev, info.st_ino


def checkout_identity(worktree: Path, repo_root: Path) -> CheckoutIdentity | None:
    """Pin the live directories and HEAD without letting Git discover a parent."""
    try:
        _, expected_common, _ = config._checkout_info(repo_root)
        directory = _directory_id(worktree)
        _, common, gitdir = config._checkout_info(worktree)
        if common is None or common != expected_common or gitdir is None:
            return None
        admin = _directory_id(gitdir)
        head = config._git_ref_record(gitdir / "HEAD")
        if head == "ref: refs/heads/.invalid":
            branch = None  # Reftable needs independent ownership evidence.
        elif head.startswith("ref: refs/heads/"):
            branch = head.removeprefix("ref: refs/heads/")
        else:
            return None  # Detached or malformed HEAD.
        return CheckoutIdentity(directory, common, gitdir, admin, branch)
    except (OSError, RuntimeError, ValueError):
        return None


def local_ref_oid(common_dir: Path, branch: str) -> str | None:
    """Read a canonical files-backend ref. Uncertain results require Git."""
    ref = f"refs/heads/{branch}"
    if not branch or not config._valid_git_ref_name(ref):
        return None
    try:
        path = common_dir / ref
        if path.parent.resolve() != path.parent:
            return None
        try:
            oid = config._git_ref_record(path)
        except FileNotFoundError:
            # A malformed or symbolic loose ref must never expose a stale
            # packed value. Only absence permits consulting packed-refs.
            packed = common_dir / "packed-refs"
            max_packed = 4 * 1024 * 1024
            before = packed.lstat()
            before_reparse = bool(
                getattr(before, "st_reparse_tag", 0)
                or (
                    getattr(before, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                )
            )
            if (
                stat.S_ISLNK(before.st_mode)
                or before_reparse
                or not stat.S_ISREG(before.st_mode)
                or before.st_size > max_packed
            ):
                return None
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(packed, flags)
            handle = None
            try:
                info = os.fstat(fd)
                reparse = bool(
                    getattr(info, "st_reparse_tag", 0)
                    or (
                        getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    )
                )
                if (
                    reparse
                    or not stat.S_ISREG(info.st_mode)
                    or not os.path.samestat(before, info)
                    or info.st_size > max_packed
                ):
                    return None
                handle = os.fdopen(fd, "rb")
            finally:
                if handle is None:
                    os.close(fd)
            with handle:
                raw = handle.read(max_packed + 1)
            if len(raw) > max_packed:
                return None
            wanted = ref.encode("utf-8")
            for line in raw.splitlines():
                value, _, name = line.partition(b" ")
                if name == wanted:
                    oid = value.decode("ascii")
                    break
            else:
                return None
        return oid if config._GIT_HEAD_OID_RE.fullmatch(oid) else None
    except (OSError, RuntimeError, ValueError):
        return None


def local_tips_match(
    common: Path, branch: tuple[str, str], target: tuple[str, str],
) -> bool | None:
    """None requests Git verification, never permission to use the old tips."""
    live = local_ref_oid(common, branch[0])
    base = local_ref_oid(common, target[0])
    if live is None or base is None:
        return None
    return (live, base) == (branch[1], target[1])


def checkout_still_matches(
    worktree: Path, repo_root: Path, expected_branch: str, initial_identity: CheckoutIdentity | None,
    *, worktrees: dict[str, Path | None] | None = None, allow_git: bool = True,
) -> bool:
    """Require both the live checkout and any available Git registry entry to agree."""
    if initial_identity is None or checkout_identity(worktree, repo_root) != initial_identity:
        return False
    if worktrees is not None and expected_branch in worktrees:
        actual = worktrees[expected_branch]
        if actual is None or not gitops._same_directory(actual, worktree, require_existing=True):
            return False
        if initial_identity.head_branch is None:
            return True
    if initial_identity.head_branch is not None:
        return initial_identity.head_branch == expected_branch
    if worktrees is not None or not allow_git:
        return False  # Old Git and no plaintext HEAD.
    # Standalone callers without a batch may explicitly probe the owner.
    try:
        with gitops.per_worktree():
            return gitops.current_branch(cwd=worktree) == expected_branch
    except (gitops.GitError, OSError):
        return False


ReviewedCheckouts = dict[str, tuple[str, Path | None, CheckoutIdentity | None]]


@dataclass
class ReviewSnapshot:
    branches: dict[str, dict]
    target_ref: tuple[str, str] | None
    task_refs: dict[str, tuple[str, str]]
    merges: dict[str, list[str] | gitops.GitError]

    @property
    def target_tip(self) -> str:
        return self.target_ref[1] if self.target_ref else ""

    def changed_refs(
        self, target: str, root: Path, *, reviewed: ReviewedCheckouts | None = None,
    ) -> tuple[bool, set[str]]:
        """Verify canonical names, OIDs and live checkout ownership in one pass."""
        # A live review without a pinned probe must also invalidate the pass.
        checkouts = (reviewed or {}).values()
        moved = {
            name for name, _, _ in checkouts
            if name not in self.task_refs or self.merges.get(name) is None
        }
        if not self.task_refs:
            return False, moved
        targets = gitops.local_branch_candidates(target, allow_full_ref=True)
        worktrees: dict[str, Path | None] = {}
        fresh = gitops.local_branch_refs(
            [*targets, *self.task_refs], cwd=root, worktrees=worktrees if reviewed else None,
        )
        moved.update(name for name, ref in self.task_refs.items() if fresh.get(name) != ref)
        for name, expected, initial in checkouts:
            # A wrong or detached checkout was already blocked by board_checkout.
            # Only a previously verified owner can lose the worktree mid-pass.
            if expected is None or name in moved:
                continue
            if not checkout_still_matches(expected, root, self.task_refs[name][0], initial, worktrees=worktrees):
                moved.add(name)
        return gitops.unique_branch_ref(targets, fresh) != self.target_ref, moved


def snapshot_target_merges(
    cfg: config.Config, branches: dict, root: Path, sheets: list[Sheet], *, live_reviews_only: bool,
) -> ReviewSnapshot:
    """Probe local branch tips only, including any single-pair fallback."""
    target = resolve_snapshot_local_branch(cfg.target, branches, root)
    snapshot = ReviewSnapshot(branches.copy(), target, {}, {})
    for sheet in sheets:
        name = sheet.branch
        if not name or (live_reviews_only and sheet.status not in ACTIVE_STATUSES):
            continue
        ref = resolve_snapshot_local_branch(name, branches, root, allow_full_ref=False)
        if not ref:
            snapshot.branches.pop(name, None)
            continue
        if ref[0] != name:
            snapshot.branches[name] = dict(branches[ref[0]], canonical_branch=ref[0])
        # The worktree may be restored between this snapshot and status collection.
        if not live_reviews_only or sheet.status == "review":
            snapshot.task_refs[name] = ref
    if not snapshot.task_refs:
        return snapshot
    target_tip = snapshot.target_tip
    if not target_tip:
        snapshot.merges = {name: gitops.GitError("local target branch missing") for name in snapshot.task_refs}
        return snapshot
    pairs = [(target_tip, tip) for tip in sorted({ref[1] for ref in snapshot.task_refs.values()})]
    try:
        verdicts = gitops.merge_tree_pairs(pairs, root)
    except OSError as exc:
        verdicts = {pair: gitops.GitError(str(exc)) for pair in pairs}
    except gitops.GitError:
        verdicts = {}
    for pair in pairs:
        if pair not in verdicts:
            try:
                verdicts[pair] = gitops.merge_tree_conflicts(*pair, cwd=root)
            except (gitops.GitError, OSError) as exc:
                verdicts[pair] = gitops.GitError(str(exc))
    snapshot.merges = {name: verdicts[target_tip, tip] for name, (_, tip) in snapshot.task_refs.items()}
    return snapshot


@gitops.per_worktree()
def board_checkout(
    worktree: Path, sheet: Sheet, entry: dict | None, repo_root: Path,
) -> tuple[list[tuple[str, list[str]]], str | gitops.GitError, CheckoutIdentity | None]:
    """Read only this checkout and reject review evidence from a different tip."""
    if not (worktree / ".git").exists():
        raise gitops.GitError(f"no Git worktree at {worktree}")
    if sheet.status != "review":
        return gitops.uncommitted_entries(worktree), sheet.branch, None
    initial = checkout_identity(worktree, repo_root)
    entries, actual_branch, live_oid = gitops.uncommitted_entries_and_branch(worktree)
    if isinstance(actual_branch, gitops.GitError):
        return entries, actual_branch, None
    if entry is None:
        return entries, gitops.GitError("task branch tip unavailable"), None
    expected_branch = entry.get("canonical_branch", sheet.branch)
    if actual_branch != expected_branch:
        return entries, gitops.GitError(f"worktree is on {actual_branch!r} instead of {expected_branch!r}"), None
    if live_oid != entry["tip"]:
        return entries, gitops.GitError("worktree HEAD differs from the task branch tip"), None
    return entries, sheet.branch, initial


def review_checks(
    sheet: Sheet, cfg: config.Config, root: Path, actual_branch: str | gitops.GitError,
    verdict: list[str] | gitops.GitError | None, *, target_tip: str | None = None, task_tip: str | None = None,
) -> tuple[list[str], str | None, list[str]]:
    """Combine a review checkout's branch and target merge evidence for readiness."""
    if verdict is None:
        try:
            if target_tip is None:
                target_tip = gitops.resolve_local_branch(cfg.target, cwd=root)
            if not target_tip:
                raise gitops.GitError("local target branch missing")
            if not task_tip:
                task_tip = gitops.resolve_local_branch(sheet.branch, cwd=root, allow_full_ref=False)
            if not task_tip:
                raise gitops.GitError("local task branch missing")
            verdict = gitops.merge_tree_conflicts(target_tip, task_tip, cwd=root)
        except (gitops.GitError, OSError) as exc:
            verdict = gitops.GitError(str(exc))
    doctor_fails = []
    if isinstance(actual_branch, gitops.GitError):
        doctor_fails.append(f"[active] {sheet.id} worktree error: {actual_branch}")
    elif actual_branch != sheet.branch:
        doctor_fails.append(
            f"[active] {sheet.id} worktree is on {actual_branch!r} instead of {sheet.branch!r}"
        )
    if isinstance(verdict, gitops.GitError):
        return [], str(verdict) or "merge-tree failed", doctor_fails
    return list(verdict), None, doctor_fails


def snapshot_counts(entry: dict, target_tip: str, base: str, root: Path, count) -> tuple[int, int]:
    """Only reuse counts computed against the same immutable diff baseline."""
    if target_tip and entry.get("target_tip") == target_tip and "ahead" in entry and "behind" in entry:
        return entry["ahead"], entry["behind"]
    return count(target_tip or base, entry["tip"], cwd=root)


def snapshot_committed(entry: dict, target_tip: str, base: str, ahead: int, root: Path) -> list[str]:
    """Use the same local target or recorded base as the pinned counts."""
    if target_tip and ahead == 0 and "ahead" in entry and entry.get("target_tip") == target_tip:
        return []
    return gitops.changed_files(target_tip or base, entry["tip"], cwd=root)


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
    if not target:
        return sheet.base
    return target if cfg.target.startswith("refs/heads/") else cfg.target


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
def task_uncommitted(
    sheet: Sheet, cfg: config.Config, *, repo_root: Path | None = None
) -> list[str]:
    worktree = resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not worktree.exists():
        return []
    if not (worktree / ".git").exists():
        raise gitops.GitError(f"no Git worktree at {worktree}")
    return gitops.uncommitted_files(worktree)


def task_changed_paths(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, base: str | None = None,
    uncommitted: list[str] | None = None,
) -> list[str]:
    committed = task_committed(sheet, cfg, repo_root, base=base)
    local = uncommitted if uncommitted is not None else task_uncommitted(sheet, cfg, repo_root=repo_root)
    return list(dict.fromkeys(committed + local))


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
    code = record.get("exit_code")
    if (
        isinstance(code, bool)
        or not isinstance(code, int)
        or code != 0
        or ("passed" in record and record["passed"] is not True)
    ):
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
    focus: str | None = None, branches: dict | None = None, focus_tip: str | None = None,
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
    if target_error:
        target_tip = ""
    elif target_tip is None and branches is not None:
        try:
            target_tip = snapshot_target_tip(cfg.target, branches, repo_root)
        except (gitops.GitError, OSError) as exc:
            target_tip, target_error = "", str(exc)
    for sheet in active_sheets:
        if not sheet.base or not sheet.branch:
            result["errors"].append(
                {"tasks": [sheet.id], "message": "task has no base/branch"}
            )
            continue
        try:
            if sheet.id == focus and focus_tip:
                tip = focus_tip
            elif branches is not None:
                branch_ref = resolve_snapshot_local_branch(
                    sheet.branch, branches, repo_root, allow_full_ref=False
                )
                if branch_ref is None:
                    raise gitops.GitError(f"branch {sheet.branch!r} does not exist")
                tip = branch_ref[1]
            else:
                tip = f"refs/heads/{sheet.branch}"
            if changes is not None and sheet.id in changes:
                committed, dirty = changes[sheet.id]
            elif target_error:
                raise gitops.GitError(target_error)
            else:
                start = target_tip if target_tip is not None else base_ref(cfg, repo_root)
                committed = gitops.changed_files(start or sheet.base, tip, cwd=repo_root)
                dirty = task_uncommitted(sheet, cfg, repo_root=repo_root)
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
        try:
            verdicts = gitops.merge_tree_pairs(sorted(probes), repo_root)
        except (gitops.GitError, OSError) as exc:
            verdicts = {pair: gitops.GitError(str(exc)) for pair in probes}
    else:
        verdicts = {}
        for pair in sorted(probes):
            try:
                verdicts[pair] = gitops.merge_tree_conflicts(*pair, cwd=repo_root)
            except (gitops.GitError, OSError) as exc:
                verdicts[pair] = gitops.GitError(str(exc))
    for a, b in task_pairs():
        conflicts = [] if tips[a] == tips[b] else verdicts.get((tips[a], tips[b]))
        if conflicts is None:
            conflicts = gitops.GitError("missing merge-tree verdict")
        if isinstance(conflicts, gitops.GitError):
            result["errors"].append({"tasks": [a, b], "message": str(conflicts) or "merge-tree failed"})
            continue
        local_a, local_b = dirty_by_id[a], dirty_by_id[b]
        paths_a, paths_b = files_by_id[a], files_by_id[b]
        if tips[a] == tips[b]:
            paths_a, paths_b = local_a, local_b
        pending = _pending_ancestors(local_a, paths_b) | _pending_ancestors(local_b, paths_a)
        common = (paths_a & paths_b) | pending
        record_overlap(result, a, b, common, local_a | local_b | pending, conflicts)

    try:
        if target_tip is not None:
            target_head = target_tip
        else:
            ref = base_ref(cfg, repo_root)
            target_head = gitops.rev_parse(ref or cfg.target, cwd=repo_root)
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


def batch_sync_preview(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    require_worktree: bool = False,
) -> list[dict[str, Any]]:
    """Read-only batched dry-run sync preview across ``sheets`` against ``cfg.target``.

    Uses one ``for-each-ref`` snapshot (with ``%(ahead-behind:...)`` when Git
    supports it) and one deduplicated ``git merge-tree --stdin`` batch for all
    behind branches, falling back gracefully on older Git versions.
    """
    if not sheets:
        return []

    prechecked: list[tuple[Sheet, dict[str, Any] | None]] = []
    need_git = False
    for sheet in sheets:
        branch = sheet.branch or ""
        if not branch:
            prechecked.append((sheet, {
                "id": sheet.id,
                "branch": "",
                "ahead": 0,
                "behind": 0,
                "state": "missing",
                "clean": False,
                "conflicts": [],
                "error": f"task {sheet.id} has no branch; run 'atb start {sheet.id}' first",
            }))
            continue
        if require_worktree:
            worktree = resolve_worktree(cfg, sheet, repo_root=repo_root)
            if not worktree.is_dir():
                prechecked.append((sheet, {
                    "id": sheet.id,
                    "branch": branch,
                    "ahead": 0,
                    "behind": 0,
                    "state": "missing",
                    "clean": False,
                    "conflicts": [],
                    "error": f"worktree {worktree} does not exist; run 'atb start {sheet.id}' first",
                }))
                continue
        need_git = True
        prechecked.append((sheet, None))

    branches: dict[str, dict] | None = None
    snapshot_error: str | None = None
    if need_git:
        try:
            branches = gitops.branch_snapshot(
                cfg.target,
                cwd=repo_root,
                ahead_behind=True,
                count_local_target=True,
            )
        except (gitops.GitError, ValueError):
            try:
                branches = gitops.branch_snapshot(cwd=repo_root)
            except (gitops.GitError, OSError, ValueError) as exc2:
                snapshot_error = str(exc2)
        except OSError as exc:
            snapshot_error = str(exc)

    target_tip = ""
    target_error = snapshot_error
    if branches is not None:
        target_names = gitops.local_branch_candidates(cfg.target, allow_full_ref=True)
        target_refs = _snapshot_branch_refs(target_names, branches, repo_root)
        target_ref = gitops.unique_branch_ref(target_names, target_refs)
        if target_ref:
            target_tip = target_ref[1]
        elif any(target_refs.values()):
            target_error = f"ambiguous target branch {cfg.target!r}"
        else:
            target_error = f"target branch {cfg.target!r} does not exist"

    items: list[dict[str, Any]] = []
    pending: list[tuple[int, tuple[str, str]]] = []
    probe_pairs: set[tuple[str, str]] = set()

    for sheet, ready_entry in prechecked:
        if ready_entry is not None:
            items.append(ready_entry)
            continue
        branch = sheet.branch or ""
        if branches is None or not target_tip:
            detail = target_error or f"target branch {cfg.target!r} does not exist"
            items.append({
                "id": sheet.id,
                "branch": branch,
                "ahead": 0,
                "behind": 0,
                "state": "missing",
                "clean": False,
                "conflicts": [],
                "error": f"cannot compare {branch!r} with {cfg.target!r}: {detail}",
            })
            continue
        branch_ref = resolve_snapshot_local_branch(branch, branches, repo_root, allow_full_ref=False)
        if not branch_ref:
            items.append({
                "id": sheet.id,
                "branch": branch,
                "ahead": 0,
                "behind": 0,
                "state": "missing",
                "clean": False,
                "conflicts": [],
                "error": f"cannot compare {branch!r} with {cfg.target!r}: branch {branch!r} does not exist",
            })
            continue
        canonical_branch, branch_tip = branch_ref
        entry = branches[canonical_branch]
        try:
            if (
                "ahead" in entry
                and "behind" in entry
                and entry.get("target_tip") == target_tip
            ):
                ahead, behind = int(entry["ahead"]), int(entry["behind"])
            else:
                ahead, behind = gitops.rev_list_count(target_tip, branch_tip, cwd=repo_root)
        except (gitops.GitError, OSError) as exc:
            items.append({
                "id": sheet.id,
                "branch": branch,
                "ahead": 0,
                "behind": 0,
                "state": "missing",
                "clean": False,
                "conflicts": [],
                "error": f"cannot compare {branch!r} with {cfg.target!r}: {exc}",
            })
            continue
        if behind == 0:
            items.append({
                "id": sheet.id,
                "branch": branch,
                "ahead": ahead,
                "behind": 0,
                "state": "up_to_date",
                "clean": True,
                "conflicts": [],
                "error": None,
            })
            continue
        pair = (branch_tip, target_tip)
        probe_pairs.add(pair)
        pending.append((len(items), pair))
        items.append({
            "id": sheet.id,
            "branch": branch,
            "ahead": ahead,
            "behind": behind,
            "state": "missing",
            "clean": False,
            "conflicts": [],
            "error": None,
        })

    if probe_pairs:
        ordered_pairs = sorted(probe_pairs)
        try:
            verdicts = gitops.merge_tree_pairs(ordered_pairs, repo_root)
        except (gitops.GitError, OSError) as exc:
            err = exc if isinstance(exc, gitops.GitError) else gitops.GitError(str(exc))
            verdicts = {pair: err for pair in ordered_pairs}
        for idx, pair in pending:
            verdict = verdicts.get(pair)
            if verdict is None or isinstance(verdict, gitops.GitError):
                detail = (str(verdict) or "merge-tree failed") if verdict is not None else "merge-tree failed"
                items[idx]["state"] = "missing"
                items[idx]["clean"] = False
                items[idx]["conflicts"] = []
                items[idx]["error"] = f"cannot predict the sync: {detail}"
            elif verdict:
                items[idx]["state"] = "conflict"
                items[idx]["clean"] = False
                items[idx]["conflicts"] = list(verdict)
                items[idx]["error"] = None
            else:
                items[idx]["state"] = "clean"
                items[idx]["clean"] = True
                items[idx]["conflicts"] = []
                items[idx]["error"] = None

    return items
