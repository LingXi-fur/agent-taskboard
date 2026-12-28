"""Thin wrapper around git using ``subprocess``.

Every call runs ``git ...`` with ``check=False`` and raises :class:`GitError`
(including the captured stderr) when the command exits non-zero.  The rest of
the codebase never shells out to git directly.
"""

from __future__ import annotations

import os
import re
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Collection, Iterable, Iterator

from .errors import GitError

#: A full git object id: 40 hex (SHA-1) or 64 hex (SHA-256).
_HEX_OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


_PER_WORKTREE = ContextVar("per_worktree", default=False)
_REPO_OVERRIDES = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_PREFIX", "GIT_IMPLICIT_WORK_TREE",
)


@contextmanager
def per_worktree() -> Iterator[None]:
    """Resolve each checkout from cwd, even when invoked from a Git hook."""
    token = _PER_WORKTREE.set(True)
    try:
        yield
    finally:
        _PER_WORKTREE.reset(token)


def _same_directory(a: Path, b: Path) -> bool:
    """Treat uncertain filesystem identity as a match for removal guards."""
    try:
        return os.path.samefile(a, b)
    except FileNotFoundError:
        try:
            # Only fall back to string comparison when target b is genuinely
            # absent. If invoking path a is missing or b still exists despite
            # samefile() failing, fail closed so removal never proceeds.
            if not a.exists() or b.exists():
                return True
            return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
        except (OSError, RuntimeError, ValueError):
            return True
    except (OSError, RuntimeError, ValueError):
        return True


def worktree_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Copy the caller's environment without redirects to another checkout."""
    result = (os.environ if env is None else env).copy()
    for key in _REPO_OVERRIDES:
        result.pop(key, None)
    return result


def git_env() -> dict[str, str]:
    """Environment for every git call atb makes.

    ``GIT_OPTIONAL_LOCKS=0`` stops read-only commands such as ``git status``
    from refreshing the index under ``index.lock``.  atb polls agents'
    worktrees (``status``, ``board``, ``watch``); without this an agent's own
    ``git commit`` can fail with "Unable to create index.lock".  Real writes
    (commit, merge, worktree add) still take their locks as usual.
    """
    env = worktree_env() if _PER_WORKTREE.get() else os.environ.copy()
    if _PER_WORKTREE.get():
        for key in ("GIT_DIFF_OPTS", "GIT_EXTERNAL_DIFF",
                    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
                    "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
            env.pop(key, None)
        env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run(
    args: list[str],
    cwd: str | Path | None = None,
    *,
    check: bool = True,
    stdin: str | None = None,
    raw: bool = False,
) -> subprocess.CompletedProcess:
    # Universal newline conversion can silently alias two distinct Git paths
    # (CR versus LF). Preserve bytes until after reading a NUL-delimited list.
    binary = raw or "-z" in args
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        env=git_env(),
        input=stdin.encode() if binary and stdin is not None else stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not binary,
        encoding=None if binary else "utf-8",
        errors=None if binary else "replace",
        check=False,
    )
    if binary:
        proc.stderr = proc.stderr.decode("utf-8", errors="replace")
    if binary and not raw:
        # Replacement characters could turn two different byte names into an
        # apparent match. An incomplete scan is preferable to a false handoff.
        try:
            proc.stdout = proc.stdout.decode("utf-8", errors="strict" if _PER_WORKTREE.get() else "replace")
        except UnicodeDecodeError:
            raise GitError("cannot compare non-UTF-8 Git paths safely") from None
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or "command failed"
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return proc


def rev_parse(rev: str, cwd: str | Path | None = None) -> str:
    """Return the full object name (SHA) of ``rev``."""
    proc = _run(["rev-parse", "--verify", rev], cwd=cwd)
    return proc.stdout.strip()


