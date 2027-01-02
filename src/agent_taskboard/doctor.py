"""One-shot read-only environment and board health checks (``atb doctor``)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gc, gitops, hooks, runner
from .errors import AtbError
from .sheet import Sheet, load_archived_statuses, parse

MIN_GIT_VERSION = (2, 38)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MACOS_CODEX_FALLBACKS: tuple[Path, ...] = runner._MACOS_CODEX_FALLBACKS
_RUNNERS_FIX_HINT = (
    "fix [runners.<agent>] entries in .taskboard/config.toml "
    "(run atb run --list-presets for examples)"
)


def _check_entry(
    name: str, status: str, message: str, hint: str | None = None
) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "message": message,
        "hint": hint,
    }


def _writable_probe(path: Path) -> Path:
    """Return ``path`` or its nearest existing ancestor without touching disk."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return probe


def _check_git_version() -> dict[str, Any]:
    ver = config.git_version()
    if ver is None:
        return _check_entry(
            "git",
            "FAIL",
            "git executable not found or version unreadable",
            "install git >= 2.38",
        )
    ver_str = f"{ver[0]}.{ver[1]}"
    if ver < MIN_GIT_VERSION:
        return _check_entry(
            "git",
            "FAIL",
            f"git {ver_str} < 2.38; conflict detection needs git merge-tree --write-tree",
            "upgrade git to >= 2.38",
        )
    return _check_entry("git", "OK", f"git {ver_str} (>= 2.38)")


def _check_config(
    repo_root: Path, *, existing_branches: set[str] | None = None,
    lower_branches: set[str] | None = None,
) -> tuple[dict[str, Any], config.Config | None]:
    board_dir = repo_root / ".taskboard"
    config_path = board_dir / "config.toml"
    if board_dir.is_symlink() or config_path.is_symlink():
        return (
            _check_entry(
                "config",
                "FAIL",
                ".taskboard/config.toml is a symlink; refusing to read",
                "replace symlink with a regular file inside .taskboard/",
            ),
            None,
        )
    try:
        cfg_stat = config_path.lstat()
    except FileNotFoundError:
        return (
            _check_entry(
                "config",
                "FAIL",
                ".taskboard/config.toml not found",
                "run: atb init",
            ),
            None,
        )
    except OSError as exc:
        return (
            _check_entry(
                "config",
                "FAIL",
                f"cannot inspect .taskboard/config.toml: {exc}",
                "fix .taskboard/config.toml permissions",
            ),
            None,
        )
    if not stat.S_ISREG(cfg_stat.st_mode):
        return (
            _check_entry(
                "config",
                "FAIL",
                ".taskboard/config.toml is not a regular file",
                "replace with a regular TOML file",
            ),
            None,
        )
    try:
        resolved_repo = repo_root.resolve()
        resolved_cfg = config_path.resolve()
    except OSError as exc:
        return (
            _check_entry(
                "config",
                "FAIL",
                f"cannot resolve .taskboard/config.toml: {exc}",
                "fix .taskboard/config.toml",
            ),
            None,
        )
    if not resolved_cfg.is_relative_to(resolved_repo):
        return (
            _check_entry(
                "config",
                "FAIL",
                ".taskboard/config.toml resolves outside repository",
                "replace with a regular file inside .taskboard/",
            ),
            None,
        )
    try:
        cfg = config.load_config(repo_root)
    except (AtbError, UnicodeDecodeError, OSError) as exc:
        return (
            _check_entry(
                "config",
                "FAIL",
                f"cannot load config: {exc}",
                "fix .taskboard/config.toml",
            ),
            None,
        )

    issues: list[str] = []
    hints: list[str] = []
    has_target = (
        gitops.branch_in_snapshot(cfg.target, existing_branches, repo_root, _lower=lower_branches)[0]
        if existing_branches is not None else gitops.branch_exists(cfg.target, cwd=repo_root)
    )
    if not has_target:
        issues.append(f"target branch {cfg.target!r} does not exist")
        hints.append(f"create {cfg.target!r} or update target in .taskboard/config.toml")

    wt_root = config.resolve_worktree_root(cfg, repo_root)
    probe = _writable_probe(wt_root if wt_root.exists() else wt_root.parent)
    if not os.access(probe, os.W_OK | os.X_OK):
        issues.append(f"worktree_root location {str(probe)!r} is not writable")
        hints.append("fix directory permissions or change worktree_root in .taskboard/config.toml")

    if issues:
        return (
            _check_entry("config", "FAIL", "; ".join(issues), "; ".join(hints)),
            cfg,
        )
    return (
        _check_entry(
            "config",
            "OK",
            f"config loaded (target={cfg.target}, worktree_root={wt_root})",
        ),
        cfg,
    )


