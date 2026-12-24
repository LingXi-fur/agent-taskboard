"""Antigravity sessions (read-only): ``~/.gemini/antigravity/conversations/*.db``.

Antigravity keeps one SQLite database per conversation. Only usage metadata is
read; conversation text and tool outputs are never selected.

Field sources (protobuf payloads inside the database):

* ``steps.metadata`` field 1 (nested): field 1 is the step time in Unix
  seconds, field 2 the sub-second part. ``steps.metadata`` field 4 is the tool
  call: field 2 the tool name and field 3 a JSON argument object.
* ``gen_metadata.data`` field 1 (nested): field 4 is the token usage message,
  field 19 the model name, and field 20 a key/value entry. Inside usage field 2
  is input, field 3 is output and field 5 is cache read. The ``last_step_index``
  key ties a model call to its step and ``request_id`` deduplicates rows.
* ``gen_metadata.data`` field 1.4.9 and 1.4.10 are output sub-breakdowns and are
  intentionally ignored so they are never counted twice.

The adapter opens every database with ``mode=ro`` (``PRAGMA query_only``), so
a running Antigravity keeps writing. A conversation whose database is locked,
corrupt, or missing the expected schema is skipped; the other conversations
still load. Antigravity records no working directory (its temporary-project
sessions only carry ``outside-*`` ids), so ``cwd`` stays empty: task attribution
uses the absolute file paths in tool calls and the task time window.

The parse cache key includes the ``-wal`` sidecar size and mtime: while the app
runs, writes often land in ``<uuid>.db-wal`` and the main file alone can stay
unchanged. Override the store with ``ATB_ANTIGRAVITY_DIR``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote

from .base import (
    Session,
    SessionEvent,
    add_usage,
    classify_state,
    finish_usage,
    home,
    usage_bucket,
    utcnow,
)

if TYPE_CHECKING:
    from ..cache import ParseCache

NAME = "antigravity"

#: File paths Antigravity puts in documentation examples, never real evidence.
_PLACEHOLDER_PATHS = (
    "file:///absolute/path/to/file",
    "/absolute/path/to/file",
    "file://",
)

#: JSON keys that carry a path or a command (never file contents).
_EVIDENCE_KEYS = ("CommandLine", "Path", "TargetFile", "file_path", "filePath", "path")

_WIRE_VARINT = 0
_WIRE_FIXED64 = 1
_WIRE_BYTES = 2
_WIRE_FIXED32 = 5


class _BadProtobuf(Exception):
    """A metadata blob is truncated or uses an unknown wire type."""


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    end = len(buf)
    while True:
        if pos >= end or shift >= 70:
            raise _BadProtobuf("truncated or oversized varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
        shift += 7


def _iter_fields(buf: bytes):
    """Yield ``(field_number, wire_type, value)`` from one protobuf message."""
    pos = 0
    end = len(buf)
    while pos < end:
        key, pos = _read_varint(buf, pos)
        field = key >> 3
        wire = key & 7
        if field == 0:
            raise _BadProtobuf("invalid field number 0")
        if wire == _WIRE_VARINT:
            value, pos = _read_varint(buf, pos)
            yield field, wire, value
        elif wire == _WIRE_FIXED64:
            if pos + 8 > end:
                raise _BadProtobuf("truncated fixed64")
            yield field, wire, buf[pos:pos + 8]
            pos += 8
        elif wire == _WIRE_FIXED32:
            if pos + 4 > end:
                raise _BadProtobuf("truncated fixed32")
            yield field, wire, buf[pos:pos + 4]
            pos += 4
        elif wire == _WIRE_BYTES:
            length, pos = _read_varint(buf, pos)
            if length < 0 or pos + length > end:
                raise _BadProtobuf("truncated length-delimited field")
            yield field, wire, buf[pos:pos + length]
            pos += length
        else:
            raise _BadProtobuf(f"unknown wire type {wire}")


def _decode(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text or None


def _clean_text(value: str) -> str:
    """URL-decode one path/command and remove documentation placeholders.

    Antigravity stores some paths as ``file:///Users/example/%E4%BB%A3...``; the
    percent-decoded absolute path is what the worktree matcher needs.
    """
    text = unquote(value)
    for placeholder in _PLACEHOLDER_PATHS:
        text = text.replace(placeholder, " ")
    return text.strip()


def _tool_parts(value: bytes) -> list[str]:
    """Tool name plus its path/command arguments from one field-4 message."""
    tool = ""
    args = None
    for inner, inner_wire, inner_value in _iter_fields(value):
        if inner == 2 and inner_wire == _WIRE_BYTES:
            tool = _decode(inner_value) or ""
        elif inner == 3 and inner_wire == _WIRE_BYTES:
            try:
                parsed = json.loads(inner_value.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                args = parsed
    parts: list[str] = []
    if tool:
        parts.append(tool[:80])
    if args is not None:
        for key in _EVIDENCE_KEYS:
            value = args.get(key)
            if not isinstance(value, str) or not value:
                continue
            cleaned = _clean_text(value)
            if cleaned:
                parts.append(cleaned[:300])
    return parts


def _step_info(metadata: bytes) -> tuple[int | None, str]:
    """Read a step once: time from ``metadata.1.1`` and tool evidence.

    Parsing both fields in one pass matters on a large conversation store:
    the blobs add up to tens of megabytes.
    """
    seconds = None
    parts: list[str] = []
    for field, wire, value in _iter_fields(metadata):
        if field == 1 and wire == _WIRE_BYTES and seconds is None:
            for inner, inner_wire, inner_value in _iter_fields(value):
                if inner == 1 and inner_wire == _WIRE_VARINT and inner_value > 0:
                    seconds = inner_value
                    break
        elif field == 4 and wire == _WIRE_BYTES:
            parts.extend(_tool_parts(value))
    return seconds, " ".join(parts)


def _usage_parts(usage: bytes) -> tuple[int, int, int]:
    """Decode ``1.4``: input field 2, output field 3, cache read field 5."""
    inp = outp = cache_read = 0
    for field, wire, value in _iter_fields(usage):
        if wire != _WIRE_VARINT:
            continue
        if field == 2:
            inp = value
        elif field == 3:
            outp = value
        elif field == 5:
            cache_read = value
    return inp, outp, cache_read


def _kv_entry(value: bytes) -> tuple[str | None, bytes | None]:
    key = None
    raw_value = None
    for inner, inner_wire, inner_value in _iter_fields(value):
        if inner == 1 and inner_wire == _WIRE_BYTES:
            key = _decode(inner_value)
        elif inner == 2 and inner_wire == _WIRE_BYTES:
            raw_value = inner_value
    return key, raw_value


@dataclass(frozen=True)
class _GenCall:
    """One model call decoded from ``gen_metadata``."""

    model: str
    input: int
    output: int
    cache_read: int
    step_index: int | None
    request_id: str | None


def _gen_call(data: bytes) -> _GenCall | None:
    outer = None
    for field, wire, value in _iter_fields(data):
        if field == 1 and wire == _WIRE_BYTES:
            outer = value
            break
    if outer is None:
        return None

    usage = None
    model = ""
    entries: dict[str, bytes] = {}
    for field, wire, value in _iter_fields(outer):
        if field == 4 and wire == _WIRE_BYTES:
            usage = value
        elif field == 19 and wire == _WIRE_BYTES:
            model = _decode(value) or ""
        elif field == 20 and wire == _WIRE_BYTES:
            key, raw_value = _kv_entry(value)
            if key is not None and raw_value is not None:
                entries[key] = raw_value
    if usage is None:
        return None
    inp, outp, cache_read = _usage_parts(usage)
    request_id = entries.get("request_id")
    step_index = None
    raw_step = entries.get("last_step_index")
    if raw_step is not None:
        try:
            step_index = int(raw_step.decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            step_index = None
    return _GenCall(
        model=model,
        input=inp,
        output=outp,
        cache_read=cache_read,
        step_index=step_index,
        request_id=_decode(request_id) if request_id is not None else None,
    )


@dataclass(frozen=True)
class _Stamp:
    """``stat`` subset used by the parse cache (main file plus ``-wal``)."""

    st_size: int
    st_mtime_ns: int


def _stamp(path: Path) -> _Stamp:
    """Cache identity: main database plus its WAL sidecar.

    Antigravity writes through WAL, so the main file can keep its old size and
    mtime while a conversation grows in ``<uuid>.db-wal``. Summing both sizes
    and taking the newest mtime invalidates the entry on either change.
    """
    stat = path.stat()
    size = stat.st_size
    mtime_ns = stat.st_mtime_ns
    wal = path.with_name(path.name + "-wal")
    try:
        wal_stat = wal.stat()
    except OSError:
        pass
    else:
        size += wal_stat.st_size
        mtime_ns = max(mtime_ns, wal_stat.st_mtime_ns)
    return _Stamp(size, mtime_ns)


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Open read-only; never create or recover the file."""
    uri = f"file:{Path(os.path.abspath(path)).as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        try:
            connection = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=2.0)
        except sqlite3.Error:
            raise
    connection.execute("PRAGMA query_only = 1")
    return connection


