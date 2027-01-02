"""Worktree-aware git hooks for scope enforcement and push protection (``atb hooks``).

Installs lightweight POSIX ``/bin/sh`` shims into the repository's git hooks
directory (respecting ``core.hooksPath``, otherwise ``<common-dir>/hooks`` so
the same hooks apply automatically across every linked worktree):

- ``pre-commit``: blocks staged files that violate an active task's ``allow`` /
  ``deny`` scope when committing inside a linked task worktree.  Commits on the
  main worktree are an instant no-op so human workflow is never slowed down.
- ``pre-push``: blocks direct ``git push`` from linked active task worktrees so
  agents hand off through the coordinator flow (``atb review`` / ``atb done
  --merge``), while allowing pushes from the main worktree or explicit
  ``ATB_ALLOW_TASK_PUSH=1`` overrides.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Iterable

from . import config, gitops, scope, sheet, storage
from .errors import AtbError, GitError, SheetError

#: Hook names managed by ``atb hooks``.
MANAGED_HOOKS: tuple[str, ...] = ("pre-commit", "pre-push")

#: Sentinel lines enclosing the atb-managed section inside a hook script.
MARKER_START = "# >>> atb-hook:start"
MARKER_END = "# <<< atb-hook:end"

#: Task statuses whose linked worktrees are actively guarded by hooks.
ACTIVE_STATUSES: tuple[str, ...] = ("doing", "rework", "review")

_BLOCK_RE = re.compile(
    r"(?m)^"
    + re.escape(MARKER_START)
    + r"\n(?:.*?\n)?"
    + re.escape(MARKER_END)
    + r"(?:\n|$)",
    flags=re.DOTALL,
)


# --------------------------------------------------------------------------- #
# Internal helpers
# --------------------------------------------------------------------------- #

_GIT_PATH_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE",
)


def _run_git(
    args: list[str],
    cwd: str | Path | None = None,
    *,
    check: bool = True,
    preserve_index: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``git`` with :func:`gitops.git_env` (``GIT_OPTIONAL_LOCKS=0``)."""
    env = gitops.git_env()
    for key in (
        "GIT_DIFF_OPTS",
        "GIT_EXTERNAL_DIFF",
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
    ):
        env.pop(key, None)
    if cwd is not None:
        # Absolutize any inherited relative Git path vars against caller cwd
        # before spawning git with a different working directory.
        for key in _GIT_PATH_ENV_VARS:
            raw_val = env.get(key)
            if raw_val and not os.path.isabs(raw_val):
                env[key] = os.path.abspath(raw_val)
    if preserve_index:
        if index_file := os.environ.get("GIT_INDEX_FILE"):
            env["GIT_INDEX_FILE"] = os.path.abspath(index_file)
    else:
        env.pop("GIT_INDEX_FILE", None)
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found on PATH") from exc
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or "command failed"
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return proc


def _validate_hooks(hooks: Iterable[str]) -> list[str]:
    """Validate and deduplicate requested hook names."""
    selected: list[str] = []
    seen: set[str] = set()
    for name in hooks:
        if name not in MANAGED_HOOKS:
            raise AtbError(
                f"unsupported hook {name!r}; expected one of {', '.join(MANAGED_HOOKS)}"
            )
        if name not in seen:
            seen.add(name)
            selected.append(name)
    return selected


