"""Coalesce slow console reads across browser tabs without blocking delivery."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypeVar

from . import config, sessions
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
        self._generations: dict[tuple, int] = {}
        self._revisions: dict[Path, int] = {}

    def revision(self, root: Path) -> int:
        with self._lock:
            return self._revisions.get(root, 0)

    def clear(self, root: Path, kind: str) -> None:
        slot = (root, kind)
        with self._lock:
            had_value = self._values.pop(slot, None) is not None
            self._delays.pop(slot, None)
            self._generations[slot] = self._generations.get(slot, 0) + 1
            if had_value:
                self._revisions[root] = self._revisions.get(root, 0) + 1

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
                gen = self._generations.get(slot, 0)
                self._work[slot] = (mapping, collect, gen)
                if not running:
                    try:
                        worker = threading.Thread(
                            target=self._fill, args=(slot,), name=f"atb-{kind}", daemon=True,
                        )
                        worker.start()
                    except BaseException:
                        self._work.pop(slot, None)
                        raise
            return (cached[2], cached[3]) if cached else ("pending", {})

    def _fill(self, slot: tuple) -> None:
        while True:
            with self._lock:
                mapping, collect, gen = self._work[slot]
            try:
                values = collect()
                status = "ready"
            except Exception:
                # Adapter errors must never echo private messages to the UI.
                status, values = "unavailable", {}
            with self._lock:
                current = self._work.get(slot)
                if current is None:
                    return
                if current[2] != gen or current[0] != mapping:
                    continue
                if self._generations.get(slot, 0) != gen:
                    del self._work[slot]
                    return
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


def file_stamp(folder: Path, suffix: str, *, check_parent: bool = True) -> tuple:
    """One directory walk. Include replacements and same-length saves."""
    if (check_parent and folder.parent.is_symlink()) or folder.is_symlink():
        return ()
    items = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(suffix):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    # On Windows, DirEntry.stat() populates from FindFirstFile
                    # with st_ino == 0; fall back to os.lstat() so same-mtime
                    # atomic replacements still invalidate reliably.
                    if info.st_ino == 0:
                        info = os.lstat(entry.path)
                except OSError:
                    continue
                items.append((entry.name, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size))
    except OSError:
        return ()
    return tuple(sorted(items))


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
        self._until = 0.0
        self._sample: tuple | None = None
        self._wire = b""

    def sheets(self, read: Callable[[Path], list[Sheet]]) -> list[Sheet]:
        with self._sheets_lock:
            stamp = file_stamp(self.root / ".taskboard/tasks", ".md")
            if self._sheet_stamp != stamp or not stamp:
                self._sheets = read(self.root)
                self._sheet_stamp = stamp
            # Callers may edit a parsed sheet or its nested lists.
            return deepcopy(self._sheets)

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
            file_stamp(board, ".toml", check_parent=False),
        )

    def sample(
        self, notes_dir: Path | None, encode: Callable[[], bytes], *, fresh: bool = False,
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
                        self._wire = encode()
                    self._sample = stamp
                self._until = now + self.window
            return self._sample, self._wire
