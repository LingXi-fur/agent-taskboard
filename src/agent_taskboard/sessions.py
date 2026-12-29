"""Gather agent sessions and map them to tasks.

The single place that owns the sessions → tasks relationship, shared by
``atb sessions``, per-task token usage, ``atb stats`` and the console. It
never writes anything: adapters are read-only observers.
"""

from __future__ import annotations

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
        if allowed_roots is None and task:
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
_SHELL_PART = re.compile(
    r"""'([^'\r\n]*+)'?|"((?:\\[^\r\n]|[^"\\\r\n]++)*+)"?"""
    r"""|(?i:file://(?:\\[^\r\n]|[^\s"'\\<>|;&)]++)++)"""
    r"""|(?:[^\s"'\\<>;|&(),\[\]{}]++|\\[^\r\n]?+)++"""
)
_PATH_KEY = re.compile(r"[\w.-]+(?:=|:(?!//))")
_WINDOWS_PATH = re.compile(r"(?:^|(?<=[=:]))(?:[A-Za-z]:[\\/]|~\\|\\\\)")
_SHELL_SEPARATOR = re.compile(r"""[\s<>=:;|&(),'"]""")
_LEADING_PATH_CMD = re.compile(
    r"""^[^\s'"`$;|&<>]+(?:[;|<>]|&&|&(?!\S)|\s+(?:&&|\|\||[;|&]))"""
)
_MAX_SHELL_DEPTH = 64
# A following word, ",part/..." or " - part/..." may extend a directory
# name. Match at the token end without copying or scanning the entire suffix.
_PATH_EXTENSION = re.compile(
    r"[ \t]+(?![A-Za-z]:[/\\])[^\s/\\|;&<>,)\]}\"'-]"
    r"|(?:,|[ \t]+-[ \t]++)(?![ \t]*(?:[A-Za-z]:[/\\]|[/\\]))"
    r"[^\"'<>|;)\]}\r\n=,/\\]+[/\\]"
)


def _shell_words(text: str, *, for_match: bool):
    """Join adjacent shell fragments, preserving native Windows separators."""
    parts = []
    cur_len = 0
    end = 0
    quoted = False
    first_quote = -1
    for match in _SHELL_PART.finditer(text):
        part = match[1] if match[1] is not None else match[2]
        # A dangling quote in prose still separates the preceding word.
        dangling = part is not None and match.end() - match.start() != len(part) + 2
        if parts and (match.start() != end or dangling):
            yield "".join(parts), quoted, first_quote, end
            parts.clear()
            cur_len = 0
            quoted = False
            first_quote = -1
        if part is not None:
            if first_quote < 0:
                first_quote = cur_len
            quoted = True
            if match[2] is not None and "\\" in part:
                # A native UNC path already has two leading backslashes.
                unc = part.startswith("\\\\") and not part.startswith("\\\\\\\\")
                part = re.sub(r'\\(["\\])', r'\1', part)
                if unc:
                    part = "\\" + part
        else:
            part = match[0]
            if "\\" in part and not _WINDOWS_PATH.search(part):
                # Worktree transcripts also use mixed separators (/root\src).
                escape = r"\\([^\w])" if for_match and part.startswith("/") else r"\\(.)"
                part = re.sub(escape, r"\1", part)
        parts.append(part)
        cur_len += len(part)
        end = match.end()
    if parts:
        yield "".join(parts), quoted, first_quote, end


