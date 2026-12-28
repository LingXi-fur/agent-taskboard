"""Claude Code sessions (read-only): ``~/.claude/projects/**/*.jsonl``.

Each session is one JSONL file: ``<uuid>.jsonl`` under a directory named
after the munged working directory. Lines carry ``timestamp``, ``cwd`` and
``gitBranch``; assistant lines add ``message.model`` and ``message.usage``.
Files grow very large (hundreds of MB), so only the first 4 KB (session
start) and the last 64 KB (everything else) are read for the metadata.
Token usage is summed in a separate bounded streaming pass (2 GiB per
file, line by line, never loaded whole); streaming writes the same
``message.id``/``requestId`` several times, so usage is de-duplicated by
that pair. Override the root with ``ATB_CLAUDE_HOME``.
"""

from __future__ import annotations

import json
import stat
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from . import _paths
from ._files import session_files
from .base import (
    USAGE_SCAN_LIMIT,
    AdapterError,
    Session,
    SessionEvent,
    TranscriptRead,
    adapter_home as home,
    add_usage,
    classify_state,
    evidence_text,
    finish_usage,
    iter_raw_lines_bounded,
    json_lines,
    parse_iso,
    pretty_model,
    usage_bucket,
    read_head,
    read_tail,
    summarize,
    text_from_content,
    utcnow,
)

if TYPE_CHECKING:
    from ..cache import ParseCache

NAME = "claude-code"

_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _subagent_files(path: Path) -> list[Path]:
    """Enumerate members without treating an inaccessible directory as empty."""
    sub_dir = path.with_suffix("") / "subagents"
    try:
        sub_dir.stat()
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(p for p in sub_dir.iterdir()
                  if p.match("*.jsonl") and stat.S_ISREG(p.stat().st_mode))


class _Stamp:
    """Combined size/mtime helper kept for diagnostic scripts (e.g. adapter_checkup)."""

    __slots__ = ("st_size", "st_mtime_ns")

    def __init__(self, st_size: int, st_mtime_ns: int) -> None:
        self.st_size = st_size
        self.st_mtime_ns = st_mtime_ns


def _stamp(path: Path, subagents: list[Path]) -> _Stamp:
    """Combine main transcript and subagent stats (size sum, newest mtime_ns)."""
    st = path.stat()
    if stat.S_ISDIR(st.st_mode):
        raise AdapterError(f"cannot read {path.name}: expected a transcript, found a directory")
    size = st.st_size
    mtime_ns = st.st_mtime_ns
    for sub in subagents:
        try:
            sub_st = sub.stat()
        except OSError:
            continue
        size += sub_st.st_size
        if sub_st.st_mtime_ns > mtime_ns:
            mtime_ns = sub_st.st_mtime_ns
    return _Stamp(size, mtime_ns)


def _message_usage(message: dict, obj: dict, seen: set[tuple[str, str]]) -> dict[str, int] | None:
    raw = message.get("usage")
    if obj.get("type") != "assistant" or message.get("model") == "<synthetic>" or not isinstance(raw, dict):
        return None
    identity = (str(message.get("id") or ""), str(obj.get("requestId") or ""))
    if identity in seen:
        return None
    totals, present = usage_bucket()
    add_usage(totals, present, "input", raw.get("input_tokens"))
    add_usage(totals, present, "output", raw.get("output_tokens"))
    add_usage(totals, present, "cache_read", raw.get("cache_read_input_tokens"))
    add_usage(totals, present, "cache_write", raw.get("cache_creation_input_tokens"))
    if present and identity != ("", ""):
        seen.add(identity)
    return finish_usage(totals, present)


