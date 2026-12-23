"""Gather agent sessions and map them to tasks.

The single place that owns the sessions → tasks relationship, shared by
``atb sessions``, per-task token usage, ``atb stats`` and the console. It
never writes anything: adapters are read-only observers.
"""

from __future__ import annotations

import inspect
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import adapters, cache as cache_mod, config
from .adapters import antigravity
from .adapters.base import USAGE_KEYS
from .paths import is_host_abs
from .sheet import Sheet

if TYPE_CHECKING:
    from .cache import ParseCache

_CACHE_UNSET: Any = object()


def _iter_adapter_sessions(adapter, since, cache: ParseCache | None):
    if cache is None:
        return adapter.sessions(since)
    try:
        params = inspect.signature(adapter.sessions).parameters
    except (TypeError, ValueError):
        params = {}
    if "cache" in params:
        return adapter.sessions(since, cache=cache)
    return adapter.sessions(since)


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
    owned_cache = False
    if cache is _CACHE_UNSET:
        cache = cache_mod.open_cache(enabled=True)
        owned_cache = cache is not None
    state = adapters.load_adapters()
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
            if adapter_filter and adapter.name != adapter_filter:
                continue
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
                    for session in _iter_adapter_sessions(adapter, since, cache):
                        collected.append(session)
                        entry["count"] += 1
                except Exception as exc:
                    entry["error"] = f"{type(exc).__name__}: {exc}"
                else:
                    if cache is not None and not owned_cache:
                        cache.mark_adapter_complete(adapter.name)
            elif entry["error"] is None and cache is not None and not owned_cache:
                cache.mark_adapter_complete(adapter.name)
            entries.append(entry)
    finally:
        if owned_cache and cache is not None:
            cache.flush()
    return collected, entries


def session_task_maps(
    cfg: config.Config, sheets: list[Sheet]
) -> tuple[list[tuple[Path, str]], dict[str, str]]:
    """Worktree paths and branches of started tasks, for session mapping."""
    root = config.resolve_worktree_root(cfg)
    worktrees: list[tuple[Path, str]] = []
    branches: dict[str, str] = {}
    for sheet in sheets:
        if not sheet.branch:
            continue
        worktrees.append(((root / sheet.id).resolve(), sheet.id))
        branches.setdefault(sheet.branch, sheet.id)
    worktrees.sort(key=lambda item: item[1])
    return worktrees, branches


def map_session_to_task(
    session, worktrees: list[tuple[Path, str]], branches: dict[str, str]
) -> str | None:
    """Map a session to a task: worktree cwd first, then branch name."""
    if session.cwd and is_host_abs(session.cwd):
        try:
            cwd = Path(session.cwd).resolve()
        except OSError:
            cwd = None
        if cwd is not None:
            for worktree, task_id in worktrees:
                if cwd == worktree or worktree in cwd.parents:
                    return task_id
    if session.branch:
        task_id = branches.get(session.branch)
        if task_id is not None:
            return task_id
    return None


def sessions_for_task(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    task_id: str,
    *,
    since,
) -> list:
    """Every session mapped to ``task_id`` (read-only)."""
    collected, _entries = collect_sessions(since, None)
    worktrees, branches = session_task_maps(cfg, sheets)
    return [
        session
        for session in collected
        if map_session_to_task(session, worktrees, branches) == task_id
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
    r"\batb\s+(?:start|check|review|sync|done|prompt|note)\s+(?P<id>[A-Za-z]+\d+)\b"
)

#: Absolute paths in tool evidence (POSIX or Windows drive letters).
_EVIDENCE_PATH_RE = re.compile(
    r"(?<![\w:])(?:[A-Za-z]:[\\/][^\s\"'<>|;*?]+|/[^\s\"'<>|;*?]+)"
)


