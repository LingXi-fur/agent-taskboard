"""Parse cache for session files and individual members of shared stores.

Stores the parsed results of adapters (session metadata,
session token usage, and body-free :class:`SessionEvent` lists) under the
user's cache directory so repeated exports skip re-reading and re-decompressing
unchanged session files. OpenCode uses one record per session in its shared
SQLite database. Its summaries and events are validated separately.

Cache location precedence:
1. ``$ATB_CACHE_DIR``
2. ``$XDG_CACHE_HOME/agent-taskboard``
3. ``~/.cache/agent-taskboard``

Set ``ATB_NO_CACHE=1`` (or pass ``--no-cache`` to ``atb export``) to disable
both reads and writes completely.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adapters.base import SessionEvent, TranscriptRead

#: Bump this integer whenever any adapter's parsing logic or the cached
#: record format changes. Entries written by an older version are ignored
#: automatically and re-parsed from the source file.
#: Version 4 preserves the last message role used by stale-task checks.
#: Version 5 quotes structured path evidence with spaces/delimiters and keeps
#: command-line ``file://`` URI tokens intact across shell quoting.
CACHE_VERSION = 5

_DISABLE_VALUES = frozenset({"1", "true", "yes", "on"})
_SAFE_ADAPTER_RE = re.compile(r"[^A-Za-z0-9_.-]")
_LOCK_TIMEOUT = 0.5


def is_disabled() -> bool:
    """Return True when ``ATB_NO_CACHE`` disables the parse cache."""
    raw = os.environ.get("ATB_NO_CACHE", "").strip().lower()
    return raw in _DISABLE_VALUES


def cache_dir() -> Path | None:
    """Resolve the parse cache directory from env vars or ``~/.cache``."""
    override = os.environ.get("ATB_CACHE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg) / "agent-taskboard"
    try:
        return Path(os.environ.get("HOME") or Path.home()) / ".cache" / "agent-taskboard"
    except RuntimeError:
        return None


def open_cache(
    *, enabled: bool = True, directory: Path | None = None, read_only: bool = False,
) -> ParseCache | None:
    """Return a :class:`ParseCache` when caching is enabled, else ``None``."""
    if not enabled or is_disabled():
        return None
    if directory is None:
        directory = cache_dir()
    return ParseCache(directory, read_only=read_only) if directory is not None else None


def _safe_adapter(adapter: str) -> str:
    return _SAFE_ADAPTER_RE.sub("_", adapter)


def _cache_filename(adapter: str, real_path: str) -> str:
    digest = hashlib.sha256(
        f"{adapter}\0{real_path}".encode("utf-8", errors="surrogateescape")
    ).hexdigest()[:32]
    return f"{_safe_adapter(adapter)}__{digest}.json"


def _file_stamp(
    st: os.stat_result | None, stamp: dict | list | None,
) -> tuple[int, int, dict | list | None]:
    if st is not None:
        # A composite source can carry additional JSON identity (e.g. a WAL).
        if stamp is None:
            stamp = getattr(st, "cache_stamp", None)
        return st.st_size, st.st_mtime_ns, stamp
    if stamp is None:
        raise ValueError("a source stat or custom stamp is required")
    return 0, 0, stamp


def _iso_encode(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _iso_decode(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("timestamp must be str or None")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def serialize_events(events: list[SessionEvent]) -> list[list[Any]]:
    """Encode ``SessionEvent`` objects into compact JSON-safe triples."""
    return [
        [_iso_encode(event.timestamp), event.evidence, event.usage]
        for event in events
    ]


def deserialize_events(raw: Any) -> list[SessionEvent]:
    """Decode cached event triples back into :class:`SessionEvent` objects."""
    if not isinstance(raw, list):
        raise ValueError("cached events must be a list")
    events: list[SessionEvent] = []
    for item in raw:
        if not isinstance(item, list) or len(item) != 3:
            raise ValueError("cached event entry must be a 3-element list")
        stamp_raw, evidence, usage = item
        stamp = _iso_decode(stamp_raw)
        if not isinstance(evidence, str):
            raise ValueError("cached event evidence must be a str")
        if usage is not None:
            if not isinstance(usage, dict):
                raise ValueError("cached event usage must be a dict or None")
            clean_usage: dict[str, int] = {}
            for key, val in usage.items():
                if not isinstance(key, str) or isinstance(val, bool) or not isinstance(val, int):
                    raise ValueError("cached event usage must map str -> int")
                clean_usage[key] = val
            usage = clean_usage
        events.append(SessionEvent(stamp, evidence, usage))
    return events


def encode_meta(
    *,
    session_id: str,
    cwd: str = "",
    branch: str = "",
    started_at: datetime | None = None,
    last_active_at: datetime | None = None,
    pending_user_turn: bool = False,
    model: str = "",
    last_message: str = "",
    last_message_role: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the JSON-serializable metadata dict for a cached session file."""
    return {
        "id": session_id,
        "cwd": cwd,
        "branch": branch,
        "started_at": _iso_encode(started_at),
        "last_active_at": _iso_encode(last_active_at),
        "pending_user_turn": bool(pending_user_turn),
        "model": model,
        "last_message": last_message,
        "last_message_role": last_message_role,
        "extra": dict(extra) if extra else {},
    }


