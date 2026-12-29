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

The parse cache key includes the ``-wal`` sidecar identity and header: while the app
runs, writes often land in ``<uuid>.db-wal`` and the main file alone can stay
unchanged. Override the store with ``ATB_ANTIGRAVITY_DIR``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import struct
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from heapq import nlargest
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import unquote, urlsplit

from . import _paths
from ._sqlite import sqlite_uri as _sqlite_uri
from .base import (
    AdapterError,
    Session,
    SessionEvent,
    adapter_home as home,
    add_usage,
    classify_state,
    finish_usage,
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


_FILE_URI_RE = re.compile(r"(?i:file://)[^\s\"'<>|;&)]+")
_SECOND_ARG_RE = re.compile(r"\s(?:[A-Za-z]:[\\/]|~[\\/]|/|\\\\|--?\w)")
_NEEDS_PATH_QUOTE = frozenset(" \t<>|;&(),'\"")


def _strip_file_uri(raw: str) -> str:
    if raw.lower() == "file:///absolute/path/to/file":
        return " "
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return " "
    path = parsed.path
    if parsed.netloc and parsed.netloc.lower() not in ("localhost", "[::1]", "127.0.0.1"):
        path = f"//{parsed.netloc}{path}" if path.strip("/") else ""
    elif not path.strip("/"):
        path = ""
    elif re.match(r"^/+[A-Za-z](?::|%3[Aa])[\\/]", path):
        path = path.lstrip("/")
    return path or " "


def _quote_structured_path(value: str) -> str:
    if any(ch in _NEEDS_PATH_QUOTE for ch in value):
        return json.dumps(value, ensure_ascii=False)
    return value


_CMD_PLACEHOLDERS = (
    "file:///absolute/path/to/file",
    "/absolute/path/to/file",
)


def _clean_command_text(value: str) -> str:
    """Strip documentation placeholders while keeping ``file://`` URI tokens intact."""
    text = value
    for placeholder in _CMD_PLACEHOLDERS:
        text = text.replace(placeholder, " ")
    return text.strip()


def _clean_text(value: str) -> str:
    """URL-decode one path/command and remove documentation placeholders.

    Antigravity stores some paths as ``file:///Users/example/%E4%BB%A3...``; the
    percent-decoded absolute path is what the worktree matcher needs.
    """
    if "file://" in value.lower():
        stripped = value.strip()
        if (
            stripped[:7].lower() == "file://"
            and stripped.lower().count("file://") == 1
            and not any(ch in stripped for ch in "\r\n\"'<>|;")
            and not _SECOND_ARG_RE.search(stripped)
        ):
            value = _strip_file_uri(stripped)
        else:
            value = _FILE_URI_RE.sub(lambda m: _strip_file_uri(m.group(0)), value)
    text = unquote(value)
    for placeholder in _PLACEHOLDER_PATHS:
        text = text.replace(placeholder, " ")
    return text.strip()


# Hot readers compare full tags (field << 3 | wire) and pass absolute
# bounds into nested messages. Only selected leaf strings need a slice.
def _long_varint(buf: bytes, pos: int, end: int) -> tuple[int, int]:
    """Continue after a high-bit byte, respecting the enclosing message."""
    value = buf[pos - 1] & 0x7f
    shift = 7
    while pos < end and shift < 70:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, pos
        shift += 7
    raise _BadProtobuf("truncated or oversized varint")


def _skip_field(buf: bytes, pos: int, end: int, tag: int) -> int:
    """Validate an unwanted value without materializing it."""
    if tag < 8:
        raise _BadProtobuf("invalid field number 0")
    wire = tag & 7
    if wire == _WIRE_BYTES:
        if pos >= end:
            raise _BadProtobuf("truncated or oversized varint")
        length = buf[pos]
        pos += 1
        if length >= 0x80:
            length, pos = _long_varint(buf, pos, end)
        pos += length
        if length < 0 or pos > end:
            raise _BadProtobuf("truncated length-delimited field")
    elif wire == _WIRE_VARINT:
        limit = pos + 10
        while pos < end and pos < limit:
            pos += 1
            if buf[pos - 1] < 0x80:
                return pos
        raise _BadProtobuf("truncated or oversized varint")
    elif wire == _WIRE_FIXED64:
        pos += 8
        if pos > end:
            raise _BadProtobuf("truncated fixed64")
    elif wire == _WIRE_FIXED32:
        pos += 4
        if pos > end:
            raise _BadProtobuf("truncated fixed32")
    else:
        raise _BadProtobuf(f"unknown wire type {wire}")
    return pos


def _tool_parts(value: bytes, pos: int = 0, end: int | None = None) -> list[str]:
    """Tool name plus its path/command arguments from one field-4 message."""
    if end is None:
        end = len(value)
    tool = ""
    args = None
    while pos < end:
        tag = value[pos]
        pos += 1
        if tag >= 0x80:
            tag, pos = _long_varint(value, pos, end)
        if tag not in (18, 26):
            pos = _skip_field(value, pos, end, tag)
            continue
        if pos >= end:
            raise _BadProtobuf("truncated or oversized varint")
        length = value[pos]
        pos += 1
        if length >= 0x80:
            length, pos = _long_varint(value, pos, end)
        start = pos
        pos += length
        if length < 0 or pos > end:
            raise _BadProtobuf("truncated length-delimited field")
        if tag == 18:
            tool = _decode(value[start:pos]) or ""
        else:
            try:
                parsed = json.loads(value[start:pos].decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, dict):
                args = parsed
    parts: list[str] = []
    if tool:
        parts.append(tool[:80])
    if args is not None:
        for key in _EVIDENCE_KEYS:
            argument = args.get(key)
            if not isinstance(argument, str) or not argument:
                continue
            is_cmd = key == "CommandLine"
            cleaned = _clean_command_text(argument) if is_cmd else _clean_text(argument)
            if cleaned:
                clipped = cleaned[:300]
                parts.append(clipped if is_cmd else _quote_structured_path(clipped))
    return parts


def _step_seconds(buf: bytes, pos: int, end: int) -> int | None:
    """Stop at the first positive field 1, as in the original reader."""
    while pos < end:
        tag = buf[pos]
        pos += 1
        if tag >= 0x80:
            tag, pos = _long_varint(buf, pos, end)
        if tag != 8:
            pos = _skip_field(buf, pos, end, tag)
            continue
        if pos >= end:
            raise _BadProtobuf("truncated or oversized varint")
        number = buf[pos]
        pos += 1
        if number >= 0x80:
            number, pos = _long_varint(buf, pos, end)
        if number > 0:
            return number
    return None


def _step_info(metadata: bytes) -> tuple[int | None, str]:
    """Read time from metadata.1.1 and tool evidence from metadata.4."""
    pos = 0
    end = len(metadata)
    seconds = None
    parts = None
    while pos < end:
        tag = metadata[pos]
        pos += 1
        if tag >= 0x80:
            tag, pos = _long_varint(metadata, pos, end)
        if tag not in (10, 34):
            pos = _skip_field(metadata, pos, end, tag)
            continue
        if pos >= end:
            raise _BadProtobuf("truncated or oversized varint")
        length = metadata[pos]
        pos += 1
        if length >= 0x80:
            length, pos = _long_varint(metadata, pos, end)
        start = pos
        pos += length
        if length < 0 or pos > end:
            raise _BadProtobuf("truncated length-delimited field")
        if tag == 10:
            if seconds is None:
                seconds = _step_seconds(metadata, start, pos)
        elif parts is None:
            parts = _tool_parts(metadata, start, pos)
        else:
            parts.extend(_tool_parts(metadata, start, pos))
    return seconds, " ".join(parts) if parts else ""


def _usage_parts(
    usage: bytes, pos: int = 0, end: int | None = None,
) -> tuple[int, int, int]:
    """Decode 1.4: input field 2, output field 3, cache read field 5."""
    if end is None:
        end = len(usage)
    inp = outp = cache_read = 0
    while pos < end:
        tag = usage[pos]
        pos += 1
        if tag >= 0x80:
            tag, pos = _long_varint(usage, pos, end)
        if tag not in (16, 24, 40):
            pos = _skip_field(usage, pos, end, tag)
            continue
        if pos >= end:
            raise _BadProtobuf("truncated or oversized varint")
        number = usage[pos]
        pos += 1
        if number >= 0x80:
            number, pos = _long_varint(usage, pos, end)
        if tag == 16:
            inp = number
        elif tag == 24:
            outp = number
        else:
            cache_read = number
    return inp, outp, cache_read


def _kv_entry(
    value: bytes, pos: int = 0, end: int | None = None, *, known_only: bool = False,
) -> tuple[str | None, bytes | None]:
    if end is None:
        end = len(value)
    key = None
    raw_start = raw_end = None
    while pos < end:
        tag = value[pos]
        pos += 1
        if tag >= 0x80:
            tag, pos = _long_varint(value, pos, end)
        if tag not in (10, 18):
            pos = _skip_field(value, pos, end, tag)
            continue
        if pos >= end:
            raise _BadProtobuf("truncated or oversized varint")
        length = value[pos]
        pos += 1
        if length >= 0x80:
            length, pos = _long_varint(value, pos, end)
        start = pos
        pos += length
        if length < 0 or pos > end:
            raise _BadProtobuf("truncated length-delimited field")
        if tag == 10:
            key = _decode(value[start:pos])
        else:
            raw_start, raw_end = start, pos
    if known_only and key not in ("request_id", "last_step_index"):
        return key, None
    return key, value[raw_start:raw_end] if raw_start is not None else None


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
    pos = 0
    end = len(data)
    wanted = (10,)  # envelope field 1
    model = ""
    usage_start = usage_end = None
    request_id = raw_step = None
    while pos < end:
        tag = data[pos]
        pos += 1
        if tag >= 0x80:
            tag, pos = _long_varint(data, pos, end)
        if tag not in wanted:
            pos = _skip_field(data, pos, end, tag)
            continue
        if pos >= end:
            raise _BadProtobuf("truncated or oversized varint")
        length = data[pos]
        pos += 1
        if length >= 0x80:
            length, pos = _long_varint(data, pos, end)
        start = pos
        pos += length
        if length < 0 or pos > end:
            raise _BadProtobuf("truncated length-delimited field")
        if tag == 10:
            # Descend into the first field 1 only. Ignore its outer siblings.
            pos, end = start, pos
            wanted = (34, 154, 162)  # usage, model, key/value
        elif tag == 34:
            # Only the final usage message is decoded.
            usage_start, usage_end = start, pos
        elif tag == 154:
            model = _decode(data[start:pos]) or ""
        else:
            key, raw = _kv_entry(data, start, pos, known_only=True)
            if raw is not None:
                if key == "request_id":
                    request_id = raw
                elif key == "last_step_index":
                    raw_step = raw
    if usage_start is None:
        return None
    inp, outp, cache_read = _usage_parts(data, usage_start, usage_end)
    step_index = None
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


def _wal_prefix(canonical: Path, length: int) -> bytes | None:
    try:
        with open(str(canonical) + "-wal", "rb", buffering=0) as wal:
            if os.fstat(wal.fileno()).st_size < length:
                return None
            raw = wal.read(length)
            return raw if len(raw) == length else None
    except OSError:
        return None


def _wal_checksum(data: bytes, big: bool, s0: int = 0, s1: int = 0) -> tuple[int, int]:
    """SQLite sums word pairs in the byte order indicated by the WAL magic."""
    for a, b in struct.iter_unpack(">2I" if big else "<2I", data):
        s0 = (s0 + a + s1) & 0xFFFFFFFF
        s1 = (s1 + b + s0) & 0xFFFFFFFF
    return s0, s1


def _has_plausible_wal(connection: sqlite3.Connection, canonical: Path) -> bool:
    """Only a valid WAL header and first frame can excuse a missing schema."""
    try:
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
    except (sqlite3.Error, TypeError, IndexError):
        return False
    if (not isinstance(page_size, int) or not 512 <= page_size <= 65536
            or page_size & (page_size - 1)):
        return False

    raw = _wal_prefix(canonical, 32 + 24 + page_size)
    if raw is None:
        return False
    wal_hdr = raw[:32]
    if (wal_hdr[:4] not in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")
            or int.from_bytes(wal_hdr[4:8], "big") != 3007000
            or int.from_bytes(wal_hdr[8:12], "big") != page_size):
        return False
    big = wal_hdr[:4] == b"\x37\x7f\x06\x83"
    header_sum = _wal_checksum(wal_hdr[:24], big)
    if header_sum != struct.unpack(">2I", wal_hdr[24:32]):
        return False

    frame_hdr, frame_page = raw[32:56], raw[56:]
    if int.from_bytes(frame_hdr[:4], "big") == 0 or frame_hdr[8:16] != wal_hdr[16:24]:
        return False
    partial = _wal_checksum(frame_hdr[:8], big, *header_sum)
    return _wal_checksum(frame_page, big, *partial) == struct.unpack(">2I", frame_hdr[16:24])


class _WalStamp(NamedTuple):
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int | None
    header_hex: str | None


@dataclass(frozen=True)
class _Stamp:
    """Keep the file identities separate even when aggregate stats coincide."""

    st_size: int
    st_mtime_ns: int
    st_dev: int
    st_ino: int
    st_ctime_ns: int | None
    wal: _WalStamp | None

    @property
    def has_wal(self) -> bool:
        return self.wal is not None and self.wal.size > 0

    @property
    def cacheable(self) -> bool:
        if self.st_ino == 0 or self.st_ctime_ns is None:
            return False
        return (self.wal is None or not self.wal.size
                or (self.wal.ino != 0 and self.wal.ctime_ns is not None
                    and self.wal.header_hex is not None))

    @property
    def cache_stamp(self) -> list:
        return [self.st_dev, self.st_ino, self.st_ctime_ns, list(self.wal) if self.wal else None]

    @property
    def latest_mtime_ns(self) -> int:
        return max(self.st_mtime_ns, self.wal.mtime_ns) if self.wal else self.st_mtime_ns


def _stamp(canonical: Path) -> _Stamp:
    """Look for the WAL beside the canonical database path."""
    stat = os.stat(canonical)
    try:
        sidecar = os.stat(str(canonical) + "-wal")
    except FileNotFoundError:
        wal = None
    else:
        # Include both salts so a recycled WAL cannot reuse a previous snapshot.
        header = _wal_prefix(canonical, 32) if sidecar.st_ino and sidecar.st_size >= 32 else None
        wal = _WalStamp(sidecar.st_dev, sidecar.st_ino, sidecar.st_size,
                        sidecar.st_mtime_ns, getattr(sidecar, "st_ctime_ns", None),
                        header.hex() if header else None)
    return _Stamp(stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino,
                  getattr(stat, "st_ctime_ns", None), wal)


def _unchanged(canonical: Path, stamp: _Stamp) -> bool:
    try:
        return _stamp(canonical) == stamp
    except OSError:
        return False


def _ancestor_stamps(canonical: Path) -> tuple[tuple[int, int, int, int], ...] | None:
    """Renaming a directory and restoring it still changes its parent's times."""
    try:
        return tuple(
            (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
            for st in map(os.stat, canonical.parents)
        )
    except OSError:
        return None


class _ReadConnection(sqlite3.Connection):
    """Report the open mode without changing the connection API."""

    used_immutable: bool


def _connect_ro(path: Path, *, immutable: bool = False) -> _ReadConnection:
    """Prefer a WAL-aware reader for sessions and a sidecar-free schema probe."""
    uri = _sqlite_uri(path)
    # Even mode=ro can create -shm and -wal on a writable filesystem.
    timeout = 0 if immutable else 2.0
    try:
        connection = sqlite3.connect(uri + ("&immutable=1" if immutable else ""),
                                     uri=True, timeout=timeout, factory=_ReadConnection)
    except sqlite3.Error:
        if immutable:
            raise
        immutable = True
        connection = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=timeout,
                                     factory=_ReadConnection)
    ready = False
    try:
        connection.execute("PRAGMA query_only = 1")
        if type(connection) is _ReadConnection:
            connection.used_immutable = immutable
        ready = True
        return connection
    finally:
        if not ready:
            connection.close()


def _data_version(connection: sqlite3.Connection) -> int | None:
    """SQLite's data version is comparable only on the same open connection."""
    try:
        return connection.execute("PRAGMA data_version").fetchone()[0]
    except (OSError, sqlite3.Error, TypeError, IndexError):
        return None


def _matches_source(
    connection: sqlite3.Connection, canonical: Path, stamp: _Stamp, version: int | None,
) -> bool:
    """Check the open reader against the pre-open file and WAL identities."""
    try:
        opened = next((file for _, name, file in connection.execute("PRAGMA database_list")
                       if name == "main"), None)
        if not opened or os.path.realpath(opened) != str(canonical):
            return False
        if version is None or version != _data_version(connection):
            return False
        if not _unchanged(canonical, stamp):
            return False
        if stamp.has_wal:
            # A live snapshot can legitimately differ from the main header.
            return True

        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        page_count = connection.execute("PRAGMA page_count").fetchone()[0]
        return page_size * page_count == stamp.st_size
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, IndexError):
        return False