def _render_managed_block(hook: str) -> str:
    """Render the POSIX ``/bin/sh`` managed block for ``hook`` (LF endings)."""
    if hook == "pre-push":
        comment = (
            "# Managed by agent-taskboard (atb hooks). "
            "Bypass with ATB_SKIP_HOOKS=1 or ATB_ALLOW_TASK_PUSH=1."
        )
        guard = (
            'if [ "${ATB_SKIP_HOOKS:-0}" != "1" ] '
            '&& [ "${ATB_ALLOW_TASK_PUSH:-0}" != "1" ]; then'
        )
    else:
        comment = (
            "# Managed by agent-taskboard (atb hooks). "
            "Bypass with ATB_SKIP_HOOKS=1."
        )
        guard = 'if [ "${ATB_SKIP_HOOKS:-0}" != "1" ]; then'

    lines = [
        MARKER_START,
        comment,
        "_atb_prev_status=$?",
        'if [ "$_atb_prev_status" -ne 0 ]; then',
        '  exit "$_atb_prev_status"',
        "fi",
        guard,
        "  if command -v atb >/dev/null 2>&1; then",
        f"    atb hooks run {hook} || exit $?",
    ]
    # GUI clients often omit the installer environment from PATH. Keep the
    # absolute venv path (resolving its symlinks would lose the venv).
    installed = shutil.which("atb")
    if installed:
        exe = shlex.quote(Path(installed).absolute().as_posix())
        lines.extend([
            f"  elif [ -x {exe} ]; then",
            f"    {exe} hooks run {hook} || exit $?",
        ])
    interpreters = ["python3", "python"]
    if sys.executable:
        interpreters.insert(0, shlex.quote(Path(sys.executable).absolute().as_posix()))
    for python in interpreters:
        lines.extend([
            f'  elif command -v {python} >/dev/null 2>&1 && '
            f'{python} -c "import agent_taskboard" 2>/dev/null; then',
            f"    {python} -m agent_taskboard hooks run {hook} || exit $?",
        ])
    lines.extend([
        "  fi",
        "fi",
        MARKER_END,
    ])
    return "\n".join(lines) + "\n"


def _check_append_shebang(path: Path, existing: str) -> None:
    """Refuse to splice shell syntax into a hook written in another language."""
    first = existing.partition("\n")[0]
    if not first.startswith("#!"):
        return
    try:
        words = shlex.split(first[2:])
    except ValueError:
        words = []
    if words and Path(words[0]).name == "env":
        words = words[1:]
        if words and words[0] == "-S":
            words = words[1:]
    if not words or Path(words[0]).name not in {"sh", "bash", "dash", "ash", "ksh", "zsh"}:
        raise AtbError(
            f"cannot --append a POSIX shell block to {path}: "
            f"unsupported hook shebang {first!r}"
        )


_MAX_HOOK_BYTES = 1024 * 1024


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_reparse_tag", 0)
        or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    )