@dataclass
class _Parsed:
    id: str
    started_at: datetime | None
    last_active_at: datetime | None
    model: str
    usage: dict[str, int] | None
    events: list[SessionEvent]


def data_dir() -> Path:
    """Antigravity's data directory (default ``~/.gemini/antigravity``).

    ``AntigravityAdapter.store()`` reads ``<data_dir>/conversations`` unless
    ``ATB_ANTIGRAVITY_DIR`` points directly at an override directory; when that
    override ends in ``conversations``, return its parent so sibling data
    directories (such as ``brain/``) are covered too -- unless that parent is
    the home directory or a filesystem root, which would make the off-repo
    check ignore every path under it.
    """
    override = os.environ.get("ATB_ANTIGRAVITY_DIR")
    if override:
        path = Path(override)
        if path.name != "conversations":
            return path
        parent = path.parent
        if parent == parent.parent or parent.expanduser() == home():
            return path
        return parent
    return home() / ".gemini" / "antigravity"


class AntigravityAdapter:
    name = NAME

    def __init__(self, root: Path | None = None):
        self._root = root

    def store(self) -> Path:
        if self._root is None:
            override = os.environ.get("ATB_ANTIGRAVITY_DIR")
            self._root = (
                Path(override)
                if override
                else data_dir() / "conversations"
            )
        return Path(self._root)

    def available(self) -> bool:
        return self.store().is_dir()

    def _databases(self) -> list[Path]:
        root = self.store()
        try:
            entries = sorted(root.iterdir())
        except OSError:
            return []
        return [
            path
            for path in entries
            if path.is_file()
            and path.suffix == ".db"
            and path.name != "conversation_summaries.db"
        ]

    def sessions(
        self, since: datetime, *, cache: ParseCache | None = None
    ) -> Iterator[Session]:
        store = self.store()
        if not store.is_dir():
            return
        since_aware = (
            since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
        )
        since_ts = since_aware.timestamp()

        candidates: list[tuple[Path, _Stamp]] = []
        for path in self._databases():
            try:
                stamp = _stamp(path)
            except OSError:
                continue
            if cache is not None:
                cache.mark_seen(NAME, path)
            # A file whose every byte is older than the cutoff cannot hold a
            # newer step; skip the SQLite open entirely.
            if stamp.st_mtime_ns / 1_000_000_000 < since_ts:
                continue
            candidates.append((path, stamp))

        cached: dict[Path, object] = {}
        misses: list[Path] = []
        for path, stamp in candidates:
            record = cache.get(NAME, path, stamp) if cache is not None else None
            if record is not None:
                cached[path] = record
            else:
                misses.append(path)

        # Each conversation is an independent SQLite file; reading and
        # protobuf-decoding several at once keeps a cold store (hundreds of
        # conversations) from serialising all the I/O and parsing.
        parsed = self._parse_many(misses)

        now = utcnow()
        for path, stamp in candidates:
            record = cached.get(path)
            if record is not None:
                meta = record.meta
                usage = dict(record.usage) if record.usage is not None else None
                events_loader = _cached_events_loader(cache, record, path, self)
            else:
                result = parsed.get(path)
                if result is None:
                    continue  # locked/corrupt session: skip, keep the rest
                meta = {
                    "id": result.id,
                    "cwd": "",
                    "branch": "",
                    "started_at": result.started_at,
                    "last_active_at": result.last_active_at,
                    "pending_user_turn": False,
                    "model": result.model,
                    "last_message": "",
                    "extra": {},
                }
                usage = result.usage
                events = result.events
                events_loader = lambda events=events: events
                if cache is not None:
                    record = cache.put(
                        NAME,
                        path,
                        stamp,
                        meta,
                        has_usage=True,
                        usage=usage,
                        has_events=True,
                        events=events,
                    )
                    events_loader = _cached_events_loader(
                        cache, record, path, self
                    )

            last_active = meta["last_active_at"]
            if last_active is None or last_active < since_aware:
                continue
            yield Session(
                adapter=NAME,
                id=meta["id"],
                cwd="",
                branch="",
                started_at=meta["started_at"],
                last_active_at=last_active,
                state=classify_state(last_active=last_active, now=now),
                model=meta["model"],
                last_message="",
                usage=usage,
                events_loader=events_loader,
            )

    def _parse_many(self, paths: list[Path]) -> dict[Path, _Parsed | None]:
        """Parse uncached conversations concurrently; order is preserved."""
        if not paths:
            return {}
        workers = min(8, len(paths), os.cpu_count() or 1)
        if workers <= 1:
            return {path: self._parse_safe(path) for path in paths}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(self._parse_safe, paths))
        return dict(zip(paths, results))

    def _parse_safe(self, path: Path) -> _Parsed | None:
        try:
            return self._parse(path)
        except (sqlite3.Error, OSError, _BadProtobuf, ValueError, TypeError):
            return None

    def _parse(self, path: Path) -> _Parsed | None:
        """Read one conversation database; returns None when it has no steps."""
        connection = _connect_ro(path)
        try:
            rows = connection.execute(
                "SELECT idx, metadata FROM steps ORDER BY idx"
            ).fetchall()
            gen_rows = connection.execute(
                "SELECT idx, data FROM gen_metadata ORDER BY idx"
            ).fetchall()
        finally:
            connection.close()

        timestamps: dict[int, datetime] = {}
        evidence: dict[int, str] = {}
        for idx, metadata in rows:
            if type(idx) is not int or not isinstance(metadata, (bytes, bytearray)):
                continue
            blob = bytes(metadata)
            try:
                seconds, tool = _step_info(blob)
            except _BadProtobuf:
                continue
            if seconds is not None:
                try:
                    timestamps[idx] = datetime.fromtimestamp(
                        seconds, tz=timezone.utc
                    )
                except (OverflowError, OSError, ValueError):
                    pass
            if tool:
                evidence[idx] = tool
        if not timestamps:
            return None

        seen_requests: set[str] = set()
        models: Counter[str] = Counter()
        per_step: dict[int, list[tuple[int, int, int]]] = {}
        totals, present = usage_bucket()
        any_usage = False
        for _idx, data in gen_rows:
            if not isinstance(data, (bytes, bytearray)):
                continue
            try:
                call = _gen_call(bytes(data))
            except _BadProtobuf:
                continue
            if call is None or call.input + call.output + call.cache_read == 0:
                continue
            if call.request_id is not None:
                if call.request_id in seen_requests:
                    continue
                seen_requests.add(call.request_id)
            any_usage = True
            if call.model:
                models[call.model] += 1
            add_usage(totals, present, "input", call.input)
            add_usage(totals, present, "output", call.output)
            add_usage(totals, present, "cache_read", call.cache_read)
            if call.step_index is not None:
                per_step.setdefault(call.step_index, []).append(
                    (call.input, call.output, call.cache_read)
                )

        usage = finish_usage(totals, present) if any_usage else None

        events: list[SessionEvent] = []
        for idx in sorted(set(evidence) | set(per_step)):
            event_usage = None
            calls = per_step.get(idx)
            if calls:
                step_totals, step_present = usage_bucket()
                step_total = 0
                for inp, outp, cache_read in calls:
                    add_usage(step_totals, step_present, "input", inp)
                    add_usage(step_totals, step_present, "output", outp)
                    add_usage(step_totals, step_present, "cache_read", cache_read)
                    step_total += inp + outp + cache_read
                event_usage = finish_usage(step_totals, step_present, step_total)
            events.append(
                SessionEvent(
                    timestamp=timestamps.get(idx),
                    evidence=evidence.get(idx, ""),
                    usage=event_usage,
                )
            )

        ordered_times = [timestamps[idx] for idx in timestamps]
        return _Parsed(
            id=path.stem,
            started_at=min(ordered_times),
            last_active_at=max(ordered_times),
            model=models.most_common(1)[0][0] if models else "",
            usage=usage,
            events=events,
        )


def _cached_events_loader(
    cache: ParseCache, record, path: Path, adapter: AntigravityAdapter
):
    """Decode events from the cache; re-read the database on a corrupt entry."""

    def load() -> list[SessionEvent]:
        decoded = cache.decode_events(record)
        if decoded is not None:
            return decoded
        try:
            parsed = adapter._parse(path)
        except (sqlite3.Error, OSError, _BadProtobuf):
            return []
        if parsed is None:
            return []
        cache.set_events(record, parsed.events)
        return parsed.events

    return load
