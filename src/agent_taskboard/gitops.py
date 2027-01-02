"""Thin wrapper around git using ``subprocess``.

Every call runs ``git ...`` with ``check=False`` and raises :class:`GitError`
(including the captured stderr) when the command exits non-zero.  The rest of
the codebase never shells out to git directly.
"""

from __future__ import annotations

import os
import re
import subprocess
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any, BinaryIO, Collection, Iterable, Iterator

from .errors import GitError

#: A full git object id: 40 hex (SHA-1) or 64 hex (SHA-256).
_HEX_OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_ASCII_DIGITS_RE = re.compile(r"[0-9]+")


_CHUNK = 65536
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


def _same_directory(a: Path, b: Path, *, require_existing: bool = False) -> bool:
    """Uncertain identity prevents removal but cannot prove review ownership."""
    try:
        return os.path.samefile(a, b)
    except FileNotFoundError:
        if require_existing:
            return False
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
        return not require_existing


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
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    # Universal newline conversion can silently alias two distinct Git paths
    # (CR versus LF). Preserve bytes until after reading a NUL-delimited list.
    binary = raw or "-z" in args
    env = git_env()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=subprocess.DEVNULL if stdin is None else None,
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


@contextmanager
def _git_stream(
    args: list[str], cwd: str | Path | None, *, interactive: bool = False, text: bool = False,
    error: str | None = None,
) -> Iterator[subprocess.Popen]:
    """Close both ends before waiting, even if the reader stops mid-record."""
    with subprocess.Popen(
        ["git", *args], cwd=str(cwd) if cwd is not None else None, env=git_env(),
        stdin=subprocess.PIPE if interactive else subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, encoding="utf-8" if text else None,
        errors="replace" if text else None,
    ) as proc:
        complete = False
        try:
            yield proc
            complete = True
        finally:
            if proc.stdin is not None:
                with suppress(OSError):
                    proc.stdin.close()
            with suppress(OSError):
                proc.stdout.close()
            if not complete:
                with suppress(OSError):
                    proc.kill()
            status = proc.wait()
    if status and error:
        raise GitError(error)


def log_lines(args: list[str], cwd: Path) -> Iterator[str]:
    """Stream Git history, discarding diagnostics and rejecting partial results."""
    with _git_stream(["log", *args], cwd, text=True, error="could not read Git history") as proc:
        for line in proc.stdout:
            yield line.rstrip("\n")


def log_fields(args: list[str], cwd: Path) -> Iterator[str]:
    """Stream NUL-terminated log fields without path quoting or newline translation."""
    with _git_stream(["log", "-z", *args], cwd, error="could not read Git history") as proc:
        for field in _nul_tokens(proc.stdout, error="truncated git log output"):
            yield field.decode("utf-8", errors="surrogateescape")


def local_branch_ref(branch: str, cwd: str | Path | None = None) -> str:
    """Prefer a local branch to a tag. Pinned OIDs need no extra Git call."""
    if branch.startswith("refs/") or branch in ("HEAD", "@") or _HEX_OID_RE.fullmatch(branch):
        return branch
    return f"refs/heads/{branch}" if branch_exists(branch, cwd) else branch


def _validate_rev(rev: str) -> str:
    if not isinstance(rev, str) or not rev or "\x00" in rev or rev.startswith("-"):
        raise GitError(f"invalid git revision: {rev!r}")
    return rev


def revision_range(base: str, head: str, cwd: str | Path | None = None) -> str:
    _validate_rev(base)
    _validate_rev(head)
    return f"{local_branch_ref(base, cwd)}...{local_branch_ref(head, cwd)}"


def rev_parse(rev: str, cwd: str | Path | None = None) -> str:
    """Return the full object name (SHA) of ``rev``."""
    proc = _run(["rev-parse", "--verify", "--end-of-options", local_branch_ref(rev, cwd)], cwd=cwd)
    return proc.stdout.strip()


