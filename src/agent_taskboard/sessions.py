"""Gather agent sessions and map them to tasks.

The single place that owns the sessions → tasks relationship, shared by
``atb sessions``, per-task token usage, ``atb stats`` and the console. It
never writes anything: adapters are read-only observers.
"""

from __future__ import annotations

import math
import ntpath
import os
import posixpath
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import adapters, config
from .adapters.base import USAGE_KEYS
from .paths import is_host_abs
from .sheet import TASK_ID_RE, Sheet

if TYPE_CHECKING:
    from .cache import ParseCache

_CACHE_UNSET: Any = object()


def collect_sessions(
    since,
    adapter_filter: str | None,
    *,
    cache: ParseCache | None = _CACHE_UNSET,
) -> tuple[list, list[dict]]:
    """Gather sessions from every adapter; one adapter failing never stops.

    When ``cache`` is omitted, opens the shared per-file parse cache (unless
    ``ATB_NO_CACHE=1``) and flushes dirty records without pruning so windowed
    queries like ``atb sessions`` and ``atb serve`` stay fast without erasing
    older ``atb export`` cache entries. Passing ``cache=None`` explicitly
    disables caching.
    """
    if not config.sessions_enabled():
        return [], []
    owned_cache = False
    if cache is _CACHE_UNSET:
        from . import cache as cache_mod

        cache = cache_mod.open_cache(enabled=True)
        owned_cache = cache is not None
    state = adapters.load_adapters(only=adapter_filter)
    collected: list = []
    entries: list[dict] = []
    try:
        for error in state.errors:
            entries.append({
                "name": error["adapter"],
                "available": False,
                "error": f"failed to load: {error['error']}",
                "count": 0,
            })
        for adapter in state.adapters:
            entry = {
                "name": adapter.name,
                "available": False,
                "error": None,
                "count": 0,
            }
            try:
                entry["available"] = bool(adapter.available())
            except Exception as exc:  # adapter bugs must not break the page
                entry["error"] = f"{type(exc).__name__}: {exc}"
            if entry["available"] and entry["error"] is None:
                try:
                    for session in adapters.iter_sessions(adapter, since, cache):
                        collected.append(session)
                        entry["count"] += 1
                except Exception as exc:
                    entry["error"] = f"{type(exc).__name__}: {exc}"
            if cache is not None and not owned_cache:
                if entry["available"] and entry["error"] is None:
                    cache.mark_adapter_complete(adapter.name)
                else:
                    cache.mark_adapter_incomplete(adapter.name)
            entries.append(entry)
    finally:
        if owned_cache and cache is not None:
            cache.flush()
            cache.enable_late_flush()
    return collected, entries


class _Worktrees(list):
    """A list for legacy three-argument consumers, including the HTTP console."""

    def __init__(self, root: Path):
        from .checks import RegisteredWorktrees

        super().__init__()
        self.repo_root = root.resolve()
        self.registry = RegisteredWorktrees(self.repo_root)
        self.by_id: dict[str, Path] = {}
        self.verified: dict[str, bool] = {}
        self.cwd_cache: dict[str, Path] = {}

    def canonical_cwd(self, value: str) -> Path:
        if value not in self.cwd_cache:
            self.cwd_cache[value] = Path(value).resolve()
        return self.cwd_cache[value]

    def registered(self, task_id: str) -> bool:
        if task_id not in self.verified:
            self.verified[task_id] = self.registry.contains(self.by_id[task_id])
        return self.verified[task_id]


def _with_root(worktrees, repo_root):
    """Also verify path evidence for callers supplying an ordinary list."""
    if isinstance(worktrees, _Worktrees) or repo_root is None:
        return worktrees
    prepared = _Worktrees(repo_root)
    for path, task_id in worktrees:
        prepared.by_id[task_id] = path.resolve()
        if prepared.registered(task_id):
            prepared.append((prepared.by_id[task_id], task_id))
    return prepared


def session_task_maps(
    cfg: config.Config, sheets: list[Sheet]
) -> tuple[list[tuple[Path, str]], dict[str, str]]:
    """Worktree paths and branches of started tasks, for session mapping."""
    from . import checks

    worktrees = _Worktrees(cfg.repo_root)
    branches: dict[str, str] = {}
    for sheet in sheets:
        if not sheet.branch:
            continue
        try:
            path = checks.resolve_worktree(cfg, sheet).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        worktrees.by_id[sheet.id] = path
        if worktrees.registered(sheet.id):
            worktrees.append((path, sheet.id))
        branches.setdefault(sheet.branch, sheet.id)
    worktrees.sort(key=lambda item: (-len(item[0].parts), item[1]))
    return worktrees, branches


def _locality(session, worktrees, repo_root) -> tuple[str, str | None]:
    """Return the cwd locality and any direct worktree match, independent of branch."""
    if not session.cwd:
        return "unknown", None
    prepared = isinstance(worktrees, _Worktrees)
    try:
        if is_host_abs(session.cwd):
            cwd = worktrees.canonical_cwd(session.cwd) if prepared else Path(session.cwd).resolve()
            for path, task_id in worktrees:
                if cwd.is_relative_to(path if prepared else path.resolve()):
                    return "local", task_id
            if prepared and any(cwd.is_relative_to(path) and not worktrees.registered(tid)
                                for tid, path in worktrees.by_id.items()):
                return "foreign", None
            root = worktrees.repo_root if prepared else repo_root
            if root is None:
                return "unknown", None
            if cwd.is_relative_to(root if prepared else root.resolve()):
                return "local", None
    except (OSError, RuntimeError, ValueError):
        pass
    return ("foreign" if prepared or repo_root is not None else "unknown"), None


def session_evidence(
    session, worktrees, branches, repo_root=None, *, allowed_roots=None,
    path_cache=None, ignored_roots=None,
) -> tuple[str | None, bool, bool]:
    """Keep foreign cwd and foreign path evidence distinct for CLI reporting."""
    locality, task = _locality(session, worktrees, repo_root)
    if locality == "foreign":
        return None, True, False
    if not task and session.branch:
        task = branches.get(session.branch)
    if not session.cwd:
        if allowed_roots is None:
            root = getattr(worktrees, "repo_root", repo_root)
            if root is not None or worktrees:
                allowed_roots = evidence_roots(
                    ([root] if root else []) + [path for path, _ in worktrees]
                )
        if allowed_roots is not None and has_off_repo_evidence(
            session, allowed_roots, path_cache, ignored_roots=ignored_roots
        ):
            return None, False, True
    return task, False, False


def session_mapping(session, worktrees, branches, repo_root=None) -> tuple[str | None, bool]:
    """Return a direct task match and whether the session has a foreign cwd."""
    if not session.cwd and (not session.branch or session.branch not in branches):
        # Direct mapping cannot succeed. Leave lazy events for segmentation.
        return None, False
    return session_evidence(session, _with_root(worktrees, repo_root), branches, repo_root)[:2]


def map_session_to_task(
    session, worktrees: list[tuple[Path, str]], branches: dict[str, str],
    *, repo_root: Path | None = None,
) -> str | None:
    """Prefer a task checkout. Only trust branch names within this repository."""
    return session_mapping(session, worktrees, branches, repo_root)[0]


def sessions_for_task(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    task_id: str,
    *,
    since,
) -> list:
    """Every session mapped to ``task_id`` (read-only)."""
    if not config.sessions_enabled(cfg):
        return []
    collected, _entries = collect_sessions(since, None)
    worktrees, branches = session_task_maps(cfg, sheets)
    return [
        session
        for session in collected
        if map_session_to_task(session, worktrees, branches, repo_root=repo_root) == task_id
    ]


# --------------------------------------------------------------------------- #
# segmenting long sessions across tasks
# --------------------------------------------------------------------------- #

#: How a session segment was attributed.
BASIS_WORKTREE = "worktree"
BASIS_COMMAND = "command"
BASIS_TIME_WINDOW = "time_window"

#: `atb start T001` / `atb check T002` ... in tool calls or messages.
ATB_COMMAND_RE = re.compile(
    r"\batb\s+(?:start|check|review|sync|done|prompt|note|run|show|diff|pr)\s+"
    rf"(?P<id>{TASK_ID_RE.pattern})(?![\w-])"
)