def _evidence_paths(text: str):
    """Yield plausible absolute paths from one evidence string."""
    for match in _EVIDENCE_PATH_RE.finditer(text):
        raw = match.group(0).split("#", 1)[0].rstrip(".,;:")
        if not raw:
            continue
        # ``file:///C:/x`` leaves ``/C:/x`` after the scheme; a drive letter
        # must lead on every host so recorded Windows paths stay recognisable.
        raw = re.sub(r"^/+(?=[A-Za-z]:[\\/])", "", raw)
        if os.sep == "/":
            raw = re.sub(r"^/+", "/", raw)
        yield raw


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

    A temporary-directory prefix that encloses one of ``allowed_roots`` (for
    example a test fixture or scratch checkout created inside ``/tmp`` or
    ``/var/folders``) is skipped so sibling directories next to that
    repository are still recognized as outside it.
    """
    roots = evidence_roots([antigravity.data_dir()])
    temp_candidates = [tempfile.gettempdir()]
    if os.name != "nt":
        temp_candidates.extend(_MACOS_TEMP_PREFIXES)
    for root in evidence_roots(temp_candidates):
        if any(_within(str(allowed), [root]) for allowed in allowed_roots):
            continue
        if root not in roots:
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
    directory and system temporary directories) are ignored as well — they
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
    for event in session.resolved_events():
        if not event.evidence:
            continue
        for raw in _evidence_paths(event.evidence):
            if raw in cache:
                membership = cache[raw]
            else:
                membership = None
                try:
                    if is_host_abs(raw) and os.path.exists(raw):
                        resolved = os.path.realpath(raw)
                        if not _within(resolved, ignored):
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

    pairs: tuple[tuple[str, str], ...]
    prefix: str


def _prepare_worktrees(
    worktrees: list[tuple[Path, str]]
) -> _WorktreeMatchers:
    """Build reusable substring matchers once for all worktree paths."""
    pairs: list[tuple[str, str]] = []
    for path, task_id in worktrees:
        forms: list[str] = []
        native = str(path)
        posix = path.as_posix()
        if native:
            forms.append(native)
        if posix and posix != native:
            forms.append(posix)
        for form in list(forms):
            if len(form) >= 2 and form[1] == ":" and form[0].isalpha():
                swapped = form[0].swapcase() + form[1:]
                if swapped not in forms:
                    forms.append(swapped)
        for form in forms:
            pairs.append((form, task_id))
    # Timsort is stable: longest path comes first, equal-length ties preserve
    # the earlier entry in ``worktrees``.
    pairs.sort(key=lambda item: -len(item[0]))
    prefix = (
        os.path.commonprefix([form for form, _ in pairs])
        if len(pairs) >= 2
        else ""
    )
    return _WorktreeMatchers(tuple(pairs), prefix)


def _worktree_hit(
    text: str,
    worktrees: list[tuple[Path, str]] | _WorktreeMatchers,
) -> str | None:
    """Return the task whose worktree path appears in ``text`` (longest wins)."""
    matchers = (
        worktrees
        if isinstance(worktrees, _WorktreeMatchers)
        else _prepare_worktrees(worktrees)
    )
    if matchers.prefix and matchers.prefix not in text:
        return None
    for form, task_id in matchers.pairs:
        if form in text:
            return task_id
    return None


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
            if task_id is not None:
                basis = BASIS_WORKTREE
            else:
                match = ATB_COMMAND_RE.search(event.evidence)
                if match is not None:
                    candidate = match.group("id")
                    if candidate in known_ids:
                        task_id = candidate
                        basis = BASIS_COMMAND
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
    mapped = map_session_to_task(session, worktrees, branches)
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
    blocked = bool(
        allowed_roots is not None
        and not session.cwd
        and has_off_repo_evidence(
            session, allowed_roots, path_cache, ignored_roots=ignored_roots
        )
    )
    return _segment_session(
        session, matchers, windows, known_ids,
        blocked_time_window=blocked,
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

    Runs the old (unguarded) rules for each no-cwd session whose evidence
    points outside this repository, then counts what would have been
    attributed by time window and how many tokens that would have been.
    """
    matchers = _prepare_worktrees(worktrees)
    cache = path_cache if path_cache is not None else {}
    ignored = ignored_evidence_roots(allowed_roots)
    excluded_sessions = 0
    excluded_segments = 0
    totals: dict[str, int] = {}
    present: set[str] = set()
    for session in collected:
        if session.cwd:
            continue
        if not session.resolved_events():
            continue
        if not has_off_repo_evidence(
            session, allowed_roots, cache, ignored_roots=ignored
        ):
            continue
        potential = _segment_session(
            session, matchers, windows, known_ids,
            blocked_time_window=False,
        )
        time_segments = [s for s in potential if s.basis == BASIS_TIME_WINDOW]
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
    allowed_roots: list[Path] | None = None,
    path_cache: dict[str, bool | None] | None = None,
) -> dict[str, list[SessionSegment]]:
    """Segment every session and group the pieces by task id.

    ``allowed_roots`` enables the off-repo guard for sessions without cwd
    (the repository root and its task worktrees); ``None`` keeps the old
    behaviour for callers that have not resolved the roots.
    """
    matchers = _prepare_worktrees(worktrees)
    cache = (
        path_cache
        if path_cache is not None
        else ({} if allowed_roots is not None else None)
    )
    ignored = (
        ignored_evidence_roots(allowed_roots)
        if allowed_roots is not None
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
        allowed_roots=allowed_roots, path_cache=path_cache,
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