def resolve_commit(ref: str, cwd: Path) -> str:
    """Resolve a user-selected revision to one immutable commit, never an option."""
    ref = local_branch_ref(ref, cwd)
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
    refs = (
        (target,)
        if target.startswith("refs/") or target in ("HEAD", "@") or _HEX_OID_RE.fullmatch(target)
        else (f"refs/heads/{target}", target)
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


def _valid_batch_spec(spec: str, *, allow_tab: bool = False) -> bool:
    return (
        isinstance(spec, str) and bool(spec) and not spec.startswith("-")
        and not any((ord(ch) < 0x20 and not (allow_tab and ch == "\t")) or ord(ch) == 0x7F for ch in spec)
    )


def local_branch_candidates(name: str, *, allow_full_ref: bool = False) -> tuple[str, ...]:
    """Task names are literal. Only a configured target can also be a full ref."""
    if not isinstance(name, str):
        return ()
    branch = name.removeprefix("refs/heads/") if allow_full_ref else name
    if not _valid_batch_spec(branch) or re.search(r"[\x80-\x9f]", branch):
        return ()
    return (branch, name) if branch != name else (name,)


def unique_branch_ref(
    names: Iterable[str], refs: dict[str, tuple[str, str] | None],
) -> tuple[str, str] | None:
    """Reject two distinct branches even if they point at the same commit."""
    matches = [refs[name] for name in names if refs.get(name) is not None]
    return matches[0] if len(matches) == 1 else None


def resolve_local_branch(
    target: str, cwd: str | Path | None = None, *, allow_full_ref: bool = True,
) -> str | None:
    """Verify a local branch without revision expansion or tag fallback."""
    names = local_branch_candidates(target, allow_full_ref=allow_full_ref)
    if not names:
        return None
    if len(names) > 1:
        ref = unique_branch_ref(names, local_branch_refs(names, cwd))
        return ref[1] if ref else None
    try:
        proc = _run(["show-ref", "--verify", "--hash", "--", f"refs/heads/{names[0]}"],
                    cwd=cwd, check=False)
    except (GitError, OSError, UnicodeError):
        return None
    oid = proc.stdout.removesuffix("\n")
    return oid if not proc.returncode and _HEX_OID_RE.fullmatch(oid) else None


def _object_chunks(stream: BinaryIO, remaining: int) -> Iterator[bytes]:
    while remaining:
        chunk = stream.read(min(remaining, _CHUNK))
        if not chunk:
            raise EOFError
        remaining -= len(chunk)
        yield chunk


def _frontmatter(chunks: Iterator[bytes], limit: int | None = None) -> bytes | None:
    """Retain only complete sheet fences. A chunk boundary is never EOF."""
    buf = bytearray()
    line_start = 0
    for chunk in chunks:
        start = 0
        while start < len(chunk):
            lf = chunk.find(b"\n", start)
            end = len(chunk) if lf < 0 else lf + 1
            # Even with a split BOM, the opening line fits in eight bytes.
            bound = limit if line_start else 8
            if bound is not None and len(buf) + end - start > bound:
                return None
            buf.extend(chunk[start:end])
            if lf < 0:
                break
            if not line_start:
                if buf.startswith(b"\xef\xbb\xbf"):
                    del buf[:3]
                if (limit is not None and len(buf) > limit) or buf not in (b"+++\n", b"+++\r\n"):
                    return None
            elif len(buf) - line_start <= 5 and buf[line_start:] in (b"+++\n", b"+++\r\n"):
                return bytes(buf)
            line_start = len(buf)
            start = end
    # Only exhausting the declared object size permits a non-LF closing line.
    if line_start and len(buf) - line_start <= 4 and buf[line_start:] in (b"+++", b"+++\r"):
        return bytes(buf)
    return None


def _read_batch_blob(
    stream: BinaryIO, spec: bytes, max_bytes: int | None, prefix_on_oversize: int, frontmatter: bool,
) -> bytes | None:
    header = stream.readline()
    if not header.endswith(b"\n"):
        raise EOFError
    header = header[:-1].removesuffix(b"\r")
    if header.startswith(spec) and header[len(spec):] in (b" missing", b" ambiguous", b" excluded"):
        return None
    fields = header.split(b" ", 3)
    if (len(fields) != 3 or not _HEX_OID_RE.fullmatch(fields[0].decode("ascii", "replace"))
            or fields[1] not in (b"blob", b"tree", b"commit", b"tag") or not fields[2].isdigit()):
        raise ValueError("invalid cat-file batch header")

    size = int(fields[2])
    chunks = _object_chunks(stream, size)
    payload = None
    if fields[1] == b"blob":
        if frontmatter:
            payload = _frontmatter(chunks, max_bytes)
        elif max_bytes is not None and size <= max_bytes:
            payload = b"".join(chunks)
        elif prefix_on_oversize > 0:
            keep = min(size, prefix_on_oversize)
            payload = b"".join(_object_chunks(stream, keep))
            chunks = _object_chunks(stream, size - keep)
    for _ in chunks:
        pass  # Drain skipped objects and any body left after a closing fence.
    if stream.read(1) != b"\n":
        raise EOFError
    return payload


def iter_cat_file_frontmatter(
    specs: Iterable[str], cwd: str | Path | None = None, *, max_header_bytes: int | None = None,
) -> Iterator[tuple[str, bytes | None]]:
    """Read complete task headers up to an optional cap, excluding BOM and body."""
    return iter_cat_file_batch(specs, cwd, max_bytes=max_header_bytes, frontmatter=True)


def iter_cat_file_batch(
    specs: Iterable[str], cwd: str | Path | None = None, *,
    max_bytes: int | None = 4 * 1024 * 1024, prefix_on_oversize: int = 0, frontmatter: bool = False,
) -> Iterator[tuple[str, bytes | None]]:
    """Query one spec at a time. Never reuse a stream after losing framing."""
    proc = None
    aborted = False
    if max_bytes is not None:
        max_bytes = max(0, max_bytes)
    with ExitStack() as stack:
        for spec in specs:
            if aborted or not _valid_batch_spec(spec, allow_tab=True):
                yield spec, None
                continue
            try:
                encoded = spec.encode("utf-8")
            except UnicodeEncodeError:
                yield spec, None
                continue
            try:
                if proc is None:
                    proc = stack.enter_context(_git_stream(["cat-file", "--batch"], cwd, interactive=True))
                proc.stdin.write(encoded + b"\n")
                proc.stdin.flush()
                payload = _read_batch_blob(
                    proc.stdout, encoded, max_bytes, prefix_on_oversize, frontmatter,
                )
            except (OSError, EOFError, ValueError):
                aborted = True
                if proc is not None:
                    with suppress(OSError):
                        proc.kill()
                    stack.close()
                payload = None
            yield spec, payload
            del payload


def cat_file_batch(
    specs: Iterable[str], cwd: str | Path | None = None, *, max_bytes: int = 4 * 1024 * 1024,
) -> dict[str, bytes | None]:
    """Read each distinct spec once, in first-seen order."""
    return dict(iter_cat_file_batch(dict.fromkeys(specs), cwd, max_bytes=max_bytes))


def local_branch_refs(
    names: Iterable[str], cwd: str | Path | None = None, *, worktrees: dict[str, Path | None] | None = None,
) -> dict[str, tuple[str, str] | None]:
    """Record a path or explicit None for each ref when Git supports worktreepath."""
    result: dict[str, tuple[str, str] | None] = dict.fromkeys(names)
    if not result:
        return result
    fields = "%(refname:lstrip=2)%09%(objectname)"
    if worktrees is not None:
        # Unlike refs, worktree paths can contain tabs and newlines.
        fields += "%09%(worktreepath)%00"
    try:
        proc = _run(["for-each-ref", "--format=" + fields, "refs/heads"], cwd=cwd, raw=True,
                    env_extra={"LC_ALL": "C"} if worktrees is not None else None)
    except GitError as exc:
        # A missing field is distinct from a supported field reporting no owner.
        if worktrees is not None and "unknown field name" in str(exc) and "worktreepath" in str(exc):
            return local_branch_refs(result, cwd=cwd)
        return result
    except OSError:
        return result
    branches = {}
    for line in proc.stdout.split(b"\0\n" if worktrees is not None else b"\n"):
        try:
            name, _, tail = line.decode("utf-8").partition("\t")
        except UnicodeDecodeError:
            continue
        oid, _, path = tail.partition("\t")
        if _HEX_OID_RE.fullmatch(oid):
            branches[name] = oid
            if worktrees is not None:
                worktrees[name] = Path(path) if path else None
    variants: dict[str, list[str]] = {}
    for name in branches:
        variants.setdefault(name.lower(), []).append(name)
    for name in result:
        if not local_branch_candidates(name):
            continue
        if name in branches:
            result[name] = name, branches[name]
        elif candidates := variants.get(name.lower()):
            # Only Git can decide if a case alias resolves (loose vs packed refs).
            try:
                ref = f"refs/heads/{name}"
                proc = _run(["show-ref", "--verify", "--", ref], cwd=cwd)
            except (GitError, OSError):
                continue
            oid, _, returned = proc.stdout.removesuffix("\n").partition(" ")
            if proc.returncode == 0 and returned == ref:
                matching = [canonical for canonical in candidates if branches[canonical] == oid]
                if len(matching) == 1:
                    result[name] = matching[0], oid
    return result


def local_branch_oids(
    names: Iterable[str], cwd: str | Path | None = None,
) -> dict[str, str | None]:
    return {name: ref[1] if ref else None for name, ref in local_branch_refs(names, cwd).items()}


def resolve_commits_batch(
    specs: Iterable[str], cwd: str | Path | None = None
) -> dict[str, str | None]:
    """Resolve multiple commit specs in one ``git cat-file --batch-check`` call."""
    ordered: list[str] = []
    result: dict[str, str | None] = {}
    for spec in dict.fromkeys(specs):
        if _valid_batch_spec(spec):
            ordered.append(spec)
        else:
            result[spec] = None
    if not ordered:
        return result
    payload = "".join(f"{spec}^{{commit}}\n" for spec in ordered)
    try:
        proc = _run(
            ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
            cwd=cwd,
            check=False,
            stdin=payload,
        )
    except (GitError, OSError):
        return result
    raw_out = proc.stdout[:-1] if proc.stdout.endswith("\n") else proc.stdout
    lines = raw_out.split("\n") if raw_out else []
    if proc.returncode != 0 or len(lines) != len(ordered):
        return result
    for spec, line in zip(ordered, lines):
        parts = line.split()
        if len(parts) == 2 and parts[1] == "commit" and _HEX_OID_RE.fullmatch(parts[0]):
            result[spec] = parts[0]
        else:
            result[spec] = None
    return result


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
    count_local_target: bool = False,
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
    # Standup reserves its last Git call for reftable ownership verification.
    # Exclude format syntax as well as invalid ref names before interpolation.
    inline = None
    if count_local_target and ahead_behind and target:
        from .config import _valid_git_ref_name

        name = target.removeprefix("refs/heads/")
        if (not name.startswith(("-", "refs/")) and not re.search(r"[%()\s\x80-\x9f]", name)
                and _valid_git_ref_name(f"refs/heads/{name}")):
            inline = name
    if inline:
        fields.append(f"%(ahead-behind:refs/heads/{inline})")
    elif ahead_behind and target:
        target_oid = resolve_target_commit(target, cwd)
        if target_oid is not None:
            fields.append(f"%(ahead-behind:{target_oid})")
    proc = _run(
        ["for-each-ref", "--format=" + "\t".join(fields), "refs/heads"],
        cwd=cwd,
        raw=True,
        env_extra={"LC_ALL": "C"} if (inline or target_oid) else None,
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
        if (target_oid or inline) and len(parts) >= 4:
            counts = parts[3].split()
            if len(counts) == 2:
                entry["target_tip"] = target_oid
                entry["ahead"] = int(counts[0])
                entry["behind"] = int(counts[1])
        snapshot[parts[0]] = entry
    if inline:
        # The reference may have changed while Git enumerated branches. Both
        # counts on its own row must be zero to certify the comparison OID.
        anchor = snapshot.get(inline, {})
        ambiguous = target != inline and target in snapshot
        if not ambiguous and anchor.get("ahead") == anchor.get("behind") == 0:
            for entry in snapshot.values():
                entry["target_tip"] = anchor["tip"]
        else:
            for entry in snapshot.values():
                for key in ("ahead", "behind", "target_tip"):
                    entry.pop(key, None)
    elif target_oid:
        name = target.removeprefix("refs/heads/")
        if name in snapshot and snapshot[name]["tip"] != target_oid:
            # The target moved between rev-parse and enumeration. The counts
            # cannot prove anything about a diff against the enumerated tip.
            for entry in snapshot.values():
                for key in ("ahead", "behind", "target_tip"):
                    entry.pop(key, None)
    return snapshot


def is_unsupported_ahead_behind(exc: GitError) -> bool:
    """Return True when ``for-each-ref`` rejected ``%(ahead-behind:...)`` as unsupported."""
    detail = str(exc).lower()
    if " failed: " in detail:
        detail = detail.split(" failed: ", 1)[1]
    return "unknown field name" in detail or "unsupported" in detail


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
    _validate_rev(branch)
    _validate_rev(base)
    raw_path = str(path)
    if not raw_path or "\x00" in raw_path:
        raise GitError(f"invalid worktree path: {raw_path!r}")
    _run(["worktree", "add", "-b", branch, "--", raw_path, base], cwd=cwd)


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
    counts = _run(["rev-list", "--left-right", "--count", revision_range(a, b, cwd)], cwd=cwd)
    behind, ahead = counts.stdout.split()
    return int(ahead), int(behind)


def merge_base(a: str, b: str, cwd: str | Path | None = None) -> str:
    """Return the merge base of revs ``a`` and ``b``."""
    _validate_rev(a)
    _validate_rev(b)
    proc = _run(["merge-base", local_branch_ref(a, cwd), local_branch_ref(b, cwd)], cwd=cwd)
    return proc.stdout.strip()


def is_ancestor(base: str, tip: str, cwd: Path) -> bool:
    """Compare two resolved commit IDs, distinguishing failure from divergence."""
    _validate_rev(base)
    _validate_rev(tip)
    if base == tip:
        return True
    proc = _run(["merge-base", "--is-ancestor", base, tip], cwd=cwd, check=False)
    if proc.returncode not in (0, 1):
        raise GitError("Cannot verify recorded base ancestry")
    return proc.returncode == 0


def unique_merge_base(a: str, b: str, cwd: Path) -> str | None:
    """Line numbers require one unambiguous common ancestor."""
    _validate_rev(a)
    _validate_rev(b)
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


def _unquote_git_path(raw: str) -> str:
    """Decode Git's quote.c escapes as bytes before interpreting UTF-8."""
    if not raw.startswith('"'):
        return raw
    if len(raw) < 2 or not raw.endswith('"'):
        raise ValueError("incomplete quoted Git path")
    escapes = {ord(key): bytes([value]) for key, value in zip(
        '"\\tnrbfva', b'"\\\t\n\r\b\f\v\a'
    )}

    def decode(match: re.Match[bytes]) -> bytes:
        token = match[1]
        if len(token) == 3:
            return bytes([int(token, 8)])
        if not token or token[0] not in escapes:
            raise ValueError("invalid Git path escape")
        return escapes[token[0]]

    return re.sub(rb"\\([0-3][0-7]{2}|.?)", decode, raw[1:-1].encode("utf-8")).decode("utf-8")


def first_changed_lines(cwd: Path, base: str, tip: str | None, names: list[str]) -> dict[str, int]:
    """One literal diff. Match complete headers, never Git's output order."""
    expected = {"b/" + n: n for n in names}
    data = line_diff(cwd, base, tip, names)
    lines = {}
    seen = set()
    name = None
    header = False
    for row in data.split(b"\n"):
        if row.startswith(b"diff --"):
            name = None
            header = row.startswith(b"diff --git ")
        elif header and row.startswith((b"index ", b"new file mode ", b"new mode ")):
            if row.endswith((b" 160000", b" 120000")):
                header = False  # Gitlinks and symlinks have no source lines.
        elif header and row.startswith(b"+++ "):
            header = False  # Hunk contents can also start with "+++ ".
            try:
                name = expected.get(_unquote_git_path(row[4:].removesuffix(b"\t").decode("utf-8")))
            except ValueError:
                continue
            if name in seen:
                lines.pop(name, None)
                name = None
            if name:
                seen.add(name)
        elif name and row.startswith(b"@@"):
            match = re.match(rb"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", row)
            if not match:
                name = None
            elif int(match[1]) > 0 and match[2] != b"0":
                lines[name] = int(match[1])
                name = None
    return lines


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
    _validate_rev(a)
    _validate_rev(b)
    proc = _run(
        ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
         local_branch_ref(a, cwd), local_branch_ref(b, cwd)],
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
    Retry malformed output and unsupported options individually. A failure
    to run the probe itself is an error for every pair in that batch.
    """
    results = {}
    if not all(_HEX_OID_RE.fullmatch(oid) for pair in pairs for oid in pair):
        raise GitError("merge batch requires full commit ids")
    batch_supported = True
    for start in range(0, len(pairs), 128):
        group = pairs[start:start + 128]
        if batch_supported and len(group) > 1:
            try:
                proc = _run(
                    ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", "--stdin"],
                    cwd=cwd, check=False, stdin="".join(f"{a} {b}\n" for a, b in group),
                )
            except (GitError, OSError) as exc:
                for pair in group:
                    results[pair] = GitError(str(exc))
                continue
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
            except (GitError, OSError) as exc:
                results[pair] = GitError(str(exc))
    return results


def _nul_tokens(stream: BinaryIO, *, error: str = "truncated git diff --numstat output") -> Iterator[bytes]:
    """Keep only the unfinished field between reads, including split UTF-8 sequences."""
    pending = bytearray()
    while chunk := stream.read(_CHUNK):
        parts = chunk.split(b"\0")
        if len(parts) == 1:
            pending.extend(chunk)
            continue
        pending.extend(parts[0])
        yield bytes(pending)
        yield from parts[1:-1]
        pending = bytearray(parts[-1])
    if pending:
        raise GitError(error)


def structured_diffstat(
    base: str, branch: str, cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Stream numstat records without translating CR or LF in filenames."""
    args = [
        "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
        "--numstat", "-z", "-M", revision_range(base, branch, cwd), "--",
    ]
    files = []
    added = removed = 0
    with _git_stream(args, cwd, error="git diff --numstat failed") as proc:
        tokens = (token.decode("utf-8", errors="replace") for token in _nul_tokens(proc.stdout))
        for token in tokens:
            fields = token.split("\t", 2)
            if len(fields) != 3:
                raise GitError("malformed git diff --numstat output")
            ins, dels, path = fields
            if path:
                item = {"path": path}
            else:
                old_path, new_path = next(tokens, None), next(tokens, None)
                if not old_path or not new_path:
                    raise GitError("malformed git diff --numstat output")
                item = {"path": new_path, "old_path": old_path}
            binary = ins == dels == "-"
            if not binary and not (_ASCII_DIGITS_RE.fullmatch(ins) and _ASCII_DIGITS_RE.fullmatch(dels)):
                raise GitError("malformed git diff --numstat output")
            try:
                insertions = None if binary else int(ins)
                deletions = None if binary else int(dels)
            except ValueError as exc:
                raise GitError("malformed git diff --numstat output") from exc
            item.update(insertions=insertions, deletions=deletions, binary=binary)
            files.append(item)
            added += insertions or 0
            removed += deletions or 0
    return {
        "files": files,
        "totals": {"files": len(files), "insertions": added, "deletions": removed},
    }


def diff_stat(base: str, head: str, cwd: str | Path | None = None) -> str:
    """Return the ``git diff --stat base...head`` output."""
    proc = _run(
        [
            "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
            "--stat", revision_range(base, head, cwd), "--",
        ],
        cwd=cwd,
    )
    return proc.stdout.rstrip("\n")


def current_branch(cwd: str | Path | None = None) -> str:
    """Return the current branch name, raising :class:`GitError` if detached."""
    proc = _run(["symbolic-ref", "-q", "HEAD"], cwd=cwd, check=False)
    if proc.returncode != 0:
        raise GitError("not on a branch (detached HEAD)")
    return proc.stdout.strip().removeprefix("refs/heads/")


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
    return coordinator_root(worktree_list(cwd=cwd))


def coordinator_root(entries: list[dict[str, str]]) -> Path | None:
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
    _validate_rev(branch)
    if not isinstance(message, str) or "\x00" in message:
        raise GitError("invalid git merge message")
    return _run(["merge", "--no-ff", branch, "-m", message], cwd=cwd, check=False)


def merge_abort(cwd: str | Path | None = None) -> None:
    """Abort an in-progress merge (best effort; ignores failures)."""
    _run(["merge", "--abort"], cwd=cwd, check=False)


def rebase(target: str, cwd: str | Path | None = None) -> subprocess.CompletedProcess:
    """Run ``git rebase <target>`` without raising."""
    _validate_rev(target)
    return _run(["rebase", local_branch_ref(target, cwd)], cwd=cwd, check=False)


def rebase_abort(cwd: str | Path | None = None) -> None:
    """Abort an in-progress rebase (best effort; ignores failures)."""
    _run(["rebase", "--abort"], cwd=cwd, check=False)


def merge_branch(
    target: str, cwd: str | Path | None = None
) -> subprocess.CompletedProcess:
    """Run ``git merge <target> --no-edit`` without raising."""
    _validate_rev(target)
    return _run(["merge", local_branch_ref(target, cwd), "--no-edit"], cwd=cwd, check=False)


def conflicted_files(cwd: str | Path | None = None) -> list[str]:
    """Return the unmerged paths of an in-progress rebase or merge."""
    proc = _run(
        [
            "-c", "core.quotePath=false",
            "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
            "--name-only", "--diff-filter=U", "-z",
        ],
        cwd=cwd,
        raw=True,
        check=False,
    )
    decoded = proc.stdout.decode("utf-8", errors="replace")
    return [path for path in decoded.split("\0") if path]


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
    raw_path = str(path)
    if not raw_path or "\x00" in raw_path:
        raise GitError(f"invalid worktree path: {raw_path!r}")
    _run(["worktree", "remove", "--", raw_path], cwd=cwd)


def branch_delete(name: str, cwd: str | Path | None = None) -> None:
    """Delete a fully-merged branch with ``-d`` (never the force flag)."""
    _validate_rev(name)
    _run(["branch", "-d", "--", name], cwd=cwd)


def upstream_ref(target: str, cwd: str | Path | None = None) -> str | None:
    """Resolve the full upstream ref even when a tag shadows its short name."""
    branch = target.removeprefix("refs/heads/")
    if not branch:
        return None
    proc = _run(
        ["rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", f"{branch}@{{upstream}}"],
        cwd=cwd,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def upstream_name(target: str, cwd: str | Path | None = None) -> str | None:
    """Short display name for the upstream."""
    ref = upstream_ref(target, cwd)
    return ref.removeprefix("refs/remotes/") if ref else None


def preferred_remote(cwd: str | Path | None = None) -> str | None:
    """Use origin if present, otherwise only an unambiguous single remote."""
    names = _run(["remote"], cwd=cwd, check=False).stdout.splitlines()
    if "origin" in names:
        return "origin"
    return names[0] if len(names) == 1 else None


def config_value(key: str, cwd: str | Path | None = None) -> str | None:
    """Read a single routing value. Only an absent key permits fallback."""
    if not isinstance(key, str) or not key or "\x00" in key or key.startswith("-"):
        raise GitError(f"invalid git config key: {key!r}")
    proc = _run(["config", "--get-all", "-z", "--", key], cwd=cwd, check=False, raw=True)
    if proc.returncode == 1 and not proc.stdout and not proc.stderr:
        return None
    if proc.returncode or not proc.stdout.endswith(b"\0"):
        raise GitError(f"cannot read git config {key}")
    if proc.stdout.count(b"\0") != 1:
        raise GitError(f"multiple values for {key}")
    try:
        value = proc.stdout[:-1].decode("utf-8")
    except UnicodeDecodeError:
        raise GitError(f"invalid encoding for {key}") from None
    if not value.strip() or value == ".":
        raise GitError(f"invalid push configuration for {key}")
    return value


def _validate_remote_name(remote: str, label: str, cwd: str | Path | None = None) -> str:
    if not remote or remote == "." or any(ch.isspace() or ch == "\x00" for ch in remote):
        raise GitError(f"invalid remote name for {label}")
    if _run(["check-ref-format", f"refs/remotes/{remote}/HEAD"], cwd=cwd, check=False).returncode:
        raise GitError(f"invalid remote name for {label}")
    return remote


def tracking_target(branch: str, cwd: str | Path | None = None) -> tuple[str, str] | None:
    """Read a complete tracking pair even before the first fetch."""
    remote = config_value(f"branch.{branch}.remote", cwd)
    merge = config_value(f"branch.{branch}.merge", cwd)
    if remote is None and merge is None:
        return None
    if remote is None or merge is None:
        raise GitError(f"incomplete upstream configuration for {branch!r}")
    _validate_remote_name(remote, f"branch.{branch}.remote", cwd)
    if not merge.startswith("refs/heads/") or merge == "refs/heads/HEAD" or _run(
        ["check-ref-format", merge], cwd=cwd, check=False
    ).returncode:
        raise GitError(f"invalid upstream branch for {branch!r}")
    return remote, merge.removeprefix("refs/heads/")


def remote_exists(name: str, cwd: str | Path | None = None) -> bool:
    """Return whether a git remote named ``name`` is configured."""
    proc = _run(["remote", "get-url", "--", name], cwd=cwd, check=False)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _single_push_url_bytes(remote: str, cwd: str | Path | None = None) -> bytes:
    """Read the sole effective push URL as exact raw bytes (no lossy text decoding)."""
    proc = _run(["remote", "get-url", "--push", "--all", "--", remote], cwd=cwd, check=False, raw=True)
    if proc.returncode:
        raise GitError(f"push remote {remote!r} does not exist")
    raw = proc.stdout
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    urls = raw.split(b"\n")
    if len(urls) != 1 or not urls[0].strip():
        raise GitError(f"remote {remote!r} must have exactly one push URL")
    url = urls[0]
    if b"\x00" in url or b"\r" in url:
        raise GitError(f"remote {remote!r} has invalid push URL")
    try:
        decoded = url.decode("utf-8")
    except UnicodeDecodeError:
        raise GitError(f"remote {remote!r} has invalid push URL encoding") from None
    # Git can synthesize the remote name itself for a fetch-only config.
    if decoded == remote:
        has_cfg = False
        for key in (f"remote.{remote}.pushurl", f"remote.{remote}.url"):
            cfg_proc = _run(["config", "--get-all", "-z", key], cwd=cwd, check=False, raw=True)
            if cfg_proc.returncode == 0 and cfg_proc.stdout:
                has_cfg = True
                break
        if not has_cfg:
            raise GitError(f"remote {remote!r} has no push URL")
    return url


def single_push_url(remote: str, cwd: str | Path | None = None) -> str:
    """Check every effective push URL without exposing credentials in errors."""
    return _single_push_url_bytes(remote, cwd).decode("utf-8")


def push_target(target: str, cwd: str | Path | None = None) -> tuple[str, str]:
    """Follow Git's push-remote precedence with an explicit destination branch."""
    branch = target.removeprefix("refs/heads/")
    tracking = tracking_target(branch, cwd)
    override = config_value(f"branch.{branch}.pushRemote", cwd)
    if override is not None:
        _validate_remote_name(override, f"branch.{branch}.pushRemote", cwd)
    default = config_value("remote.pushDefault", cwd)
    if default is not None:
        _validate_remote_name(default, "remote.pushDefault", cwd)
    remote = override or default or (tracking[0] if tracking else preferred_remote(cwd))
    if not remote:
        raise GitError(f"push remote for {branch!r} does not exist or is ambiguous")
    single_push_url(remote, cwd)
    return remote, tracking[1] if tracking else branch


def upstream_status(target: str, cwd: str | Path | None = None) -> dict:
    """Return ``{target, upstream, ahead, behind}`` using local refs only.

    ``upstream`` is ``None`` when the branch has no configured upstream or when
    its remote-tracking ref does not exist locally (we never fetch here).
    """
    ref = upstream_ref(target, cwd=cwd)
    if not ref or not ref.startswith("refs/remotes/"):
        return {"target": target, "upstream": None, "ahead": None, "behind": None}
    branch = target.removeprefix("refs/heads/")
    proc = _run(
        ["rev-list", "--count", "--left-right", f"refs/heads/{branch}...{ref}"],
        cwd=cwd,
    )
    parts = proc.stdout.split()
    ahead = int(parts[0]) if len(parts) == 2 else 0
    behind = int(parts[1]) if len(parts) == 2 else 0
    return {"target": target, "upstream": ref.removeprefix("refs/remotes/"), "ahead": ahead, "behind": behind}


def verified_merge_oid(
    target_head: str, task_head: str, cwd: str | Path | None = None
) -> str:
    """Require a new two-parent merge of precisely the two checked commits and expected tree."""
    fields = _run(
        ["--no-replace-objects", "rev-list", "-1", "--parents", "HEAD", "--"], cwd=cwd
    ).stdout.split()
    if fields[1:] != [target_head, task_head] or not _HEX_OID_RE.fullmatch(fields[0]):
        raise GitError("cannot verify merge parents; refusing to push")
    merge_oid = fields[0]
    tree_proc = _run(
        ["--no-replace-objects", "merge-tree", "--write-tree", "--no-messages", target_head, task_head],
        cwd=cwd,
        check=False,
    )
    if tree_proc.returncode != 0:
        raise GitError("cannot verify merge tree; refusing to push")
    lines = tree_proc.stdout.splitlines()
    expected_tree = lines[0].strip() if lines else ""
    if not _HEX_OID_RE.fullmatch(expected_tree):
        raise GitError("cannot verify merge tree; refusing to push")
    actual_tree = _run(
        ["--no-replace-objects", "rev-parse", "--verify", f"{merge_oid}^{{tree}}"],
        cwd=cwd,
    ).stdout.strip()
    if actual_tree != expected_tree:
        raise GitError("merge tree does not match checked commits; refusing to push")
    return merge_oid


def head_matches(branch: str, oid: str, cwd: str | Path | None = None) -> bool:
    """A detached or unreadable HEAD cannot confirm the coordinator's tip."""
    try:
        return current_branch(cwd) == branch and rev_parse("HEAD", cwd) == oid
    except GitError:
        return False


def _url_rewrite_snapshot(cwd: str | Path | None = None) -> bytes:
    """Snapshot all configured url.*.insteadOf / url.*.pushInsteadOf rules as raw bytes."""
    proc = _run(
        ["config", "--get-regexp", "-z", r"^url\..*\.(insteadOf|pushInsteadOf)$"],
        cwd=cwd,
        check=False,
        raw=True,
    )
    if proc.returncode == 1 and not proc.stdout and not proc.stderr:
        return b""
    if proc.returncode:
        raise GitError("cannot read git url rewrite configuration")
    return proc.stdout


def _instead_of_prefixes(snapshot: bytes) -> list[bytes]:
    prefixes: list[bytes] = []
    for entry in snapshot.split(b"\0"):
        if not entry or b"\n" not in entry:
            continue
        key, _, value = entry.partition(b"\n")
        if key.lower().endswith(b".insteadof"):
            # Empty insteadOf prefixes are accepted by Git and match every URL.
            prefixes.append(value)
    return prefixes


def _refspec_matches(pattern: str, ref: str) -> bool:
    if "*" not in pattern:
        return pattern == ref
    head, _, tail = pattern.partition("*")
    if "*" in tail:
        return False
    return ref.startswith(head) and ref.endswith(tail) and len(ref) >= len(head) + len(tail)


def _mapped_tracking_ref(
    remote: str, dest_branch: str, src_oid: str, cwd: str | Path | None = None,
) -> tuple[str, str] | None:
    """Resolve ``(tracking_ref, expected_old_oid)`` from ``remote.<remote>.fetch`` fail-closed."""
    if not dest_branch or dest_branch == "HEAD":
        return None
    proc = _run(["config", "--get-all", "-z", f"remote.{remote}.fetch"], cwd=cwd, check=False, raw=True)
    if proc.returncode != 0 or not proc.stdout:
        return None
    target_src = f"refs/heads/{dest_branch}"
    negatives: list[str] = []
    positives: list[tuple[str, str]] = []
    for raw_spec in proc.stdout.split(b"\0"):
        if not raw_spec:
            continue
        try:
            spec = raw_spec.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if spec.startswith("^"):
            negatives.append(spec[1:])
            continue
        clean = spec.lstrip("+")
        if ":" not in clean:
            continue
        src, _, dst = clean.partition(":")
        positives.append((src, dst))
    if any(_refspec_matches(neg, target_src) for neg in negatives):
        return None
    mapped: str | None = None
    for src, dst in positives:
        if src == target_src:
            mapped = dst
            break
        if src == "refs/heads/*" and dst.endswith("/*") and "*" not in dst[:-2]:
            mapped = dst[:-1] + dest_branch
            break
    if not mapped or not mapped.startswith("refs/remotes/"):
        return None
    if _run(["check-ref-format", mapped], cwd=cwd, check=False).returncode:
        return None
    # Fail closed: only proceed when symbolic-ref confirms exit 1 with empty stderr
    # (meaning mapped is definitively NOT a symbolic ref and inspection did not error).
    sym = _run(["symbolic-ref", "-q", mapped], cwd=cwd, check=False)
    if sym.returncode != 1 or sym.stderr.strip():
        return None
    cur = _run(["show-ref", "--verify", "--", mapped], cwd=cwd, check=False)
    if cur.returncode == 0:
        old_oid = (cur.stdout.split() or [""])[0]
        if not _HEX_OID_RE.fullmatch(old_oid):
            return None
        return mapped, old_oid
    exists = _run(["show-ref", "--exists", "--", mapped], cwd=cwd, check=False)
    if exists.returncode == 2:
        return mapped, "0" * len(src_oid)
    if exists.returncode == 129 and cur.returncode == 128 and "not a valid ref" in cur.stderr:
        return mapped, "0" * len(src_oid)
    return None


def _ephemeral_push_env(verified_url: str, ephemeral: str, nonce: str) -> dict[str, str]:
    """Bind ephemeral remote exclusively to ``verified_url`` via a random nonce."""
    base = git_env()
    try:
        count = max(0, int(base.get("GIT_CONFIG_COUNT", "0")))
    except ValueError:
        count = 0
    entries = (
        (f"url.{verified_url}.insteadOf", nonce),
        (f"url.{verified_url}.pushInsteadOf", nonce),
        (f"remote.{ephemeral}.url", nonce),
        (f"remote.{ephemeral}.pushurl", nonce),
    )
    extra: dict[str, str] = {"GIT_CONFIG_COUNT": str(count + len(entries))}
    for offset, (key, val) in enumerate(entries):
        extra[f"GIT_CONFIG_KEY_{count + offset}"] = key
        extra[f"GIT_CONFIG_VALUE_{count + offset}"] = val
    return extra


def push(
    remote: str,
    ref: str,
    cwd: str | Path | None = None,
    *,
    expected_url: bytes | str | None = None,
    expected_rewrites: bytes | None = None,
    verify_target: tuple[str, str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Revalidate routing, URL rewrites, and exact push URL, then push via a nonce-pinned remote."""
    if verify_target is not None:
        branch, expected_remote, expected_dest = verify_target
        if push_target(branch, cwd) != (expected_remote, expected_dest):
            raise GitError("push target configuration changed after preflight; refusing to push")
    rewrites = _url_rewrite_snapshot(cwd)
    if expected_rewrites is not None and rewrites != expected_rewrites:
        raise GitError("git url rewrite configuration changed after preflight; refusing to push")
    current_url = _single_push_url_bytes(remote, cwd)
    if expected_url is not None:
        expected_bytes = (
            expected_url if isinstance(expected_url, bytes) else expected_url.encode("utf-8")
        )
        if current_url != expected_bytes:
            raise GitError(f"push URL for remote {remote!r} changed after preflight; refusing to push")
    if any(current_url.startswith(prefix) for prefix in _instead_of_prefixes(rewrites)):
        raise GitError("push URL would be rewritten again by url.*.insteadOf; refusing to push")
    verified_url = current_url.decode("utf-8")
    # Pin verified_url behind a one-time random nonce so Git ignores every local/global
    # url.*.insteadOf, url.*.pushInsteadOf, mutable remote.* config, and remote-name collision.
    nonce = f"__atb_url_{os.urandom(12).hex()}://"
    ephemeral = f"__atb_push_{os.urandom(8).hex()}"
    env_extra = _ephemeral_push_env(verified_url, ephemeral, nonce)
    proc = _run(
        ["push", "--no-follow-tags", "--", ephemeral, ref],
        cwd=cwd,
        check=False,
        env_extra=env_extra,
    )
    if proc.returncode == 0 and ":refs/heads/" in ref:
        src_oid, _, dest_ref = ref.partition(":")
        dest_branch = dest_ref.removeprefix("refs/heads/")
        if _HEX_OID_RE.fullmatch(src_oid):
            resolved = _mapped_tracking_ref(remote, dest_branch, src_oid, cwd)
            if resolved:
                tracking_ref, old_oid = resolved
                _run(["update-ref", "--no-deref", tracking_ref, src_oid, old_oid], cwd=cwd, check=False)
    return proc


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
    base: str, head: str, cwd: str | Path | None = None, *, renamed: set[str] | None = None,
) -> list[str]:
    """Return paths changed between ``base...head`` (committed changes).

    Uses ``git diff --name-status -z -M`` so renames are detected and both the
    old and new paths are returned.
    """
    proc = _run(
        [
            "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
            "--name-status", "-z", "-M", revision_range(base, head, cwd), "--",
        ],
        cwd=cwd,
    )
    if proc.stdout and not proc.stdout.endswith("\0"):
        raise GitError("malformed git diff --name-status output")
    tokens = proc.stdout.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if status[:1] in ("R", "C"):  # rename/copy: two paths follow
            if i + 1 >= len(tokens):
                raise GitError("malformed git diff --name-status output")
            if renamed is not None:
                renamed.update(tokens[i:i + 2])
            paths.append(tokens[i])
            paths.append(tokens[i + 1])
            i += 2
        else:
            if i >= len(tokens):
                raise GitError("malformed git diff --name-status output")
            paths.append(tokens[i])
            i += 1
    return _dedup(paths)


def uncommitted_entries_and_branch(
    worktree: str | Path, *, strict_paths: bool = False,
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
    try:
        decoded = proc.stdout.decode("utf-8", errors="strict" if strict_paths else "replace")
    except UnicodeDecodeError:
        raise GitError("cannot compare non-UTF-8 Git paths safely") from None
    tokens = iter(decoded.split("\0"))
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
    if branch == "(detached)" and _HEX_OID_RE.fullmatch(oid):
        # Porcelain uses the same spelling for a legal literal branch name.
        try:
            with per_worktree():
                branch = current_branch(cwd=worktree)
        except (GitError, OSError) as exc:
            return entries, GitError(str(exc)), None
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
    if proc.stdout and not proc.stdout.endswith("\0"):
        raise GitError("malformed git status output")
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
    _validate_rev(ref)
    out = _run(["log", "-1", "--format=%ct", local_branch_ref(ref, cwd), "--"], cwd=cwd).stdout.strip()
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