def _check_sheets(repo_root: Path) -> tuple[dict[str, Any], list[Sheet]]:
    board_dir = repo_root / ".taskboard"
    tasks_dir = board_dir / "tasks"
    if board_dir.is_symlink() or tasks_dir.is_symlink():
        return (
            _check_entry(
                "sheets",
                "FAIL",
                "refusing to read symlinked .taskboard/tasks directory",
                "replace symlinked taskboard directories with regular directories",
            ),
            [],
        )
    if not tasks_dir.is_dir():
        return (
            _check_entry(
                "sheets",
                "OK",
                "0 task sheet(s) (no .taskboard/tasks directory yet)",
            ),
            [],
        )
    try:
        resolved_repo = repo_root.resolve()
        resolved_tasks = tasks_dir.resolve()
    except OSError as exc:
        return (
            _check_entry(
                "sheets",
                "FAIL",
                f"cannot resolve .taskboard/tasks: {exc}",
                "fix .taskboard/tasks directory",
            ),
            [],
        )
    if not resolved_tasks.is_relative_to(resolved_repo):
        return (
            _check_entry(
                "sheets",
                "FAIL",
                ".taskboard/tasks resolves outside repository",
                "keep task sheets inside the repository",
            ),
            [],
        )

    valid_sheets: list[Sheet] = []
    problems: list[str] = []
    for path in sorted(tasks_dir.glob("*.md")):
        if path.is_symlink():
            problems.append(f"{path.name} refused (symlink)")
            continue
        try:
            st = path.lstat()
        except OSError as exc:
            problems.append(f"{path.name} cannot be inspected ({exc})")
            continue
        if not stat.S_ISREG(st.st_mode):
            problems.append(f"{path.name} refused (not a regular file)")
            continue
        try:
            if (
                stat.S_ISLNK(st.st_mode)
                or getattr(st, "st_reparse_tag", 0)
                or (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
            ):
                problems.append(f"{path.name} refused (symlink or reparse point)")
                continue
            if not path.resolve().is_relative_to(resolved_tasks):
                problems.append(f"{path.name} refused (outside .taskboard/tasks)")
                continue
            from . import storage

            text = storage._read_regular_bytes(path).decode("utf-8")
            sheet = parse(text)
        except (AtbError, UnicodeDecodeError, OSError, RuntimeError) as exc:
            problems.append(f"{path.name} failed to parse ({exc})")
            continue
        if path.stem != sheet.id:
            problems.append(f"{path.name} has mismatched id {sheet.id!r}")
        valid_sheets.append(sheet)

    by_id = {sheet.id: sheet for sheet in valid_sheets}
    known_ids = set(by_id) | set(load_archived_statuses(repo_root))
    for sheet in valid_sheets:
        for dep in sheet.depends:
            if dep not in known_ids:
                problems.append(f"{sheet.id} depends on missing task {dep!r}")

    if problems:
        return (
            _check_entry(
                "sheets",
                "FAIL",
                "; ".join(problems),
                "fix or remove invalid fields in .taskboard/tasks/",
            ),
            valid_sheets,
        )
    return (
        _check_entry("sheets", "OK", f"{len(valid_sheets)} task sheet(s) valid"),
        valid_sheets,
    )


def _same_branch_ref(
    actual: str,
    expected: str,
    repo_root: Path,
    existing_branches: set[str] | None,
) -> bool:
    """True when ``actual`` and ``expected`` refer to the same local branch.

    On case-insensitive filesystems, Git can resolve a differently capitalized
    loose ref while ``for-each-ref`` and ``symbolic-ref`` report the on-disk
    spelling. Never fold case when both spellings exist distinctly.
    """
    if actual == expected:
        return True
    if actual.lower() != expected.lower():
        return False
    if existing_branches is None:
        try:
            existing_branches = set(gitops.branch_snapshot(cwd=repo_root))
        except gitops.GitError:
            return False
    return (
        actual in existing_branches
        and expected not in existing_branches
        and gitops.branch_exists(expected, cwd=repo_root)
    )


def _check_active_tasks(
    valid_sheets: list[Sheet], cfg: config.Config | None, repo_root: Path,
    *, existing_branches: set[str] | None = None,
    lower_branches: set[str] | None = None,
    observed_branches: dict[Path, str] | None = None,
) -> dict[str, Any]:
    if cfg is None:
        return _check_entry(
            "active",
            "WARN",
            "skipped active task check because config could not be loaded",
            "fix config first",
        )
    active = [s for s in valid_sheets if s.status in checks.ACTIVE_STATUSES]
    if not active:
        return _check_entry("active", "OK", "0 active task(s)")

    problems: list[str] = []
    hints: list[str] = []
    for sheet in active:
        if not sheet.branch:
            problems.append(f"{sheet.id} ({sheet.status}) has no branch set")
            hints.append(f"atb start {sheet.id}")
            continue
        has_branch = (
            gitops.branch_in_snapshot(sheet.branch, existing_branches, repo_root, _lower=lower_branches)[0]
            if existing_branches is not None else gitops.branch_exists(sheet.branch, cwd=repo_root)
        )
        wt = checks.resolve_worktree(cfg, sheet)
        has_wt = wt.exists()
        if not has_branch or not has_wt:
            missing = []
            if not has_branch:
                missing.append(f"branch {sheet.branch!r}")
            if not has_wt:
                missing.append(f"worktree {str(wt)!r}")
            problems.append(
                f"{sheet.id} ({sheet.status}) missing {' and '.join(missing)}"
            )
            hints.append(f"atb start {sheet.id} (or update task status)")
            continue
        try:
            actual_branch = None
            if observed_branches:
                actual_branch = observed_branches.get(wt)
                if not actual_branch:
                    try:
                        actual_branch = observed_branches.get(wt.resolve())
                    except OSError:
                        actual_branch = None
            if not actual_branch:
                actual_branch = gitops.current_branch(cwd=wt)
        except gitops.GitError as exc:
            problems.append(f"{sheet.id} worktree error: {exc}")
            hints.append(f"git -C {shlex.quote(str(wt))} switch {shlex.quote(sheet.branch)}")
            continue
        if not _same_branch_ref(actual_branch, sheet.branch, repo_root, existing_branches):
            problems.append(
                f"{sheet.id} worktree is on {actual_branch!r} instead of {sheet.branch!r}"
            )
            hints.append(f"git -C {shlex.quote(str(wt))} switch {shlex.quote(sheet.branch)}")

    if problems:
        dedup_hints = list(dict.fromkeys(hints))
        return _check_entry(
            "active", "FAIL", "; ".join(problems), "; ".join(dedup_hints)
        )
    return _check_entry(
        "active", "OK", f"all {len(active)} active task(s) healthy"
    )


def _check_gc_leftovers(
    valid_sheets: list[Sheet], cfg: config.Config | None, repo_root: Path,
    *, existing_branches: set[str] | None = None,
    lower_branches: set[str] | None = None,
) -> dict[str, Any]:
    if cfg is None:
        return _check_entry(
            "leftovers",
            "WARN",
            "skipped leftover check because config could not be loaded",
            "fix config first",
        )
    candidates = gc.collect_candidates(
        valid_sheets, cfg, repo_root, existing_branches=existing_branches,
        lower_branches=lower_branches, snapshot_attempted=True,
    )
    if not candidates:
        return _check_entry(
            "leftovers", "OK", "no leftover worktrees or branches for done/dropped tasks"
        )
    ids = ", ".join(item["id"] for item in candidates)
    return _check_entry(
        "leftovers",
        "WARN",
        f"{len(candidates)} done/dropped task(s) still have worktree or branch: {ids}",
        "run: atb gc",
    )


def _check_orphan_worktrees(
    valid_sheets: list[Sheet],
    cfg: config.Config | None,
    repo_root: Path,
    *,
    worktree_entries: list[dict[str, str]] | None = None,
    worktree_error: gitops.GitError | None = None,
) -> dict[str, Any]:
    if cfg is None:
        return _check_entry(
            "orphans",
            "WARN",
            "skipped orphan worktree check because config could not be loaded",
            "fix config first",
        )
    wt_root = config.resolve_worktree_root(cfg, repo_root).resolve()
    known_wts = {
        checks.resolve_worktree(cfg, sheet).resolve() for sheet in valid_sheets
    }
    tasks_dir = repo_root / ".taskboard" / "tasks"
    if tasks_dir.is_dir():
        for sheet_path in tasks_dir.glob("*.md"):
            known_wts.add((wt_root / sheet_path.stem).resolve())
    if worktree_error is not None:
        return _check_entry(
            "orphans", "FAIL", f"cannot list worktrees: {worktree_error}", "check git worktree list"
        )
    if worktree_entries is not None:
        entries = worktree_entries
    else:
        try:
            entries = gitops.worktree_list(cwd=repo_root)
        except gitops.GitError as exc:
            return _check_entry(
                "orphans", "FAIL", f"cannot list worktrees: {exc}", "check git worktree list"
            )

    main_path = Path(entries[0]["path"]).resolve() if entries else None
    orphans: list[str] = []
    for entry in entries:
        wt_path = Path(entry["path"]).resolve()
        if main_path is not None and wt_path == main_path:
            continue
        if wt_path.parent == wt_root and wt_path not in known_wts:
            orphans.append(str(wt_path))

    if orphans:
        return _check_entry(
            "orphans",
            "WARN",
            f"{len(orphans)} orphan worktree(s) under {wt_root}: {', '.join(orphans)}",
            f"git worktree remove {orphans[0]}",
        )
    return _check_entry("orphans", "OK", f"no orphan worktrees under {wt_root}")


def _check_upstream(cfg: config.Config | None, repo_root: Path) -> dict[str, Any]:
    """WARN when the target has unpushed commits; INFO when it has no upstream."""
    if cfg is None:
        return _check_entry(
            "upstream",
            "INFO",
            "skipped upstream check because config could not be loaded",
            "fix config first",
        )
    info = gitops.upstream_status(cfg.target, cwd=repo_root)
    if info["upstream"] is None:
        remote = gitops.preferred_remote(repo_root)
        if not remote:
            return _check_entry(
                "upstream", "INFO", f"target branch {cfg.target!r} has no upstream (local-only)",
            )
        return _check_entry(
            "upstream",
            "INFO",
            f"target branch {cfg.target!r} has no upstream (push is optional)",
            f"git branch --set-upstream-to={shlex.quote(f'{remote}/{cfg.target}')} {shlex.quote(cfg.target)}",
        )
    if info["ahead"] and info["ahead"] > 0:
        return _check_entry(
            "upstream",
            "WARN",
            f"{info['ahead']} commit(s) on {cfg.target!r} not pushed "
            f"to {info['upstream']!r}",
            "git push",
        )
    return _check_entry(
        "upstream", "OK", f"{cfg.target!r} is up to date with {info['upstream']!r}"
    )


def _check_budgets(cfg: config.Config | None) -> dict[str, Any]:
    """Report invalid [budgets.*] config; never more than a config-level issue."""
    if cfg is None:
        return _check_entry(
            "budgets", "INFO", "skipped: config could not be loaded"
        )
    budgets, errors = config.configured_budgets(cfg)
    if errors:
        return _check_entry(
            "budgets",
            "FAIL",
            "invalid token budget config: " + "; ".join(errors),
            "use [budgets.<agent>] with positive integer tokens_per_day / "
            "tokens_per_week",
        )
    if not budgets:
        return _check_entry(
            "budgets", "INFO", "no token budgets configured"
        )
    return _check_entry(
        "budgets", "OK",
        f"{len(budgets)} agent budget(s): " + ", ".join(sorted(budgets)),
    )


def _check_templates(cfg: config.Config | None) -> dict[str, Any]:
    """Report invalid [templates.*] config cleanly."""
    if cfg is None:
        return _check_entry(
            "templates", "INFO", "skipped: config could not be loaded"
        )
    templates, errors = config.configured_templates(cfg)
    if errors:
        return _check_entry(
            "templates",
            "FAIL",
            "invalid task template config: " + "; ".join(errors),
            "check [templates.<name>] entries in .taskboard/config.toml",
        )
    if not templates:
        return _check_entry(
            "templates", "INFO", "no task templates configured"
        )
    return _check_entry(
        "templates",
        "OK",
        f"{len(templates)} task template(s): " + ", ".join(sorted(templates)),
    )


def _iter_posix_tokens(command: str):
    """Lazily yield ``(unquoted, raw)`` POSIX shell tokens (applying POSIX line continuation)."""
    i = 0
    n = len(command)
    while i < n:
        while i < n:
            if command[i] in " \t":
                i += 1
            elif command[i : i + 2] == "\\\n":
                i += 2
            else:
                break
        if i >= n:
            break
        if command[i] in "\n;&|<>()":
            ch = command[i]
            i += 1
            yield ch, ch
            continue
        unquoted: list[str] = []
        raw: list[str] = []
        while i < n and command[i] not in " \t\n;&|<>()":
            if command[i : i + 2] == "\\\n":
                i += 2
                continue
            ch = command[i]
            if ch == "'":
                raw.append(ch)
                i += 1
                while i < n and command[i] != "'":
                    raw.append(command[i])
                    unquoted.append(command[i])
                    i += 1
                if i >= n:
                    raise ValueError("No closing quotation")
                raw.append("'")
                i += 1
            elif ch == '"':
                raw.append(ch)
                i += 1
                while i < n and command[i] != '"':
                    if command[i : i + 2] == "\\\n":
                        i += 2
                        continue
                    c = command[i]
                    if c == "\\":
                        if i + 1 >= n:
                            raise ValueError("No closing quotation")
                        nxt = command[i + 1]
                        raw.append("\\" + nxt)
                        if nxt in ('"', "\\", "$", "`"):
                            unquoted.append(nxt)
                        else:
                            unquoted.append("\\" + nxt)
                        i += 2
                    else:
                        raw.append(c)
                        unquoted.append(c)
                        i += 1
                if i >= n:
                    raise ValueError("No closing quotation")
                raw.append('"')
                i += 1
            elif ch == "\\":
                if i + 1 >= n:
                    raise ValueError("No escaped character")
                nxt = command[i + 1]
                raw.append("\\" + nxt)
                unquoted.append(nxt)
                i += 2
            else:
                raw.append(ch)
                unquoted.append(ch)
                i += 1
        yield "".join(unquoted), "".join(raw)


_SHELL_RESERVED_VARS = frozenset({
    "ATB_RUN_ID",
    "BASH", "BASHOPTS", "BASH_SUBSHELL", "BASH_VERSINFO", "BASH_VERSION",
    "COMP_WORDBREAKS", "DIRSTACK", "EPOCHREALTIME", "EPOCHSECONDS", "EUID",
    "FUNCNAME", "GROUPS", "HISTCMD", "HOSTNAME", "HOSTTYPE", "IFS", "LINENO",
    "MACHTYPE", "MAILCHECK", "OLDPWD", "OPTERR", "OPTIND", "OSTYPE",
    "PIPESTATUS", "POSIXLY_CORRECT", "PPID", "PS1", "PS2", "PS4", "PWD",
    "RANDOM", "SECONDS", "SHELL", "SHELLOPTS", "SHLVL", "SRANDOM", "UID", "_",
})


def _expand_posix_word(
    raw_word: str,
    *,
    split_sensitive: bool = True,
    env: dict[str, str] | None = None,
    allow_unknown: bool = False,
) -> str:
    """Expand unquoted ``~`` and ASCII ``$VAR``/``${VAR}`` conservatively like POSIX sh."""
    lookup_env = os.environ if env is None else env
    out: list[str] = []
    i = 0
    n = len(raw_word)
    if raw_word.startswith("~"):
        slash = raw_word.find("/")
        prefix = raw_word if slash < 0 else raw_word[:slash]
        if not any(ch in prefix for ch in ("'", '"', "\\", "$")):
            if prefix == "~" and "HOME" in lookup_env:
                out.append(lookup_env["HOME"])
            else:
                out.append(os.path.expanduser(prefix))
            i = len(prefix)

    def _lookup_var(name: str) -> str:
        if name == "IFS":
            if allow_unknown:
                # POSIX /bin/sh initializes IFS to space/tab/newline regardless of inherited env.
                return " \t\n"
            raise ValueError("shell-managed variable $IFS cannot be validated in runner command prefix")
        if name in _SHELL_RESERVED_VARS or name.startswith("BASH_"):
            if allow_unknown:
                return ""
            raise ValueError(f"shell-managed or runtime variable ${name} cannot be validated in runner command prefix")
        if name not in lookup_env:
            if allow_unknown:
                return ""
            raise ValueError(f"unset variable ${name} cannot be validated in runner command prefix")
        return lookup_env[name]

    def _read_var(pos: int) -> tuple[str, int] | None:
        if pos + 1 < n and raw_word[pos + 1] == "{":
            close = raw_word.find("}", pos + 2)
            if close > pos + 2:
                name = raw_word[pos + 2 : close]
                if _ENV_NAME_RE.fullmatch(name):
                    return _lookup_var(name), close + 1
            raise ValueError("unsupported shell parameter expansion in runner command prefix")
        if pos + 1 < n and raw_word[pos + 1].isascii() and (
            raw_word[pos + 1].isalpha() or raw_word[pos + 1] == "_"
        ):
            end = pos + 2
            while end < n and raw_word[end].isascii() and (
                raw_word[end].isalnum() or raw_word[end] == "_"
            ):
                end += 1
            return _lookup_var(raw_word[pos + 1 : end]), end
        if pos + 1 < n and raw_word[pos + 1] in "(@*?$-!#0123456789":
            raise ValueError("unsupported shell expansion in runner command prefix")
        return None

    while i < n:
        ch = raw_word[i]
        if ch == "'":
            i += 1
            while i < n and raw_word[i] != "'":
                out.append(raw_word[i])
                i += 1
            i += 1
        elif ch == '"':
            i += 1
            while i < n and raw_word[i] != '"':
                c = raw_word[i]
                if c == "\\" and i + 1 < n:
                    nxt = raw_word[i + 1]
                    if nxt in ('"', "\\", "$", "`"):
                        out.append(nxt)
                    else:
                        out.append("\\" + nxt)
                    i += 2
                elif c == "`":
                    raise ValueError("command substitution is not supported in runner command prefix")
                elif c == "$":
                    expanded = _read_var(i)
                    if expanded is not None:
                        val, i = expanded
                        out.append(val)
                    else:
                        out.append("$")
                        i += 1
                else:
                    out.append(c)
                    i += 1
            i += 1
        elif ch == "\\" and i + 1 < n:
            out.append(raw_word[i + 1])
            i += 2
        elif ch == "`":
            raise ValueError("command substitution is not supported in runner command prefix")
        elif ch == "$":
            expanded = _read_var(i)
            if expanded is not None:
                if split_sensitive:
                    raise ValueError(
                        "unquoted variable expansion in runner command prefix is subject to field splitting; quote it"
                    )
                val, i = expanded
                out.append(val)
            else:
                out.append("$")
                i += 1
        else:
            if split_sensitive and ch in "*?[":
                raise ValueError("unquoted glob pattern in runner command prefix")
            out.append(ch)
            i += 1
    return "".join(out)


def _is_shell_assignment(raw_word: str) -> bool:
    """Return True only when ``NAME=`` is unquoted and unescaped in POSIX sh."""
    eq = raw_word.find("=")
    return eq > 0 and bool(_ENV_NAME_RE.fullmatch(raw_word[:eq]))


def _extract_runner_invocation(
    command: str, *, posix: bool | None = None, syntax_checked: bool = False,
    expand_env: bool = False, env: dict[str, str] | None = None,
) -> list[tuple[str, str | None, bool]]:
    """Return ``[(executable, path_override, allow_builtin), ...]`` for simple wrappers."""
    use_posix = (os.name != "nt") if posix is None else posix
    if use_posix:
        # sh -n already checked the rendered command. Stop at the executable:
        # later $(cat ...) substitutions do not affect prefix resolution.
        token_stream = _iter_posix_tokens(command)
        tokens = iter(token_stream if syntax_checked else list(token_stream))
    else:
        from .cli import _split_windows_command
        tokens = iter((tok, tok) for tok in _split_windows_command(command))
    steps: list[tuple[str, str | None, bool]] = []
    path_override: str | None = None
    external_only = False
    # Context-sensitive wrapper FSM:
    # - "shell": initial shell prefix (unquoted VAR=val, bare exec, bare command, env, call)
    # - "exec_opts" / "exec_target": after `exec` (only `--`, then env or external target)
    # - "command_opts" / "command_target": after `command` (only `--`, then env or target)
    # - "env_opts": after `env` (portable `-`/`-i`/`-u NAME`/`--`, then VAR=val/env/target)
    # - "env_assign": after `env` options ended (only VAR=val, env, or external target)
    state = "shell"
    for token, raw in tokens:
        if state == "shell" and (_is_shell_assignment(raw) if use_posix else bool(_ENV_ASSIGN_RE.match(token))):
            name, _, raw_val = raw.partition("=")
            if expand_env and use_posix:
                val = _expand_posix_word(
                    raw_val, split_sensitive=False, env=env, allow_unknown=(name != "PATH"),
                )
            else:
                val = token.partition("=")[2]
            if name == "PATH":
                path_override = val
            continue
        if expand_env and use_posix:
            # Allow non-PATH assignment RHS values (e.g. `env FOO="x$IFS/test"`) to
            # reference shell/unset vars without altering executable or PATH lookup.
            non_path_env_assign = (
                state in ("env_opts", "env_assign")
                and _is_shell_assignment(raw)
                and raw.partition("=")[0] != "PATH"
            )
            if non_path_env_assign:
                name, _, raw_val = raw.partition("=")
                val = _expand_posix_word(raw_val, split_sensitive=True, env=env, allow_unknown=True)
                token = f"{name}={val}"
            else:
                token = _expand_posix_word(raw, split_sensitive=True, env=env, allow_unknown=False)
        if state == "env_opts" and token.startswith("-"):
            if token == "--":
                state = "env_assign"
            elif token in ("-", "-i"):
                path_override = ""
            elif token == "-u":
                nxt = next(tokens, None)
                unset_name = (
                    _expand_posix_word(nxt[1], split_sensitive=True, env=env, allow_unknown=False)
                    if (nxt is not None and expand_env and use_posix)
                    else (nxt[0] if nxt is not None else None)
                )
                if not unset_name or not _ENV_NAME_RE.fullmatch(unset_name):
                    raise ValueError(f"invalid env -u variable name {unset_name!r}")
                if unset_name == "PATH":
                    path_override = ""
            else:
                raise ValueError(f"unsupported env option {token!r}")
            continue
        if state == "exec_opts" and token.startswith("-"):
            if token == "--":
                state = "exec_target"
                continue
            raise ValueError(f"unsupported exec option {token!r}")
        if state == "command_opts" and token.startswith("-"):
            if token == "--":
                state = "command_target"
                continue
            raise ValueError(f"unsupported command option {token!r}")
        if not token:
            raise ValueError("empty executable token")
        if state in ("env_opts", "env_assign") and _ENV_ASSIGN_RE.match(token):
            name, _, value = token.partition("=")
            if name == "PATH":
                path_override = value
            if state == "env_opts":
                state = "env_assign"
            continue
        base = os.path.basename(token.replace("\\", "/")).lower()
        if base == "env":
            # Validate every env wrapper (bare, explicit path, or case variant) under
            # the PATH active when it is invoked, alongside the wrapped command.
            steps.append((token, path_override, False))
            external_only = True
            state = "env_opts"
            continue
        if use_posix and base in ("exec", "command"):
            if state == "shell" and token == "exec":
                external_only = True
                state = "exec_opts"
                continue
            if state == "shell" and token == "command":
                state = "command_opts"
                continue
            raise ValueError(f"unsupported wrapper {token!r}")
        if state == "shell" and not use_posix and token.lower() == "call":
            continue
        steps.append((token, path_override, not external_only and not steps))
        return steps
    raise ValueError("no executable token found")


def _extract_runner_binary(command: str, *, posix: bool | None = None,
                           syntax_checked: bool = False) -> str:
    """Unwrap simple command prefixes without evaluating shell expressions."""
    steps = _extract_runner_invocation(
        command, posix=posix, syntax_checked=syntax_checked,
    )
    return steps[-1][0]


def _find_runner_binary(
    binary: str,
    *,
    platform: str | None = None,
    codex_fallbacks: tuple[Path, ...] | None = None,
) -> str | None:
    """Resolve a runner executable via PATH, with macOS ChatGPT.app codex fallback."""
    fallbacks = _MACOS_CODEX_FALLBACKS if codex_fallbacks is None else codex_fallbacks
    return runner.find_runner_binary(
        binary,
        platform=platform,
        codex_fallbacks=fallbacks,
    )


def _check_runners(cfg: config.Config | None) -> list[dict[str, Any]]:
    """Validate configured ``[runners.*]`` entries and check PATH availability (read-only)."""
    if cfg is None:
        return []
    runners_map, errors = runner.configured_runners(cfg)
    if not runners_map and not errors:
        return []

    issues: list[str] = list(errors)
    ready: list[str] = []
    missing: list[tuple[str, str]] = []

    for agent in sorted(runners_map):
        spec = runners_map[agent]
        try:
            runner.render_command(spec.command, {})
        except AtbError as exc:
            issues.append(f"runners.{agent}: {exc}")
            continue
        try:
            binary = _extract_runner_binary(spec.command)
        except ValueError as exc:
            issues.append(f"runners.{agent}: malformed command ({exc})")
            continue
        if _find_runner_binary(binary):
            ready.append(agent)
        else:
            missing.append((agent, binary))

    if issues:
        return [
            _check_entry(
                "runners",
                "WARN",
                "; ".join(issues),
                _RUNNERS_FIX_HINT,
            )
        ]

    if missing:
        missing_desc = ", ".join(f"{agent} ({binary})" for agent, binary in missing)
        if ready:
            msg = (
                f"{len(ready)}/{len(runners_map)} configured runner(s) ready on PATH "
                f"({', '.join(ready)}); missing from PATH: {missing_desc}"
            )
        else:
            msg = (
                f"{len(missing)} configured runner(s) not found on PATH: "
                f"{missing_desc}"
            )
        return [
            _check_entry(
                "runners",
                "INFO",
                msg,
                "install the runner CLI(s) onto PATH or update [runners.<agent>].command in .taskboard/config.toml",
            )
        ]

    return [
        _check_entry(
            "runners",
            "OK",
            f"{len(runners_map)} configured runner(s) ready on PATH: {', '.join(ready)}",
        )
    ]


def _check_hooks(repo_root: Path) -> dict[str, Any]:
    """Report status of optional atb git hooks without failing when absent."""
    try:
        status = hooks.hooks_status(repo_root)
    except AtbError as exc:
        return _check_entry("hooks", "WARN", f"cannot inspect git hooks: {exc}")
    installed = [
        name for name, info in status["hooks"].items() if info["installed"]
    ]
    if not installed:
        return _check_entry(
            "hooks",
            "INFO",
            "git scope/no-push hooks not installed (optional)",
            "run: atb hooks install",
        )
    non_exec = [
        name
        for name in installed
        if not status["hooks"][name]["executable"]
    ]
    if non_exec:
        return _check_entry(
            "hooks",
            "WARN",
            f"installed hook(s) not executable: {', '.join(non_exec)}",
            "run: atb hooks install",
        )
    return _check_entry(
        "hooks",
        "OK",
        f"{len(installed)} git hook(s) active: {', '.join(installed)}",
    )


def _check_gitignore(
    repo_root: Path, *, ignored: dict[str, bool] | None = None
) -> dict[str, Any]:
    """WARN when local-only .taskboard state could be committed by mistake."""
    rel = ".taskboard/notes/T001.jsonl"
    is_ignored = ignored[rel] if (ignored is not None and rel in ignored) else _is_path_gitignored(repo_root, rel)
    if is_ignored:
        return _check_entry(
            "gitignore", "OK", ".taskboard/notes/ is ignored by git"
        )
    return _check_entry(
        "gitignore",
        "WARN",
        ".taskboard/notes/ is not in .gitignore (atb note stores notes there)",
        "echo '.taskboard/notes/' >> .gitignore (atb init does this for new repos)",
    )


def _gitignored_paths(repo_root: Path, rel_paths: list[str]) -> dict[str, bool]:
    """Check multiple paths in ONE ``git check-ignore -z --stdin`` call."""
    if not rel_paths:
        return {}
    if len(rel_paths) == 1:
        return {rel_paths[0]: _is_path_gitignored(repo_root, rel_paths[0])}
    try:
        payload = ("\0".join(rel_paths) + "\0").encode("utf-8")
        proc = subprocess.run(
            ["git", "check-ignore", "-z", "--stdin"],
            cwd=str(repo_root),
            env=gitops.git_env(),
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
        if proc.returncode == 1:
            return {p: False for p in rel_paths}
        if proc.returncode == 0:
            raw_hits = {
                item.decode("utf-8", errors="replace")
                for item in proc.stdout.split(b"\0")
                if item
            }
            norm_hits = {item.rstrip("/") for item in raw_hits}
            return {
                p: (p in raw_hits or p.rstrip("/") in norm_hits)
                for p in rel_paths
            }
    except (OSError, subprocess.SubprocessError):
        pass
    return {p: _is_path_gitignored(repo_root, p) for p in rel_paths}


def _is_path_gitignored(repo_root: Path, rel_path: str) -> bool:
    """Return True if ``rel_path`` is ignored by git in ``repo_root``."""
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "-q", "--", rel_path],
            cwd=str(repo_root),
            env=gitops.git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
    except (OSError, subprocess.SubprocessError):
        pass
    gitignore = repo_root / ".gitignore"
    try:
        from . import storage

        text = storage._read_regular_bytes(
            gitignore, max_bytes=1024 * 1024
        ).decode("utf-8", errors="replace")
    except OSError:
        return False
    # Without Git, recognize the common directory and file rules only.
    directory, _, filename = rel_path.rpartition("/")
    accepted = {directory, f"{directory}/", ".taskboard/", ".taskboard/*"}
    if filename:
        suffix = Path(filename).suffix
        accepted.update({rel_path, f"{directory}/*", f"{directory}/*{suffix}", f"*{suffix}"})
    ignored = False
    for line in text.splitlines():
        pattern = line.strip()
        if pattern.removeprefix("!").removeprefix("/") in accepted:
            ignored = not pattern.startswith("!")
    return ignored


def _check_agent_runs_gitignore(
    repo_root: Path,
    cfg: config.Config | None,
    *,
    ignored: dict[str, bool] | None = None,
) -> dict[str, Any] | None:
    """WARN when ``.taskboard/agent-runs/`` exists (or ``[runners]`` is configured) and is not gitignored."""
    runs_dir = repo_root / ".taskboard" / "agent-runs"
    runs_exists = runs_dir.exists() or runs_dir.is_symlink()
    raw_runners = cfg.extra.get("runners") if cfg is not None else None
    has_runners = isinstance(raw_runners, dict) and bool(raw_runners)
    if not runs_exists and not has_runners:
        return None
    rel = ".taskboard/agent-runs/"
    is_ignored = ignored[rel] if (ignored is not None and rel in ignored) else _is_path_gitignored(repo_root, rel)
    if is_ignored:
        return _check_entry(
            "agent-runs",
            "OK",
            ".taskboard/agent-runs/ is ignored by git",
        )
    detail = (
        ".taskboard/agent-runs/ exists and is not ignored by git"
        if runs_exists
        else ".taskboard/agent-runs/ is not ignored by git ([runners] is configured)"
    )
    return _check_entry(
        "agent-runs",
        "WARN",
        detail,
        "add '.taskboard/agent-runs/' to .gitignore so runner logs are never committed",
    )


def _check_archive(repo_root: Path) -> dict[str, Any] | None:
    """Verify ``.taskboard/archive/`` is a real directory inside the repo and count sheets."""
    arch_dir = repo_root / ".taskboard" / "archive"
    if not arch_dir.exists() and not arch_dir.is_symlink():
        return None
    if arch_dir.is_symlink():
        return _check_entry(
            "archive",
            "FAIL",
            ".taskboard/archive must be a real directory, not a symlink",
            "replace .taskboard/archive with a real directory inside the repository",
        )
    if not arch_dir.is_dir():
        return _check_entry(
            "archive",
            "FAIL",
            ".taskboard/archive exists but is not a directory",
            "remove or rename .taskboard/archive so it can be a directory",
        )
    try:
        resolved_repo = repo_root.resolve()
        resolved_arch = arch_dir.resolve()
    except OSError as exc:
        return _check_entry(
            "archive",
            "FAIL",
            f"cannot resolve .taskboard/archive: {exc}",
            "check .taskboard/archive permissions and symlinks",
        )
    if not resolved_arch.is_relative_to(resolved_repo):
        return _check_entry(
            "archive",
            "FAIL",
            ".taskboard/archive resolves outside repository root",
            "ensure .taskboard/archive is a real directory inside the repository",
        )
    try:
        count = sum(
            1
            for path in arch_dir.glob("*.md")
            if not path.is_symlink() and path.is_file()
        )
    except OSError as exc:
        return _check_entry(
            "archive",
            "FAIL",
            f"cannot read .taskboard/archive: {exc}",
            "check .taskboard/archive directory permissions",
        )
    status = "OK" if count > 0 else "INFO"
    return _check_entry(
        "archive",
        status,
        f"{count} archived task sheet(s) in .taskboard/archive/",
    )


def _check_adapters() -> list[dict[str, Any]]:
    """One entry per session adapter: OK / INFO (store missing) / WARN (error).

    A broken or missing adapter is never a FAIL: observing sessions is
    optional, so it must not turn `atb doctor` red.
    """
    from . import adapters, cache

    items: list[dict[str, Any]] = []
    ro_cache = cache.open_cache(read_only=True)
    probe_since = datetime.now(timezone.utc) - timedelta(minutes=5)
    state = adapters.load_adapters()
    for failure in state.errors:
        items.append(
            _check_entry(
                f"adapter:{failure['adapter']}",
                "WARN",
                f"adapter failed to load: {failure['error']}",
                "fix or uninstall the plugin",
            )
        )
    for adapter in state.adapters:
        name = getattr(adapter, "name", type(adapter).__name__)
        try:
            available = bool(adapter.available())
        except Exception as exc:
            items.append(
                _check_entry(
                    f"adapter:{name}",
                    "WARN",
                    f"adapter error: {type(exc).__name__}: {exc}",
                    "the store may have changed; update atb",
                )
            )
            continue
        if not available:
            items.append(
                _check_entry(
                    f"adapter:{name}",
                    "INFO",
                    "store not found; adapter inactive",
                    "install the tool or point its ATB_*_HOME at the store",
                )
            )
            continue
        # Attribute lookup resolves a lazy parser, so wait for availability.
        try:
            probe = adapters._doctor_probe_for(adapter)
            if callable(probe):
                probe()
                detail = "store accessible; no conclusive error in sampled databases"
            else:
                for _ in adapters.iter_sessions(adapter, probe_since, ro_cache):
                    pass  # exhaust generators to surface read errors
                detail = "store found; sessions observable"
        except Exception as exc:
            items.append(
                _check_entry(
                    f"adapter:{name}",
                    "WARN",
                    f"adapter error: {type(exc).__name__}: {exc}",
                    "the store format may have changed; update atb",
                )
            )
            continue
        items.append(_check_entry(f"adapter:{name}", "OK", detail))
    return items


def _run_doctor_with_context(
    repo_root: Path, *, failures_only: bool = False, task_id: str | None = None,
    observed_branches: dict[Path, str] | None = None,
    worktrees_out: list[dict[str, str]] | None = None,
) -> tuple[dict[str, Any], int, config.Config | None, list[Sheet]]:
    """Run health checks once and also return the guarded config & valid sheets."""
    git_item = _check_git_version()
    local_branches = gitops.local_branch_names(cwd=repo_root)
    lower_branches = {name.lower() for name in local_branches} if local_branches is not None else None
    cfg_item, cfg = _check_config(
        repo_root, existing_branches=local_branches, lower_branches=lower_branches,
    )
    sheets_item, valid_sheets = _check_sheets(repo_root)

    worktree_entries: list[dict[str, str]] | None = None
    worktree_error: gitops.GitError | None = None
    caller_observed: dict[Path, str] = {}
    if observed_branches:
        for obs_path, obs_branch in observed_branches.items():
            if not obs_branch:
                continue
            caller_observed[obs_path] = obs_branch
            try:
                caller_observed[obs_path.resolve()] = obs_branch
            except OSError:
                pass
    merged_observed: dict[Path, str] | None = caller_observed or None
    if cfg is not None:
        try:
            worktree_entries = gitops.worktree_list(cwd=repo_root)
        except gitops.GitError as exc:
            worktree_error = exc
        if worktrees_out is not None and worktree_entries is not None:
            worktrees_out.extend(worktree_entries)
        if worktree_entries:
            _, repo_common, _ = config._checkout_info(repo_root)
            if repo_common is not None:
                inferred: dict[Path, str] = {}
                for entry in worktree_entries:
                    if entry.get("bare") or entry.get("prunable") or entry.get("detached"):
                        continue
                    wt_branch = entry.get("branch")
                    wt_path_raw = entry.get("path")
                    if not wt_branch or not wt_path_raw:
                        continue
                    try:
                        wt_path = Path(wt_path_raw).resolve()
                    except OSError:
                        continue
                    kind, common, _gitdir = config._checkout_info(wt_path)
                    if kind in ("main", "linked", "separate") and common == repo_common:
                        inferred[wt_path] = wt_branch
                if inferred:
                    if caller_observed:
                        inferred.update(caller_observed)
                    merged_observed = inferred

    # The review drawer reports only failures for its selected task. Sheet
    # and dependency validation above still covers the entire repository.
    active = valid_sheets
    if failures_only and task_id is not None:
        active = [s for s in valid_sheets if s.id == task_id]
    active_item = _check_active_tasks(
        active, cfg, repo_root, existing_branches=local_branches, lower_branches=lower_branches,
        observed_branches=merged_observed,
    )
    upstream_item = None if failures_only else _check_upstream(cfg, repo_root)
    # Neither GC suggestions nor optional session adapters can produce a FAIL.
    leftover_item = None if failures_only else _check_gc_leftovers(
        valid_sheets, cfg, repo_root, existing_branches=local_branches, lower_branches=lower_branches,
    )
    orphan_item = _check_orphan_worktrees(
        valid_sheets, cfg, repo_root,
        worktree_entries=worktree_entries, worktree_error=worktree_error,
    )
    if failures_only:
        gitignore_item = None
        agent_runs_item = None
    else:
        runs_dir = repo_root / ".taskboard" / "agent-runs"
        raw_runners = cfg.extra.get("runners") if cfg is not None else None
        need_agent_runs = (
            runs_dir.exists()
            or runs_dir.is_symlink()
            or (isinstance(raw_runners, dict) and bool(raw_runners))
        )
        ignore_targets = [".taskboard/notes/T001.jsonl"]
        if need_agent_runs:
            ignore_targets.append(".taskboard/agent-runs/")
        ignored_map = _gitignored_paths(repo_root, ignore_targets)
        gitignore_item = _check_gitignore(repo_root, ignored=ignored_map)
        agent_runs_item = _check_agent_runs_gitignore(repo_root, cfg, ignored=ignored_map)
    archive_item = _check_archive(repo_root)
    budget_item = _check_budgets(cfg)
    templates_item = _check_templates(cfg)
    runner_items = [] if failures_only else _check_runners(cfg)
    hooks_item = None if failures_only else _check_hooks(repo_root)
    adapter_items = [] if failures_only or not config.sessions_enabled(cfg) else _check_adapters()

    items = [
        git_item,
        cfg_item,
        sheets_item,
        active_item,
        *([upstream_item] if upstream_item is not None else []),
        *([leftover_item] if leftover_item is not None else []),
        orphan_item,
        *([gitignore_item] if gitignore_item is not None else []),
    ]
    if agent_runs_item is not None:
        items.append(agent_runs_item)
    if archive_item is not None:
        items.append(archive_item)
    items.extend([
        budget_item,
        templates_item,
    ])
    items.extend(runner_items)
    if hooks_item is not None:
        items.append(hooks_item)
    items.extend(adapter_items)
    has_fail = any(item["status"] == "FAIL" for item in items)
    has_warn = any(item["status"] == "WARN" for item in items)
    overall = "FAIL" if has_fail else ("WARN" if has_warn else "OK")
    exit_code = 1 if has_fail else 0
    return {
        "status": overall,
        "exit_code": exit_code,
        "checks": items,
    }, exit_code, cfg, valid_sheets


def _collect_dependencies() -> dict[str, Any]:
    """Inspect the running distribution or its own source tree only."""
    import tomllib
    from importlib import metadata

    from . import _fingerprint

    source = "importlib.metadata"
    try:
        requirements = metadata.requires("agent-taskboard") or []
    except (metadata.PackageNotFoundError, OSError, ValueError):
        source = "pyproject.toml"
        try:
            here = Path(__file__).resolve()
            pkg_root = here.parents[2]
            if (
                here != pkg_root / "src" / "agent_taskboard" / "doctor.py"
                or not (pkg_root / "src" / "agent_taskboard" / "__init__.py").is_file()
            ):
                raise ValueError("not a source checkout")
            raw = _fingerprint.read_regular_file(pkg_root, "pyproject.toml", max_bytes=64 * 1024)
            project = tomllib.loads(raw.decode("utf-8")).get("project")
            if not isinstance(project, dict) or project.get("name") != "agent-taskboard":
                raise ValueError("unexpected project")
            requirements = project.get("dependencies")
            if not isinstance(requirements, list) or not all(isinstance(d, str) for d in requirements):
                raise ValueError("invalid dependency list")
        except (OSError, ValueError, RecursionError, IndexError):
            return {"runtime_count": None, "runtime": [], "source": "unavailable"}

    # A direct reference may contain local paths, credentials or a private URL.
    runtime = []
    for requirement in requirements:
        name, _, marker = requirement.partition(";")
        if re.search(r"\bextra\s*==", marker):
            continue
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", name)
        runtime.append(match[1] if match else "unknown")
    return {"runtime_count": len(runtime), "runtime": runtime, "source": source}


def _web_asset_budget() -> dict[str, Any]:
    import gzip
    from importlib import resources

    web = resources.files("agent_taskboard").joinpath("web")
    files = {}
    css = ""
    for name in ("index.html", "app.js", "style.css", "locales/en.json", "locales/zh.json"):
        raw = web.joinpath(*name.split("/")).read_bytes()
        files[name] = {
            "raw_bytes": len(raw),
            "gzip_bytes": len(gzip.compress(raw, compresslevel=6)),
        }
        if name == "style.css":
            css = re.sub(r"/\*.*?\*/", "", raw.decode("utf-8"), flags=re.S)
    raw_bytes = sum(item["raw_bytes"] for item in files.values())
    gzip_bytes = sum(item["gzip_bytes"] for item in files.values())
    # Count active standard declarations once, excluding @supports and WebKit aliases.
    filters = re.findall(r"[{;]\s*backdrop-filter\s*:\s*([^;}]+)", css, re.I)
    return {
        "raw_bytes": raw_bytes,
        "gzip_bytes": gzip_bytes,
        "savings_pct": round(100 * (raw_bytes - gzip_bytes) / raw_bytes, 1) if raw_bytes else 0.0,
        "files": files,
        "backdrop_filter_count": sum(
            not re.fullmatch(r"none\s*(!important\s*)?", value.strip(), re.I) for value in filters
        ),
        "idle_animation_count": len(re.findall(
            r"@(?:-webkit-)?keyframes\s+(?:liquidDrift|livePulse)\b", css
        )),
    }


def _startup_modules() -> dict[str, Any]:
    """One isolated interpreter, with a fresh package import for every entry point."""
    import json

    # Probe adapters first so other entry points cannot warm sqlite3.
    names = ("adapters_load", "mcp_server", "mcp_scan", "cli_parser", "top_tui")
    result: dict[str, Any] = dict.fromkeys(names)
    result["sqlite3_loaded"] = None
    result["latency_ms"] = dict.fromkeys(names)
    probe = """
import importlib, json, sys, time
sys.path.insert(0, sys.argv[1])
results = {}
for name in sys.argv[2:]:
    for key in tuple(sys.modules):
        if key == 'agent_taskboard' or key.startswith('agent_taskboard.'):
            del sys.modules[key]
    start = time.perf_counter()
    module_name = {'cli_parser': 'cli', 'adapters_load': 'adapters'}.get(name, name)
    module = importlib.import_module('agent_taskboard.' + module_name)
    if name == 'cli_parser':
        module.build_parser()
    elif name == 'adapters_load':
        module.load_adapters()
        results['sqlite3_loaded'] = 'sqlite3' in sys.modules or '_sqlite3' in sys.modules
    elapsed = round(1000 * (time.perf_counter() - start), 2)
    results[name] = [sum(k.startswith('agent_taskboard.') for k in sys.modules), elapsed]
print(json.dumps(results))
"""
    try:
        # No cwd, sitecustomize or ambient PYTHONPATH on the import path.
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", probe, str(Path(__file__).resolve().parents[1]), *names],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", timeout=5, check=True,
        )
        measured = json.loads(proc.stdout)
        for name in names:
            count, elapsed = measured[name]
            if type(count) is int and type(elapsed) in (int, float):
                result[name] = count
                result["latency_ms"][name] = elapsed
        if isinstance(measured.get("sqlite3_loaded"), bool):
            result["sqlite3_loaded"] = measured["sqlite3_loaded"]
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        pass  # Advisory only. Never echo child output or host paths.
    return result