# Start at a token boundary, never in the middle of another absolute path.
_PATH_START = re.compile(r"(?:[A-Za-z]:[\\/]|(?i:file://)|~[\\/]|/|\\\\)")
# Consume disjoint runs, including incomplete quotes in transcript fragments.
# A gap between runs is an unescaped word boundary.
_SHELL_FAST = re.compile(
    r"""['"]"""
    r"""|(?i:file://(?:\\[^\r\n]|[^\s"'\\<>|;&)]++)++)"""
    r"""|(?:[^\s"'\\<>;|&(),\[\]{}`]++|\\[^\r\n]?+)++"""
)
_PATH_KEY = re.compile(r"[\w.-]+(?:=|:(?!//))")
_WINDOWS_PATH = re.compile(r"(?:^|(?<=[=:]))(?:[A-Za-z]:[\\/]|~\\|\\\\)")
_SHELL_SEPARATOR = re.compile(r"""[\s<>=:;|&(),'"]""")
_LEADING_PATH_CMD = re.compile(
    r"""^[^\s'"`$;|&<>]+(?:[;|<>]|&&|&(?!\S)|\s+(?:&&|\|\||[;|&]))"""
)
_HEREDOC_OP = re.compile(
    r"""(?<!<)<<(-?)[ \t]*(?:'([^'\r\n]+)'|"([^"\r\n]+)"|([^\s<>;|&()'"`]+))"""
)
_CONTRACTION_SUFFIX = re.compile(r"'(?:s|t|re|ve|ll|d|m)(?![A-Za-z0-9_])", re.IGNORECASE)
_MAX_SHELL_DEPTH = 64
# A following word, ",part/..." or " - part/..." may extend a directory
# name. Match at the token end without copying or scanning the entire suffix.
_PATH_EXTENSION = re.compile(
    r"[ \t]+(?![A-Za-z]:[/\\])[^\s/\\|;&<>,)\]}\"'-]"
    r"|(?:,|[ \t]+-[ \t]++)(?![ \t]*(?:[A-Za-z]:[/\\]|[/\\]))"
    r"[^\"'<>|;)\]}\r\n=,/\\]+[/\\]"
)


def _is_contraction_apostrophe(text: str, idx: int) -> bool:
    if idx <= 0 or not (text[idx - 1].isascii() and text[idx - 1].isalpha()):
        return False
    m = _CONTRACTION_SUFFIX.match(text, idx)
    if not m:
        return False
    if m.end() < len(text) and text[m.end()] == "'":
        return False
    # English contraction stems are short ASCII words, never KEY=value tokens.
    k = idx - 1
    limit = max(-1, idx - 25)
    while k > limit and text[k] not in " \t\r\n;|&()<>'\"`":
        if text[k] == "=":
            return False
        k -= 1
    return k == -1 or text[k] in " \t\r\n;|&()<>'\"`"


def _heredoc_is_shell_exec(clause: str) -> bool:
    """True when a shell clause runs a POSIX shell reading commands from stdin."""
    at_cmd = True
    state = ""
    is_shell = False
    shell_has_c = False
    prev_adapter = False
    current_cmd = ""
    for word, quoted, first_quote, _start, _end, _ in _shell_words(
        clause, for_match=False, skip_comments=True
    ):
        was_adapter = prev_adapter
        prev_adapter = False
        if state == "adapter_shell":
            if not quoted and len(word) > 1 and word[0] in ("-", "+"):
                state = "shell"
                is_shell = True
            elif word.startswith(("cmd=", "command=")) and first_quote != 0:
                state = ""
                is_shell = False
                at_cmd = True
            else:
                state = ""
                is_shell = False
                continue
        if state == "env_val":
            state = "env"
            continue
        if state == "env":
            if word == "--":
                state = ""
                at_cmd = True
                continue
            if word in ("-C", "--chdir", "--unset", "-S", "--split-string"):
                state = "env_val"
                continue
            if word.startswith("-") or _ENV_ASSIGN_RE.match(word):
                continue
            state = ""
            at_cmd = True
        elif state == "wrapper":
            if word == "--":
                state = ""
                at_cmd = True
                continue
            if word.startswith("-"):
                continue
            state = ""
            at_cmd = True
        elif state == "shell_opt_val":
            state = "shell"
            continue
        elif state == "shell":
            if word in ("--", "-"):
                state = ""
                continue
            if word in _SHELL_VAL_OPTS:
                state = "shell_opt_val"
                continue
            if word.startswith("--"):
                continue
            if len(word) > 1 and word[0] in ("-", "+"):
                if word[0] == "-" and "c" in word[1:]:
                    shell_has_c = True
                if word[-1] in ("o", "O"):
                    state = "shell_opt_val"
                continue
            state = ""
            continue

        if (
            was_adapter
            and word.startswith(("cmd=", "command="))
            and first_quote != 0
            and current_cmd not in ("echo", "printf", "grep", "rg")
        ):
            rest = word.split("=", 1)[1]
            is_shell = False
            shell_has_c = False
            state = ""
            if not rest or (_ENV_ASSIGN_RE.match(rest) and not _PATH_START.match(rest)):
                at_cmd = True
                current_cmd = ""
                continue
            word = rest
            at_cmd = True
        elif not at_cmd:
            if not quoted and word.lower() in _ADAPTER_CMD_PREFIXES:
                prev_adapter = True
            continue

        if _ENV_ASSIGN_RE.match(word) and not _PATH_START.match(word):
            continue
        if not quoted and word.lower() in _ADAPTER_CMD_PREFIXES:
            prev_adapter = True
            if word.lower() == "bash":
                state = "adapter_shell"
                at_cmd = False
                current_cmd = ""
            continue
        tool = _normalize_cmd_name(word)
        if tool in _SHELL_PREFIX_WORDS:
            continue
        if tool == "env":
            state = "env"
            at_cmd = False
            current_cmd = "env"
        elif tool in ("command", "builtin"):
            state = "wrapper"
            at_cmd = False
            current_cmd = ""
        elif tool in _POSIX_SHELLS:
            is_shell = True
            state = "shell"
            at_cmd = False
            current_cmd = tool
        else:
            is_shell = False
            at_cmd = False
            current_cmd = tool
    return (is_shell or state == "adapter_shell") and not shell_has_c


_PASSTHROUGH_PIPE_CMDS = frozenset({"cat", "tee", "head", "tail"})


def _clause_first_cmd(clause: str) -> str:
    """Return normalized primary command name for a shell clause (for pipe checks)."""
    at_cmd = True
    state = ""
    prev_adapter = False
    for word, quoted, first_quote, _start, _end, _ in _shell_words(
        clause, for_match=False, skip_comments=True
    ):
        was_adapter = prev_adapter
        prev_adapter = False
        if state == "env_val":
            state = "env"
            continue
        if state == "env":
            if word == "--":
                state = ""
                at_cmd = True
                continue
            if word in ("-C", "--chdir", "--unset", "-S", "--split-string"):
                state = "env_val"
                continue
            if word.startswith("-") or _ENV_ASSIGN_RE.match(word):
                continue
            state = ""
            at_cmd = True
        elif state == "wrapper":
            if word == "--":
                state = ""
                at_cmd = True
                continue
            if word.startswith("-"):
                continue
            state = ""
            at_cmd = True
        if was_adapter and word.startswith(("cmd=", "command=")) and first_quote != 0:
            rest = word.split("=", 1)[1]
            if not rest or (_ENV_ASSIGN_RE.match(rest) and not _PATH_START.match(rest)):
                at_cmd = True
                continue
            word = rest
            at_cmd = True
        elif not at_cmd:
            if not quoted and word.lower() in _ADAPTER_CMD_PREFIXES:
                prev_adapter = True
            continue
        if _ENV_ASSIGN_RE.match(word) and not _PATH_START.match(word):
            continue
        if not quoted and word.lower() in _ADAPTER_CMD_PREFIXES:
            prev_adapter = True
            continue
        tool = _normalize_cmd_name(word)
        if tool in _SHELL_PREFIX_WORDS:
            continue
        if tool == "env":
            state = "env"
            at_cmd = False
            continue
        if tool in ("command", "builtin"):
            state = "wrapper"
            at_cmd = False
            continue
        return tool
    return ""


