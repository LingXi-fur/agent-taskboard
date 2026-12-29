"""Adapter framework base types: the ``Session`` record and shared helpers.

Adapters are read-only observers over each tool's local session store. They
never write, never take locks (SQLite is opened ``mode=ro``) and fail soft:
anything unexpected raises :class:`AdapterError`, which the CLI reports for
that adapter alone while the others keep working.

State rules (documented here so every adapter agrees):

- ``working``  — a user turn has no assistant/tool reply after it yet, or the
  store explicitly marks the session busy (OpenCode ``time_busy > time_idle``).
- ``waiting``  — the last turn finished (the newest event is the assistant's
  reply) and there was activity within the idle window (30 minutes).
- ``idle``     — no recorded activity for longer than the idle window.
- ``unknown``  — the store carries no timestamps for the phase.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Protocol

from ._paths import home


def adapter_home() -> Path:
    """Look up the re-export dynamically so adapters can override either binding."""
    return home()


def __getattr__(name: str) -> Any:
    if name == "sqlite3":
        import sqlite3

        globals()[name] = sqlite3
        return sqlite3
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


#: How long a session stays "waiting" after its last activity.
IDLE_WINDOW = timedelta(minutes=30)

#: How much of a big JSONL file an adapter reads (head and tail only).
TAIL_BYTES = 64 * 1024
HEAD_BYTES = 4 * 1024

#: Truncation limit for the last-message summary.
SUMMARY_LIMIT = 120

#: Token-usage keys shared by every adapter. Adapters only include keys the
#: store actually records — never zeros for missing data.
USAGE_KEYS = ("input", "output", "cache_read", "cache_write", "total")

#: Per-file byte budget for streaming token-usage scanning. Usage totals are
#: accumulated line-by-line (bounded O(1) memory); a 2 GiB ceiling still guards
#: against runaway decompression bombs without truncating real long transcripts
#: (which commonly reach 100-400 MiB uncompressed in Claude Code and Codex).
USAGE_SCAN_LIMIT = 2 * 1024 * 1024 * 1024

#: Maximum bytes buffered for a single JSONL line during streaming scans.
#: Giant newline-free lines beyond this cap are discarded in O(1) memory.
MAX_LINE_BYTES = 1024 * 1024


def usage_bucket() -> tuple[dict[str, int], set[str]]:
    """Return ``(totals, present_keys)`` for accumulating usage."""
    return {}, set()


def token_value(value: object) -> int | None:
    """Token fields are JSON numbers, excluding booleans and non-finite floats."""
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return int(value)
    return None


def add_usage(
    totals: dict[str, int], present: set[str], key: str, value: object
) -> None:
    """Accumulate one source value; ``None`` means "not recorded"."""
    number = token_value(value)
    if number is None:
        return
    totals[key] = totals.get(key, 0) + number
    present.add(key)


def finish_usage(
    totals: dict[str, int], present: set[str], total: int | None = None
) -> dict[str, int] | None:
    """Build the public usage dict: only recorded keys, plus ``total``."""
    if total is None and not present:
        return None
    result = {
        key: totals[key]
        for key in ("input", "output", "cache_read", "cache_write")
        if key in present
    }
    if total is not None:
        result["total"] = int(total)
    elif result:
        result["total"] = sum(result.values())
    return result


#: Tool-input keys worth keeping as segmentation evidence (paths and
#: commands only — never file contents or message bodies).
EVIDENCE_KEYS = (
    "command", "cmd", "file_path", "filePath", "path", "notebook_path",
    "pattern", "cwd", "directory", "description",
)
_STRUCTURED_PATH_KEYS = frozenset({
    "file_path", "filePath", "path", "notebook_path", "cwd", "directory",
})
_PATH_QUOTE_CHARS = frozenset(" \t<>|;&(),'\"")


def evidence_text(
    name: str = "", payload: Any = None, text: str = ""
) -> str:
    """Build a short, body-free evidence string for one tool call/message."""
    parts: list[str] = []
    if name:
        parts.append(str(name)[:80])
    if isinstance(payload, dict):
        for key in EVIDENCE_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value:
                clipped = value[:300]
                if key in _STRUCTURED_PATH_KEYS and any(ch in _PATH_QUOTE_CHARS for ch in clipped):
                    clipped = json.dumps(clipped, ensure_ascii=False)
                parts.append(f"{key}={clipped}")
            elif isinstance(value, (int, float)):
                parts.append(f"{key}={value}")
    if text:
        parts.append(str(text)[:200])
    return " ".join(parts)


@dataclass
class SessionEvent:
    """One timestamped, body-free event inside a session (for segmentation)."""

    timestamp: datetime | None
    evidence: str = ""
    usage: dict[str, int] | None = None


class AdapterError(Exception):
    """Raised when an adapter's store cannot be read or understood."""