def _validate_usage(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("cached usage must be dict or None")
    clean: dict[str, int] = {}
    for key, val in value.items():
        if not isinstance(key, str) or isinstance(val, bool) or not isinstance(val, int):
            raise ValueError("cached usage must map str -> int")
        clean[key] = val
    return clean


def _validate_meta(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("cached meta must be a dict")
    for key in ("id", "cwd", "branch", "model", "last_message", "last_message_role"):
        if not isinstance(raw.get(key), str):
            raise ValueError(f"cached meta[{key!r}] must be str")
    if raw["last_message_role"] not in ("", "user", "assistant"):
        raise ValueError("invalid last message role")
    if not isinstance(raw.get("pending_user_turn"), bool):
        raise ValueError("cached meta['pending_user_turn'] must be bool")
    extra = raw.get("extra")
    if not isinstance(extra, dict):
        raise ValueError("cached meta['extra'] must be dict")
    return {
        "id": raw["id"],
        "cwd": raw["cwd"],
        "branch": raw["branch"],
        "started_at": _iso_decode(raw.get("started_at")),
        "last_active_at": _iso_decode(raw.get("last_active_at")),
        "pending_user_turn": raw["pending_user_turn"],
        "model": raw["model"],
        "last_message": raw["last_message"],
        "last_message_role": raw["last_message_role"],
        "extra": dict(extra),
    }


_MAX_RECORD_BYTES = 16 * 1024 * 1024


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_reparse_tag", 0)
        or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    )


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant in cache record: {token!r}")


def _validate_cache_file(path: Path, *, max_bytes: int | None = None) -> None:
    """Verify ``path`` is a regular, non-linked, bounded cache file before reading."""
    limit = _MAX_RECORD_BYTES if max_bytes is None else max_bytes
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise OSError(errno.ELOOP, "refusing to read linked or non-regular cache record", str(path))
    if info.st_size > limit:
        raise ValueError(f"cache record exceeds {limit} bytes: {path}")


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` as UTF-8 JSON via a 0600 temp file and atomic replace."""
    from .storage import replace_atomic

    try:
        existing = target.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and (
        stat.S_ISLNK(existing.st_mode)
        or _is_reparse(existing)
        or not stat.S_ISREG(existing.st_mode)
    ):
        raise OSError(errno.ELOOP, "refusing to overwrite linked or non-regular cache record", str(target))

    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".tmp-", suffix=".json", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        try:
            fresh = target.lstat()
        except FileNotFoundError:
            fresh = None
        if fresh is not None and (
            stat.S_ISLNK(fresh.st_mode)
            or _is_reparse(fresh)
            or not stat.S_ISREG(fresh.st_mode)
        ):
            raise OSError(errno.ELOOP, "refusing to overwrite linked or non-regular cache record", str(target))
        replace_atomic(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass
class CacheRecord:
    """In-memory handle for one cached source file."""

    filename: str
    adapter: str
    real_path: str
    size: int
    mtime_ns: int
    version: int
    meta: dict[str, Any]
    has_usage: bool = False
    usage: dict[str, int] | None = None
    has_events: bool = False
    raw_events: list[list[Any]] | None = None
    dirty: bool = False
    stamp: dict | list | None = None
    flushed: bool = False  # Written by this cache, distinct from a clean disk hit.


class ParseCache:
    """Parse cache backed by one 0600 JSON file per source or store member."""

    def __init__(self, directory: Path, *, read_only: bool = False):
        self.read_only = bool(read_only)
        self.auto_flush_late = False
        self.directory = Path(directory)
        self._started_ns = time.time_ns()
        self._realpaths: dict[Path, str] = {}
        self._entries: dict[str, CacheRecord] = {}
        self._seen: dict[str, set[str]] = {}
        self._completed_adapters: set[str] = set()
        self._incomplete_adapters: set[str] = set()

    def _real_path(self, path: Path) -> str:
        if is_disabled():
            return str(path)
        cached = self._realpaths.get(path)
        if cached is None:
            try:
                cached = os.path.realpath(path)
            except OSError:
                cached = str(path)
            self._realpaths[path] = cached
        return cached

    def _key(self, path: Path, member: str | None) -> str:
        if member is None:
            return self._real_path(path)
        # Shared-store readers pass the canonical path pinned when opening
        # the store. Resolving it again could follow a newly swapped symlink.
        return f"{path}\0{member}"

    def mark_seen(
        self, adapter: str, path: Path, *, member: str | None = None, resolved: bool = False,
    ) -> str:
        """Protect a source or a single store member from pruning."""
        if resolved:
            # Keep the caller's pinned identity for subsequent get/put calls.
            # Even a previously canonical path can be replaced with a symlink.
            self._realpaths[path] = str(path)
        fname = _cache_filename(adapter, self._key(path, member))
        self._seen.setdefault(adapter, set()).add(fname)
        return fname

    def pin_transcript(
        self, adapter: str, path: Path, st: os.stat_result,
        members: dict[Path, os.stat_result] | None = None,
    ) -> TranscriptRead | None:
        if is_disabled() or not st.st_ino or any(not m.st_ino for m in (members or {}).values()):
            return None
        source = TranscriptRead(path, st, members)
        self.mark_seen(adapter, source.canonical, resolved=True)
        return source

    def mark_adapter_complete(self, adapter: str) -> None:
        """Allow :meth:`prune` to remove unseen entries for ``adapter``."""
        if adapter not in self._incomplete_adapters:
            self._completed_adapters.add(adapter)

    def mark_adapter_incomplete(self, adapter: str) -> None:
        """Veto pruning for the rest of this run, even if iteration finishes."""
        self._incomplete_adapters.add(adapter)
        self._completed_adapters.discard(adapter)

    def get(
        self, adapter: str, path: Path, st: os.stat_result | None,
        *, member: str | None = None, stamp: dict | list | None = None,
    ) -> CacheRecord | None:
        """Match a file stat, or pass None and a JSON stamp for a store member."""
        if is_disabled():
            return None
        real = self._key(path, member)
        fname = self.mark_seen(adapter, path, member=member)
        size, mtime_ns, stamp = _file_stamp(st, stamp)

        existing = self._entries.get(fname)
        if existing is not None:
            if (
                existing.version == CACHE_VERSION
                and existing.adapter == adapter
                and existing.real_path == real
                and existing.size == size
                and existing.mtime_ns == mtime_ns
                and existing.stamp == stamp
            ):
                return existing
            return None

        record = self._read_record(fname, adapter, real, size, mtime_ns, stamp)
        if record is not None:
            self._entries[fname] = record
        return record

    def _read_record(
        self, fname: str, adapter: str, real: str, size: int, mtime_ns: int,
        stamp: dict | list | None, *, merging: bool = False,
    ) -> CacheRecord | None:
        target = self.directory / fname
        try:
            _validate_cache_file(target)
            raw_text = target.read_text(encoding="utf-8")
            data = json.loads(raw_text, parse_constant=_reject_json_constant)
        except (FileNotFoundError, ValueError, RecursionError):
            return None
        except OSError:
            if merging:
                # An unreadable record may contain the other writer's results.
                raise
            return None

        try:
            if not isinstance(data, dict):
                return None
            if type(data.get("version")) is not int or data["version"] != CACHE_VERSION:
                return None
            if data.get("adapter") != adapter:
                return None
            if data.get("path") != real:
                return None
            if type(data.get("size")) is not int or data["size"] != size:
                return None
            if type(data.get("mtime_ns")) is not int or data["mtime_ns"] != mtime_ns:
                return None
            if data.get("stamp") != stamp:
                return None

            meta = _validate_meta(data.get("meta"))
            has_usage = data.get("has_usage", False)
            has_events = data.get("has_events", False)
            if not isinstance(has_usage, bool) or not isinstance(has_events, bool):
                return None
            usage = _validate_usage(data["usage"]) if has_usage else None
            raw_events = data.get("events") if has_events else None
            if has_events and not isinstance(raw_events, list):
                return None
        except (ValueError, TypeError, KeyError, OverflowError):
            return None

        return CacheRecord(
            filename=fname,
            adapter=adapter,
            real_path=real,
            size=size,
            mtime_ns=mtime_ns,
            stamp=stamp,
            version=CACHE_VERSION,
            meta=meta,
            has_usage=has_usage,
            usage=usage,
            has_events=has_events,
            raw_events=raw_events,
            dirty=False,
        )

    def put(
        self,
        adapter: str,
        path: Path,
        st: os.stat_result | None,
        meta: dict[str, Any],
        *,
        member: str | None = None,
        stamp: dict | list | None = None,
        has_usage: bool = False,
        usage: dict[str, int] | None = None,
        has_events: bool = False,
        events: list[SessionEvent] | None = None,
    ) -> CacheRecord:
        """Store freshly parsed metadata (and optional usage/events) in memory."""
        real = self._key(path, member)
        fname = self.mark_seen(adapter, path, member=member)
        size, mtime_ns, stamp = _file_stamp(st, stamp)
        record = CacheRecord(
            filename=fname,
            adapter=adapter,
            real_path=real,
            size=size,
            mtime_ns=mtime_ns,
            stamp=stamp,
            version=CACHE_VERSION,
            meta=meta,
            has_usage=has_usage,
            usage=dict(usage) if usage is not None else None,
            has_events=has_events,
            raw_events=serialize_events(events or []) if has_events else None,
            dirty=not self.read_only and not is_disabled(),
        )
        self._entries[fname] = record
        return record

    def enable_late_flush(self) -> None:
        """Persist lazy results once the collector has finished its batch."""
        self.auto_flush_late = not self.read_only and not is_disabled()

    def mark_dirty(self, record: CacheRecord) -> None:
        record.dirty = not self.read_only and not is_disabled()
        if record.dirty and self.auto_flush_late:
            # flush handles write errors per record and never prunes.
            self.flush(only=record)

    def set_usage(
        self, record: CacheRecord, usage: dict[str, int] | None
    ) -> None:
        """Attach resolved session usage to ``record`` in memory."""
        record.has_usage = True
        record.usage = dict(usage) if usage is not None else None
        self.mark_dirty(record)

    def set_events(
        self, record: CacheRecord, events: list[SessionEvent]
    ) -> None:
        """Attach resolved segmentation events to ``record`` in memory."""
        record.has_events = True
        record.raw_events = serialize_events(events)
        self.mark_dirty(record)

    def decode_events(self, record: CacheRecord) -> list[SessionEvent] | None:
        """Decode cached events from ``record``, or ``None`` if absent/corrupt."""
        if not record.has_events:
            return None
        try:
            return deserialize_events(record.raw_events)
        except (ValueError, TypeError, KeyError, OverflowError):
            # Only a successful recovery may replace the cached value.
            return None

    def _merge_missing(self, record: CacheRecord) -> None:
        """Keep independent lazy results published since we read the metadata."""
        has_valid_events = self.decode_events(record) is not None
        if record.has_usage and has_valid_events:
            return
        disk = self._read_record(
            record.filename, record.adapter, record.real_path,
            record.size, record.mtime_ns, record.stamp, merging=True,
        )
        if disk is None:
            if record.has_events and not has_valid_events:
                record.has_events, record.raw_events = False, None
            return
        if not record.has_usage and disk.has_usage:
            record.has_usage, record.usage = True, disk.usage
        if not has_valid_events:
            if self.decode_events(disk) is not None:
                record.has_events, record.raw_events = True, disk.raw_events
                # OpenCode validates cached triples against their own DB generation.
                if record.adapter == "opencode":
                    for key in ("event_generation", "event_digest"):
                        if key in disk.meta["extra"]:
                            record.meta["extra"][key] = disk.meta["extra"][key]
            elif record.has_events:
                record.has_events, record.raw_events = False, None

    def flush(self, *, only: CacheRecord | None = None) -> None:
        """Persist dirty records, optionally just one late lazy-loader result."""
        if self.read_only or is_disabled():
            return
        if only is not None and self._entries.get(only.filename) is not only:
            return
        records = (only,) if only is not None else self._entries.values()
        dirty = [r for r in records if r.dirty and r.version == CACHE_VERSION]
        if not dirty:
            return
        from .storage import _directory_lock

        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _directory_lock(self.directory, timeout=_LOCK_TIMEOUT):
                for record in dirty:
                    try:
                        self._merge_missing(record)
                        self._write_record(record)
                    except (TypeError, ValueError, OSError, KeyError, AttributeError, RecursionError):
                        # Leave just this record dirty for a later retry.
                        continue
                    record.dirty = False
                    record.flushed = True
        except OSError:
            return  # Directory unavailable or busy. Leave the batch pending.

    def _write_record(self, record: CacheRecord) -> None:
        meta = record.meta
        payload = {
            "version": CACHE_VERSION,
            "published_ns": time.time_ns(),
            "adapter": record.adapter,
            "path": record.real_path,
            "size": record.size,
            "mtime_ns": record.mtime_ns,
            "meta": encode_meta(
                session_id=meta["id"],
                cwd=meta["cwd"],
                branch=meta["branch"],
                started_at=meta["started_at"],
                last_active_at=meta["last_active_at"],
                pending_user_turn=meta["pending_user_turn"],
                model=meta["model"],
                last_message=meta["last_message"],
                last_message_role=meta.get("last_message_role", ""),
                extra=meta.get("extra"),
            ),
            "has_usage": record.has_usage,
            "usage": record.usage if record.has_usage else None,
            "has_events": record.has_events,
            "events": record.raw_events if record.has_events else None,
        }
        if record.stamp is not None:
            payload["stamp"] = record.stamp
        _atomic_write_json(self.directory / record.filename, payload)

    def prune(self) -> int:
        """Delete cache files for completed adapters not seen in this run."""
        if self.read_only or is_disabled() or not self._completed_adapters:
            return 0
        from .storage import _directory_lock

        try:
            with _directory_lock(self.directory, timeout=_LOCK_TIMEOUT):
                return self._prune_locked()
        except OSError:
            return 0

    def _prune_locked(self) -> int:
        patterns = {
            adapter: re.compile(rf"{re.escape(_safe_adapter(adapter))}__[0-9a-f]{{32}}\.json")
            for adapter in self._completed_adapters
        }
        removed = 0
        for entry in list(self.directory.iterdir()):
            name = entry.name
            for adapter, pattern in patterns.items():
                if not pattern.fullmatch(name) or name in self._seen.get(adapter, ()):
                    continue
                try:
                    _validate_cache_file(entry)
                    data = json.loads(
                        entry.read_text(encoding="utf-8"),
                        parse_constant=_reject_json_constant,
                    )
                    if isinstance(data, dict) and data.get("adapter") == adapter:
                        # A writer may have won the lock after our scan began.
                        published = data.get("published_ns", 0)
                        if type(published) is not int or published >= self._started_ns:
                            break
                        entry.unlink()
                        removed += 1
                        break
                except (OSError, ValueError, RecursionError):
                    # Without a readable owner, leave the file alone.
                    break
        return removed

    def finish(self) -> None:
        """Persist dirty records and prune stale entries."""
        if self.read_only or is_disabled():
            return
        self.flush()
        self.prune()