def _split_heredocs(command: str) -> tuple[str, list[tuple[str, bool, bool]]]:
    """Separate POSIX heredoc bodies from executable shell lines in O(n) time."""
    if "<<" not in command or "\n" not in command:
        return command, []
    lines = command.splitlines(keepends=True)
    cmd_lines: list[str] = []
    bodies: list[tuple[str, bool, bool]] = []
    i = 0
    total = len(lines)
    quote = ""
    arith_depth = 0
    while i < total:
        line = lines[i]
        cmd_lines.append(line)
        i += 1
        # Track quotes and ((...)) arithmetic across lines so << inside them is ignored.
        j = 0
        llen = len(line)
        clause_start = 0
        clause_parts: list[str] = []
        # Each pending entry: (delim, strip_tabs, quoted_delim, is_stdin)
        clause_pending: list[list] = []
        clause_cursor = 0
        line_clauses: list[tuple[str, list[list], str]] = []

        def _finish_clause(end_idx: int, sep_after: str) -> None:
            nonlocal clause_start, clause_cursor
            clause_parts.append(line[clause_cursor:end_idx])
            clause_text = " ".join(clause_parts)
            line_clauses.append((clause_text, list(clause_pending), sep_after))
            clause_pending.clear()
            clause_parts.clear()
            clause_start = end_idx
            clause_cursor = end_idx

        while j < llen:
            ch = line[j]
            if quote == "'":
                if ch == "'":
                    quote = ""
                j += 1
                continue
            if ch == "\\":
                j += 2
                continue
            if quote == '"':
                if ch == '"':
                    quote = ""
                j += 1
                continue
            if ch == "'":
                if not _is_contraction_apostrophe(line, j):
                    quote = "'"
                j += 1
                continue
            if ch == '"':
                quote = '"'
                j += 1
                continue
            if ch == "#" and arith_depth == 0 and (j == 0 or line[j - 1] in " \t;|&("):
                _finish_clause(j, "")
                break
            if ch == "(" and j + 1 < llen and line[j + 1] == "(":
                arith_depth += 1
                j += 2
                continue
            if arith_depth > 0 and ch == ")" and j + 1 < llen and line[j + 1] == ")":
                arith_depth -= 1
                j += 2
                continue
            if arith_depth == 0 and ch in ";|&(":
                # Keep FD duplication like 2>&1 / <&0 inside the same shell clause.
                if ch == "&" and j > 0 and line[j - 1] in "><":
                    j += 1
                    continue
                if ch == "|" and j + 1 < llen and line[j + 1] == "|":
                    _finish_clause(j, "||")
                    j += 2
                    clause_start = j
                    clause_cursor = j
                    continue
                if ch == "|" and j + 1 < llen and line[j + 1] == "&":
                    _finish_clause(j, "|")
                    j += 2
                    clause_start = j
                    clause_cursor = j
                    continue
                _finish_clause(j, ch)
                j += 1
                clause_start = j
                clause_cursor = j
                continue
            if arith_depth == 0 and ch == "<":
                if j + 1 < llen and line[j + 1] == "<":
                    m = _HEREDOC_OP.match(line, j)
                    if m:
                        fd_start = j
                        while fd_start > clause_cursor and line[fd_start - 1].isdigit():
                            fd_start -= 1
                        if fd_start < j and (
                            fd_start == clause_cursor or line[fd_start - 1] in " \t;|&("
                        ):
                            fd = line[fd_start:j]
                            cut = fd_start
                        else:
                            fd = ""
                            cut = j
                        clause_parts.append(line[clause_cursor:cut])
                        clause_cursor = m.end()
                        is_stdin = fd in ("", "0")
                        if is_stdin:
                            for entry in clause_pending:
                                entry[3] = False
                        strip_tabs = bool(m[1])
                        if m[2] is not None:
                            clause_pending.append([m[2], strip_tabs, True, is_stdin])
                        elif m[3] is not None:
                            clause_pending.append([m[3], strip_tabs, True, is_stdin])
                        else:
                            raw_delim = m[4]
                            quoted_delim = "\\" in raw_delim
                            delim = re.sub(r"\\(.)", r"\1", raw_delim) if quoted_delim else raw_delim
                            clause_pending.append([delim, strip_tabs, quoted_delim, is_stdin])
                        j = m.end()
                        continue
                # A later stdin redirection (<file or 0<file or <<<word) overrides earlier stdin heredocs.
                fd_start = j
                while fd_start > clause_cursor and line[fd_start - 1].isdigit():
                    fd_start -= 1
                if fd_start < j and (
                    fd_start == clause_cursor or line[fd_start - 1] in " \t;|&("
                ):
                    fd = line[fd_start:j]
                else:
                    fd = ""
                if fd in ("", "0"):
                    for entry in clause_pending:
                        entry[3] = False
                if j + 2 < llen and line[j + 1] == "<" and line[j + 2] == "<":
                    j += 3
                    continue
            j += 1
        else:
            _finish_clause(llen, "")
        specs: list[tuple[str, bool, bool, bool]] = []
        for idx, (clause_text, pending_list, sep_after) in enumerate(line_clauses):
            if not pending_list:
                continue
            exec_stdin = _heredoc_is_shell_exec(clause_text)
            if (
                not exec_stdin
                and sep_after == "|"
                and idx + 1 < len(line_clauses)
                and _clause_first_cmd(clause_text) in _PASSTHROUGH_PIPE_CMDS
                and _heredoc_is_shell_exec(line_clauses[idx + 1][0])
            ):
                exec_stdin = True
            for delim, strip_tabs, quoted_delim, is_stdin in pending_list:
                specs.append((delim, strip_tabs, quoted_delim, exec_stdin and is_stdin))
        for delim, strip_tabs, quoted_delim, exec_body in specs:
            body_lines: list[str] = []
            while i < total:
                bline = lines[i]
                i += 1
                stripped = bline.rstrip("\r\n")
                if strip_tabs:
                    stripped = stripped.lstrip("\t")
                if stripped == delim:
                    break
                body_lines.append(bline)
            if body_lines:
                bodies.append(("".join(body_lines), quoted_delim, exec_body))
    return "".join(cmd_lines), bodies


def _extract_cmd_subst(raw: str):
    """Yield executable $(...) and `...` command substitutions from double quotes."""
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and i + 1 < n and raw[i + 1] == "(":
            if i + 2 < n and raw[i + 2] == "(":
                i += 3
                continue
            start = i + 2
            i = start
            depth = 1
            quote = ""
            while i < n and depth > 0:
                c = raw[i]
                if quote == "'":
                    if c == "'":
                        quote = ""
                elif c == "\\":
                    i += 2
                    continue
                elif quote == '"':
                    if c == '"':
                        quote = ""
                elif c in ("'", '"'):
                    quote = c
                elif c == "#" and (i == start or raw[i - 1] in " \t;|&()\n\r`{"):
                    while i < n and raw[i] not in "\r\n":
                        i += 1
                    continue
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            inner = raw[start:i]
            if inner:
                yield inner
            if i < n and raw[i] == ")":
                i += 1
            continue
        if ch == "`":
            start = i + 1
            i = start
            parts: list[str] = []
            while i < n and raw[i] != "`":
                if raw[i] == "\\" and i + 1 < n and raw[i + 1] in ("\\", "`", "$", '"'):
                    parts.append(raw[i + 1])
                    i += 2
                else:
                    parts.append(raw[i])
                    i += 1
            inner = "".join(parts)
            if inner:
                yield inner
            if i < n and raw[i] == "`":
                i += 1
            continue
        i += 1