@dataclass
class Session:
    """One observed agent session, normalised across tools."""

    adapter: str
    id: str
    cwd: str = ""
    branch: str = ""
    started_at: datetime | None = None
    last_active_at: datetime | None = None
    state: str = "unknown"
    model: str = ""
    last_message: str = ""
    #: Role of ``last_message`` when the adapter records it ("assistant"/"user"),
    #: empty when unavailable. Used only for conservative stale reasons.
    last_message_role: str = ""
    usage: dict[str, int] | None = None
    #: Optional lazy usage reader (e.g. claude-code streams a big file only
    #: when somebody actually asks for the tokens); excluded from compare.
    usage_loader: Any = field(default=None, repr=False, compare=False)
    #: Lazy, body-free events for splitting long sessions across tasks.
    events_loader: Any = field(default=None, repr=False, compare=False)
    events: list[SessionEvent] = field(default_factory=list, repr=False)
    extra: dict[str, Any] = field(default_factory=dict)

    def resolved_usage(self) -> dict[str, int] | None:
        """Return usage, memoizing a successful lazy read."""
        if self.usage is None and self.usage_loader is not None:
            loader = self.usage_loader
            self.usage_loader = None
            try:
                self.usage = loader()
            except OSError:
                self.usage_loader = loader
                self.usage = None
        return self.usage

    def resolved_events(self) -> list[SessionEvent]:
        """Return the segmentation events, memoizing a successful lazy read."""
        if not self.events and self.events_loader is not None:
            try:
                self.events = list(self.events_loader() or [])
            except (OSError, AdapterError):
                # A transient read or unavailable decompressor can be retried.
                return self.events
            self.events_loader = None
        return self.events


class Adapter(Protocol):
    """The contract every session-store adapter implements."""

    name: str

    def available(self) -> bool:
        """Return whether this adapter's store exists on this machine."""
        ...

    def sessions(self, since: datetime) -> Iterator[Session]:
        """Yield sessions with activity on or after ``since`` (read-only)."""
        ...


# --------------------------------------------------------------------------- #
# helpers shared by the built-in adapters
# --------------------------------------------------------------------------- #

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso(value: Any) -> datetime | None:
    """Parse an ISO timestamp (``Z``-suffixed or offset) into an aware UTC dt."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def epoch_ms(value: Any) -> datetime | None:
    """Parse a millisecond unix timestamp into an aware UTC datetime."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(number / 1000, tz=timezone.utc)


def classify_state(
    *,
    busy: bool | None = None,
    last_user_after_reply: bool | None = None,
    last_active: datetime | None,
    now: datetime | None = None,
) -> str:
    """Apply the shared state rules (see the module docstring)."""
    if last_user_after_reply is True or busy is True:
        return "working"
    if last_active is None:
        return "unknown"
    reference = now or utcnow()
    if last_active >= reference - IDLE_WINDOW:
        return "waiting"
    return "idle"


def summarize(text: str, limit: int = SUMMARY_LIMIT) -> str:
    """Collapse whitespace and truncate ``text`` to ``limit`` characters."""
    collapsed = re.sub(r"\s+", " ", (text or "")).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


#: CCR-style routed model names carry the real model hex-encoded after "-h",
#: e.g. "anthropic/claude-ccr-h7a686970752f676c6d2d352e332d666c617368" is
#: "zhipu-glm-5.3-flash".
_CCR_MODEL_RE = re.compile(r"^(?P<route>.*)-h(?P<hex>[0-9a-f]{8,})$")

#: Long unreadable model ids are truncated to this length for display.
MODEL_DISPLAY_LIMIT = 24


def pretty_model(name: str) -> str:
    """Decode hex-encoded routed model names; truncate anything unreadable."""
    if not name:
        return ""
    match = _CCR_MODEL_RE.match(name)
    if match is not None:
        try:
            decoded = bytes.fromhex(match.group("hex")).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            decoded = ""
        if decoded and all(char.isprintable() for char in decoded):
            return decoded
    if len(name) > MODEL_DISPLAY_LIMIT:
        return name[: MODEL_DISPLAY_LIMIT - 1].rstrip() + "…"
    return name