def _is_linked_hook(path: Path) -> bool:
    """True when ``path`` is a symlink or Windows reparse point."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AtbError(f"cannot inspect hook path {path}: {exc}") from exc
    return stat.S_ISLNK(info.st_mode) or _is_reparse(info)


def _read_hook_bytes(path: Path, *, max_bytes: int = _MAX_HOOK_BYTES) -> tuple[bytes, int]:
    """Read a regular non-linked hook file atomically with ``O_NOFOLLOW`` and size cap."""
    try:
        before = path.lstat()
    except OSError as exc:
        raise AtbError(f"cannot read hook {path}: {exc}") from exc
    if stat.S_ISLNK(before.st_mode) or _is_reparse(before):
        raise AtbError(f"refusing to read symlinked hook: {path}")
    if not stat.S_ISREG(before.st_mode):
        raise AtbError(f"hook path is not a regular file: {path}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise AtbError(f"cannot open hook {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if (
            _is_reparse(info)
            or not stat.S_ISREG(info.st_mode)
            or not os.path.samestat(before, info)
        ):
            raise AtbError(f"refusing to read changed or linked hook: {path}")
        mode = stat.S_IMODE(info.st_mode)
    except BaseException:
        os.close(fd)
        raise
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise AtbError(f"cannot read hook {path}: {exc}") from exc
    if len(raw) > max_bytes:
        raise AtbError(f"hook file exceeds {max_bytes} bytes: {path}")
    return raw, mode


def _write_hook_file(path: Path, content: str, *, mode: int | None = 0o755) -> None:
    """Atomically write ``content`` with LF line endings and mode ``mode``."""
    if _is_linked_hook(path):
        raise AtbError(f"refusing to modify symlinked hook: {path}")
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(normalized)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt" and mode is not None:
            os.chmod(tmp_path, mode)
        if _is_linked_hook(path):
            raise AtbError(f"refusing to modify symlinked hook: {path}")
        storage.replace_atomic(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _is_executable(path: Path) -> bool:
    """Return whether ``path`` exists as a regular file and is executable."""
    try:
        if _is_linked_hook(path) or not path.is_file():
            return False
    except (AtbError, OSError):
        return False
    if os.name == "nt":
        return os.access(path, os.X_OK)
    try:
        return bool(path.lstat().st_mode & 0o111)
    except OSError:
        return False


def _has_partial_markers(text: str) -> bool:
    """Return True if a start or end marker line exists without a valid pair."""
    lines = set(text.splitlines())
    return (MARKER_START in lines or MARKER_END in lines) and _BLOCK_RE.search(text) is None


def _strip_managed_block(text: str) -> tuple[str, bool]:
    """Remove any managed atb block from ``text``, returning ``(remainder, found)``."""
    found = False
    current = text.replace("\r\n", "\n").replace("\r", "\n")
    while True:
        match = _BLOCK_RE.search(current)
        if match is None:
            break
        found = True
        before = current[: match.start()]
        after = current[match.end() :]
        if not after.strip():
            trimmed = before.rstrip("\n")
            current = trimmed + ("\n" if trimmed else "")
        elif not before.strip():
            current = after.lstrip("\n")
        else:
            before_trimmed = before.rstrip("\n")
            after_trimmed = after.lstrip("\n")
            current = before_trimmed + "\n\n" + after_trimmed
            if not current.endswith("\n"):
                current += "\n"
    return current, found


def _has_custom_content(remainder: str) -> bool:
    """Return True if ``remainder`` has content beyond ``#!/bin/sh`` and whitespace."""
    non_empty = [line.strip() for line in remainder.splitlines() if line.strip()]
    return bool(non_empty) and non_empty != ["#!/bin/sh"]


def _show_toplevel(cwd: Path | None) -> Path:
    """Return the resolved top-level directory of the current git worktree."""
    proc = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    raw = proc.stdout.strip()
    if not raw:
        raise GitError("git rev-parse --show-toplevel returned empty output")
    return Path(raw).resolve()


def _matches_damaged_header(text: str, top: Path, branch: str) -> bool:
    """Recover identity only, never scope, from intact lines in a broken header."""
    for line in text.lstrip("\ufeff").removeprefix("+++").splitlines():
        if line == "+++":
            break
        if line.partition("=")[0].strip() not in ("id", "branch"):
            continue
        try:
            field = tomllib.loads(line)
        except tomllib.TOMLDecodeError:
            continue
        if field.get("id") == top.name or (branch and field.get("branch") == branch):
            return True
    return False


def _find_checkout_fast(
    start: Path,
) -> tuple[str, Path | None, Path | None, Path | None]:
    """Locate the enclosing checkout via filesystem metadata with zero Git calls.

    Returns ``(kind, top, common, gitdir)`` where ``kind`` is one of
    ``"main"``, ``"separate"``, ``"linked"``, ``"unversioned"``, or ``"invalid"``.
    """
    try:
        if not start.exists():
            return "invalid", None, None, None
        current = start.resolve()
        if not current.is_dir():
            current = current.parent
    except OSError:
        return "invalid", None, None, None
    while True:
        marker = current / ".git"
        try:
            marker.lstat()
        except FileNotFoundError:
            parent = current.parent
            if parent == current:
                return "unversioned", None, None, None
            current = parent
            continue
        except OSError:
            return "invalid", None, None, None
        kind, common, gitdir = config._checkout_info(current)
        return kind, current, common, gitdir


def _read_linked_branch(gitdir: Path | None) -> str | None:
    """Read branch from ``gitdir/HEAD`` without forking git.

    Returns ``""`` on detached HEAD, a branch name on symbolic ``refs/heads/*``,
    or ``None`` when Git must resolve it (e.g. reftable ``.invalid`` stub).
    """
    if gitdir is None:
        return None
    try:
        head = config._git_ref_record(gitdir / "HEAD")
    except (OSError, ValueError):
        return None
    if not head:
        return None
    if head == "ref: refs/heads/.invalid":
        return None
    if head.startswith("ref: "):
        ref = head[5:].lstrip(" \t")
        return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ""
    return ""


