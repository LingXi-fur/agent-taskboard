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
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, Iterable

from . import config, gitops, scope, sheet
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

def _run_git(
    args: list[str],
    cwd: str | Path | None = None,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run ``git`` with :func:`gitops.git_env` (``GIT_OPTIONAL_LOCKS=0``)."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd is not None else None,
            env=gitops.git_env(),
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


def _write_hook_file(path: Path, content: str) -> None:
    """Write ``content`` with LF line endings and executable mode ``0o755``."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(normalized)
    if os.name != "nt":
        path.chmod(0o755)


def _is_executable(path: Path) -> bool:
    """Return whether ``path`` exists and is executable."""
    if not path.is_file():
        return False
    if os.name == "nt":
        return os.access(path, os.X_OK)
    try:
        return bool(path.stat().st_mode & 0o111)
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


def _find_active_task(top: Path, board_root: Path) -> sheet.Sheet | None:
    """Prefer the task directory name, then the branch of a renamed worktree."""
    tasks_dir = board_root / ".taskboard" / "tasks"
    try:
        branch = gitops.current_branch(cwd=top)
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

    branch_match = None
    for path in files:
        if path.suffix != ".md":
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
            if branch and branch == parsed.branch:
                branch_match = parsed
    return branch_match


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


def _staged_files(cwd: Path) -> list[str]:
    """Return repo-relative staged paths (including both sides of renames/copies)."""
    proc = _run_git(["diff", "--cached", "--name-status", "-z", "-M"], cwd=cwd)
    return _parse_name_status_z(proc.stdout)


def _active_task_context(cwd: Path | None) -> tuple[Path, Path, sheet.Sheet] | None:
    """Resolve ``(top, board_root, active_sheet)`` or ``None`` if hook is a no-op."""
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
        if hook_path.is_dir():
            raise AtbError(f"hook path is a directory: {hook_path}")

        block = _render_managed_block(hook)
        if not hook_path.exists():
            plan.append((hook, hook_path, "installed", f"#!/bin/sh\n{block}"))
            continue

        raw_bytes = hook_path.read_bytes()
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

    removed: list[str] = []
    stripped: list[str] = []
    not_installed: list[str] = []

    for hook in selected:
        hook_path = hooks_dir / hook
        if not hook_path.is_file():
            not_installed.append(hook)
            continue

        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        remainder, found = _strip_managed_block(existing)
        if not found:
            not_installed.append(hook)
            continue

        if _has_custom_content(remainder):
            with hook_path.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(remainder)
            stripped.append(hook)
        else:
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
        if not hook_path.is_file():
            per_hook[hook] = {
                "installed": False,
                "custom_present": False,
                "executable": False,
                "path": str(hook_path),
            }
            continue

        text = hook_path.read_text(encoding="utf-8", errors="replace")
        remainder, installed = _strip_managed_block(text)
        custom_present = _has_custom_content(remainder) if installed else True
        executable = _is_executable(hook_path)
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

    try:
        ctx = _active_task_context(cwd)
    except SheetError as exc:
        return (1, f"atb pre-commit: blocked commit: {exc}")
    if ctx is None:
        return (0, "")
    top, _board_root, task = ctx

    try:
        paths = _staged_files(top)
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