def text_from_content(content: Any) -> str:
    """Extract displayable text from an OpenAI/Anthropic content value."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def json_lines(raw: str) -> Iterator[dict]:
    """Yield the JSON objects of a JSONL chunk, skipping broken lines."""
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                yield obj
        except (ValueError, RecursionError):
            # Oversized integers can fail conversion before a truncated line ends.
            continue


def _identity(st: os.stat_result) -> list[int]:
    # On Windows Python 3.12+, os.stat() aliases st_ctime_ns to CreationTime
    # (st_birthtime_ns) while os.fstat() reports ChangeTime. Compare the
    # timestamp both APIs agree on so descriptor checks work after edits/utime.
    change_ns = (
        getattr(st, "st_birthtime_ns", st.st_ctime_ns)
        if os.name == "nt"
        else st.st_ctime_ns
    )
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, change_ns]


class TranscriptRead:
    """Pin the file set at discovery and verify each descriptor used for parsing."""

    def __init__(
        self, path: Path, st: os.stat_result, members: dict[Path, os.stat_result] | None = None,
    ):
        self.files = {path: (os.path.realpath(path), _identity(st))}
        for member, info in (members or {}).items():
            self.files[member] = (os.path.realpath(member), _identity(info))
        self.canonical = Path(self.files[path][0])
        self.cache_stamp = [[p.name, real, stamp] for p, (real, stamp) in self.files.items()]
        self.valid = all(stamp[1] for _, stamp in self.files.values())

    def matches(self, paths: list[Path]) -> bool:
        if not self.valid or list(self.files) != paths:
            return False
        try:
            return all(
                os.path.realpath(p) == real and _identity(Path(real).stat()) == stamp
                for p, (real, stamp) in self.files.items()
            )
        except OSError:
            return False

    def check_handle(self, path: Path, handle, *, consumed: int | None = None) -> None:
        current = _identity(os.fstat(handle.fileno()))
        if path not in self.files or current != self.files[path][1]:
            self.valid = False
        elif consumed is not None and consumed < current[2]:
            raise OSError("incomplete transcript")


@contextmanager
def open_transcript(path: Path, source: TranscriptRead | None):
    with path.open("rb") as handle:
        if source is not None:
            source.check_handle(path, handle)
        yield handle
        if source is not None:
            source.check_handle(path, handle)


def _stream_decompressed(path: Path, source: TranscriptRead | None = None) -> "subprocess.Popen[bytes]":
    if shutil.which("zstd") is None:
        raise AdapterError(
            f"{path.name} is zstd-compressed but the zstd binary was not found"
        )
    if source is not None:
        # Feed the verified descriptor directly to zstd, avoiding a second path lookup.
        with path.open("rb") as handle:
            source.check_handle(path, handle)
            return subprocess.Popen(
                ["zstd", "-dc"], stdin=handle, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
    return subprocess.Popen(
        ["zstd", "-dc", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def _head_zstd(path: Path, limit: int) -> str:
    proc = _stream_decompressed(path)
    try:
        chunk = proc.stdout.read(limit) if proc.stdout else b""
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        proc.kill()
        proc.wait()
    return chunk.decode("utf-8", errors="replace")


def _append_rolling(window: bytearray, chunk: bytes, limit: int) -> None:
    if limit <= 0 or not chunk:
        return
    if len(chunk) >= limit:
        window[:] = chunk[-limit:]
    else:
        overflow = len(window) + len(chunk) - limit
        if overflow > 0:
            del window[:overflow]
        window.extend(chunk)


def _tail_zstd(
    path: Path, limit: int, *, max_bytes: int = USAGE_SCAN_LIMIT
) -> str:
    cap = max(0, int(max_bytes))
    proc = _stream_decompressed(path)
    window = bytearray()
    consumed = 0
    stopped_early = False
    try:
        assert proc.stdout is not None
        while consumed < cap:
            chunk = proc.stdout.read(min(64 * 1024, cap - consumed))
            if not chunk:
                break
            consumed += len(chunk)
            _append_rolling(window, chunk, limit)
        else:
            stopped_early = True
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if stopped_early:
            proc.kill()
        returncode = proc.wait()
    if stopped_early or returncode != 0:
        return ""
    return window.decode("utf-8", errors="replace")


def _read_window(path: Path, limit: int, source: TranscriptRead | None, *, tail: bool) -> str:
    """Read a complete metadata window from one verified plain-file descriptor."""
    with open_transcript(path, source) as handle:
        size = os.fstat(handle.fileno()).st_size
        expected = min(size, max(0, limit))
        if tail:
            handle.seek(size - expected)
        data = bytearray()
        while len(data) < expected:
            chunk = handle.read(expected - len(data))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) != expected:
            raise OSError("incomplete transcript metadata")
        return data.decode("utf-8", errors="replace")


def read_head(path: Path, limit: int = HEAD_BYTES, *, source: TranscriptRead | None = None) -> str:
    """Read the first ``limit`` bytes; handles plain and zstd-compressed files.

    Only a small chunk is held in memory, and the decompressor process is
    killed as soon as the chunk is read.
    """
    if path.suffix == ".zst":
        return _head_zstd(path, limit)
    return _read_window(path, limit, source, tail=False)


def read_tail(path: Path, limit: int = TAIL_BYTES, *, source: TranscriptRead | None = None) -> str:
    """Read the last ``limit`` bytes; handles plain and zstd-compressed files.

    Decompression streams the file through a pipe with a hard byte cap and
    keeps only the rolling ``limit`` window in memory.
    """
    if path.suffix == ".zst":
        return _tail_zstd(path, limit)
    return _read_window(path, limit, source, tail=True)


def scan_zstd(
    path: Path,
    *,
    head_limit: int = HEAD_BYTES,
    tail_limit: int = TAIL_BYTES,
    line_limit: int = USAGE_SCAN_LIMIT,
    max_bytes: int | None = None,
    max_line_bytes: int = MAX_LINE_BYTES,
    source: TranscriptRead | None = None,
    on_raw_line: Callable[[bytes], None] | None = None,
) -> tuple[str, str]:
    """Decompress a ``.zst`` file once, returning ``(head, tail)`` and feeding lines.

    Streams ``zstd -dc`` a single time with bounded memory and a hard
    decompressed byte ceiling (``max_bytes``, defaulting to
    :data:`USAGE_SCAN_LIMIT`). Captures the first ``head_limit`` bytes, keeps a
    rolling ``tail_limit`` window, and calls ``on_raw_line`` for every
    newline-delimited raw line (up to ``max_line_bytes`` bytes each) within the
    first ``line_limit`` decompressed bytes. Stops reading and kills ``zstd``
    early once the byte cap is reached (or once ``head_limit`` and
    ``line_limit`` are satisfied when ``tail_limit <= 0``). When stopped early
    before EOF, ``tail`` is returned as ``""`` so callers never mistake a
    truncated prefix for the final transcript tail.
    """
    byte_cap = (
        max(0, int(max_bytes))
        if max_bytes is not None
        else max(USAGE_SCAN_LIMIT, head_limit, tail_limit, line_limit)
    )
    line_cap = max(1, int(max_line_bytes))
    proc = _stream_decompressed(path, source)
    head_parts: list[bytes] = []
    head_len = 0
    window = bytearray()
    total_consumed = 0
    line_consumed = 0
    line_buffer = bytearray()
    discarding_line = False
    succeeded = False
    stopped_early = False
    try:
        assert proc.stdout is not None
        while total_consumed < byte_cap:
            if (
                tail_limit <= 0
                and head_len >= head_limit
                and (on_raw_line is None or line_consumed >= line_limit)
            ):
                stopped_early = True
                break
            chunk = proc.stdout.read(min(65536, byte_cap - total_consumed))
            if not chunk:
                break
            total_consumed += len(chunk)
            if head_len < head_limit:
                take = chunk[: head_limit - head_len]
                head_parts.append(take)
                head_len += len(take)
            if on_raw_line is not None and line_consumed < line_limit:
                line_chunk = chunk[: line_limit - line_consumed]
                line_consumed += len(line_chunk)
                pos = 0
                chunk_len = len(line_chunk)
                while pos < chunk_len:
                    nl = line_chunk.find(b"\n", pos)
                    if nl == -1:
                        segment = line_chunk[pos:]
                        if not discarding_line:
                            if len(line_buffer) + len(segment) > line_cap:
                                line_buffer.clear()
                                discarding_line = True
                            else:
                                line_buffer.extend(segment)
                        break
                    segment = line_chunk[pos:nl]
                    if discarding_line:
                        discarding_line = False
                    elif len(line_buffer) + len(segment) > line_cap:
                        line_buffer.clear()
                    else:
                        line_buffer.extend(segment)
                        on_raw_line(bytes(line_buffer))
                        line_buffer.clear()
                    pos = nl + 1
                if line_consumed >= line_limit:
                    if line_buffer and not discarding_line:
                        on_raw_line(bytes(line_buffer))
                    line_buffer.clear()
                    discarding_line = False
            if tail_limit > 0:
                _append_rolling(window, chunk, tail_limit)
        else:
            stopped_early = True
        if on_raw_line is not None and line_buffer and not discarding_line:
            on_raw_line(bytes(line_buffer))
        succeeded = True
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if not succeeded or stopped_early:
            proc.kill()
        returncode = proc.wait()
    if not stopped_early and returncode != 0:
        return "", ""
    head = b"".join(head_parts).decode("utf-8", errors="replace")
    tail = "" if stopped_early else window.decode("utf-8", errors="replace")
    return head, tail


def sqlite_mtime(path: Path) -> datetime:
    """Return newest UTC mtime across a SQLite DB and its ``-wal``/``-shm`` sidecars."""
    latest = path.stat().st_mtime
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        try:
            side_mtime = sidecar.stat().st_mtime
        except OSError:
            continue
        if side_mtime > latest:
            latest = side_mtime
    return datetime.fromtimestamp(latest, tz=timezone.utc)


def iter_raw_lines_bounded(
    path: Path,
    limit: int = USAGE_SCAN_LIMIT,
    *,
    max_line_bytes: int = MAX_LINE_BYTES,
    strict: bool = False,
    source: TranscriptRead | None = None,
) -> Iterator[bytes]:
    """Yield raw lines from a plain/zstd store, bounded and streaming.

    Preserve the original scan boundaries. Plain lines include LF and
    crossing the byte limit drops the last line. Zstd strips LF and emits
    the final prefix at the limit. Oversize lines use bounded discard buffers.
    """
    line_cap = max(1, int(max_line_bytes))
    if path.suffix == ".zst":
        proc = _stream_decompressed(path, source)
        eof = False
        try:
            assert proc.stdout is not None
            consumed = 0
            buffer = bytearray()
            discarding = False
            while consumed < limit:
                chunk = proc.stdout.read(min(65536, limit - consumed))
                if not chunk:
                    eof = True
                    break
                consumed += len(chunk)
                pos = 0
                chunk_len = len(chunk)
                while pos < chunk_len:
                    nl = chunk.find(b"\n", pos)
                    if nl == -1:
                        segment = chunk[pos:]
                        if not discarding:
                            if len(buffer) + len(segment) > line_cap:
                                buffer.clear()
                                discarding = True
                            else:
                                buffer.extend(segment)
                        break
                    segment = chunk[pos:nl]
                    if discarding:
                        discarding = False
                    elif len(buffer) + len(segment) > line_cap:
                        buffer.clear()
                    else:
                        buffer.extend(segment)
                        yield bytes(buffer)
                        buffer.clear()
                    pos = nl + 1
            if buffer and not discarding:
                yield bytes(buffer)
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if not eof:
                proc.kill()
            code = proc.wait()
        if strict and (not eof or code != 0):
            raise OSError("incomplete zstd transcript")
        return
    consumed = 0
    try:
        with open_transcript(path, source) as handle:
            discarding = False
            while consumed < limit:
                raw = handle.readline(line_cap + 1)
                if not raw:
                    if strict and source is not None:
                        source.check_handle(path, handle, consumed=consumed)
                    break
                consumed += len(raw)
                if consumed > limit:
                    break
                ends_nl = raw.endswith(b"\n")
                if discarding:
                    if ends_nl:
                        discarding = False
                    continue
                if len(raw) > line_cap:
                    if not ends_nl:
                        discarding = True
                    continue
                yield raw
    except OSError:
        if strict:
            raise
        return


def iter_lines_bounded(
    path: Path,
    limit: int = USAGE_SCAN_LIMIT,
    *,
    max_line_bytes: int = MAX_LINE_BYTES,
) -> Iterator[str]:
    """Decode each bounded line, replacing invalid UTF-8."""
    for raw in iter_raw_lines_bounded(path, limit, max_line_bytes=max_line_bytes):
        yield raw.decode("utf-8", errors="replace")


def _root(primary: str | os.PathLike, *fallbacks: str | os.PathLike) -> Path:
    """First existing directory among ``primary`` and ``fallbacks``."""
    for candidate in (primary, *fallbacks):
        if Path(candidate).is_dir():
            return Path(candidate)
    return Path(primary)