def _resolve_adopted_worktree(raw: Any, board_root: Path) -> Path | None:
    if not isinstance(raw, str) or not raw:
        return None
    path = Path(raw)
    try:
        return path.resolve() if path.is_absolute() else (board_root / path).resolve()
    except OSError:
        return None


def _is_registered_linked_gitdir(common: Path | None, gitdir: Path | None) -> bool:
    """Verify ``gitdir`` is registered directly under ``<common>/worktrees/<name>``."""
    if common is None or gitdir is None:
        return False
    wt_root = common / "worktrees"
    try:
        if wt_root.is_symlink() or not wt_root.is_dir():
            return False
        resolved_wt_root = wt_root.resolve(strict=True)
        entry = wt_root / gitdir.name
        if entry.is_symlink() or not entry.is_dir():
            return False
        return gitdir.parent == resolved_wt_root and entry.resolve(strict=True) == gitdir
    except OSError:
        return False


def _find_active_task(
    top: Path, board_root: Path, *, branch: str | None = None
) -> sheet.Sheet | None:
    """Prefer the task directory name, adopted worktree path, then branch."""
    tasks_dir = board_root / ".taskboard" / "tasks"
    direct_skip: str | None = None
    if sheet.TASK_ID_RE.fullmatch(top.name):
        expected_name = f"{top.name}.md"
        try:
            exact_present = expected_name in os.listdir(tasks_dir)
        except OSError:
            exact_present = False
        if exact_present:
            direct = tasks_dir / expected_name
            try:
                if not direct.is_symlink() and direct.is_file():
                    parsed = sheet.parse(direct.read_bytes().decode("utf-8"))
                    if parsed.id == top.name:
                        if parsed.status in ACTIVE_STATUSES:
                            return parsed
                        direct_skip = expected_name
            except (SheetError, OSError, UnicodeError):
                pass

    if branch is None:
        try:
            proc = _run_git(["symbolic-ref", "-q", "HEAD"], cwd=top, check=False)
            branch = (
                proc.stdout.strip().removeprefix("refs/heads/")
                if proc.returncode == 0
                else ""
            )
        except (GitError, OSError):
            branch = ""
    try:
        cfg = config.load_config(board_root)
        under_root = top.is_relative_to(config.resolve_worktree_root(cfg, repo_root=board_root))
    except (AtbError, OSError, ValueError):
        under_root = False

    try:
        files = sorted(tasks_dir.iterdir())
    except FileNotFoundError:
        return None
    except OSError as exc:
        if under_root:
            raise SheetError(f"cannot inspect managed task sheets: {exc}") from exc
        return None

    top_resolved = top.resolve()
    worktree_match = None
    branch_match = None
    for path in files:
        if path.suffix != ".md":
            continue
        if direct_skip is not None and path.name == direct_skip:
            continue
        raw = b""
        try:
            if path.is_symlink() or not path.is_file():
                raise SheetError("expected a regular task sheet")
            raw = path.read_bytes()
            parsed = sheet.parse(raw.decode("utf-8"))
            if parsed.id != path.stem:
                raise SheetError(f"task id {parsed.id!r} does not match filename")
        except (SheetError, OSError, UnicodeError) as exc:
            # Unrelated human worktrees can share worktree_root with tasks.
            # A broken sibling alone is not evidence that this is its checkout.
            branch_id = branch.rsplit("/", 1)[-1]
            if (
                path.stem == top.name
                or (under_root and branch_id.casefold() == path.stem.casefold())
                or _matches_damaged_header(raw.decode("utf-8", errors="replace"), top, branch)
            ):
                raise SheetError(f"cannot read task sheet {path.name}: {exc}") from exc
            continue
        if parsed.status in ACTIVE_STATUSES:
            if top.name == parsed.id:
                return parsed
            if worktree_match is None:
                adopted = _resolve_adopted_worktree(parsed.extra.get("worktree"), board_root)
                if adopted is not None and gitops._same_directory(
                    adopted, top_resolved, require_existing=True
                ):
                    worktree_match = parsed
            if branch and branch == parsed.branch:
                branch_match = parsed
    return worktree_match or branch_match


