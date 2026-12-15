"""Claude Code sessions (read-only): ``~/.claude/projects/**/*.jsonl``.

Each session is one JSONL file: ``<uuid>.jsonl`` under a directory named
after the munged working directory. Lines carry ``timestamp``, ``cwd`` and
``gitBranch``; assistant lines add ``message.model`` and ``message.usage``.
Files grow very large (hundreds of MB), so only the first 4 KB (session
start) and the last 64 KB (everything else) are read for the metadata.
Token usage is summed in a separate bounded streaming pass (64 MiB per
file, line by line, never loaded whole); streaming writes the same
``message.id``/``requestId`` several times, so usage is de-duplicated by
that pair. Override the root with ``ATB_CLAUDE_HOME``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .base import (
    USAGE_SCAN_LIMIT,
    AdapterError,
    Session,
    SessionEvent,
    add_usage,
    classify_state,
    evidence_text,
    finish_usage,
    home,
    iter_lines_bounded,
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


class ClaudeCodeAdapter:
    name = NAME

    def __init__(self, root: Path | None = None):
        self._root = root

    def store(self) -> Path:
        if self._root is None:
            base = os.environ.get("ATB_CLAUDE_HOME")
            self._root = Path(base) if base else home() / ".claude"
        return self._root / "projects"

    def available(self) -> bool:
        return self.store().is_dir()

    def sessions(
        self, since: datetime, *, cache: ParseCache | None = None
    ) -> Iterator[Session]:
        store = self.store()
        if not store.is_dir():
            return
        now = utcnow()
        for path in sorted(store.rglob("*.jsonl")):
            if "subagents" in path.parts:
                continue  # sub-agent transcripts are not user sessions
            if cache is not None:
                cache.mark_seen(NAME, path)
            try:
                session = self._session_from_file(path, since, now, cache=cache)
            except AdapterError:
                raise
            except OSError as exc:
                raise AdapterError(f"cannot read {path.name}: {exc}") from exc
            if session is not None:
                yield session

    def _usage_from_file(self, path: Path) -> dict[str, int] | None:
        """Sum assistant ``message.usage`` across the session, streamed.

        Only the first USAGE_SCAN_LIMIT bytes are read (bounded memory and
        time for multi-hundred-MB transcripts). Streaming writes the same
        message repeatedly; the (message.id, requestId) pair de-duplicates
        them so a single response is counted once.
        """
        totals, present = usage_bucket()
        seen: set[tuple[str, str]] = set()
        budget = USAGE_SCAN_LIMIT
        try:
            with path.open("rb") as handle:
                for raw in handle:
                    budget -= len(raw)
                    if budget < 0:
                        break
                    if b'"usage"' not in raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    message = obj.get("message")
                    if not isinstance(message, dict):
                        continue
                    raw_usage = message.get("usage")
                    if not isinstance(raw_usage, dict):
                        continue
                    identity = (
                        str(message.get("id") or ""),
                        str(obj.get("requestId") or ""),
                    )
                    if identity != ("", "") and identity in seen:
                        continue
                    seen.add(identity)
                    add_usage(totals, present, "input", raw_usage.get("input_tokens"))
                    add_usage(totals, present, "output", raw_usage.get("output_tokens"))
                    add_usage(
                        totals, present, "cache_read",
                        raw_usage.get("cache_read_input_tokens"),
                    )
                    add_usage(
                        totals, present, "cache_write",
                        raw_usage.get("cache_creation_input_tokens"),
                    )
        except OSError:
            return None
        return finish_usage(totals, present)

    def _events_for_file(self, path: Path) -> list[SessionEvent]:
        """Timestamped, body-free tool/text evidence from a session file."""
        events: list[SessionEvent] = []
        seen_usage: set[tuple[str, str]] = set()
        for raw in iter_lines_bounded(path):
            if '"tool_use"' not in raw and '"usage"' not in raw and '"text"' not in raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            stamp = parse_iso(obj.get("timestamp"))
            message = obj.get("message")
            if not isinstance(message, dict):
                continue
            usage = None
            identity = (
                str(message.get("id") or ""),
                str(obj.get("requestId") or ""),
            )
            raw_usage = message.get("usage")
            if isinstance(raw_usage, dict) and identity != ("", ""):
                if identity not in seen_usage:
                    seen_usage.add(identity)
                    totals, present = usage_bucket()
                    add_usage(totals, present, "input", raw_usage.get("input_tokens"))
                    add_usage(totals, present, "output", raw_usage.get("output_tokens"))
                    add_usage(totals, present, "cache_read",
                              raw_usage.get("cache_read_input_tokens"))
                    add_usage(totals, present, "cache_write",
                              raw_usage.get("cache_creation_input_tokens"))
                    usage = finish_usage(totals, present)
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

    def _session_from_file(
        self,
        path: Path,
        since: datetime,
        now: datetime,
        *,
        cache: ParseCache | None = None,
    ) -> Session | None:
        st = path.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=now.tzinfo)
        if mtime < since:
            return None

        record = cache.get(NAME, path, st) if cache is not None else None
        if record is not None:
            meta = record.meta
        else:
            session_id = path.stem

            started: datetime | None = None
            head = read_head(path)
            for obj in json_lines(head):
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

            for obj in json_lines(read_tail(path)):
                stamp = parse_iso(obj.get("timestamp"))
                if stamp is not None:
                    last_active = stamp
                if obj.get("cwd"):
                    cwd = obj["cwd"]
                if obj.get("gitBranch"):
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
            if cache is not None:
                record = cache.put(NAME, path, st, meta)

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
                result = self._usage_from_file(path)
                cache.set_usage(record, result)
                return result

            usage_loader = _load_usage
        else:
            usage = None
            usage_loader = lambda path=path: self._usage_from_file(path)

        if cache is not None and record is not None:
            def _load_events(
                path=path, record=record, cache=cache
            ) -> list[SessionEvent]:
                decoded = cache.decode_events(record)
                if decoded is not None:
                    return decoded
                events = self._events_for_file(path)
                cache.set_events(record, events)
                return events

            events_loader = _load_events
        else:
            events_loader = lambda path=path: self._events_for_file(path)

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