def _scan_double_quote(
    text: str, start: int, last_dq: int, last_rparen: int, budget: list[int]
) -> tuple[str, int, bool]:
    """Scan a double-quoted token, keeping nested $(..."..."...) intact."""
    n = len(text)
    if start < last_dq and budget[0] > 0:
        i = start + 1
        # Stack entries: '"' (inside double quote), 's' (inside $(...) parens),
        # "'" (single quote inside $(...)), '(' (nested parens inside $(...)).
        stack = ['"']
        steps = 0
        while i < n and stack:
            ch = text[i]
            top = stack[-1]
            if top == "'":
                if ch == "'":
                    stack.pop()
                i += 1
            elif ch == "\\":
                i += 2 if i + 1 < n else 1
            elif top == '"':
                if ch == '"':
                    stack.pop()
                    i += 1
                elif (
                    ch == "$"
                    and i + 1 < n
                    and text[i + 1] == "("
                    and not (i + 2 < n and text[i + 2] == "(")
                    and i < last_rparen
                ):
                    stack.append("s")
                    i += 2
                else:
                    i += 1
            else:
                if ch in ("'", '"'):
                    stack.append(ch)
                    i += 1
                elif ch == "#" and (i == 0 or text[i - 1] in " \t;|&()\n\r`{"):
                    while i < n and text[i] not in "\r\n":
                        i += 1
                elif ch == "(":
                    stack.append("(")
                    i += 1
                elif ch == ")":
                    stack.pop()
                    i += 1
                else:
                    i += 1
            steps += 1
            if not stack:
                return text[start + 1:i - 1], i, False
        budget[0] -= steps
    # Dangling double quote: stop at newline (ignoring multiline nesting).
    i = start + 1
    while i < n and text[i] not in "\r\n":
        if text[i] == "\\":
            if i + 1 < n and text[i + 1] not in "\r\n":
                i += 2
            else:
                i += 1
        elif text[i] == '"':
            return text[start + 1:i], i + 1, False
        else:
            i += 1
    return text[start + 1:i], i, True


def _shell_words(text: str, *, for_match: bool, skip_comments: bool = False):
    """Join adjacent shell fragments, preserving native Windows separators."""
    parts = []
    subst_parts = []
    cur_len = 0
    end = 0
    start = 0
    quoted = False
    first_quote = -1
    pos = 0
    n = len(text)
    last_dq = text.rfind('"')
    last_rparen = text.rfind(")")
    dq_budget = [2 * n]
    next_nl = 0 if "\n" in text else -1
    next_cr = 0 if "\r" in text else -1
    prev_unquoted_lower = ""

    def _next_eol(after: int) -> int:
        nonlocal next_nl, next_cr
        if next_nl != -1 and next_nl <= after:
            next_nl = text.find("\n", after + 1)
        if next_cr != -1 and next_cr <= after:
            next_cr = text.find("\r", after + 1)
        if next_nl == -1:
            return next_cr
        if next_cr == -1:
            return next_nl
        return next_cr if next_cr < next_nl else next_nl

    while pos < n:
        match = _SHELL_FAST.search(text, pos)
        if not match:
            break
        mstart = match.start()
        mend = match.end()
        ch = text[mstart]
        prev_token = (
            "".join(parts).lower()
            if parts and mstart != end and not quoted
            else ("" if parts else prev_unquoted_lower)
        )
        is_adapter_leading_comment = (
            skip_comments
            and prev_token in _ADAPTER_CMD_PREFIXES
            and ch in ("c", "C")
            and match[0].startswith(("cmd=#", "command=#"))
        )
        if (
            skip_comments
            and (
                (ch == "#" and (mstart == 0 or text[mstart - 1] in " \t;|&()\n\r`{"))
                or is_adapter_leading_comment
            )
        ):
            if parts:
                yield "".join(parts), quoted, first_quote, start, end, tuple(subst_parts)
                parts.clear()
                subst_parts.clear()
                cur_len = 0
                quoted = False
                first_quote = -1
            prev_unquoted_lower = ""
            eol = _next_eol(mstart)
            if eol == -1:
                break
            pos = eol
            continue
        part = None
        is_double = False
        dangling = False
        if ch == "'":
            if _is_contraction_apostrophe(text, mstart):
                # Keep prose contractions (I'll, don't, it's) from swallowing later quotes.
                part = None
                mend = mstart + 1
            else:
                close = text.find("'", mstart + 1)
                if close != -1:
                    part = text[mstart + 1:close]
                    mend = close + 1
                else:
                    eol = _next_eol(mstart)
                    end_q = n if eol == -1 else eol
                    part = text[mstart + 1:end_q]
                    mend = end_q
                    dangling = True
        elif ch == '"':
            part, mend, dangling = _scan_double_quote(text, mstart, last_dq, last_rparen, dq_budget)
            is_double = True
        pos = mend
        if parts and (mstart != end or dangling):
            word_out = "".join(parts)
            yield word_out, quoted, first_quote, start, end, tuple(subst_parts)
            prev_unquoted_lower = "" if quoted else word_out.lower()
            parts.clear()
            subst_parts.clear()
            cur_len = 0
            quoted = False
            first_quote = -1
        if not parts:
            start = mstart
        if part is not None:
            if first_quote < 0:
                first_quote = cur_len
            quoted = True
            if is_double:
                if "$" in part or "`" in part:
                    subst_parts.append(part)
                if "\\" in part:
                    # A native UNC path already has two leading backslashes.
                    unc = part.startswith("\\\\") and not part.startswith("\\\\\\\\")
                    part = re.sub(r'\\(["\\])', r'\1', part)
                    if unc:
                        part = "\\" + part
        else:
            part = "'" if ch == "'" else match[0]
            if "\\" in part and not _WINDOWS_PATH.search(part):
                # Worktree transcripts also use mixed separators (/root\src).
                escape = r"\\([^\w])" if for_match and part.startswith("/") else r"\\(.)"
                part = re.sub(escape, r"\1", part)
        parts.append(part)
        cur_len += len(part)
        end = mend
    if parts:
        yield "".join(parts), quoted, first_quote, start, end, tuple(subst_parts)


def _evidence_paths(text: str, *, for_match: bool = False):
    for path, _ in _path_evidence(text, for_match=for_match):
        yield path


_CD_OPTS = re.compile(r"^-[PLqse@]+$")
_PUSHD_OPTS = re.compile(r"^-[nqPLs]+$")
_GIT_VAL_OPTS = frozenset({
    "-c", "--namespace", "--config-env", "--super-prefix", "--list-cmds",
})
_GIT_DIR_OPTS = frozenset({"-C", "--git-dir", "--work-tree"})
_SHELL_PREFIX_WORDS = frozenset({
    "if", "then", "elif", "else", "do", "!", "time", "nohup", "exec", "sudo",
})
_ADAPTER_CMD_PREFIXES = frozenset({
    "run_command", "exec_command", "bash", "shell", "terminal",
})
_POSIX_SHELLS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "ash", "fish", "csh", "tcsh",
})
_SHELL_EXEC_CMDS = frozenset({
    "eval", "ssh", "su", "sudo", "xargs", "find", "parallel",
    "timeout", "nice", "watch", "cmd", "pwsh", "powershell",
    "run_command", "exec_command", "shell", "terminal",
})
_SHELL_VAL_OPTS = frozenset({
    "-o", "+o", "-O", "+O", "--rcfile", "--init-file",
})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_CMD_SEP = re.compile(r"[;|&()\n`{]")
_SHELL_LINE_CONT = re.compile(
    r"('[^']*')|((?:^|[ \t;|&()\r\n`{]|(?:cmd|command)=)#[^\r\n]*)|\\\r?\n"
)