def resolve_commit(ref: str, cwd: Path) -> str:
    """Resolve a user-selected revision to one immutable commit, never an option."""
    proc = _run(["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
                cwd=cwd, check=False)
    oid = proc.stdout.strip()
    if proc.returncode or not _HEX_OID_RE.fullmatch(oid):
        raise GitError("cannot resolve scan target to a commit. Check --target and local refs.")
    return oid


def resolve_target_commit(target: str, cwd: str | Path | None = None) -> str | None:
    """Pin a target to a commit, preferring a local branch over a same-named tag."""
    if not isinstance(target, str) or not target or "\x00" in target or target.startswith("-"):
        return None
    refs = (target,) if target.startswith("refs/") or target in ("HEAD", "@") else (
        f"refs/heads/{target}", target,
    )
    for ref in refs:
        try:
            proc = _run(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                        cwd=cwd, check=False)
        except (GitError, OSError):
            return None
        if proc.returncode == 0:
            oid = proc.stdout.removesuffix("\n")
            return oid if _HEX_OID_RE.fullmatch(oid) else None
    return None


def has_commits(cwd: str | Path | None = None) -> bool:
    """Return whether the repository has at least one commit (a valid HEAD)."""
    proc = _run(["rev-parse", "--verify", "-q", "HEAD"], cwd=cwd, check=False)
    return proc.returncode == 0


def branch_exists(name: str, cwd: str | Path | None = None) -> bool:
    """Return whether local branch ``name`` exists."""
    proc = _run(
        ["show-ref", "--verify", "--quiet", f"refs/heads/{name}"],
        cwd=cwd,
        check=False,
    )
    return proc.returncode == 0


def branch_in_snapshot(
    name: str, snapshot: Collection[str], cwd: str | Path, *, _lower: set[str] | None = None,
) -> tuple[bool, bool]:
    """Return (exists, matched by Git after a case-only snapshot miss)."""
    if name in snapshot:
        return True, False
    lower = _lower if _lower is not None else {branch.lower() for branch in snapshot}
    if name.lower() not in lower:
        return False, False
    # Loose and packed refs can behave differently even on the same filesystem.
    exists = branch_exists(name, cwd=cwd)
    return exists, exists


def branch_snapshot(
    target: str | None = None,
    cwd: str | Path | None = None,
    *,
    ahead_behind: bool = False,
) -> dict[str, dict]:
    """Return one entry per local branch from a single ``git for-each-ref``.

    Each entry has ``tip`` (full SHA) and ``committer_time`` (Unix seconds of
    the tip commit).  With ``ahead_behind`` it also carries ``ahead``/``behind``
    relative to ``target``; that uses ``%(ahead-behind:<rev>)`` which requires
    git >= 2.41 (callers fall back to ``rev-list`` on older git).
    """
    # Strip only refs/heads/. :short can add "heads/" for a same-named tag.
    fields = ["%(refname:lstrip=2)", "%(objectname)", "%(committerdate:unix)"]
    target_oid = None
    if ahead_behind and target:
        target_oid = resolve_target_commit(target, cwd)
        if target_oid is not None:
            fields.append(f"%(ahead-behind:{target_oid})")
    proc = _run(
        ["for-each-ref", "--format=" + "\t".join(fields), "refs/heads"],
        cwd=cwd, raw=True,
    )
    try:
        output = proc.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise GitError("non-UTF-8 branch name in refs/heads") from None
    snapshot: dict[str, dict] = {}
    # Git forbids tabs and LF in ref names, but allows Unicode line separators.
    for line in output.split("\n"):
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        entry: dict = {"tip": parts[1], "committer_time": float(parts[2] or 0)}
        if target_oid and len(parts) >= 4:
            counts = parts[3].split()
            if len(counts) == 2:
                entry["target_tip"] = target_oid
                entry["ahead"] = int(counts[0])
                entry["behind"] = int(counts[1])
        snapshot[parts[0]] = entry
    if target_oid:
        name = target.removeprefix("refs/heads/")
        if name in snapshot and snapshot[name]["tip"] != target_oid:
            # The target moved between rev-parse and enumeration. The counts
            # cannot prove anything about a diff against the enumerated tip.
            for entry in snapshot.values():
                for key in ("ahead", "behind", "target_tip"):
                    entry.pop(key, None)
    return snapshot


def local_branch_names(cwd: str | Path | None = None) -> set[str] | None:
    """An empty snapshot is authoritative. None requests individual probes."""
    try:
        return set(branch_snapshot(cwd=cwd))
    except (GitError, OSError, ValueError):
        return None


def merged_branches(target: str, cwd: str | Path | None = None) -> set[str] | None:
    """Return local branches reachable from target, or None if Git cannot tell."""
    oid = resolve_target_commit(target, cwd)
    if oid is None:
        return None
    try:
        proc = _run(
            ["for-each-ref", f"--merged={oid}", "--format=%(refname:lstrip=2)", "refs/heads"],
            cwd=cwd, raw=True,
        )
        return {line.decode("utf-8") for line in proc.stdout.split(b"\n") if line}
    except (GitError, OSError, UnicodeDecodeError):
        return None


def worktree_add(
    path: str | Path, branch: str, base: str, cwd: str | Path | None = None
) -> None:
    """Create a new worktree at ``path`` on new branch ``branch`` from ``base``."""
    _run(["worktree", "add", "-b", branch, str(path), base], cwd=cwd)


def worktree_list(cwd: str | Path | None = None) -> list[dict[str, str]]:
    """Return the registered worktrees as parsed ``--porcelain`` dicts.

    Each dict has ``path`` and ``head`` keys, plus ``branch`` when the worktree
    is on a branch (short name, without ``refs/heads/``).
    """
    proc = _run(["worktree", "list", "--porcelain", "-z"], cwd=cwd)
    result: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in proc.stdout.split("\0"):
        if line == "":
            if current:
                result.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current["path"] = value
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            branch = value
            if branch.startswith("refs/heads/"):
                branch = branch[len("refs/heads/"):]
            current["branch"] = branch
        elif key == "bare":
            current["bare"] = "true"
        elif key == "detached":
            current["detached"] = "true"
        elif key == "locked":
            current["locked"] = "true"
        elif key == "prunable":
            current["prunable"] = "true"
    if current:
        result.append(current)
    return result


def rev_list_count(
    a: str, b: str, cwd: str | Path | None = None
) -> tuple[int, int]:
    """Return ``(ahead, behind)`` commit counts of ``b`` relative to ``a``.

    ``ahead`` is the number of commits reachable from ``b`` but not ``a``;
    ``behind`` is the number reachable from ``a`` but not ``b``.
    """
    counts = _run(["rev-list", "--left-right", "--count", f"{a}...{b}"], cwd=cwd)
    behind, ahead = counts.stdout.split()
    return int(ahead), int(behind)


def merge_base(a: str, b: str, cwd: str | Path | None = None) -> str:
    """Return the merge base of revs ``a`` and ``b``."""
    proc = _run(["merge-base", a, b], cwd=cwd)
    return proc.stdout.strip()


def unique_merge_base(a: str, b: str, cwd: Path) -> str | None:
    """Line numbers require one unambiguous common ancestor."""
    if a == b:
        return a
    oid = _run(["merge-base", "--all", a, b], cwd=cwd).stdout.strip()
    return oid if _HEX_OID_RE.fullmatch(oid) else None


def _inspect_bytes(cwd: Path, args: list[str]) -> bytes:
    """Only used for bounded, literal line probes. Never put patches in errors."""
    env = git_env()
    env["LC_ALL"] = "C"
    try:
        return subprocess.run(
            ["git", "--literal-pathspecs", *args], cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError("line inspection unavailable") from exc


def blob_sizes(cwd: Path, oid: str, names: list[str]) -> dict[bytes, int]:
    """Only regular files, with raw names for exact matching."""
    data = _inspect_bytes(cwd, ["ls-tree", "-l", "-z", oid, "--", *names])
    sizes = {}
    for item in data.split(b"\0"):
        header, _, name = item.partition(b"\t")
        meta = header.split()
        if (len(meta) == 4 and meta[0] in (b"100644", b"100755")
                and meta[1] == b"blob" and meta[3].isdigit()):
            sizes[name] = int(meta[3])
    return sizes


def line_diff(cwd: Path, base: str, tip: str | None, names: list[str]) -> bytes:
    """Zero-context Git hunks from a common base to a commit or working tree."""
    return _inspect_bytes(cwd, [
        "-c", "core.quotePath=false", "diff", "--no-ext-diff", "--no-textconv",
        "--no-color", "--no-renames", "--full-index", "--src-prefix=a/", "--dst-prefix=b/",
        "--no-relative", "--unified=0", "--inter-hunk-context=0", "--no-indent-heuristic",
        "--diff-algorithm=histogram", base, *([tip] if tip else []), "--", *names,
    ])


def merge_tree_conflicts(
    a: str, b: str, cwd: str | Path | None = None
) -> list[str]:
    """Return the paths that actually conflict when merging ``a`` into ``b``.

    Uses ``git merge-tree --write-tree --name-only --no-messages a b`` which
    performs a real merge *without touching any worktree*.  ``--no-messages``
    keeps the informational "Auto-merging"/"CONFLICT" lines out of stdout, so
    only the tree OID and the conflicted paths remain.  A clean merge returns
    ``[]``; a conflict returns the conflicted paths.  If the command fails
    without producing a tree OID (e.g. an invalid ref), it raises
    :class:`GitError` carrying git's stderr.
    """
    proc = _run(
        ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", a, b],
        cwd=cwd,
        check=False,
    )
    if proc.returncode == 0:
        return []
    # -z preserves whitespace, non-ASCII and newlines in conflict paths.
    # Git may report a directory conflict with no individual file names.
    # Never turn an unsuccessful merge into a clean verdict.
    lines = [line for line in proc.stdout.split("\0") if line]
    if proc.returncode != 1 or len(lines) < 2 or not _HEX_OID_RE.fullmatch(lines[0]):
        detail = proc.stderr.strip() or "merge-tree failed or reported a conflict without file names"
        raise GitError(f"git merge-tree {a} {b} failed: {detail}")
    return lines[1:]


def merge_tree_pairs(
    pairs: list[tuple[str, str]], cwd: Path,
) -> dict[tuple[str, str], list[str] | GitError]:
    """Batch pinned commit pairs. Older Git versions fall back to single probes.

    With --stdin, *each record* starts with 1 for success or 0 for conflict.
    A malformed record, missing path list or failed process needs a retry
    individually, never a guess from the batch exit code.
    """
    results = {}
    if not all(_HEX_OID_RE.fullmatch(oid) for pair in pairs for oid in pair):
        raise GitError("merge batch requires full commit ids")
    batch_supported = True
    for start in range(0, len(pairs), 128):
        group = pairs[start:start + 128]
        if batch_supported and len(group) > 1:
            proc = _run(
                ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", "--stdin"],
                cwd=cwd, check=False, stdin="".join(f"{a} {b}\n" for a, b in group),
            )
            records = proc.stdout.split("\0\0")
            if not proc.returncode and len(records) == len(group) + 1 and not records[-1]:
                for pair, record in zip(group, records):
                    fields = record.split("\0")
                    if len(fields) < 2 or not _HEX_OID_RE.fullmatch(fields[1]):
                        break
                    if fields[0] == "1" and len(fields) == 2:
                        results[pair] = []
                    elif fields[0] == "0" and len(fields) > 2:
                        results[pair] = fields[2:]
                    else:
                        break
                else:
                    continue
            batch_supported = False
        for pair in group:
            try:
                results[pair] = merge_tree_conflicts(*pair, cwd=cwd)
            except GitError as exc:
                results[pair] = exc
    return results


def diff_stat(base: str, head: str, cwd: str | Path | None = None) -> str:
    """Return the ``git diff --stat base...head`` output."""
    proc = _run(["diff", "--stat", f"{base}...{head}"], cwd=cwd)
    return proc.stdout.rstrip("\n")


def current_branch(cwd: str | Path | None = None) -> str:
    """Return the current branch name, raising :class:`GitError` if detached."""
    proc = _run(["symbolic-ref", "--short", "-q", "HEAD"], cwd=cwd, check=False)
    if proc.returncode != 0:
        raise GitError("not on a branch (detached HEAD)")
    return proc.stdout.strip()


def require_sync_branch(worktree: Path, expected: str) -> None:
    """Refuse to modify another branch or abort a user's existing operation."""
    if not (worktree / ".git").exists():
        raise GitError(f"no Git worktree at {worktree}")
    git_dir = Path(_run(["rev-parse", "--absolute-git-dir"], cwd=worktree).stdout.strip())
    for marker, operation in (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"),
                              ("rebase-apply", "rebase")):
        if (git_dir / marker).exists():
            raise GitError(f"cannot sync {worktree}: {operation} already in progress")
    actual = _run(["branch", "--show-current"], cwd=worktree).stdout.strip()
    if actual != expected:
        raise GitError(
            f"cannot sync {worktree}: expected branch {expected!r}, "
            f"found {actual or 'detached HEAD'!r}"
        )


def main_worktree_root(cwd: str | Path | None = None) -> Path | None:
    """The first porcelain record is the coordinator, or bare Git storage."""
    entries = worktree_list(cwd=cwd)
    if not entries or not entries[0].get("path"):
        raise GitError("cannot locate the main worktree")
    if entries[0].get("bare"):
        return None
    return Path(entries[0]["path"]).resolve()


def is_main_worktree(cwd: str | Path | None = None) -> bool:
    """Return whether ``cwd`` is the main worktree (not a linked one)."""
    entries = worktree_list(cwd=cwd)
    if not entries or entries[0].get("bare"):
        return False
    main_path = Path(entries[0]["path"]).resolve()
    top = Path(_run(["rev-parse", "--show-toplevel"], cwd=cwd).stdout.strip()).resolve()
    return main_path == top


def merge_no_ff(
    branch: str, message: str, cwd: str | Path | None = None
) -> subprocess.CompletedProcess:
    """Run ``git merge --no-ff <branch> -m <message>`` without raising."""
    return _run(["merge", "--no-ff", branch, "-m", message], cwd=cwd, check=False)


def merge_abort(cwd: str | Path | None = None) -> None:
    """Abort an in-progress merge (best effort; ignores failures)."""
    _run(["merge", "--abort"], cwd=cwd, check=False)


def rebase(target: str, cwd: str | Path | None = None) -> subprocess.CompletedProcess:
    """Run ``git rebase <target>`` without raising."""
    return _run(["rebase", target], cwd=cwd, check=False)


def rebase_abort(cwd: str | Path | None = None) -> None:
    """Abort an in-progress rebase (best effort; ignores failures)."""
    _run(["rebase", "--abort"], cwd=cwd, check=False)


def merge_branch(
    target: str, cwd: str | Path | None = None
) -> subprocess.CompletedProcess:
    """Run ``git merge <target> --no-edit`` without raising."""
    return _run(["merge", target, "--no-edit"], cwd=cwd, check=False)


def conflicted_files(cwd: str | Path | None = None) -> list[str]:
    """Return the unmerged paths of an in-progress rebase or merge."""
    proc = _run(
        ["diff", "--name-only", "--diff-filter=U"], cwd=cwd, check=False
    )
    return [line for line in proc.stdout.splitlines() if line.strip()]


def remote_tracking_name(
    branch: str, cwd: str | Path | None = None
) -> str | None:
    """Return the remote-tracking ref (``origin/<branch>``) if one exists."""
    proc = _run(
        ["for-each-ref", "refs/remotes", "--format=%(refname:short)"],
        cwd=cwd,
        check=False,
    )
    for name in proc.stdout.split():
        if name.endswith("/" + branch):
            return name
    return None


def worktree_remove(path: str | Path, cwd: str | Path | None = None) -> None:
    """Remove a worktree; refuses (``GitError``) when it has local changes."""
    _run(["worktree", "remove", str(path)], cwd=cwd)


def branch_delete(name: str, cwd: str | Path | None = None) -> None:
    """Delete a fully-merged branch with ``-d`` (never the force flag)."""
    _run(["branch", "-d", name], cwd=cwd)


def upstream_name(target: str, cwd: str | Path | None = None) -> str | None:
    """Return ``target``'s configured upstream (e.g. ``origin/main``) or None."""
    proc = _run(
        ["rev-parse", "--abbrev-ref", f"{target}@{{upstream}}"],
        cwd=cwd,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def remote_exists(name: str, cwd: str | Path | None = None) -> bool:
    """Return whether a git remote named ``name`` is configured."""
    proc = _run(["config", "--get", f"remote.{name}.url"], cwd=cwd, check=False)
    return proc.returncode == 0


def upstream_status(target: str, cwd: str | Path | None = None) -> dict:
    """Return ``{target, upstream, ahead, behind}`` using local refs only.

    ``upstream`` is ``None`` when the branch has no configured upstream or when
    its remote-tracking ref does not exist locally (we never fetch here).
    """
    name = upstream_name(target, cwd=cwd)
    if name is None:
        return {"target": target, "upstream": None, "ahead": None, "behind": None}
    tracking = _run(
        ["rev-parse", "--verify", "--quiet", f"refs/remotes/{name}"],
        cwd=cwd,
        check=False,
    )
    if tracking.returncode != 0:
        return {"target": target, "upstream": None, "ahead": None, "behind": None}
    proc = _run(
        ["rev-list", "--count", "--left-right", f"{target}...{name}"],
        cwd=cwd,
    )
    parts = proc.stdout.split()
    ahead = int(parts[0]) if len(parts) == 2 else 0
    behind = int(parts[1]) if len(parts) == 2 else 0
    return {"target": target, "upstream": name, "ahead": ahead, "behind": behind}


def push(
    remote: str, ref: str, cwd: str | Path | None = None
) -> subprocess.CompletedProcess:
    """Push ``ref`` to ``remote`` without raising (never forces)."""
    return _run(["push", remote, ref], cwd=cwd, check=False)


def _dedup(paths: Iterable[str]) -> list[str]:
    """Deduplicate ``paths`` while preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            result.append(path)
    return result


def changed_files(
    base: str, head: str, cwd: str | Path | None = None
) -> list[str]:
    """Return paths changed between ``base...head`` (committed changes).

    Uses ``git diff --name-status -z -M`` so renames are detected and both the
    old and new paths are returned.
    """
    proc = _run(["diff", "--name-status", "-z", "-M", f"{base}...{head}"], cwd=cwd)
    tokens = proc.stdout.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if status[:1] in ("R", "C"):  # rename/copy: two paths follow
            paths.append(tokens[i])
            paths.append(tokens[i + 1])
            i += 2
        else:
            paths.append(tokens[i])
            i += 1
    return _dedup(paths)


def uncommitted_entries_and_branch(
    worktree: str | Path,
) -> tuple[list[tuple[str, list[str]]], str | GitError, str | None]:
    """Read the live branch, HEAD and path entries in one porcelain v2 call."""
    if not (Path(worktree) / ".git").exists():
        # Prevent Git from walking up into an unrelated parent checkout.
        return [], GitError(f"no Git worktree at {worktree}"), None
    with per_worktree():
        proc = _run(
            ["--no-optional-locks", "status", "--porcelain=v2", "--branch",
             "--no-ahead-behind", "-z", "--untracked-files=all"],
            cwd=worktree, raw=True,
        )
    branch = oid = ""
    entries = []
    # Keep dirty entries even for non-UTF-8 POSIX names. Other per-worktree
    # commands still require strict decoding for exact path comparisons.
    tokens = iter(proc.stdout.decode("utf-8", errors="replace").split("\0"))
    for row in tokens:
        if row.startswith("# branch.head "):
            branch = row.removeprefix("# branch.head ")
        elif row.startswith("# branch.oid "):
            oid = row.removeprefix("# branch.oid ")
        elif row.startswith("? "):
            entries.append(("??", [row[2:]]))
        elif row.startswith(("1 ", "2 ", "u ")):
            # The last field is the literal pathname, possibly containing spaces.
            fields = row.split(" ", {"1": 8, "2": 9, "u": 10}[row[0]])
            paths = [fields[-1]]
            if row[0] == "2":
                original = next(tokens, "")
                if not original:
                    raise GitError("incomplete rename in git status")
                paths.append(original)
            entries.append((fields[1].replace(".", " "), paths))
    if branch == "(detached)":
        return entries, GitError("not on a branch (detached HEAD)"), None
    if oid == "(initial)":
        return entries, GitError("not on a branch (unborn HEAD)"), None
    if not branch or not _HEX_OID_RE.fullmatch(oid):
        return entries, GitError("cannot determine worktree HEAD"), None
    return entries, branch, oid


def uncommitted_entries(
    worktree: str | Path, cwd: str | Path | None = None
) -> list[tuple[str, list[str]]]:
    """Return ``(status, paths)`` for each uncommitted entry.

    A staged rename is one entry with two paths (old, new), matching what
    ``git status --porcelain`` counts as a single line.
    """
    proc = _run(
        ["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=worktree,
    )
    tokens = proc.stdout.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    entries: list[tuple[str, list[str]]] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 3:
            continue
        xy = entry[:2]
        paths = [entry[3:]]  # skip the two status chars and the separating space
        if ("R" in xy or "C" in xy) and i < len(tokens):
            paths.append(tokens[i])  # original path
            i += 1
        entries.append((xy, paths))
    return entries


def uncommitted_files(
    worktree: str | Path, cwd: str | Path | None = None
) -> list[str]:
    """Return uncommitted paths (including untracked files) in ``worktree``.

    Uses ``git status --porcelain=v1 -z --untracked-files=all`` and handles the
    two-path form used for staged renames/copies.
    """
    paths: list[str] = []
    for _status, entry_paths in uncommitted_entries(worktree, cwd):
        paths.extend(entry_paths)
    return _dedup(paths)


def commit_time(ref: str, cwd: str | Path | None = None) -> float:
    """Return the committer timestamp (Unix seconds) of ``ref``'s tip commit."""
    out = _run(["log", "-1", "--format=%ct", ref], cwd=cwd).stdout.strip()
    return float(out) if out else 0.0


def latest_mtime(
    root: str | Path, paths: Iterable[str]
) -> float | None:
    """Return the newest ``st_mtime`` among existing ``paths`` under ``root``."""
    latest: float | None = None
    for rel in paths:
        try:
            mtime = (Path(root) / rel).stat().st_mtime
        except OSError:
            continue
        if latest is None or mtime > latest:
            latest = mtime
    return latest