def _process_budget() -> dict[str, Any]:
    rss = None
    if sys.platform in ("darwin", "linux"):
        try:
            import resource

            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            if sys.platform == "darwin":
                rss //= 1024
        except (ImportError, OSError):
            pass
    return {"python_version": sys.version.split()[0], "rss_kb": rss}


def collect_runtime_budget(repo_root: Path) -> dict[str, Any]:
    """Read local package and polling costs without changing health or exit status."""
    from . import _fingerprint

    cfg = _fingerprint.safe_load_config(repo_root, config.Config(repo_root=repo_root))
    trusted_git = _fingerprint.resolve_trusted_git(repo_root)
    fp = _fingerprint.repo_fingerprint(repo_root, cfg, trusted_git=trusted_git)
    try:
        assets = _web_asset_budget()
    except (OSError, UnicodeError):
        assets = None
    return {
        "dependencies": _collect_dependencies(),
        "web_assets": assets,
        "startup_modules": _startup_modules(),
        "fingerprint": {"active": fp is not None, "entries": len(fp or ())},
        "process": _process_budget(),
    }


def _render_runtime_budget(budget: dict[str, Any]) -> list[str]:
    lines = ["", "Runtime Budget (Lightweight Audit)"]
    count = budget["dependencies"]["runtime_count"]
    deps = "unavailable" if count is None else str(count)
    if count == 0:
        deps += " (Python stdlib + git)"
    lines.append(f"Runtime dependencies: {deps}")
    web = budget["web_assets"]
    if web is None:
        lines.append("Web Console bundle: unavailable")
    else:
        lines.append(
            f"Web Console bundle: {web['raw_bytes'] / 1024:.1f} KB raw -> "
            f"{web['gzip_bytes'] / 1024:.1f} KB gzip (-{web['savings_pct']:.1f}%)"
            f" · backdrop-filter: {web['backdrop_filter_count']}/5"
            f" · idle animations: {web['idle_animation_count']}"
        )
    startup = budget["startup_modules"]
    imports = [
        f"{name.removesuffix('_parser')}={startup[name] if startup[name] is not None else 'unavailable'}"
        for name in ("mcp_server", "mcp_scan", "cli_parser", "top_tui")
    ]
    adapters = startup.get("adapters_load")
    imports.append(f"adapters={adapters if adapters is not None else 'unavailable'}")
    sqlite = startup.get("sqlite3_loaded")
    if sqlite is not None:
        imports.append("sqlite3=loaded" if sqlite else "sqlite3=deferred")
    lines.append("Lazy imports: " + " · ".join(imports))
    fp = budget["fingerprint"]
    lines.append(
        f"Idle fingerprint: active ({fp['entries']} entries, 0 git forks)"
        if fp["active"] else "Idle fingerprint: inactive (full scans)"
    )
    rss = budget["process"]["rss_kb"]
    if rss is not None:
        lines.append(f"Process RSS: {rss / 1024:.1f} MB")
    return lines


def run_doctor(
    repo_root: Path, *, failures_only: bool = False, task_id: str | None = None,
    include_perf: bool = False, observed_branches: dict[Path, str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Run health checks. Review callers may skip expensive advisory-only probes."""
    payload, exit_code, _cfg, _sheets = _run_doctor_with_context(
        repo_root, failures_only=failures_only, task_id=task_id, observed_branches=observed_branches,
    )
    if include_perf:
        payload["runtime_budget"] = collect_runtime_budget(repo_root)
    return payload, exit_code


def render_doctor(result: dict[str, Any]) -> str:
    """Render one check per line with OK/WARN/FAIL status, detail, and hint."""
    lines: list[str] = []
    for item in result["checks"]:
        hint = f" (hint: {item['hint']})" if item.get("hint") else ""
        lines.append(
            f"{item['status']:<4}  {item['name']}: {item['message']}{hint}"
        )
    if "runtime_budget" in result:
        lines.extend(_render_runtime_budget(result["runtime_budget"]))
    return "\n".join(lines)
