"""Per-task notes (``atb note``): an append-only JSONL stream.

Notes live in ``.taskboard/notes/<ID>.jsonl``, one JSON object per line —
``{"timestamp": <UTC ISO 8601>, "by": <name>, "text": <note>}`` — exactly
like ``.taskboard/runs/``: local, untracked and ignored by git. They are the
lightweight "where is this task stuck?" channel: agents and humans append a
sentence, ``atb log`` shows it on the timeline and ``atb review`` shows the
last three.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from . import gitops, storage
from .errors import AtbError
from .paths import local_record
from .sheet import validate_task_id

#: Maximum length of a single note, in characters (no truncation).
NOTE_LIMIT = 4000


def storage_root(repo_root: Path) -> Path:
    """The repository whose ``.taskboard/notes`` holds every note.

    Notes are written from wherever an agent works — usually a linked task
    worktree — but they must be visible in the main repository (`atb log`,
    `atb review`, `atb serve`). So the storage root is always the MAIN
    worktree, found through the shared git directory, never the current
    checkout.
    """
    try:
        # Ignore GIT_DIR etc. inherited from a hook in a different checkout.
        with gitops.per_worktree():
            return gitops.main_worktree_root(repo_root)
    except (gitops.GitError, OSError) as exc:
        if (repo_root / ".git").is_file():
            raise AtbError("cannot locate the main worktree for task notes") from exc
        return Path(repo_root)


def notes_path(repo_root: Path, task_id: str) -> Path:
    """Return the JSONL file that stores ``task_id``'s notes."""
    validate_task_id(task_id)
    return storage_root(repo_root) / ".taskboard" / "notes" / f"{task_id}.jsonl"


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
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep each complete JSON record together, even for multi-byte text on
    # Windows where append mode alone cannot serialize concurrent writers.
    with storage._directory_lock(path.parent), path.open("ab") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return record


def load_notes(repo_root: Path, task_id: str) -> list[dict[str, str]]:
    """Return every readable note for ``task_id``, oldest first."""
    return read_notes_file(notes_path(repo_root, task_id))


def read_notes_file(path: Path) -> list[dict[str, str]]:
    """Read notes when the main worktree has already been resolved for a batch."""
    return sorted(_iter_notes(path), key=lambda note: note["timestamp"])


def latest_note(path: Path) -> dict[str, str] | None:
    """Match the last entry of the stable sort without keeping the history."""
    latest = None
    for note in _iter_notes(path):
        if latest is None or note["timestamp"] >= latest["timestamp"]:
            latest = note
    return latest


def _iter_notes(path: Path) -> Iterator[dict[str, str]]:
    if not local_record(path):
        return
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line.strip())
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
