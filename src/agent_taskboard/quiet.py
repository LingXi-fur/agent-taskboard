"""Reuse clean *notification probes* for small linked checkouts.

Never used to compute board state, review results or writes. Each server
serializes probes per repository. No timers, listeners or helper processes.
"""

from __future__ import annotations

import hashlib
from itertools import islice
import os
import stat
import time
from pathlib import Path

from . import gitops


_MAX_ENTRIES = 512
_MAX_TREES = 8
_MAX_AGE = 30.0


def _plain(info: os.stat_result) -> bool:
    return (
        (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _stamp(info: os.stat_result) -> tuple:
    return info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _signature(root: Path, tree: Path) -> bytes | None:
    """Stat a bounded tree and its linked index. Unknown layouts use Git."""
    common = root / ".git"
    slots = common / "worktrees"
    pointer = tree / ".git"
    for directory in (common, slots, tree):
        info = directory.lstat()
        if not _plain(info) or not stat.S_ISDIR(info.st_mode):
            return None
    info = pointer.lstat()
    if not _plain(info) or not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
        return None
    with pointer.open("rb") as stream:
        line = stream.read(4097)
    if not line.startswith(b"gitdir: ") or len(line) > 4096:
        return None
    # Trust only one direct child of this repository's worktree registry.
    # Do not resolve, glob or follow a location supplied by the pointer.
    slot = Path(os.fsdecode(line[8:].rstrip(b"\r\n")))
    if slot.parent != slots or slot.name in {"", ".", ".."}:
        return None
    info = slot.lstat()
    if not _plain(info) or not stat.S_ISDIR(info.st_mode):
        return None
    digest = hashlib.sha256(line)
    for name in (slot / "index", slot / "HEAD", common / "config"):
        info = name.lstat()
        if not _plain(info) or not stat.S_ISREG(info.st_mode):
            return None
        if name.name == "index" and info.st_size > 64 * 1024:
            return None
        digest.update(repr(_stamp(info)).encode())

    # Enumerate at most one extra name to detect overflow. Directory order
    # can change between scans even when all file metadata stays the same.
    pending = [os.fspath(tree)]
    remaining = _MAX_ENTRIES
    while pending:
        folder = pending.pop()
        digest.update(os.fsencode(folder) + b"\0")
        with os.scandir(folder) as scan:
            entries = list(islice(scan, remaining + 1))
        remaining -= len(entries)
        if remaining < 0:
            return None
        entries.sort(key=lambda entry: entry.name)
        for entry in entries:
            # A Windows DirEntry can have stale attributes and a zero inode.
            # Fetch the file's own identity without following symbolic links.
            info = os.lstat(entry.path)
            if not _plain(info) or (entry.name == ".git" and folder != os.fspath(tree)):
                return None
            digest.update(os.fsencode(entry.name) + b"\0")
            digest.update(repr(_stamp(info)).encode())
            if stat.S_ISDIR(info.st_mode):
                pending.append(entry.path)
    return digest.digest()


class QuietCheckouts:
    """Keep at most eight clean fingerprints. Dirty checkouts always use Git."""

    def __init__(self, root: Path):
        self.root = root
        self._clean: dict[Path, tuple[float, str, bytes | None]] = {}
        self._heads: dict[Path, str] = {}

    def begin(self, registered: list[dict], active: list[Path]) -> None:
        heads = {Path(w["path"]): w["head"] for w in registered
                 if w.get("path") and w.get("head") and not w.get("prunable")}
        self._heads = {path: heads[path] for path in active[:_MAX_TREES] if path in heads}
        self._clean = {p: value for p, value in self._clean.items() if p in self._heads}

    def entries(self, tree: Path) -> list:
        head = self._heads.get(tree)
        now = time.monotonic()
        old = self._clean.pop(tree, None)
        if not head:
            return gitops.uncommitted_entries(tree)
        if old and old[2] is None and now < old[0]:
            # Oversized, inaccessible, dirty or unusual checkout. Avoid paying
            # for both the metadata pass and Git at every poll.
            self._clean[tree] = old
            return gitops.uncommitted_entries(tree)
        try:
            key = _signature(self.root, tree)
        except (OSError, ValueError, RuntimeError):
            key = None
        if key and old and now < old[0] and (head, key) == old[1:]:
            self._clean[tree] = old
            return []
        entries = gitops.uncommitted_entries(tree)
        self._clean[tree] = (now + _MAX_AGE, head, None if entries else key)
        return entries
