"""Coalesce slow console reads across browser tabs without blocking delivery."""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypeVar

from . import config, notes, sessions
from .sheet import Sheet


def linked_activity(cfg: config.Config, sheets: list[Sheet]) -> dict:
    """Match the session panel's worktree/branch rules without replaying transcripts.

    Full time-window and tool-event attribution is available from atb status
    and the default tasks API. Neither should run on every live refresh.
    """
    if not config.sessions_enabled(cfg):
        return {}
    since = datetime.now(timezone.utc) - timedelta(days=30)
    collected, _ = sessions.collect_sessions(since, None)
    worktrees, branches = sessions.session_task_maps(cfg, sheets)
    activity: dict[str, dict] = {}
    for session in collected:
        end = session.last_active_at
        if end is None:
            continue
        task_id = sessions.map_session_to_task(session, worktrees, branches, repo_root=cfg.repo_root)
        if not task_id:
            continue
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if task_id in activity and end <= activity[task_id]["end"]:
            continue
        # The stale-reason rule only needs to know if the assistant asked
        # a question. Do not retain messages or conversation identifiers.
        question = (session.last_message or "").rstrip().endswith(("?", "？"))
        activity[task_id] = {
            "end": end, "last_message_role": session.last_message_role,
            "last_message": "?" if question else "",
        }
    return activity


class LiveSummaries:
    """Keep the caller independent of slow optional reads.

    Slots are bounded by configured repositories and fixed kinds. Each has
    one worker across all browser tabs. On a mapping change the old data
    is immediately hidden and only the latest requested mapping is built.
    """

    def __init__(self, ttl: float = 90.0, *, max_ttl: float | None = None):
        self.ttl = ttl
        self.max_ttl = max(ttl, max_ttl or ttl)
        self._delays: dict[tuple, float] = {}
        self._lock = threading.Lock()
        self._values: dict[tuple, tuple[tuple, float, str, dict]] = {}
        self._work: dict[tuple, tuple[tuple, Callable[[], dict]]] = {}
        self._revisions: dict[Path, int] = {}

    def revision(self, root: Path) -> int:
        with self._lock:
            return self._revisions.get(root, 0)

    def get(
        self, root: Path, kind: str, mapping: tuple, collect: Callable[[], dict],
    ) -> tuple[str, dict]:
        slot = (root, kind)
        with self._lock:
            cached = self._values.get(slot)
            if cached and cached[0] != mapping:
                del self._values[slot]
                self._delays.pop(slot, None)
                cached = None
            if not cached or cached[1] <= time.monotonic():
                running = slot in self._work
                self._work[slot] = (mapping, collect)
                if not running:
                    worker = threading.Thread(
                        target=self._fill, args=(slot,), name=f"atb-{kind}", daemon=True,
                    )
                    worker.start()
            return (cached[2], cached[3]) if cached else ("pending", {})

    def _fill(self, slot: tuple) -> None:
        while True:
            with self._lock:
                mapping, collect = self._work[slot]
            try:
                values = collect()
                status = "ready"
            except Exception:
                # Adapter errors must never echo private messages to the UI.
                status, values = "unavailable", {}
            with self._lock:
                if self._work[slot][0] != mapping:
                    continue
                del self._work[slot]
                old = self._values.get(slot)
                changed = not old or (status, values) != old[2:]
                delay = self.ttl if changed else min(
                    self.max_ttl, self._delays.get(slot, self.ttl) * 2,
                )
                self._delays[slot] = delay
                self._values[slot] = (mapping, time.monotonic() + delay, status, values)
                if changed:
                    root = slot[0]
                    self._revisions[root] = self._revisions.get(root, 0) + 1
                return


T = TypeVar("T")