def _normalize_cmd_name(word: str) -> str:
    raw = word.replace("\\", "/")
    name = raw.rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _path_evidence(text: str, *, for_match: bool = False):
    """Inspect quoted commands one layer at a time, keeping whole path arguments."""
    pending = [(text, 0, True)]
    seen = {(text, True)}
    # Sibling words are disjoint and unescaping never grows them. Bound the
    # total rescanned characters as well as the number of nested shells.
    remaining = _MAX_SHELL_DEPTH * len(text)

    def _enqueue(inner: str, next_depth: int, next_exec: bool) -> bool:
        nonlocal remaining
        if not inner or next_depth > _MAX_SHELL_DEPTH:
            return False
        if (inner, next_exec) in seen or (not next_exec and (inner, True) in seen):
            return True
        if len(inner) > remaining:
            return False
        seen.add((inner, next_exec))
        remaining -= len(inner)
        pending.append((inner, next_depth, next_exec))
        return True

    def _strip_line_cont(raw_cmd: str) -> str:
        if "\\\n" in raw_cmd or "\\\r\n" in raw_cmd:
            return _SHELL_LINE_CONT.sub(lambda m: m[1] or m[2] or "", raw_cmd)
        return raw_cmd

    for raw_command, depth, exec_shell in pending:
        command = _strip_line_cont(raw_command)
        if exec_shell:
            command, heredocs = _split_heredocs(command)
            for body_text, quoted_delim, exec_body in heredocs:
                if exec_body:
                    _enqueue(body_text, depth + 1, True)
                else:
                    _enqueue(body_text, depth + 1, False)
                    if not quoted_delim and ("$" in body_text or "`" in body_text):
                        for subst_cmd in _extract_cmd_subst(body_text):
                            _enqueue(subst_cmd, depth + 1, True)
        frames = [[command, _shell_words(command, for_match=for_match, skip_comments=exec_shell), 0]]
        switch = ""
        shell_c = False
        at_cmd_pos = exec_shell
        current_cmd = ""
        prev_adapter_prefix = False
        adapter_at_start = False
        seen_root_word = False

        def _push_env_split(payload: str) -> None:
            nonlocal remaining
            if payload and len(frames) < _MAX_SHELL_DEPTH and len(payload) <= remaining:
                remaining -= len(payload)
                clean = _strip_line_cont(payload)
                frames.append([clean, _shell_words(clean, for_match=for_match, skip_comments=exec_shell), 0])

        def _apply_cmd_word(tool_raw: str) -> None:
            nonlocal switch, shell_c, at_cmd_pos, current_cmd
            tool = _normalize_cmd_name(tool_raw)
            if tool in _SHELL_PREFIX_WORDS:
                at_cmd_pos = True
            elif tool in ("cd", "pushd", "git"):
                switch = tool
                current_cmd = tool
                at_cmd_pos = False
            elif tool in _POSIX_SHELLS:
                switch = "shell"
                shell_c = False
                current_cmd = ""
                at_cmd_pos = False
            elif tool == "env":
                switch = "env"
                current_cmd = tool
                at_cmd_pos = False
            elif tool in ("command", "builtin"):
                switch = "wrapper"
                current_cmd = ""
                at_cmd_pos = False
            else:
                current_cmd = tool
                at_cmd_pos = False

        while frames:
            frame = frames[-1]
            frame_cmd = frame[0]
            try:
                word, quoted, first_quote, start, end, subst_parts = next(frame[1])
            except StopIteration:
                tail_gap = frame_cmd[frame[2]:]
                frames.pop()
                if tail_gap.strip(" \t"):
                    switch = ""
                    shell_c = False
                    if _SHELL_CMD_SEP.search(tail_gap):
                        at_cmd_pos = exec_shell
                        current_cmd = ""
                        prev_adapter_prefix = False
                continue
            # A directory operand has stronger provenance than a file argument.
            # Keep the distinction through nested quoted shell commands, while
            # recognizing directory-switching tools only at executable positions.
            gap = frame_cmd[frame[2]:start]
            if gap.strip(" \t"):
                switch = ""
                shell_c = False
                if _SHELL_CMD_SEP.search(gap):
                    at_cmd_pos = exec_shell
                    current_cmd = ""
                    prev_adapter_prefix = False
            frame[2] = end
            is_first_root_word = len(frames) == 1 and not seen_root_word
            if len(frames) == 1:
                seen_root_word = True
            directory = False
            shell_cmd_arg = False
            was_adapter_prefix = prev_adapter_prefix
            prev_adapter_prefix = False
            if switch == "adapter_shell":
                if not quoted and len(word) > 1 and word[0] in ("-", "+"):
                    switch = "shell"
                    shell_c = False
                elif adapter_at_start or (word.startswith(("cmd=", "command=")) and first_quote != 0):
                    switch = ""
                    at_cmd_pos = exec_shell
                    current_cmd = ""
                else:
                    switch = ""
                adapter_at_start = False

            adapter_kv_whole_quoted = (
                exec_shell
                and not switch
                and was_adapter_prefix
                and depth == 0
                and len(frames) == 1
                and word.startswith(("cmd=", "command="))
                and quoted
                and 0 < first_quote <= word.find("=") + 1
                and current_cmd not in ("echo", "printf", "grep", "rg")
            )
            if exec_shell and subst_parts and not adapter_kv_whole_quoted and depth < _MAX_SHELL_DEPTH:
                for dq_raw in subst_parts:
                    for subst_cmd in _extract_cmd_subst(dq_raw):
                        _enqueue(subst_cmd, depth + 1, True)

            if switch in ("cd", "pushd"):
                if word == "--":
                    switch = "dir_arg"
                    continue
                if (switch == "cd" and _CD_OPTS.match(word)) or (switch == "pushd" and _PUSHD_OPTS.match(word)):
                    continue
                directory = True
                switch = ""
            elif switch == "dir_arg":
                directory = True
                switch = ""
            elif switch == "git_dir_arg":
                directory = True
                switch = "git"
            elif switch == "git_opt_val":
                switch = "git"
                continue
            elif switch == "git":
                if word in _GIT_DIR_OPTS:
                    switch = "git_dir_arg"
                    continue
                if word.startswith("-C") and len(word) > 2:
                    directory = True
                    word = word[2:]
                elif word.startswith(("--git-dir=", "--work-tree=")):
                    directory = True
                elif word in _GIT_VAL_OPTS:
                    switch = "git_opt_val"
                    continue
                elif word.startswith("-"):
                    continue
                else:
                    switch = ""
            elif switch == "shell_opt_val":
                switch = "shell"
                continue
            elif switch == "shell_end_opts":
                if shell_c:
                    shell_cmd_arg = True
                switch = ""
                shell_c = False
            elif switch == "shell":
                if word in ("--", "-"):
                    switch = "shell_end_opts"
                    continue
                if word in _SHELL_VAL_OPTS:
                    switch = "shell_opt_val"
                    continue
                if word.startswith("--"):
                    continue
                if len(word) > 1 and word[0] in ("-", "+"):
                    if word[0] == "-" and "c" in word[1:]:
                        shell_c = True
                    if word[-1] in ("o", "O"):
                        switch = "shell_opt_val"
                    continue
                if shell_c:
                    shell_cmd_arg = True
                switch = ""
                shell_c = False
            elif switch == "env_dir_arg":
                directory = True
                switch = "env"
            elif switch == "env_val":
                switch = "env"
                continue
            elif switch == "env_split_arg":
                switch = "env"
                _push_env_split(word)
                continue
            elif switch == "env":
                if word == "--":
                    switch = ""
                    at_cmd_pos = exec_shell
                    current_cmd = ""
                    continue
                if word == "-":
                    continue
                if word in ("-C", "--chdir"):
                    switch = "env_dir_arg"
                    continue
                if word.startswith("--chdir="):
                    directory = True
                elif word in ("--unset",):
                    switch = "env_val"
                    continue
                elif word == "--split-string":
                    switch = "env_split_arg"
                    continue
                elif word.startswith("--split-string="):
                    _push_env_split(word[len("--split-string="):])
                    continue
                elif word.startswith("--"):
                    continue
                elif word.startswith("-"):
                    handled = False
                    for idx, ch in enumerate(word[1:], 1):
                        if ch == "C":
                            if idx + 1 < len(word):
                                directory = True
                                word = word[idx + 1:]
                            else:
                                switch = "env_dir_arg"
                                handled = True
                            break
                        if ch == "S":
                            if idx + 1 < len(word):
                                _push_env_split(word[idx + 1:])
                            else:
                                switch = "env_split_arg"
                            handled = True
                            break
                        if ch in ("u", "P"):
                            if idx + 1 == len(word):
                                switch = "env_val"
                            handled = True
                            break
                    if handled or not directory:
                        continue
                elif _ENV_ASSIGN_RE.match(word):
                    pass
                else:
                    switch = ""
                    at_cmd_pos = exec_shell
                    current_cmd = ""
            elif switch == "wrapper":
                if word == "--":
                    switch = ""
                    at_cmd_pos = exec_shell
                    current_cmd = ""
                    continue
                if word.startswith("-"):
                    continue
                switch = ""
                at_cmd_pos = exec_shell
                current_cmd = ""

            word_at_cmd_pos = at_cmd_pos
            unwrapped_adapter_cmd = ""
            is_adapter_cmd_kv = (
                exec_shell
                and not directory
                and not switch
                and was_adapter_prefix
                and depth == 0
                and len(frames) == 1
                and word.startswith(("cmd=", "command="))
                and first_quote != 0
                and current_cmd not in ("echo", "printf", "grep", "rg")
            )
            if is_adapter_cmd_kv:
                eq = word.find("=")
                rest = word[eq + 1:]
                if adapter_kv_whole_quoted:
                    word_at_cmd_pos = True
                    unwrapped_adapter_cmd = rest
                    at_cmd_pos = False
                    current_cmd = ""
                elif not rest or (_ENV_ASSIGN_RE.match(rest) and not _PATH_START.match(rest)):
                    word_at_cmd_pos = False
                    at_cmd_pos = True
                    current_cmd = ""
                else:
                    word_at_cmd_pos = True
                    _apply_cmd_word(rest)
            elif not directory and not switch and at_cmd_pos:
                if _ENV_ASSIGN_RE.match(word) and not _PATH_START.match(word):
                    word_at_cmd_pos = False
                    at_cmd_pos = True
                elif (
                    depth == 0
                    and len(frames) == 1
                    and not quoted
                    and word.lower() in _ADAPTER_CMD_PREFIXES
                ):
                    prev_adapter_prefix = True
                    if word.lower() == "bash":
                        switch = "adapter_shell"
                        adapter_at_start = is_first_root_word
                        at_cmd_pos = False
                        current_cmd = ""
                    else:
                        at_cmd_pos = True
                else:
                    _apply_cmd_word(word)
            elif (
                exec_shell
                and depth == 0
                and len(frames) == 1
                and not quoted
                and word.lower() in _ADAPTER_CMD_PREFIXES
            ):
                prev_adapter_prefix = True

            raw_word = word
            pos = 0
            prefix = _PATH_START.match(word)
            while not prefix and (key := _PATH_KEY.match(word, pos)):
                pos = key.end()
                prefix = _PATH_START.match(word, pos)
            if pos:
                word = word[pos:]
            if (quoted or shell_cmd_arg) and depth < _MAX_SHELL_DEPTH:
                # Don't treat the first fragment of "/path with spaces" or
                # cmd=p="/path & more" as a second path. Only rescan from 0
                # when a stripped assignment prefix itself was inside quotes
                # (first_quote < pos), no path prefix matched, or the word
                # starts with an unspaced path immediately followed by a shell
                # command operator (e.g. '/etc/hosts; echo hi').
                if unwrapped_adapter_cmd:
                    inner = unwrapped_adapter_cmd
                    has_sep = bool(_SHELL_SEPARATOR.search(inner))
                elif (
                    (pos and 0 <= first_quote < pos)
                    or not prefix
                    or _LEADING_PATH_CMD.match(word)
                ):
                    inner = raw_word
                    has_sep = bool(_SHELL_SEPARATOR.search(inner))
                elif word[:7].lower() == "file://" and not any(ch in word for ch in " \t\r\n'\"|;<>"):
                    inner = ""
                    has_sep = False
                else:
                    offset = prefix.end() - pos
                    inner = word[offset:]
                    has_sep = bool(_SHELL_SEPARATOR.search(word, offset))
                if has_sep:
                    next_exec = exec_shell and (
                        shell_cmd_arg or word_at_cmd_pos or current_cmd in _SHELL_EXEC_CMDS
                    )
                    _enqueue(inner, depth + 1, next_exec)
            if not prefix:
                continue
            raw = word
            if not quoted:
                if for_match:
                    if _PATH_EXTENSION.match(frame_cmd, end):
                        continue
                    raw = re.sub(r":\d+(?::\d+)?$", "", raw)
                    if raw.startswith("/") and "\\" in raw:
                        # Also consider the POSIX shell interpretation.
                        yield _expand_evidence_path(re.sub(r"\\(\w)", r"\1", raw)), directory
                else:
                    raw = re.sub(r"(?<=[^./\\])\.$", "", raw.rstrip(",;:"))
            expanded = _expand_evidence_path(raw)
            if expanded and (directory or expanded.strip("/\\")):
                yield expanded, directory


