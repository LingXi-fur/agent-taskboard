"""Small reads from local task receipts and captured logs."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

from .paths import local_record


_MAX_RECORD = 1024 * 1024


@contextmanager
def _open_record(path: Path) -> Iterator[BinaryIO]:
    """Walk .taskboard and the store without following links, then pin the file."""
    from ._fingerprint import board_directory

    with board_directory(path.parent) as store:
        with store.open_regular(path.name) as (fd, info):
            if info.st_nlink != 1:
                raise ValueError("linked record")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                yield handle


def run_history(repo_root: Path, task_id: str) -> Iterator[dict]:
    """Stream a fixed snapshot, skipping malformed or oversized individual lines."""
    from .sheet import TASK_ID_RE

    if not TASK_ID_RE.fullmatch(task_id):
        return
    try:
        with _open_record(repo_root / ".taskboard" / "runs" / f"{task_id}.jsonl") as handle:
            remaining = os.fstat(handle.fileno()).st_size
            while remaining:
                line = handle.readline(min(remaining, _MAX_RECORD + 1))
                if not line:
                    return
                remaining -= len(line)
                if len(line) > _MAX_RECORD:
                    while remaining and not line.endswith(b"\n"):
                        line = handle.readline(min(remaining, _MAX_RECORD))
                        if not line:
                            return
                        remaining -= len(line)
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    yield record
    except (OSError, ValueError):
        return


def last_json_object(path: Path) -> dict | None:
    """Decode only the last nonblank JSONL record, including a long final line.

    A partial write must never make an older passing test appear current.
    """
    parts = []
    try:
        with _open_record(path) as handle:
            end = handle.seek(0, 2)
            limit = max(0, end - _MAX_RECORD)
            while end:
                if end <= limit:
                    return None
                start = max(limit, end - 8192)
                handle.seek(start)
                block = handle.read(end - start)
                if len(block) != end - start:
                    return None  # truncated while reading
                end = start
                if not parts:
                    block = block.rstrip()
                    if not block:
                        continue
                split = max(block.rfind(b"\n"), block.rfind(b"\r"))
                parts.append(block[split + 1:])
                if split >= 0:
                    break
        if not parts:
            return None
        record = json.loads(b"".join(reversed(parts)).decode("utf-8").strip())
    except (OSError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def log_tail(path: Path, max_chars: int) -> str:
    """Use a bounded UTF-8 suffix and preserve text-mode newline handling."""
    if max_chars <= 0 or not local_record(path):
        return ""
    try:
        with path.open("rb") as handle:
            end = handle.seek(0, 2)
            # A code point occupies at most four bytes. Include a boundary
            # character so a split multibyte sequence can't enter the result.
            start = max(0, end - 4 * (max_chars + 1))
            handle.seek(start)
            raw = handle.read(end - start)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return text[-max_chars:]
