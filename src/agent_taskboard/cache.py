"""Per-file parse cache for session-store adapters (used by ``atb export``).

Stores the parsed per-file results of file-based adapters (session metadata,
session token usage, and body-free :class:`SessionEvent` lists) under the
user's cache directory so repeated exports skip re-reading and re-decompressing
unchanged session files.

Cache location precedence:
1. ``$ATB_CACHE_DIR``
2. ``$XDG_CACHE_HOME/agent-taskboard``
3. ``~/.cache/agent-taskboard``

Set ``ATB_NO_CACHE=1`` (or pass ``--no-cache`` to ``atb export``) to disable
both reads and writes completely.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adapters.base import SessionEvent, home

#: Bump this integer whenever any adapter's parsing logic or the cached
#: record format changes. Entries written by an older version are ignored
#: automatically and re-parsed from the source file.
CACHE_VERSION = 1

_DISABLE_VALUES = frozenset({"1", "true", "yes", "on"})
_SAFE_ADAPTER_RE = re.compile(r"[^A-Za-z0-9_.-]")


def is_disabled() -> bool:
    """Return True when ``ATB_NO_CACHE`` disables the parse cache."""
    raw = os.environ.get("ATB_NO_CACHE", "").strip().lower()
    return raw in _DISABLE_VALUES


def cache_dir() -> Path:
    """Resolve the parse cache directory from env vars or ``~/.cache``."""
    override = os.environ.get("ATB_CACHE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg) / "agent-taskboard"
    return home() / ".cache" / "agent-taskboard"


def open_cache(*, enabled: bool = True, directory: Path | None = None) -> ParseCache | None:
    """Return a :class:`ParseCache` when caching is enabled, else ``None``."""
    if not enabled or is_disabled():
        return None
    return ParseCache(directory if directory is not None else cache_dir())


def _safe_adapter(adapter: str) -> str:
    return _SAFE_ADAPTER_RE.sub("_", adapter)


def _cache_filename(adapter: str, real_path: str) -> str:
    digest = hashlib.sha256(
        f"{adapter}\0{real_path}".encode("utf-8")
    ).hexdigest()[:32]
    return f"{_safe_adapter(adapter)}__{digest}.json"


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
    for key in ("id", "cwd", "branch", "model", "last_message"):
        if not isinstance(raw.get(key), str):
            raise ValueError(f"cached meta[{key!r}] must be str")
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
        "extra": dict(extra),
    }


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` as UTF-8 JSON via a 0600 temp file and ``os.replace``."""
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".tmp-", suffix=".json", dir=str(target.parent)
        )
    except OSError:
        return
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, target)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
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