def _evidence_paths(text: str, *, for_match: bool = False):
    """Inspect quoted commands one layer at a time, keeping whole path arguments."""
    pending = [(text, 0)]
    seen = {text}
    # Sibling words are disjoint and unescaping never grows them. Bound the
    # total rescanned characters as well as the number of nested shells.
    remaining = _MAX_SHELL_DEPTH * len(text)
    for command, depth in pending:
        for word, quoted, first_quote, end in _shell_words(command, for_match=for_match):
            raw_word = word
            pos = 0
            prefix = _PATH_START.match(word)
            while not prefix and (key := _PATH_KEY.match(word, pos)):
                pos = key.end()
                prefix = _PATH_START.match(word, pos)
            if pos:
                word = word[pos:]
            if quoted and depth < _MAX_SHELL_DEPTH:
                # Don't treat the first fragment of "/path with spaces" or
                # cmd=p="/path & more" as a second path. Only rescan from 0
                # when a stripped assignment prefix itself was inside quotes
                # (first_quote < pos), no path prefix matched, or the word
                # starts with an unspaced path immediately followed by a shell
                # command operator (e.g. '/etc/hosts; echo hi').
                if (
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
                if has_sep and len(inner) <= remaining and inner not in seen:
                    seen.add(inner)
                    remaining -= len(inner)
                    pending.append((inner, depth + 1))
            if not prefix:
                continue
            raw = word
            if not quoted:
                if for_match:
                    if _PATH_EXTENSION.match(command, end):
                        continue
                    raw = re.sub(r":\d+(?::\d+)?$", "", raw)
                    if raw.startswith("/") and "\\" in raw:
                        # Also consider the POSIX shell interpretation.
                        yield _expand_evidence_path(re.sub(r"\\(\w)", r"\1", raw))
                else:
                    raw = raw.rstrip(".,;:")
            expanded = _expand_evidence_path(raw)
            if expanded and expanded.strip("/\\"):
                yield expanded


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
        for raw in _evidence_paths(event.evidence):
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
    blocked_time_window: bool,
    foreign: bool = False,
    verify=None,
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
            elif not foreign:
                match = ATB_COMMAND_RE.search(event.evidence)
                if match is not None:
                    candidate = match.group("id")
                    if candidate in known_ids:
                        task_id = candidate
                        basis = BASIS_COMMAND
        if foreign and task_id is None and event.evidence:
            close(stamp)
            current = None
            continue
        if task_id is None and stamp is not None:
            moment = stamp.timestamp()
            candidates = [
                candidate for candidate, (start, end) in windows.items()
                if start <= moment and (end is None or moment < end)
            ]
            if current is None:
                # nothing assigned yet: a unique window may claim this event,
                # unless the session's evidence points at another project.
                if len(candidates) == 1 and not blocked_time_window:
                    task_id = candidates[0]
                    basis = BASIS_TIME_WINDOW
            else:
                current_window = windows.get(current["task"])
                inside = (
                    current_window is None
                    or (
                        current_window[0] <= moment
                        and (current_window[1] is None or moment < current_window[1])
                    )
                )
                if not inside:
                    # the current task's window ended: only switch when a
                    # single window matches and time windows are allowed
                    if len(candidates) == 1 and not blocked_time_window:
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
        if current is not None and event.usage:
            for key in USAGE_KEYS:
                value = event.usage.get(key)
                if value is None:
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
    window when exactly one task matches. Time windows never attribute a
    session without ``cwd`` when its evidence references a real path outside
    ``allowed_roots`` (the repository and its task worktrees). Evidence-free
    stretches before any attribution stay unattributed — nothing is guessed.
    """
    worktrees = _with_root(worktrees, repo_root)
    mapped, foreign, blocked = session_evidence(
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
        blocked_time_window=blocked or foreign, foreign=foreign,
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

    Count time-only guesses for off-repo evidence and, for known foreign
    directories, rejected task-ID commands in the same legacy summary.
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
        potential = _segment_session(
            session, matchers, windows, known_ids,
            blocked_time_window=False,
        )
        time_segments = [s for s in potential if s.basis == BASIS_TIME_WINDOW
                         or (foreign and s.basis == BASIS_COMMAND)]
        if not time_segments:
            continue
        excluded_sessions += 1
        excluded_segments += len(time_segments)
        for segment in time_segments:
            if not segment.usage:
                continue
            for key in USAGE_KEYS:
                value = segment.usage.get(key)
                if value is None:
                    continue
                totals[key] = totals.get(key, 0) + int(value)
                present.add(key)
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
