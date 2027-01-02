"""Per-task notes (``atb note``): an append-only JSONL stream.

Notes live in ``.taskboard/notes/<ID>.jsonl``, one JSON object per line —
``{"timestamp": <UTC ISO 8601>, "by": <name>, "text": <note>}`` — exactly
like ``.taskboard/runs/``: local, untracked and ignored by git. They are the
lightweight "where is this task stuck?" channel: agents and humans append a
sentence, ``atb log`` shows it on the timeline and ``atb review`` shows the
last three.
"""

from __future__ import annotations

import heapq
import json
import os
import stat
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from . import storage
from .errors import AtbError
from .paths import local_record, open_local_record
from .sheet import validate_task_id

#: Maximum length of a single note, in characters (no truncation).
NOTE_LIMIT = 4000
#: Maximum raw byte length decoded for any single JSONL line.
_MAX_NOTE_LINE = 256 * 1024


def storage_root(repo_root: Path) -> Path:
    """Compatibility for console callers that already pass the board root."""
    return repo_root


def notes_path(repo_root: Path, task_id: str) -> Path:
    """Return the JSONL file that stores ``task_id``'s notes."""
    validate_task_id(task_id)
    return repo_root / ".taskboard" / "notes" / f"{task_id}.jsonl"


def validate_text(text: str) -> str:
    """Normalize and validate note text; empty or oversized text raises."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if not cleaned.strip():
        raise AtbError("note text must not be empty")
    if len(cleaned) > NOTE_LIMIT:
        raise AtbError(
            f"note text is {len(cleaned)} characters; the limit is "
            f"{NOTE_LIMIT} (nothing was written)"
        )
    return cleaned


def append_note(
    repo_root: Path, task_id: str, text: str, by: str
) -> dict[str, str]:
    """Append one validated note and return the stored record."""
    cleaned = validate_text(text)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "by": by,
        "text": cleaned,
    }
    path = notes_path(repo_root, task_id)
    if not local_record(path, allow_missing=True):
        raise AtbError("notes must be stored in a regular local file")
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep each complete JSON record together, even for multi-byte text on
    # Windows where append mode alone cannot serialize concurrent writers.
    with storage._directory_lock(path.parent):
        if not local_record(path, allow_missing=True):
            raise AtbError("notes must be stored in a regular local file")
        try:
            with open_local_record(path, "ab", mode_bits=0o600) as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise AtbError(f"cannot write note: {exc}") from exc
    return record


def load_notes(repo_root: Path, task_id: str) -> list[dict[str, str]]:
    """Return every readable note for ``task_id``, oldest first."""
    return read_notes_file(notes_path(repo_root, task_id))


def read_notes_file(path: Path) -> list[dict[str, str]]:
    """Read notes when the main worktree has already been resolved for a batch."""
    return sorted(_iter_notes(path), key=lambda note: note["timestamp"])


def read_recent_notes(path: Path, limit: int = 3) -> list[dict[str, str]]:
    """Return the last ``limit`` notes in timestamp order using O(limit) memory."""
    if limit <= 0:
        return []
    top: list[tuple[tuple[str, int], dict[str, str]]] = []
    for seq, note in enumerate(_iter_notes(path)):
        key = (note["timestamp"], seq)
        if len(top) < limit:
            heapq.heappush(top, (key, note))
        elif key > top[0][0]:
            heapq.heapreplace(top, (key, note))
    top.sort(key=lambda item: item[0])
    return [note for _, note in top]


def recent_notes(repo_root: Path, task_id: str, limit: int = 3) -> list[dict[str, str]]:
    """Return the last ``limit`` notes for ``task_id`` without loading full history."""
    return read_recent_notes(notes_path(repo_root, task_id), limit=limit)


def latest_note(path: Path) -> dict[str, str] | None:
    """Match the last entry of the stable sort without keeping the history."""
    latest = None
    for note in _iter_notes(path):
        if latest is None or note["timestamp"] >= latest["timestamp"]:
            latest = note
    return latest


_MAX_NOTES_BYTES = 16 * 1024 * 1024


def _iter_notes(path: Path) -> Iterator[dict[str, str]]:
    if not local_record(path):
        return
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    try:
        before = path.lstat()
        if (
            stat.S_ISLNK(before.st_mode)
            or not stat.S_ISREG(before.st_mode)
            or getattr(before, "st_reparse_tag", 0)
            or (getattr(before, "st_file_attributes", 0) & reparse_flag)
            or before.st_nlink != 1
        ):
            return
    except OSError:
        return
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_reparse_tag", 0)
            or (getattr(info, "st_file_attributes", 0) & reparse_flag)
            or info.st_nlink != 1
            or not os.path.samestat(before, info)
        ):
            os.close(fd)
            return
        truncated_head = info.st_size > _MAX_NOTES_BYTES
        if truncated_head:
            # Seek 1 byte before the tail window so an exact newline boundary is preserved.
            os.lseek(fd, info.st_size - _MAX_NOTES_BYTES - 1, os.SEEK_SET)
            remaining = _MAX_NOTES_BYTES + 1
        else:
            remaining = info.st_size
        handle = os.fdopen(fd, "rb")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return
    try:
        with handle:
            if truncated_head:
                while remaining:
                    discard = handle.readline(min(remaining, _MAX_NOTE_LINE))
                    if not discard:
                        return
                    remaining -= len(discard)
                    if discard.endswith(b"\n"):
                        break
            while remaining:
                raw_line = handle.readline(min(remaining, _MAX_NOTE_LINE + 1))
                if not raw_line:
                    return
                remaining -= len(raw_line)
                if len(raw_line) > _MAX_NOTE_LINE:
                    while remaining and not raw_line.endswith(b"\n"):
                        raw_line = handle.readline(min(remaining, _MAX_NOTE_LINE))
                        if not raw_line:
                            return
                        remaining -= len(raw_line)
                    continue
                stripped = raw_line.decode("utf-8", errors="replace").strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(record, dict):
                    continue
                text = record.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                yield {
                    "timestamp": str(record.get("timestamp") or ""),
                    "by": str(record.get("by") or ""),
                    "text": text,
                }
    except OSError:
        return