@dataclass
class _Parsed:
    id: str
    started_at: datetime | None
    last_active_at: datetime | None
    model: str
    usage: dict[str, int] | None
    events: list[SessionEvent]
    used_immutable: bool = field(default=False, compare=False)
    validated_stamp: _Stamp | None = field(default=None, compare=False)

    def can_cache(self, path: Path, stamp: _Stamp) -> bool:
        # Equality covers both the initial scan and the immediate pre-open
        # stamp. Recheck after close, including WAL creation or removal.
        return (
            self.validated_stamp == stamp
            and not (self.used_immutable and stamp.has_wal)
            and _unchanged(path, stamp)
        )


def data_dir() -> Path:
    """Return the data directory containing Antigravity's session artifacts."""
    return _paths.antigravity_data_dir(get_home=home)


class AntigravityAdapter:
    name = NAME

    def __init__(self, root: Path | None = None):
        self._root = root

    def store(self) -> Path:
        if self._root is None:
            self._root = _paths.antigravity_store(data_dir=data_dir)
        return Path(self._root)

    def available(self) -> bool:
        return _paths.antigravity_available(self.store())

    def _database_entries(self) -> Iterator[os.DirEntry[str]]:
        with os.scandir(self.store()) as entries:
            for entry in entries:
                if entry.name.endswith(".db") and entry.name != "conversation_summaries.db":
                    yield entry

    def _databases(self, cache: ParseCache | None = None) -> list[Path]:
        paths = []
        try:
            for entry in self._database_entries():
                try:
                    if entry.is_file():
                        paths.append(Path(entry.path))
                except OSError:
                    if cache is not None:
                        cache.mark_adapter_incomplete(NAME)
                    continue  # inaccessible individual conversation
        except OSError:
            if cache is not None:
                cache.mark_adapter_incomplete(NAME)
            return []
        return sorted(paths)

    def _doctor_probe(self) -> None:
        """Check store access and sample schemas without decoding conversations."""

        saw_db_entries = False

        def candidates() -> Iterator[tuple[int, str]]:
            nonlocal saw_db_entries
            for entry in self._database_entries():
                saw_db_entries = True
                try:
                    if entry.is_file():
                        yield entry.stat().st_mtime_ns, entry.path
                except OSError:
                    continue

        try:
            newest = nlargest(3, candidates())
        except OSError as exc:
            raise AdapterError(f"cannot scan {self.store()}: {exc}") from exc
        if saw_db_entries and not newest:
            raise AdapterError(f"cannot access any conversation database in {self.store()}")

        inconclusive = False
        for _, path in newest:
            try:
                canonical = Path(os.path.realpath(path))
                connection = _connect_ro(canonical, immutable=True)
                try:
                    # Force SQLite to read the schema before considering WAL-only tables.
                    connection.execute("SELECT 1 FROM sqlite_master LIMIT 1")
                    try:
                        connection.execute(
                            "SELECT typeof(idx), typeof(metadata) FROM steps LIMIT 1"
                        ).fetchone()
                        connection.execute(
                            "SELECT typeof(idx), typeof(data) FROM gen_metadata LIMIT 1"
                        ).fetchone()
                    except sqlite3.OperationalError as exc:
                        if (str(exc).lower().startswith(("no such table", "no such column"))
                                and _has_plausible_wal(connection, canonical)):
                            inconclusive = True
                        continue
                finally:
                    connection.close()
            except (sqlite3.Error, OSError):
                continue
            return
        if newest and not inconclusive:
            raise AdapterError(
                f"cannot read conversation tables in any of {len(newest)} sampled databases"
            )

    def sessions(
        self, since: datetime, *, cache: ParseCache | None = None
    ) -> Iterator[Session]:
        since_aware = (
            since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
        )
        since_ts = since_aware.timestamp()

        # The first sorted alias supplies the session ID. All I/O uses its target.
        candidates: dict[Path, tuple[str, _Stamp]] = {}
        cached = {}
        misses: list[Path] = []
        for path in self._databases(cache):
            try:
                canonical = Path(os.path.realpath(path))
                if canonical in candidates:
                    continue
                stamp = _stamp(canonical)
            except OSError:
                if cache is not None:
                    cache.mark_adapter_incomplete(NAME)
                continue
            if cache is not None:
                cache.mark_seen(NAME, canonical, resolved=True)
            if stamp.latest_mtime_ns / 1_000_000_000 < since_ts:
                continue
            candidates[canonical] = (path.stem, stamp)
            record = (
                cache.get(NAME, canonical, stamp)
                if cache is not None and stamp.cacheable else None
            )
            if record is not None:
                cached[canonical] = record
            else:
                misses.append(canonical)

        # Each conversation is an independent SQLite file; reading and
        # protobuf-decoding several at once keeps a cold store (hundreds of
        # conversations) from serialising all the I/O and parsing.
        parsed = self._parse_many(misses)

        now = utcnow()
        for canonical, (session_id, stamp) in candidates.items():
            record = cached.get(canonical)
            if record is not None:
                meta = record.meta
                usage = dict(record.usage) if record.usage is not None else None
                events_loader = _cached_events_loader(cache, record, canonical, self, stamp)
            else:
                result = parsed.get(canonical)
                if result is None:
                    continue  # locked/corrupt session: skip, keep the rest
                meta = {
                    "id": session_id,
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
                if cache is not None and result.can_cache(canonical, stamp):
                    record = cache.put(
                        NAME,
                        canonical,
                        stamp,
                        meta,
                        has_usage=True,
                        usage=usage,
                        has_events=True,
                        events=events,
                    )
                    events_loader = _cached_events_loader(
                        cache, record, canonical, self, stamp
                    )

            last_active = meta["last_active_at"]
            if last_active is None or last_active < since_aware:
                continue
            yield Session(
                adapter=NAME,
                id=session_id,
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
        except (sqlite3.Error, OSError, _BadProtobuf, ValueError, TypeError, RecursionError):
            return None

    def _parse(self, path: Path) -> _Parsed | None:
        """Read one conversation database; returns None when it has no steps."""
        try:
            stamp = _stamp(path)
        except OSError:
            stamp = None  # May still be readable, but cannot safely populate the cache.
        ancestors_before = _ancestor_stamps(path)
        # Only SQLite may open the database. Closing a separate descriptor
        # can release another connection's POSIX locks in this process.
        connection = _connect_ro(path)
        try:
            used_immutable = getattr(connection, "used_immutable", False)
            version = _data_version(connection)
            rows = connection.execute(
                "SELECT idx, metadata FROM steps ORDER BY idx"
            ).fetchall()
            gen_rows = connection.execute(
                "SELECT idx, data FROM gen_metadata ORDER BY idx"
            ).fetchall()
            verified = (
                stamp is not None and stamp.cacheable
                and type(connection) is _ReadConnection
                and ancestors_before is not None
                and _matches_source(connection, path, stamp, version)
                and _ancestor_stamps(path) == ancestors_before
            )
        finally:
            connection.close()
        if verified:
            verified = _ancestor_stamps(path) == ancestors_before and _unchanged(path, stamp)

        timestamps: dict[int, datetime] = {}
        evidence: dict[int, str] = {}
        for idx, metadata in rows:
            if type(idx) is not int or not isinstance(metadata, (bytes, bytearray)):
                continue
            blob = metadata if type(metadata) is bytes else bytes(metadata)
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
                call = _gen_call(data if type(data) is bytes else bytes(data))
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
            used_immutable=used_immutable,
            validated_stamp=stamp if verified else None,
        )


def _cached_events_loader(
    cache: ParseCache, record, path: Path, adapter: AntigravityAdapter, stamp: _Stamp
):
    """Decode events from the cache; re-read the database on a corrupt entry."""

    def load() -> list[SessionEvent]:
        decoded = cache.decode_events(record)
        if decoded is not None:
            return decoded
        parsed = adapter._parse_safe(path)
        if parsed is None or not parsed.can_cache(path, stamp):
            return []
        cache.set_events(record, parsed.events)
        return parsed.events

    return load
