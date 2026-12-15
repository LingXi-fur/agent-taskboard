"""OpenCode sessions (read-only): ``~/.local/share/opencode/opencode.db``.

The SQLite database is opened with ``file:...?mode=ro`` (plus
``PRAGMA query_only``), so atb never takes a write lock and a running
OpenCode keeps working: SQLite readers and the writer coexist through the
WAL. The columns used are ``session_v2`` (directory, model, tokens including
``tokens_reasoning`` when present, busy and idle timestamps), the newest
readable ``session_message``/``session_part`` text per session for the last
message, and ``session_message`` + ``session_part`` for per-event evidence and
token usage. Token usage comes from the session row's cumulative counter
columns (``tokens_input``/``tokens_output``+``tokens_reasoning``/
``tokens_cache_read``/``tokens_cache_write``); absent columns are omitted
rather than zeroed. Override the data directory with ``ATB_OPENCODE_HOME``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import (
    AdapterError,
    Session,
    SessionEvent,
    add_usage,
    classify_state,
    epoch_ms,
    evidence_text,
    finish_usage,
    home,
    usage_bucket,
    pretty_model,
    summarize,
    text_from_content,
    utcnow,
)

NAME = "opencode"

#: Non-conversational message types that should never become ``last_message``
#: or text evidence (compaction still contributes token usage).
_NON_CONVERSATION_TYPES = frozenset({
    "system",
    "synthetic",
    "idle",
    "compaction",
    "model-switched",
})


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _usage_from_tokens(tokens: Any) -> dict[str, int] | None:
    """Normalize an OpenCode message ``tokens`` dict into shared usage keys.

    Supports both the current nested format
    ``{"input", "output", "reasoning", "cache": {"read", "write"}}`` and
    older flat dicts (``cache_read``, ``cache_write``, ``cached``, ``total``).
    Reasoning tokens are included in ``output`` to match the ``tokens`` CLI
    convention (generation-side tokens).
    """
    if not isinstance(tokens, dict):
        return None
    totals, present = usage_bucket()
    inp = tokens.get("input")
    if _is_number(inp):
        add_usage(totals, present, "input", inp)
    outp = tokens.get("output")
    if _is_number(outp):
        add_usage(totals, present, "output", outp)
    reasoning = tokens.get("reasoning")
    if _is_number(reasoning):
        add_usage(totals, present, "output", reasoning)

    cache = tokens.get("cache")
    cache_read = None
    cache_write = None
    if isinstance(cache, dict):
        if _is_number(cache.get("read")):
            cache_read = cache.get("read")
        if _is_number(cache.get("write")):
            cache_write = cache.get("write")
    if cache_read is None:
        raw_cr = tokens.get("cache_read")
        if not _is_number(raw_cr):
            raw_cr = tokens.get("cached")
        if _is_number(raw_cr):
            cache_read = raw_cr
    if cache_write is None:
        raw_cw = tokens.get("cache_write")
        if _is_number(raw_cw):
            cache_write = raw_cw
    if cache_read is not None:
        add_usage(totals, present, "cache_read", cache_read)
    if cache_write is not None:
        add_usage(totals, present, "cache_write", cache_write)

    raw_total = tokens.get("total")
    explicit_total = int(raw_total) if _is_number(raw_total) else None
    return finish_usage(totals, present, explicit_total)


def _evidence_from_parts(items: list[Any]) -> list[str]:
    """Extract body-free tool/text evidence from OpenCode content/part dicts."""
    parts: list[str] = []
    for part in items:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "tool":
            state = part.get("state") or {}
            payload = state.get("input") if isinstance(state, dict) else None
            parts.append(evidence_text(str(part.get("name") or ""), payload))
        elif kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(evidence_text("", None, text))
    return parts


class OpenCodeAdapter:
    name = NAME

    def __init__(self, root: Path | None = None):
        self._root = root

    def db_path(self) -> Path:
        if self._root is not None:
            return Path(self._root) / "opencode.db"
        override = os.environ.get("ATB_OPENCODE_HOME")
        if override:
            return Path(override) / "opencode.db"
        data_home = os.environ.get("XDG_DATA_HOME")
        if data_home:
            return Path(data_home) / "opencode" / "opencode.db"
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            return Path(local_appdata) / "opencode" / "opencode.db"
        return home() / ".local" / "share" / "opencode" / "opencode.db"

    def available(self) -> bool:
        return self.db_path().is_file()

    def sessions(self, since: datetime) -> Iterator[Session]:
        db_path = self.db_path()
        if not db_path.is_file():
            return
        since_ms = int(since.timestamp() * 1000)
        uri = f"file:{db_path.as_posix()}?mode=ro"
        try:
            # mode=ro: no journal, no write lock, WAL readers coexist with the
            # running app's writer.
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            raise AdapterError(f"cannot open {db_path.name}: {exc}") from exc
        try:
            connection.execute("PRAGMA query_only = 1")
            columns = _table_columns(connection, "session_v2")
            reasoning_expr = (
                "tokens_reasoning" if "tokens_reasoning" in columns else "NULL"
            )
            rows = connection.execute(
                f"""
                SELECT id, directory, title, model, time_created, time_updated,
                       time_busy, time_idle, time_archived,
                       tokens_input, tokens_output, {reasoning_expr},
                       tokens_cache_read, tokens_cache_write
                FROM session_v2
                WHERE time_updated >= ?
                ORDER BY time_updated DESC
                """,
                (since_ms,),
            ).fetchall()
        except sqlite3.Error as exc:
            # close before raising: on Windows an open handle keeps the file
            # locked, which would break test cleanup (and any external tool)
            connection.close()
            raise AdapterError(f"cannot read sessions: {exc}") from exc

        now = utcnow()
        sessions = [
            self._session_from_row(row, now) for row in rows
        ]
        sessions = [item for item in sessions if item is not None]
        try:
            self._attach_last_messages(connection, sessions)
        finally:
            connection.close()
        yield from sessions

    def _attach_last_messages(
        self, connection: sqlite3.Connection, sessions: list[Session]
    ) -> None:
        """Fill ``last_message`` for every session with grouped queries."""
        by_id = {session.id: session for session in sessions}
        remaining = set(by_id)
        has_parts = _table_exists(connection, "session_part")
        while remaining:
            chunk = sorted(remaining)[:100]
            placeholders = ",".join("?" * len(chunk))
            part_texts: dict[str, str] = {}
            if has_parts:
                try:
                    part_cursor = connection.execute(
                        """
                        SELECT message_id, data FROM session_part
                        WHERE session_id IN (%s) AND type = 'text'
                        ORDER BY ordinal DESC, time_created DESC
                        """ % placeholders,
                        chunk,
                    )
                    for message_id, raw_part in part_cursor:
                        mid = str(message_id)
                        if mid in part_texts:
                            continue
                        text = self._part_text(raw_part)
                        if text:
                            part_texts[mid] = text
                except sqlite3.Error:
                    part_texts = {}
            try:
                cursor = connection.execute(
                    """
                    SELECT id, session_id, type, data FROM session_message
                    WHERE session_id IN (%s)
                    ORDER BY time_created DESC
                    """ % placeholders,
                    chunk,
                )
                pending = set(chunk)
                for message_id, session_id, msg_type, raw in cursor:
                    sid = str(session_id)
                    if sid not in pending:
                        continue
                    if str(msg_type or "") in _NON_CONVERSATION_TYPES:
                        continue
                    session = by_id.get(sid)
                    if session is None or session.last_message:
                        pending.discard(sid)
                        continue
                    text = self._message_text(raw)
                    if not text and part_texts:
                        text = part_texts.get(str(message_id), "")
                    if text:
                        session.last_message = text
                        role = str(msg_type or "")
                        session.last_message_role = (
                            "assistant" if role == "assistant" else
                            "user" if role == "user" else "")
                        pending.discard(sid)
                        if not pending:
                            break
                remaining -= set(chunk)
            except sqlite3.Error as exc:
                raise AdapterError(f"cannot read messages: {exc}") from exc

    def _events_for(self, session_id: str) -> list[SessionEvent]:
        """Timestamped, body-free events for one session (read-only)."""
        db_path = self.db_path()
        uri = f"file:{db_path.as_posix()}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error:
            return []
        parts_by_message: dict[str, list[dict[str, Any]]] = {}
        try:
            connection.execute("PRAGMA query_only = 1")
            rows = connection.execute(
                """
                SELECT id, type, time_created, data FROM session_message
                WHERE session_id = ? ORDER BY time_created ASC
                """,
                (session_id,),
            ).fetchall()
            if _table_exists(connection, "session_part"):
                part_rows = connection.execute(
                    """
                    SELECT message_id, data FROM session_part
                    WHERE session_id = ?
                    ORDER BY ordinal ASC, time_created ASC
                    """,
                    (session_id,),
                ).fetchall()
                for message_id, raw_part in part_rows:
                    if not raw_part:
                        continue
                    try:
                        parsed = json.loads(raw_part)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(parsed, dict):
                        parts_by_message.setdefault(str(message_id), []).append(parsed)
        except sqlite3.Error:
            return []
        finally:
            connection.close()
        events: list[SessionEvent] = []
        for message_id, msg_type, created_ms, raw in rows:
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            time_block = data.get("time") or {}
            stamp = epoch_ms(
                time_block.get("created")
                if isinstance(time_block, dict) and time_block.get("created")
                else created_ms
            )
            kind = str(msg_type or "")
            parts: list[str] = []
            content = data.get("content")
            if isinstance(content, list) and content:
                parts.extend(_evidence_from_parts(content))
            elif str(message_id) in parts_by_message:
                parts.extend(_evidence_from_parts(parts_by_message[str(message_id)]))
            elif kind not in _NON_CONVERSATION_TYPES:
                text = data.get("text")
                if isinstance(text, str) and text:
                    parts.append(evidence_text("", None, text))
            usage = _usage_from_tokens(data.get("tokens"))
            if parts or usage is not None:
                events.append(
                    SessionEvent(stamp, " ".join(part for part in parts if part), usage)
                )
        return events

    def _part_text(self, raw) -> str:
        if not raw:
            return ""
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return ""
        if not isinstance(data, dict):
            return ""
        text = data.get("text")
        return summarize(text) if isinstance(text, str) else ""

    def _message_text(self, raw) -> str:
        if not raw:
            return ""
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return ""
        if not isinstance(data, dict):
            return ""
        text = text_from_content(data.get("content"))
        if not text and isinstance(data.get("text"), str):
            text = data["text"]
        return summarize(text)

    def _session_from_row(self, row, now: datetime) -> Session | None:
        (
            session_id,
            directory,
            _title,
            model_raw,
            time_created,
            time_updated,
            time_busy,
            time_idle,
            time_archived,
            tokens_input,
            tokens_output,
            tokens_reasoning,
            tokens_cache_read,
            tokens_cache_write,
        ) = row
        last_active = epoch_ms(time_updated)
        if last_active is None:
            return None
        started = epoch_ms(time_created)
        model = ""
        if model_raw:
            try:
                parsed = json.loads(model_raw)
                if isinstance(parsed, dict):
                    model = pretty_model(
                        str(parsed.get("id") or parsed.get("model") or "")
                    )
                elif isinstance(parsed, str):
                    model = pretty_model(parsed)
            except (json.JSONDecodeError, TypeError):
                model = pretty_model(str(model_raw))

        busy: bool | None = None
        if time_busy is not None and time_idle is not None:
            busy = int(time_busy) > int(time_idle)
        # the session row carries cumulative token counters; include reasoning
        # tokens in output so generation-side tokens match the per-message ledger
        totals, present = usage_bucket()
        add_usage(totals, present, "input", tokens_input)
        add_usage(totals, present, "output", tokens_output)
        add_usage(totals, present, "output", tokens_reasoning)
        add_usage(totals, present, "cache_read", tokens_cache_read)
        add_usage(totals, present, "cache_write", tokens_cache_write)
        usage = finish_usage(totals, present)

        session = Session(
            adapter=NAME,
            id=str(session_id),
            cwd=str(directory or ""),
            started_at=started,
            last_active_at=last_active,
            state=classify_state(busy=busy, last_active=last_active, now=now),
            model=model,
            last_message="",
            usage=usage,
            events_loader=(
                lambda sid=str(session_id): self._events_for(sid)
            ),
        )
        if time_archived is not None:
            session.extra["archived"] = True
        return session