def _expand_evidence_path(raw: str) -> str:
    if raw[:7].lower() == "file://":
        from urllib.parse import unquote, urlsplit

        try:
            parsed = urlsplit(raw)
        except ValueError:
            return ""
        path = unquote(parsed.path)
        netloc = parsed.netloc
        if netloc and netloc.lower() not in ("localhost", "[::1]", "127.0.0.1"):
            return f"//{netloc}{path}" if path.strip("/") else ""
        if not path.strip("/"):
            return ""
        return re.sub(r"^/+(?=[A-Za-z]:[\\/])", "", path)
    if raw.startswith(("~/", "~\\")):
        return os.path.expanduser(raw)
    return raw


def evidence_roots(paths) -> list[Path]:
    """Resolve and de-duplicate the roots that count as "this repository".

    The caller passes the repository root, its main worktree and every task
    worktree. Resolution keeps path comparisons stable across symlinks.
    """
    roots: list[Path] = []
    for path in paths:
        try:
            root = Path(path).resolve()
        except (OSError, ValueError):
            continue
        if root not in roots:
            roots.append(root)
    return roots


def _within(path: str, roots: list[Path]) -> bool:
    key = os.path.normcase(path)
    for root in roots:
        root_key = os.path.normcase(str(root))
        try:
            if os.path.commonpath([key, root_key]) == root_key:
                return True
        except ValueError:
            continue
    return False


#: macOS system temporary directories that may differ from
#: ``tempfile.gettempdir()`` (``/tmp`` resolves to ``/private/tmp`` and
#: per-user temp trees live under ``/private/var/folders``).
_MACOS_TEMP_PREFIXES = ("/private/var/folders", "/private/tmp")
_POSIX_RUNTIME_ROOTS = (
    "/dev", "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin",
    "/usr/local/sbin", "/usr/libexec", "/opt/homebrew/bin", "/opt/homebrew/sbin",
    "/opt/local/bin", "/proc", "/sys", "/System",
)


def _runtime_evidence_roots(allowed_roots: list[Path] = ()) -> list[Path]:
    """System executable directories whose symlinked binaries stay ignored."""
    candidates: list[str] = []
    if os.name != "nt":
        candidates.extend(_POSIX_RUNTIME_ROOTS)
    elif system_root := os.environ.get("SystemRoot"):
        candidates.extend(os.path.join(system_root, name) for name in ("System32", "SysWOW64"))
    return [
        root
        for root in evidence_roots(candidates)
        if not any(_within(str(allowed), [root]) for allowed in allowed_roots)
    ]


def ignored_evidence_roots(allowed_roots: list[Path] = ()) -> list[Path]:
    """Resolve prefixes ignored by off-repo evidence checks.

    Paths under these roots count neither as inside this repository nor as
    evidence of another project:

    - Antigravity's own data directory (reused from :func:`antigravity.data_dir`,
      default ``~/.gemini/antigravity``): Antigravity writes brain artifacts,
      plans, and scratch files there during any session regardless of project.
    - System temporary directories (``tempfile.gettempdir()``, plus macOS
      ``/private/var/folders`` and ``/private/tmp``): ephemeral temp files
      touched by tools or editors do not mean the session belongs to another
      repository.
    - System binaries and devices such as /bin/cat and /dev/null.

    Any directory that encloses one of ``allowed_roots`` (for
    example a test fixture or scratch checkout created inside ``/tmp`` or
    ``/var/folders``) is skipped so sibling directories next to that
    repository are still recognized as outside it.
    """
    antigravity = sys.modules.get("agent_taskboard.adapters.antigravity")
    data_dir_fn = (
        getattr(antigravity, "data_dir", None) if antigravity is not None else None
    )
    data_dir = (
        data_dir_fn()
        if callable(data_dir_fn)
        else adapters._paths.antigravity_data_dir(get_home=adapters.base.home)
    )
    candidates = evidence_roots([data_dir])
    if any(_within(str(allowed), candidates) for allowed in allowed_roots):
        # Projects under scratch/ need to remain distinguishable from siblings.
        candidates = [Path(data_dir) / name for name in (
            "brain", "conversations", "knowledge", "browser_recordings", "implicit",
            "code_tracker", "annotations", "daemon", "global_workflows",
        )]
    system_dirs = []
    try:
        system_dirs.append(tempfile.gettempdir())
    except OSError:
        pass
    if os.name != "nt":
        system_dirs.extend(_MACOS_TEMP_PREFIXES)
        system_dirs.extend(_POSIX_RUNTIME_ROOTS)
    elif system_root := os.environ.get("SystemRoot"):
        system_dirs.extend(os.path.join(system_root, name) for name in ("System32", "SysWOW64"))
    roots = []
    for root in evidence_roots([*candidates, *system_dirs]):
        if any(_within(str(allowed), [root]) for allowed in allowed_roots):
            continue
        roots.append(root)
    return roots