def _parse_name_status_z(output: str) -> list[str]:
    """Parse ``git diff --name-status -z -M`` output into normalized unique paths.

    Renames (``R*``) and copies (``C*``) emit both the old and new paths so
    scope rules catch moves both into and out of protected areas.
    """
    if not output:
        return []
    if not output.endswith("\0"):
        raise GitError("truncated staged diff output")
    tokens = output[:-1].split("\0")
    paths: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        count = 2 if status[:1] in ("R", "C") else 1
        candidates = tokens[i : i + count]
        if not status or len(candidates) != count or not all(candidates):
            raise GitError("malformed staged diff output")
        i += count
        for raw in candidates:
            norm = raw.replace("\\", "/")
            if norm and norm not in seen:
                seen.add(norm)
                paths.append(norm)
    return paths


def _staged_files(cwd: Path, *, preserve_index: bool = False) -> list[str]:
    """Return repo-relative staged paths (including both sides of renames/copies)."""
    proc = _run_git(
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "--cached",
            "--no-ext-diff",
            "--no-textconv",
            "--name-status",
            "-z",
            "-M",
        ],
        cwd=cwd,
        preserve_index=preserve_index,
    )
    return _parse_name_status_z(proc.stdout)


def _active_task_context(cwd: Path | None) -> tuple[Path, Path, sheet.Sheet] | None:
    """Resolve ``(top, board_root, active_sheet)`` or ``None`` if hook is a no-op."""
    if not os.environ.get("GIT_CEILING_DIRECTORIES") and (
        cwd is not None or not os.environ.get("GIT_WORK_TREE")
    ):
        try:
            start = Path(cwd) if cwd is not None else Path.cwd()
        except OSError:
            return None
        kind, fast_top, common, gitdir = _find_checkout_fast(start)
        if cwd is None and (env_git_dir := os.environ.get("GIT_DIR")):
            try:
                env_dir = Path(env_git_dir)
                resolved_env_dir = (
                    env_dir.resolve() if env_dir.is_absolute() else (start / env_dir).resolve()
                )
            except OSError:
                resolved_env_dir = None
            if gitdir is None or resolved_env_dir != gitdir:
                kind = "invalid"
        if kind == "linked" and not _is_registered_linked_gitdir(common, gitdir):
            kind = "invalid"
        if kind in ("main", "separate", "unversioned"):
            return None
        if kind == "linked" and fast_top is not None:
            try:
                main_root = config.linked_coordinator_root(fast_top)
                if (
                    main_root is not None
                    and main_root != fast_top
                    and config.read_board_config(main_root) is not None
                ):
                    board_root = main_root
                elif main_root is not None and config.read_board_config(fast_top) is not None:
                    board_root = fast_top
                else:
                    board_root = config.find_board_root(fast_top)
            except (AtbError, OSError) as exc:
                raise SheetError(f"cannot locate task board: {exc}") from exc
            branch = _read_linked_branch(gitdir)
            task = _find_active_task(fast_top, board_root, branch=branch)
            if task is None:
                return None
            return fast_top, board_root, task

    try:
        top = _show_toplevel(cwd)
        main_root = gitops.main_worktree_root(cwd)
    except (GitError, OSError):
        return None

    # Instant no-op on the main worktree so human commits/pushes are never blocked.
    if main_root is not None and top.resolve() == main_root.resolve():
        return None

    try:
        board_root = config.find_board_root(top)
    except (AtbError, OSError) as exc:
        raise SheetError(f"cannot locate task board: {exc}") from exc
    task = _find_active_task(top, board_root)
    if task is None:
        return None
    return top, board_root, task


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def resolve_hooks_dir(repo_root: Path) -> Path:
    """Return the active git hooks directory for ``repo_root``.

    Uses ``git rev-parse --git-path hooks``, which honors ``core.hooksPath``
    when configured and otherwise resolves to ``<common-dir>/hooks`` (shared
    automatically across all linked git worktrees).
    """
    root = Path(repo_root)
    proc = _run_git(["rev-parse", "--git-path", "hooks"], cwd=root)
    raw = proc.stdout.strip()
    if not raw:
        raise GitError("git rev-parse --git-path hooks returned empty output")
    path = Path(raw)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def install_hooks(
    repo_root: Path,
    *,
    hooks: tuple[str, ...] = MANAGED_HOOKS,
    force: bool = False,
    append: bool = False,
) -> dict[str, Any]:
    """Install or idempotently update atb git hooks for ``repo_root``.

    Raises :class:`AtbError` if an unsupported hook name is requested, if both
    ``force`` and ``append`` are set, or if a pre-existing custom hook exists
    without ``append=True`` or ``force=True``.
    """
    if force and append:
        raise AtbError("cannot combine --force and --append")

    selected = _validate_hooks(hooks)
    hooks_dir = resolve_hooks_dir(repo_root)

    # Plan and validate every hook before touching disk so conflicts never
    # leave the repository in a half-installed state.
    plan: list[tuple[str, Path, str, str]] = []
    for hook in selected:
        hook_path = hooks_dir / hook
        if _is_linked_hook(hook_path):
            raise AtbError(f"refusing to modify symlinked hook: {hook_path}")
        if hook_path.is_dir():
            raise AtbError(f"hook path is a directory: {hook_path}")
        if os.path.lexists(hook_path) and not hook_path.is_file():
            raise AtbError(f"hook path is not a regular file: {hook_path}")

        block = _render_managed_block(hook)
        if not os.path.lexists(hook_path):
            plan.append((hook, hook_path, "installed", f"#!/bin/sh\n{block}"))
            continue

        raw_bytes, _orig_mode = _read_hook_bytes(hook_path)
        existing = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")

        if _BLOCK_RE.search(existing) is not None:
            updated_text = _BLOCK_RE.sub(lambda _m: block, existing, count=1)
            if raw_bytes == updated_text.encode("utf-8") and _is_executable(hook_path):
                plan.append((hook, hook_path, "unchanged", updated_text))
            else:
                plan.append((hook, hook_path, "updated", updated_text))
            continue

        if _has_partial_markers(existing):
            if force:
                plan.append((hook, hook_path, "updated", f"#!/bin/sh\n{block}"))
                continue
            raise AtbError(
                f"hook {hook!r} at {hook_path} has incomplete atb markers; "
                "fix it manually or re-run with --force"
            )

        if force:
            plan.append((hook, hook_path, "updated", f"#!/bin/sh\n{block}"))
        elif append:
            _check_append_shebang(hook_path, existing)
            if not existing.strip():
                appended_text = f"#!/bin/sh\n{block}"
            else:
                sep = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
                appended_text = existing + sep + block
            plan.append((hook, hook_path, "updated", appended_text))
        else:
            raise AtbError(
                f"existing {hook!r} hook found at {hook_path}; "
                "use --append to chain after it or --force to overwrite it"
            )

    hooks_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []

    for hook, hook_path, action, content in plan:
        if action == "unchanged":
            unchanged.append(hook)
            continue
        _write_hook_file(hook_path, content)
        if action == "installed":
            installed.append(hook)
        else:
            updated.append(hook)

    return {
        "hooks_dir": str(hooks_dir),
        "installed": installed,
        "updated": updated,
        "unchanged": unchanged,
    }