class ClaudeCodeAdapter:
    name = NAME

    def __init__(self, root: Path | None = None):
        self._root = root

    def store(self) -> Path:
        if self._root is None:
            self._root = _paths.claude_code_root(get_home=home)
        return _paths.claude_code_store(self._root)

    def available(self) -> bool:
        return _paths.claude_code_available(self.store())

    def sessions(
        self, since: datetime, *, cache: ParseCache | None = None
    ) -> Iterator[Session]:
        store = self.store()

        def incomplete() -> None:
            if cache is not None:
                cache.mark_adapter_incomplete(NAME)

        try:
            paths = session_files(
                store, "*.jsonl", skip_dir="subagents", strict_root=True, on_error=incomplete,
            )
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as exc:
            raise AdapterError(f"cannot scan {store}: {exc}") from exc
        now = utcnow()
        for path in paths:
            if cache is not None:
                cache.mark_seen(NAME, path)
            try:
                session = self._session_from_file(path, since, now, cache=cache)
            except OSError:
                incomplete()
                continue  # An inaccessible transcript doesn't invalidate its siblings.
            if session is not None:
                yield session

    def _scan_usage_one(
        self,
        path: Path,
        totals: dict[str, int],
        present: set[str],
        *, source: TranscriptRead | None = None,
    ) -> None:
        """Propagate incomplete reads, including failures in a subagent."""
        seen: set[tuple[str, str]] = set()
        for raw in iter_raw_lines_bounded(path, limit=USAGE_SCAN_LIMIT, strict=True, source=source):
            if b'"usage"' not in raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                continue
            if not isinstance(obj, dict) or not isinstance(obj.get("message"), dict):
                continue
            usage = _message_usage(obj["message"], obj, seen)
            if usage:
                for key, value in usage.items():
                    if key != "total":
                        add_usage(totals, present, key, value)

    def _usage_from_file(
        self, path: Path, subagents: list[Path] | None = None, *,
        strict: bool = False, source: TranscriptRead | None = None,
    ) -> dict[str, int] | None:
        """Sum assistant ``message.usage`` across the session and its subagents.

        Streamed line-by-line within ``USAGE_SCAN_LIMIT`` bytes per file.
        Streaming writes the same message repeatedly; the (message.id,
        requestId) pair de-duplicates them within each file so a single
        response is counted once.
        """
        totals, present = usage_bucket()
        try:
            subs = _subagent_files(path) if subagents is None else subagents
            for member in [path, *subs]:
                self._scan_usage_one(member, totals, present, source=source)
        except OSError:
            if strict:
                raise
            return None
        return finish_usage(totals, present)

    def _events_for_one(
        self, path: Path, *, strict: bool = False, source: TranscriptRead | None = None,
    ) -> list[SessionEvent]:
        """Timestamped, body-free tool/text evidence from one JSONL file."""
        events: list[SessionEvent] = []
        seen_usage: set[tuple[str, str]] = set()
        for raw in iter_raw_lines_bounded(path, strict=strict, source=source):
            if b'"tool_use"' not in raw and b'"usage"' not in raw and b'"text"' not in raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                continue
            if not isinstance(obj, dict):
                continue
            stamp = parse_iso(obj.get("timestamp"))
            message = obj.get("message")
            if not isinstance(message, dict):
                continue
            usage = _message_usage(message, obj, seen_usage)
            content = message.get("content")
            blocks = content if isinstance(content, list) else [content]
            parts: list[str] = []
            for block in blocks:
                if isinstance(block, dict):
                    kind = block.get("type")
                    if kind == "tool_use":
                        parts.append(evidence_text(
                            str(block.get("name") or ""), block.get("input")
                        ))
                    elif kind == "text":
                        parts.append(evidence_text(
                            "", None, str(block.get("text") or "")
                        ))
                    # tool_result may embed file contents: never keep it
                elif isinstance(block, str):
                    parts.append(evidence_text("", None, block))
            if parts or usage is not None:
                events.append(SessionEvent(
                    stamp, " ".join(part for part in parts if part), usage
                ))
        return events

    def _events_for_file(
        self, path: Path, subagents: list[Path] | None = None, *,
        strict: bool = False, source: TranscriptRead | None = None,
    ) -> list[SessionEvent]:
        """Timestamped, body-free tool/text evidence for a session + subagents."""
        events = self._events_for_one(path, strict=strict, source=source)
        subs = _subagent_files(path) if subagents is None else subagents
        if not subs:
            return events
        for sub in subs:
            events.extend(self._events_for_one(sub, strict=strict, source=source))
        events.sort(key=lambda ev: ev.timestamp or _MIN_UTC)
        return events

    def _session_from_file(
        self,
        path: Path,
        since: datetime,
        now: datetime,
        *,
        cache: ParseCache | None = None,
    ) -> Session | None:
        subagents = _subagent_files(path)
        st = path.stat()
        if stat.S_ISDIR(st.st_mode):
            raise AdapterError(f"cannot read {path.name}: expected a transcript, found a directory")
        members = {sub: sub.stat() for sub in subagents}
        newest = max([st.st_mtime_ns, *(m.st_mtime_ns for m in members.values())])
        mtime = datetime.fromtimestamp(newest / 1_000_000_000, tz=now.tzinfo)
        if mtime < since:
            return None

        source = cache.pin_transcript(NAME, path, st, members) if cache is not None else None
        record = (
            cache.get(NAME, source.canonical, st, stamp=source.cache_stamp)
            if source is not None else None
        )
        if record is not None:
            meta = record.meta
        else:
            session_id = path.stem

            started: datetime | None = None
            head = read_head(path, source=source)
            for obj in json_lines(head):
                if not isinstance(obj, dict):
                    continue
                stamp = parse_iso(obj.get("timestamp"))
                if stamp is not None:
                    started = stamp
                    break

            cwd = ""
            branch = ""
            model = ""
            last_active: datetime | None = None
            last_text = ""
            last_text_role = ""
            pending_user_turn = False

            for obj in json_lines(read_tail(path, source=source)):
                if not isinstance(obj, dict):
                    continue
                stamp = parse_iso(obj.get("timestamp"))
                if stamp is not None:
                    last_active = stamp
                if isinstance(obj.get("cwd"), str) and obj["cwd"]:
                    cwd = obj["cwd"]
                if isinstance(obj.get("gitBranch"), str) and obj["gitBranch"]:
                    branch = obj["gitBranch"]
                role = obj.get("type")
                message = obj.get("message")
                if not isinstance(message, dict):
                    continue
                if message.get("model"):
                    model = pretty_model(str(message["model"]))
                text = summarize(text_from_content(message.get("content")))
                if not text:
                    continue
                if role == "user":
                    pending_user_turn = True
                    last_text = text
                    last_text_role = "user"
                elif role == "assistant":
                    pending_user_turn = False
                    last_text = text
                    last_text_role = "assistant"

            for sub in subagents:
                try:
                    sub_tail = read_tail(sub, source=source)
                except OSError:
                    if source is not None:
                        source.valid = False
                    continue
                for obj in json_lines(sub_tail):
                    stamp = parse_iso(obj.get("timestamp"))
                    if stamp is not None and (
                        last_active is None or stamp > last_active
                    ):
                        last_active = stamp

            meta = {
                "id": session_id,
                "cwd": cwd,
                "branch": branch,
                "started_at": started,
                "last_active_at": last_active,
                "pending_user_turn": pending_user_turn,
                "model": model,
                "last_message": last_text,
                "last_message_role": last_text_role,
                "extra": {},
            }
            if source is not None and source.matches([path, *_subagent_files(path)]):
                record = cache.put(NAME, source.canonical, st, meta, stamp=source.cache_stamp)

        last_active = meta["last_active_at"]
        if last_active is None or last_active < since:
            return None

        if record is not None and record.has_usage:
            usage = dict(record.usage) if record.usage is not None else None
            usage_loader = None
        elif cache is not None and record is not None:
            usage = None

            def _load_usage(
                path=path, record=record, cache=cache
            ) -> dict[str, int] | None:
                current = _subagent_files(path)
                stable = source.matches([path, *current])
                result = self._usage_from_file(path, current, strict=True, source=source)
                if stable and source.matches([path, *_subagent_files(path)]):
                    cache.set_usage(record, result)
                return result

            usage_loader = _load_usage
        else:
            usage = None
            usage_loader = lambda path=path: self._usage_from_file(path, strict=True)

        if cache is not None and record is not None:
            def _load_events(
                path=path, record=record, cache=cache
            ) -> list[SessionEvent]:
                current = _subagent_files(path)
                stable = source.matches([path, *current])
                if stable:
                    decoded = cache.decode_events(record)
                    if decoded is not None:
                        return decoded
                events = self._events_for_file(path, current, strict=True, source=source)
                if stable and source.matches([path, *_subagent_files(path)]):
                    cache.set_events(record, events)
                return events

            events_loader = _load_events
        else:
            events_loader = lambda path=path: self._events_for_file(path, strict=True)

        return Session(
            adapter=NAME,
            id=meta["id"],
            cwd=meta["cwd"],
            branch=meta["branch"],
            started_at=meta["started_at"],
            last_active_at=last_active,
            state=classify_state(
                last_user_after_reply=meta["pending_user_turn"],
                last_active=last_active,
                now=now,
            ),
            model=meta["model"],
            last_message=meta["last_message"],
            last_message_role=meta.get("last_message_role", ""),
            usage=usage,
            usage_loader=usage_loader,
            events_loader=events_loader,
        )