class ConcurrentReads:
    """Share only overlapping reads. A completed result never outlives its callers."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending: dict[tuple, Future] = {}

    def run(self, key: tuple, read: Callable[[], T]) -> T:
        with self._lock:
            job = self._pending.get(key)
            leader = job is None
            if leader:
                job = self._pending[key] = Future()
        if not leader:
            return job.result()
        try:
            result = read()
        except BaseException as exc:
            job.set_exception(exc)
            raise
        else:
            job.set_result(result)
            return result
        finally:
            with self._lock:
                del self._pending[key]


def file_stamp(folder: Path, suffix: str) -> tuple:
    """One directory walk. Include replacements and same-length saves."""
    if folder.parent.is_symlink() or folder.is_symlink():
        return ()
    items = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(suffix):
                    continue
                try:
                    # On Windows DirEntry may lack the file ID or retain old
                    # metadata after an atomic save. Read the current entry
                    # without following links, even when size and time match.
                    info = os.lstat(entry.path)
                except OSError:
                    continue
                items.append((entry.name, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size))
    except OSError:
        return ()
    return tuple(sorted(items))


def notes_only(before: tuple | None, after: tuple) -> bool:
    """A note patch is safe only when the task set and test receipts agree."""
    return (
        before is not None and after[0] is not None
        and before[:2] == after[:2] and before[3:] == after[3:]
        and before[2] != after[2]
    )


def _changed_note_files(before: tuple, after: tuple) -> list[str]:
    old = {item[0]: item for item in before}
    new = {item[0]: item for item in after}
    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))


class BoardFiles:
    """Read-side caches owned by one server and one configured checkout.

    Ordinary GETs stat the sheets on every request. The short sampling window
    applies only to simultaneous SSE subscribers. No Git or adapter calls while
    holding the sampling lock, and no timer or watcher when there are no tabs.
    """

    def __init__(self, root: Path, poll: float):
        self.root = root
        self.window = min(0.75, max(0.01, poll * 0.75))
        self._sheets_lock = threading.Lock()
        self._sheet_stamp: tuple | None = None
        self._sheets: list[Sheet] = []
        self._sample_lock = threading.Lock()
        self._main_stamp: tuple | None = None
        self._until = 0.0
        self._sample: tuple | None = None
        self._wire: bytes | None = None
        self._patch: tuple[tuple, bytes] | None = None

    def sheets(
        self, read: Callable[[Path], list[Sheet]], *, note_files: list[str] | None = None,
    ) -> list[Sheet]:
        with self._sheets_lock:
            stamp = file_stamp(self.root / ".taskboard/tasks", ".md")
            if self._sheet_stamp != stamp or not stamp:
                self._sheets = read(self.root)
                self._sheet_stamp = stamp
            # Callers may edit a parsed sheet or its nested lists. For a
            # note patch, avoid copying unrelated bodies and nested fields.
            if note_files is not None:
                changed = set(note_files)
                return deepcopy([s for s in self._sheets if f"{s.id}.jsonl" in changed])
            return deepcopy(self._sheets)

    def notes_dir(self) -> Path:
        """Remember an ordinary main checkout only after Git confirmed it.

        Linked worktrees, redirected/common directories and uncertain layouts
        still resolve through Git. Replacing the directory invalidates the hit.
        """
        git = self.root / ".git"
        stamp = None
        try:
            info = git.lstat()
            if (stat.S_ISDIR(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and not os.path.lexists(git / "commondir")):
                stamp = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)
        except OSError:
            pass
        if stamp and self._main_stamp == stamp:
            return self.root / ".taskboard/notes"
        root = notes.storage_root(self.root)
        self._main_stamp = stamp if root == self.root else None
        return root / ".taskboard/notes"

    def _stamp(self, notes_dir: Path | None) -> tuple:
        board = self.root / ".taskboard"
        return (
            notes_dir,
            file_stamp(board / "tasks", ".md"),
            file_stamp(notes_dir, ".jsonl") if notes_dir is not None else (),
            file_stamp(board / "runs", ".jsonl"),
        )

    def read_key(self, notes_dir: Path | None) -> tuple:
        """Fresh on every GET. Never join a pre-save request after a file edit."""
        board = self.root / ".taskboard"
        return (
            self._stamp(notes_dir),
            file_stamp(board / "agent-runs", ".jsonl"),
            file_stamp(board, ".toml"),
        )

    def sample(
        self, notes_dir: Path | None, encode: Callable[[], bytes], *, fresh: bool = False,
        previous: tuple | None = None, encode_notes: Callable[[list[str]], bytes] | None = None,
    ) -> tuple[tuple, bytes]:
        # A newly opened or resumed page may follow a save inside another
        # subscriber's polling window. Recheck metadata before its first event.
        with self._sample_lock:
            now = time.monotonic()
            if fresh or self._sample is None or self._sample[0] != notes_dir or now >= self._until:
                stamp = self._stamp(notes_dir)
                if self._sample != stamp:
                    # Test receipts change readiness, but the sheet-only SSE
                    # payload contains no test results. Reuse those bytes.
                    if self._sample is None or self._sample[:3] != stamp[:3]:
                        self._wire = None
                    self._patch = None
                    self._sample = stamp
                self._until = now + self.window
            if previous == self._sample:
                return self._sample, b""
            # Peers can be at different generations. Keep at most one patch
            # and compare each subscriber's own baseline, including deletions.
            if encode_notes and previous is not None and notes_only(previous, self._sample):
                if self._patch is None or self._patch[0] != previous[2]:
                    names = _changed_note_files(previous[2], self._sample[2])
                    self._patch = previous[2], encode_notes(names)
                return self._sample, self._patch[1]
            if self._wire is None:
                self._wire = encode()
            return self._sample, self._wire