def has_off_repo_evidence(
    session,
    roots,
    path_cache=None,
    *,
    ignored_roots: list[Path] | None = None,
) -> bool:
    """True when a session without cwd references a real path outside ``roots``.

    Antigravity records no working directory, so the time-window fallback can
    attribute work done in another project to whichever task happened to be
    open. Only existing paths count (placeholders and absent paths are
    ignored). Paths under ``ignored_roots`` (by default Antigravity's own data
    directory, temporary directories and OS runtime paths) are ignored as well — they
    count neither as inside this repository nor as outside. The cache is
    tri-state: True = inside, False = outside, None = missing, invalid, or
    ignored.
    """
    if session.cwd:
        return False
    cache = path_cache if path_cache is not None else {}
    ignored = (
        ignored_roots
        if ignored_roots is not None
        else ignored_evidence_roots(roots)
    )
    runtime_roots: list[Path] | None = None
    for event in session.resolved_events():
        if not event.evidence:
            continue
        for raw, directory in _path_evidence(event.evidence):
            # An incidental read may already have cached this path as ignored.
            if directory and is_host_abs(raw) and os.path.isdir(raw):
                if not _within(os.path.realpath(raw), roots):
                    return True
                continue
            if raw in cache:
                membership = cache[raw]
            else:
                membership = None
                try:
                    candidate = raw
                    if is_host_abs(candidate) and not os.path.exists(candidate) and ("#" in candidate or "?" in candidate):
                        base_path = re.split(r"[?#]", candidate, maxsplit=1)[0]
                        if (
                            base_path != candidate
                            and base_path.strip("/\\")
                            and is_host_abs(base_path)
                            and os.path.exists(base_path)
                        ):
                            candidate = base_path
                    if is_host_abs(candidate) and os.path.exists(candidate):
                        resolved = os.path.realpath(candidate)
                        if not _within(resolved, ignored):
                            is_runtime_alias = False
                            if os.path.isfile(resolved) and os.access(resolved, os.X_OK):
                                if runtime_roots is None:
                                    base_runtime = _runtime_evidence_roots(roots)
                                    runtime_roots = (
                                        base_runtime
                                        if ignored_roots is None
                                        else [r for r in base_runtime if r in ignored]
                                    )
                                if runtime_roots:
                                    raw_abs = os.path.abspath(candidate)
                                    alias_path = os.path.join(
                                        os.path.realpath(os.path.dirname(raw_abs)),
                                        os.path.basename(raw_abs),
                                    )
                                    is_runtime_alias = _within(alias_path, runtime_roots)
                            if not is_runtime_alias:
                                membership = _within(resolved, roots)
                except (OSError, ValueError):
                    membership = None
                cache[raw] = membership
            if membership is False:
                return True
    return False


@dataclass
class SessionSegment:
    """One slice of a session assigned to one task."""

    session: Session
    task_id: str
    start: datetime | None
    end: datetime | None
    basis: str
    usage: dict[str, int] | None


@dataclass(frozen=True)
class _WorktreeMatchers:
    """Precomputed worktree path strings sorted longest-first (ties keep order)."""

    # Map a complete normalized root to its longest-first rank and task.
    roots: dict[str, tuple[int, str]]
    max_length: int


def _path_key(raw: str) -> str:
    if ntpath.splitdrive(raw)[0]:
        return ntpath.normcase(ntpath.normpath(raw)).replace("\\", "/")
    path = posixpath.normpath(raw.replace("\\", "/"))
    if sys.platform == "darwin" and (path in ("/var", "/tmp") or path.startswith(("/var/", "/tmp/"))):
        path = "/private" + path
    return path


def _prepare_worktrees(worktrees: list[tuple[Path, str]]) -> _WorktreeMatchers:
    pairs = []
    for path, task_id in worktrees:
        raw_key = _path_key(path.as_posix())
        pairs.append((raw_key, task_id))
        if isinstance(path, Path) and path.is_absolute() and not isinstance(worktrees, _Worktrees):
            try:
                resolved_key = _path_key(path.resolve().as_posix())
            except OSError:
                resolved_key = raw_key
            if resolved_key != raw_key:
                pairs.append((resolved_key, task_id))
    pairs.sort(key=lambda item: -len(item[0]))
    roots = {}
    for rank, (key, task_id) in enumerate(pairs):
        roots.setdefault(key, (rank, task_id))
    return _WorktreeMatchers(roots, len(pairs[0][0]) if pairs else 0)


def _worktree_hit(
    text: str,
    worktrees: list[tuple[Path, str]] | _WorktreeMatchers,
) -> str | None:
    """Normalize complete path tokens before longest-first matching."""
    matchers = worktrees if isinstance(worktrees, _WorktreeMatchers) else _prepare_worktrees(worktrees)
    if not matchers.roots or ("/" not in text and "\\" not in text):
        return None
    candidates = set()
    for raw in _evidence_paths(text, for_match=True):
        candidates.add(_path_key(raw))
        if os.name == "nt" and "~" in raw:
            try:
                candidates.add(_path_key(Path(raw).resolve().as_posix()))
            except OSError:
                pass
    # Walk whole ancestors only. Lookup cost depends on path depth instead
    # of the number of worktrees multiplied by the number of path tokens.
    best = None
    for candidate in candidates:
        if len(candidate) > matchers.max_length:
            candidate = candidate[:matchers.max_length + 1].rpartition("/")[0]
        while candidate:
            hit = matchers.roots.get(candidate)
            if hit is not None:
                if best is None or hit < best:
                    best = hit
                break
            candidate = candidate.rpartition("/")[0]
    return best[1] if best else None


def _segment_usage(totals: dict[str, int], present: set[str]):
    if not present:
        return None
    result = {key: totals[key] for key in USAGE_KEYS if key in present}
    if "total" not in result:
        result["total"] = sum(result.values())
    return result


def _segment_session(
    session,
    matchers: _WorktreeMatchers,
    windows: dict[str, tuple[float, float | None]],
    known_ids: set[str],
    *,
    blocked: bool,
    verify=None,
    event_tasks: list[str | None] | None = None,
) -> list["SessionSegment"]:
    """Apply the evidence rules to one already-mapped session."""
    events = session.resolved_events()
    if not events:
        return []

    segments: list[SessionSegment] = []
    current: dict | None = None

    def close(end: datetime | None) -> None:
        if current is None:
            return
        start = current["start"]
        if end is not None and start is not None and end < start:
            end = start
        segments.append(SessionSegment(
            session, current["task"], start, end,
            current["basis"],
            _segment_usage(current["totals"], current["present"]),
        ))

    for event in events:
        stamp = event.timestamp
        task_id: str | None = None
        basis: str | None = None
        if event.evidence:
            task_id = _worktree_hit(event.evidence, matchers)
            if task_id and verify and not verify(task_id):
                task_id = None
            if task_id is not None:
                basis = BASIS_WORKTREE
            elif not blocked:
                match = ATB_COMMAND_RE.search(event.evidence)
                if match is not None:
                    candidate = match.group("id")
                    if candidate in known_ids:
                        task_id = candidate
                        basis = BASIS_COMMAND
        if blocked and task_id is None and event.evidence:
            close(stamp)
            current = None
            if event_tasks is not None:
                event_tasks.append(None)
            continue
        if task_id is None and stamp is not None:
            try:
                moment = stamp.timestamp()
            except (ValueError, OverflowError, OSError):
                moment = None
            candidates = (
                [
                    candidate for candidate, (start, end) in windows.items()
                    if start <= moment and (end is None or moment < end)
                ]
                if moment is not None
                else []
            )
            if current is None:
                # nothing assigned yet: a unique window may claim this event,
                # unless the session's evidence points at another project.
                if len(candidates) == 1 and not blocked:
                    task_id = candidates[0]
                    basis = BASIS_TIME_WINDOW
            else:
                current_window = windows.get(current["task"])
                inside = (
                    current_window is None
                    or moment is None
                    or (
                        current_window[0] <= moment
                        and (current_window[1] is None or moment < current_window[1])
                    )
                )
                if not inside:
                    # the current task's window ended: only switch when a
                    # single window matches and time windows are allowed
                    if len(candidates) == 1 and not blocked:
                        task_id = candidates[0]
                        basis = BASIS_TIME_WINDOW
                    else:
                        close(stamp)
                        current = None

        if task_id is not None and (
            current is None or task_id != current["task"]
        ):
            close(stamp)
            current = {
                "task": task_id,
                "basis": basis or BASIS_TIME_WINDOW,
                "start": stamp,
                "totals": {},
                "present": set(),
            }
        if event_tasks is not None:
            event_tasks.append(current["task"] if current is not None else None)
        if current is not None and isinstance(event.usage, dict) and event.usage:
            for key in USAGE_KEYS:
                value = event.usage.get(key)
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or (isinstance(value, float) and not math.isfinite(value))
                    or value < 0
                ):
                    continue
                current["totals"][key] = current["totals"].get(key, 0) + int(value)
                current["present"].add(key)

    close(session.last_active_at)
    return segments