def uninstall_hooks(
    repo_root: Path,
    *,
    hooks: tuple[str, ...] = MANAGED_HOOKS,
) -> dict[str, Any]:
    """Remove only the atb-managed block from each hook in ``hooks``.

    Deletes the hook file when only ``#!/bin/sh`` or whitespace remains;
    otherwise preserves the user's custom hook content.
    """
    selected = _validate_hooks(hooks)
    hooks_dir = resolve_hooks_dir(repo_root)

    # Plan and validate every selected hook before mutating disk so a linked or
    # unreadable later hook never leaves an earlier hook half-uninstalled.
    plan: list[tuple[str, Path, str, str, int | None]] = []
    for hook in selected:
        hook_path = hooks_dir / hook
        if _is_linked_hook(hook_path):
            raise AtbError(f"refusing to modify symlinked hook: {hook_path}")
        if not os.path.lexists(hook_path) or not hook_path.is_file():
            plan.append((hook, hook_path, "not_installed", "", None))
            continue

        raw_bytes, file_mode = _read_hook_bytes(hook_path)
        orig_mode = file_mode if os.name != "nt" else None
        existing = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        remainder, found = _strip_managed_block(existing)
        if not found:
            plan.append((hook, hook_path, "not_installed", "", None))
            continue

        if _has_custom_content(remainder):
            plan.append((hook, hook_path, "stripped", remainder, orig_mode))
        else:
            plan.append((hook, hook_path, "removed", "", None))

    removed: list[str] = []
    stripped: list[str] = []
    not_installed: list[str] = []

    for hook, hook_path, action, remainder, orig_mode in plan:
        if action == "not_installed":
            not_installed.append(hook)
        elif action == "stripped":
            _write_hook_file(hook_path, remainder, mode=orig_mode)
            stripped.append(hook)
        else:
            if _is_linked_hook(hook_path):
                raise AtbError(f"refusing to modify symlinked hook: {hook_path}")
            hook_path.unlink()
            removed.append(hook)

    return {
        "hooks_dir": str(hooks_dir),
        "removed": removed,
        "stripped": stripped,
        "not_installed": not_installed,
    }