class ParseCache:
    """Per-file parse cache backed by one 0600 JSON file per source file."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self._realpaths: dict[Path, str] = {}
        self._entries: dict[str, CacheRecord] = {}
        self._seen: dict[str, set[str]] = {}
        self._completed_adapters: set[str] = set()

    def _real_path(self, path: Path) -> str:
        cached = self._realpaths.get(path)
        if cached is None:
            try:
                cached = os.path.realpath(path)
            except OSError:
                cached = str(path)
            self._realpaths[path] = cached
        return cached

    def mark_seen(self, adapter: str, path: Path) -> str:
        """Record that ``path`` still exists on disk during this run."""
        real = self._real_path(path)
        fname = _cache_filename(adapter, real)
        self._seen.setdefault(adapter, set()).add(fname)
        return fname

    def mark_adapter_complete(self, adapter: str) -> None:
        """Allow :meth:`prune` to remove unseen entries for ``adapter``."""
        self._completed_adapters.add(adapter)

    def get(
        self, adapter: str, path: Path, st: os.stat_result
    ) -> CacheRecord | None:
        """Return the cached record for ``(adapter, path, st)`` or ``None``."""
        real = self._real_path(path)
        fname = _cache_filename(adapter, real)
        self._seen.setdefault(adapter, set()).add(fname)

        existing = self._entries.get(fname)
        if existing is not None:
            if (
                existing.version == CACHE_VERSION
                and existing.adapter == adapter
                and existing.real_path == real
                and existing.size == st.st_size
                and existing.mtime_ns == st.st_mtime_ns
            ):
                return existing
            return None

        target = self.directory / fname
        try:
            raw_text = target.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

        try:
            if not isinstance(data, dict):
                return None
            if data.get("version") != CACHE_VERSION:
                return None
            if data.get("adapter") != adapter:
                return None
            if data.get("path") != real:
                return None
            if data.get("size") != st.st_size:
                return None
            if data.get("mtime_ns") != st.st_mtime_ns:
                return None

            meta = _validate_meta(data.get("meta"))
            has_usage = bool(data.get("has_usage", False))
            usage = _validate_usage(data.get("usage")) if has_usage else None
            has_events = bool(data.get("has_events", False))
            raw_events = data.get("events") if has_events else None
            if has_events and not isinstance(raw_events, list):
                return None
        except (ValueError, TypeError, KeyError):
            return None

        record = CacheRecord(
            filename=fname,
            adapter=adapter,
            real_path=real,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            version=CACHE_VERSION,
            meta=meta,
            has_usage=has_usage,
            usage=usage,
            has_events=has_events,
            raw_events=raw_events,
            dirty=False,
        )
        self._entries[fname] = record
        return record

    def put(
        self,
        adapter: str,
        path: Path,
        st: os.stat_result,
        meta: dict[str, Any],
        *,
        has_usage: bool = False,
        usage: dict[str, int] | None = None,
        has_events: bool = False,
        events: list[SessionEvent] | None = None,
    ) -> CacheRecord:
        """Store freshly parsed metadata (and optional usage/events) in memory."""
        real = self._real_path(path)
        fname = _cache_filename(adapter, real)
        self._seen.setdefault(adapter, set()).add(fname)
        record = CacheRecord(
            filename=fname,
            adapter=adapter,
            real_path=real,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            version=CACHE_VERSION,
            meta=meta,
            has_usage=has_usage,
            usage=dict(usage) if usage is not None else None,
            has_events=has_events,
            raw_events=serialize_events(events or []) if has_events else None,
            dirty=True,
        )
        self._entries[fname] = record
        return record

    def set_usage(
        self, record: CacheRecord, usage: dict[str, int] | None
    ) -> None:
        """Attach resolved session usage to ``record`` and mark it dirty."""
        record.has_usage = True
        record.usage = dict(usage) if usage is not None else None
        record.dirty = True

    def set_events(
        self, record: CacheRecord, events: list[SessionEvent]
    ) -> None:
        """Attach resolved segmentation events to ``record`` and mark it dirty."""
        record.has_events = True
        record.raw_events = serialize_events(events)
        record.dirty = True

    def decode_events(self, record: CacheRecord) -> list[SessionEvent] | None:
        """Decode cached events from ``record``, or ``None`` if absent/corrupt."""
        if not record.has_events:
            return None
        try:
            return deserialize_events(record.raw_events)
        except (ValueError, TypeError, KeyError):
            record.has_events = False
            record.raw_events = None
            return None

    def flush(self) -> None:
        """Write every dirty cache record atomically with mode 0600."""
        for record in self._entries.values():
            if not record.dirty:
                continue
            meta = record.meta
            payload = {
                "version": CACHE_VERSION,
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
                    extra=meta.get("extra"),
                ),
                "has_usage": record.has_usage,
                "usage": record.usage if record.has_usage else None,
                "has_events": record.has_events,
                "events": record.raw_events if record.has_events else None,
            }
            _atomic_write_json(self.directory / record.filename, payload)
            record.dirty = False

    def prune(self) -> int:
        """Delete cache files for completed adapters not seen in this run."""
        if not self._completed_adapters or not self.directory.is_dir():
            return 0
        prefixes = {
            f"{_safe_adapter(adapter)}__": adapter
            for adapter in self._completed_adapters
        }
        removed = 0
        try:
            entries = list(self.directory.iterdir())
        except OSError:
            return 0
        for entry in entries:
            name = entry.name
            if not name.endswith(".json") or name.startswith(".tmp-"):
                continue
            owner = None
            for prefix, adapter in prefixes.items():
                if name.startswith(prefix):
                    owner = adapter
                    break
            if owner is None:
                continue
            if name not in self._seen.get(owner, set()):
                try:
                    entry.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        return removed

    def finish(self) -> None:
        """Persist dirty records and prune stale entries."""
        self.flush()
        self.prune()