def segment_session(
    session: Session,
    worktrees: list[tuple[Path, str]],
    branches: dict[str, str],
    windows: dict[str, tuple[float, float | None]],
    known_ids: set[str],
    *,
    worktree_matchers: _WorktreeMatchers | None = None,
    repo_root: Path | None = None,
    allowed_roots: list[Path] | None = None,
    path_cache: dict[str, bool | None] | None = None,
    ignored_roots: list[Path] | None = None,
) -> list[SessionSegment]:
    """Split one session into per-task segments using evidence.

    Priority: tool-call/message paths inside a task worktree, then
    ``atb <cmd> T0xx`` mentions, then the task's start→review/done time
    window when exactly one task matches. Commands and time windows never attribute a
    session without ``cwd`` when its evidence references a real path outside
    ``allowed_roots`` (the repository and its task worktrees). Evidence-free
    stretches before any attribution stay unattributed — nothing is guessed.
    """
    worktrees = _with_root(worktrees, repo_root)
    mapped, foreign, off_repo = session_evidence(
        session, worktrees, branches, repo_root, allowed_roots=allowed_roots,
        path_cache=path_cache, ignored_roots=ignored_roots,
    )
    if mapped is not None:
        return [SessionSegment(
            session, mapped, session.started_at, session.last_active_at,
            BASIS_WORKTREE, session.resolved_usage(),
        )]

    events = session.resolved_events()
    if not events:
        return []

    matchers = (
        worktree_matchers
        if worktree_matchers is not None
        else _prepare_worktrees(worktrees)
    )
    return _segment_session(
        session, matchers, windows, known_ids,
        blocked=off_repo or foreign,
        verify=worktrees.registered if isinstance(worktrees, _Worktrees) else None,
    )


def off_repo_time_window_exclusions(
    collected: list,
    worktrees: list[tuple[Path, str]],
    windows: dict[str, tuple[float, float | None]],
    known_ids: set[str],
    allowed_roots: list[Path],
    *,
    path_cache: dict[str, bool | None] | None = None,
) -> dict:
    """Summarize time-window segments the off-repo guard removed.

    Count rejected time-window guesses and ambiguous task-ID commands.
    """
    matchers = _prepare_worktrees(worktrees)
    cache = path_cache if path_cache is not None else {}
    ignored = ignored_evidence_roots(allowed_roots) if any(not s.cwd for s in collected) else []
    excluded_sessions = 0
    excluded_segments = 0
    totals: dict[str, int] = {}
    present: set[str] = set()
    for session in collected:
        locality, _ = _locality(session, worktrees, allowed_roots[0] if allowed_roots else None)
        foreign = locality == "foreign"
        if not foreign and (session.cwd or not has_off_repo_evidence(
            session, allowed_roots, cache, ignored_roots=ignored
        )):
            continue
        events = session.resolved_events()
        if not events:
            continue
        verify = worktrees.registered if isinstance(worktrees, _Worktrees) else None
        pot_tasks: list[str | None] = []
        kept_tasks: list[str | None] = []
        _segment_session(
            session, matchers, windows, known_ids,
            blocked=False, verify=verify, event_tasks=pot_tasks,
        )
        _segment_session(
            session, matchers, windows, known_ids,
            blocked=True, verify=verify, event_tasks=kept_tasks,
        )
        session_excluded = 0
        prev_excluded_task: str | None = None
        for event, pot_task, kept_task in zip(events, pot_tasks, kept_tasks):
            if pot_task is not None and kept_task is None:
                if pot_task != prev_excluded_task:
                    session_excluded += 1
                    prev_excluded_task = pot_task
                if event.usage:
                    for key in USAGE_KEYS:
                        value = event.usage.get(key)
                        if value is None:
                            continue
                        totals[key] = totals.get(key, 0) + int(value)
                        present.add(key)
            else:
                prev_excluded_task = None
        if session_excluded:
            excluded_sessions += 1
            excluded_segments += session_excluded
    usage = {key: totals[key] for key in USAGE_KEYS if key in present}
    if usage and "total" not in usage:
        usage["total"] = sum(usage.values())
    return {
        "sessions": excluded_sessions,
        "segments": excluded_segments,
        "usage": usage or None,
    }


def task_segments(
    collected: list,
    worktrees: list[tuple[Path, str]],
    branches: dict[str, str],
    windows: dict[str, tuple[float, float | None]],
    known_ids: set[str],
    *,
    repo_root: Path | None = None,
    allowed_roots: list[Path] | None = None,
    path_cache: dict[str, bool | None] | None = None,
) -> dict[str, list[SessionSegment]]:
    """Segment every session and group the pieces by task id.

    ``allowed_roots`` enables the off-repo guard for sessions without cwd
    (the repository root and its task worktrees); ``None`` keeps the old
    behaviour for callers that have not resolved the roots.
    """
    if not collected:
        return {}
    worktrees = _with_root(worktrees, repo_root)
    matchers = _prepare_worktrees(worktrees)
    cache = (
        path_cache
        if path_cache is not None
        else ({} if allowed_roots is not None else None)
    )
    ignored = (
        ignored_evidence_roots(allowed_roots)
        if allowed_roots is not None and any(not s.cwd for s in collected)
        else None
    )
    grouped: dict[str, list[SessionSegment]] = {}
    for session in collected:
        for segment in segment_session(
            session,
            worktrees,
            branches,
            windows,
            known_ids,
            repo_root=repo_root,
            worktree_matchers=matchers,
            allowed_roots=allowed_roots,
            path_cache=cache,
            ignored_roots=ignored,
        ):
            grouped.setdefault(segment.task_id, []).append(segment)
    return grouped


def task_session_activity(
    collected: list,
    worktrees: list[tuple[Path, str]],
    branches: dict[str, str],
    windows: dict[str, tuple[float, float | None]],
    known_ids: set[str],
    *,
    repo_root: Path | None = None,
    allowed_roots: list[Path] | None = None,
    path_cache: dict[str, bool | None] | None = None,
) -> dict[str, dict]:
    """Latest session segment end per task plus its last-message role/text.

    Empty when no session segment maps to the task. ``end`` is the segment's
    evidence-bounded end; ``last_message``/``role`` come from that session and
    are only used for conservative stale reasons.
    """
    grouped = task_segments(
        collected, worktrees, branches, windows, known_ids,
        repo_root=repo_root, allowed_roots=allowed_roots, path_cache=path_cache,
    )
    result: dict[str, dict] = {}
    for task_id, segments in grouped.items():
        best = None
        best_end = None
        for segment in segments:
            end = segment.end or segment.session.last_active_at
            if end is not None and (best_end is None or end > best_end):
                best, best_end = segment, end
        if best is None:
            # Segments without timestamps still tell us the session existed,
            # but cannot provide a latest activity time.
            continue
        result[task_id] = {
            "end": best_end,
            "last_message": best.session.last_message or "",
            "last_message_role": best.session.last_message_role or "",
            "adapter": best.session.adapter,
            "session_id": best.session.id,
        }
    return result
