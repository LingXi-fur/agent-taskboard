"""Small reads from local task receipts and captured logs."""

from __future__ import annotations

import json
from pathlib import Path

from .paths import local_record


def last_json_object(path: Path) -> dict | None:
    """Decode only the last nonblank JSONL record, including a long final line.

    A partial write must never make an older passing test appear current.
    """
    if not local_record(path):
        return None
    parts = []
    try:
        with path.open("rb") as handle:
            end = handle.seek(0, 2)
            while end:
                start = max(0, end - 8192)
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
