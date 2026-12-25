"""Coalesce slow console reads across browser tabs without blocking delivery."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, sessions
from .sheet import Sheet


def linked_activity(cfg: config.Config, sheets: list[Sheet]) -> dict:
    """Match the session panel's worktree/branch rules without replaying transcripts.

    Full time-window and tool-event attribution is available from atb status
    and the default tasks API. Neither should run on every live refresh.
    """
    since = datetime.now(timezone.utc) - timedelta(days=30)
    collected, _ = sessions.collect_sessions(since, None)
    worktrees, branches = sessions.session_task_maps(cfg, sheets)
    activity: dict[str, dict] = {}
    for session in collected:
        end = session.last_active_at
        if end is None:
            continue
        task_id = sessions.map_session_to_task(session, worktrees, branches)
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

    def __init__(self, ttl: float = 90.0):
        self.ttl = ttl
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
                self._values[slot] = (mapping, time.monotonic() + self.ttl, status, values)
                if not old or (status, values) != old[2:]:
                    root = slot[0]
                    self._revisions[root] = self._revisions.get(root, 0) + 1
                return