def hooks_status(repo_root: Path) -> dict[str, Any]:
    """Return installation status for every managed hook in ``repo_root``."""
    hooks_dir = resolve_hooks_dir(repo_root)
    per_hook: dict[str, dict[str, Any]] = {}
    installed_count = 0

    for hook in MANAGED_HOOKS:
        hook_path = hooks_dir / hook
        try:
            if _is_linked_hook(hook_path) or not os.path.lexists(hook_path) or not hook_path.is_file():
                per_hook[hook] = {
                    "installed": False,
                    "custom_present": False,
                    "executable": False,
                    "path": str(hook_path),
                }
                continue
            raw_bytes, file_mode = _read_hook_bytes(hook_path)
        except (AtbError, OSError):
            per_hook[hook] = {
                "installed": False,
                "custom_present": False,
                "executable": False,
                "path": str(hook_path),
            }
            continue

        text = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        remainder, installed = _strip_managed_block(text)
        custom_present = _has_custom_content(remainder) if installed else True
        executable = os.access(hook_path, os.X_OK) if os.name == "nt" else bool(file_mode & 0o111)
        if installed:
            installed_count += 1
        per_hook[hook] = {
            "installed": installed,
            "custom_present": custom_present,
            "executable": executable,
            "path": str(hook_path),
        }

    return {
        "hooks_dir": str(hooks_dir),
        "hooks": per_hook,
        "installed_count": installed_count,
        "total": len(MANAGED_HOOKS),
    }


def run_pre_commit(cwd: Path | None = None) -> tuple[int, str]:
    """Enforce active task ``allow``/``deny`` scope on staged files.

    Returns ``(0, "")`` when allowed or outside an active linked task worktree;
    returns ``(1, error_message)`` when any staged path is ``denied`` or
    ``outside`` the task's scope.
    """
    if os.environ.get("ATB_SKIP_HOOKS") == "1":
        return (0, "")

    if cwd is not None:
        with gitops.per_worktree():
            return _run_pre_commit_impl(cwd)
    return _run_pre_commit_impl(None)


def _run_pre_commit_impl(cwd: Path | None) -> tuple[int, str]:
    try:
        ctx = _active_task_context(cwd)
    except SheetError as exc:
        return (1, f"atb pre-commit: blocked commit: {exc}")
    if ctx is None:
        return (0, "")
    top, _board_root, task = ctx

    try:
        paths = _staged_files(top, preserve_index=True) if cwd is None else _staged_files(top)
    except (GitError, OSError) as exc:
        return (1, f"atb pre-commit: cannot inspect staged files for task {task.id}: {exc}")

    if not paths:
        return (0, "")

    classification = scope.classify(paths, task.allow, task.deny)
    denied = [path for path in paths if classification.get(path) == "denied"]
    outside = [path for path in paths if classification.get(path) == "outside"]

    if not denied and not outside:
        return (0, "")

    lines = [f"atb pre-commit: blocked commit in task {task.id} (scope violation)"]
    if denied:
        deny_patterns = ", ".join(task.deny) if task.deny else "<none>"
        lines.append(f"  denied (matches deny: {deny_patterns}):")
        for path in denied:
            lines.append(f"    - {path}")
    if outside:
        allow_patterns = ", ".join(task.allow) if task.allow else "<any>"
        lines.append(f"  outside allowed scope (allow: {allow_patterns}):")
        for path in outside:
            lines.append(f"    - {path}")

    lines.append("Hints:")
    lines.append("  - Unstage offending file(s): git reset HEAD <file>")
    lines.append(f"  - Expand task scope if intentional: atb edit {task.id}")
    lines.append(
        "  - Bypass once (emergency): ATB_SKIP_HOOKS=1 git commit ... "
        "(or git commit --no-verify)"
    )
    return (1, "\n".join(lines))


def run_pre_push(cwd: Path | None = None) -> tuple[int, str]:
    """Block direct ``git push`` from linked active task worktrees.

    Returns ``(0, "")`` on the main worktree, outside active tasks, or when
    ``ATB_SKIP_HOOKS=1`` / ``ATB_ALLOW_TASK_PUSH=1`` is set; returns
    ``(1, error_message)`` inside a linked active task worktree.
    """
    if (
        os.environ.get("ATB_SKIP_HOOKS") == "1"
        or os.environ.get("ATB_ALLOW_TASK_PUSH") == "1"
    ):
        return (0, "")

    if cwd is not None:
        with gitops.per_worktree():
            return _run_pre_push_impl(cwd)
    return _run_pre_push_impl(None)


def _run_pre_push_impl(cwd: Path | None) -> tuple[int, str]:
    try:
        ctx = _active_task_context(cwd)
    except SheetError as exc:
        return (1, f"atb pre-push: blocked push: {exc}")
    if ctx is None:
        return (0, "")
    _top, _board_root, task = ctx

    branch_note = f" (branch: {task.branch})" if task.branch else ""
    lines = [
        f"atb pre-push: blocked push from active task worktree {task.id}{branch_note}",
        "  Agents should not push directly from task worktrees.",
        "  Use the coordinator workflow instead:",
        f"    - Hand off for review: atb review {task.id}",
        f"    - Merge from main: atb done {task.id} --merge",
        "  To push intentionally from this worktree, override explicitly:",
        "    - ATB_ALLOW_TASK_PUSH=1 git push ...",
    ]
    return (1, "\n".join(lines))


def run_hook(hook: str, cwd: Path | None = None) -> tuple[int, str]:
    """Run a managed hook by name."""
    if hook == "pre-commit":
        return run_pre_commit(cwd=cwd)
    if hook == "pre-push":
        return run_pre_push(cwd=cwd)
    raise AtbError(
        f"unsupported hook {hook!r}; expected one of {', '.join(MANAGED_HOOKS)}"
    )


def main(argv: list[str] | None = None) -> int:
    """Minimal entrypoint for ``python3 -m agent_taskboard.hooks run <hook>``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "hooks":
        args = args[1:]
    if len(args) >= 2 and args[0] == "run":
        try:
            code, message = run_hook(args[1])
        except AtbError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return exc.exit_code
        if message:
            print(message, file=sys.stderr)
        return code
    print(
        "usage: python3 -m agent_taskboard.hooks run <pre-commit|pre-push>",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
