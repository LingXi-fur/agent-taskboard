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

import base64
import hashlib
import json
import math
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..cache import CacheRecord, ParseCache, encode_meta, is_disabled
from . import _paths
from .base import (
    AdapterError,
    Session,
    SessionEvent,
    adapter_home as home,
    add_usage,
    classify_state,
    epoch_ms,
    evidence_text,
    finish_usage,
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


def _sqlite_uri(path: Path) -> str:
    raw = os.fspath(path)
    if raw.startswith(("\\\\", "//")):
        # Keep the UNC server in the path. SQLite expects an empty authority.
        uri = "file://" + quote(raw.replace("\\", "/"))
    elif raw[1:3] in (":\\", ":/"):
        uri = "file:///" + raw[:2] + quote(raw[2:].replace("\\", "/"))
    else:
        uri = Path(path).absolute().as_uri()
    return uri + "?mode=ro"


@contextmanager
def _reader(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(_sqlite_uri(path), uri=True, timeout=5.0)
    try:
        connection.execute("PRAGMA query_only = 1")
        connection.execute("BEGIN")  # One read snapshot across summaries and parts.
        yield connection
    finally:
        connection.close()


def _generation(path: Path) -> list | None:
    """File identity and change indicators, including uncheckpointed commits."""
    try:
        st = path.stat()
        try:
            wal = path.with_name(path.name + "-wal").stat()
        except FileNotFoundError:
            wal = None
    except OSError:
        return None
    if not st.st_ino or (wal and wal.st_size and not wal.st_ino):
        # Replacement can preserve every timestamp and size. Bypass reuse.
        return None
    return [
        [st.st_dev, st.st_ino], st.st_size, st.st_mtime_ns, st.st_ctime_ns,
        # A first reader can create a zero-byte WAL without a commit.
        [wal.st_ino, wal.st_size, wal.st_mtime_ns, wal.st_ctime_ns]
        if wal and wal.st_size else None,
    ]


def _utf8_text(value: str) -> str:
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _stamp_value(value: Any) -> Any:
    """Encode exceptional SQLite scalars without conflating them with text."""
    if isinstance(value, (bytes, bytearray)):
        return ["bytes", base64.b64encode(value).decode("ascii")]
    if isinstance(value, float) and not math.isfinite(value):
        return ["float", str(value)]
    if isinstance(value, str) and not value.isascii():
        escaped = _utf8_text(value)
        if escaped != value:
            return ["surrogate", ascii(value)]
    return value


def _session_stamps(
    connection: sqlite3.Connection, rows: list[tuple], identity: list, columns: set[str],
) -> dict[str, list]:
    # Exclude title (unused). Include the raw model and all session counters.
    stamps = {
        str(row[0]): [identity, _stamp_value(row[1]), *map(_stamp_value, row[3:])]
        for row in rows
    }
    ids = list(stamps)
    ordinal = "MAX(ordinal)" if "ordinal" in columns else "NULL"
    for table, maxima in (
        ("session_message", "MAX(time_created), MAX(id)"),
        ("session_part", f"MAX(message_id), {ordinal}"),
    ):
        if table == "session_part" and not {"session_id", "message_id"} <= columns:
            continue
        # Both GROUP BYs use covering indexes. time_updated and data would
        # require visiting every table row, including large overflow pages.
        for start in range(0, len(ids), 900):
            chunk = ids[start:start + 900]
            query = f"""SELECT session_id, COUNT(*), {maxima} FROM {table}
                        WHERE session_id IN ({','.join('?' * len(chunk))})
                        GROUP BY session_id"""
            for sid, count, latest, last in connection.execute(query, chunk):
                stamps[str(sid)].append([table, count, _stamp_value(latest), _stamp_value(last)])
    return stamps


def _part_rows(
    connection: sqlite3.Connection, columns: set[str], where: str, args,
    *, descending: bool = False,
) -> sqlite3.Cursor:
    ordinal = "ordinal" if "ordinal" in columns else "NULL"
    created = "time_created" if "time_created" in columns else "NULL"
    direction = "DESC" if descending else "ASC"
    order = f"message_id {direction}"
    if "ordinal" in columns:
        order += f", ordinal {direction}"
    return connection.execute(
        f"""SELECT message_id, {ordinal}, {created}, data FROM session_part
            WHERE {where} ORDER BY {order}""", args,
    )


def _sqlite_sort_key(value: Any) -> tuple:
    """SQLite's storage class order, including loosely typed legacy columns."""
    if value is None:
        return (0, 0)
    if isinstance(value, (int, float)):
        return (0, 1) if isinstance(value, float) and math.isnan(value) else (1, value)
    if isinstance(value, str):
        return (2, value)
    if isinstance(value, (bytes, bytearray)):
        return (3, bytes(value))
    return (4, str(value))


def _part_order(row: tuple) -> tuple:
    _, ordinal, created, _ = row
    return _sqlite_sort_key(ordinal), _sqlite_sort_key(created)


def _event_rows(connection: sqlite3.Connection, sid: str):
    messages = connection.execute(
        """SELECT id, type, time_created, data FROM session_message
           WHERE session_id = ? ORDER BY time_created ASC, id ASC""", (sid,),
    )
    columns = _table_columns(connection, "session_part")
    parts = ()
    if {"session_id", "message_id", "data"} <= columns:
        parts = _part_rows(connection, columns, "session_id = ?", (sid,))
    return messages, parts


def _hashed_rows(rows, digest):
    """Fingerprint the same input used to build events, without a second query."""
    if digest is None:
        yield from rows
        return
    digest.update(b"table")
    for row in rows:
        raw = row[-1]
        if isinstance(raw, str):
            tag, payload = b"S", raw.encode("utf-8", errors="surrogatepass")
        elif isinstance(raw, (bytes, bytearray)):
            tag, payload = b"B", bytes(raw)
        else:
            tag, payload = b"O", repr(raw).encode("utf-8", errors="surrogatepass")
        digest.update(repr((*row[:-1], tag, len(payload))).encode("utf-8", errors="surrogatepass"))
        digest.update(payload)
        yield row


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, (bool, bytes, bytearray)):
        return None
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return None


def _json_dict(raw) -> dict | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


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
        return _paths.opencode_db_path(self._root, get_home=home)

    def available(self) -> bool:
        return _paths.opencode_available(self.db_path())

    def sessions(
        self, since: datetime, *, cache: ParseCache | None = None
    ) -> Iterator[Session]:
        real_path = Path(os.path.realpath(self.db_path()))
        if not real_path.is_file():
            return
        since_ms = int(since.timestamp() * 1000)
        if cache is not None and is_disabled():
            cache = None
        before = _generation(real_path) if cache is not None else None
        try:
            with _reader(real_path) as connection:
                columns = _table_columns(connection, "session_v2")
                reasoning = "tokens_reasoning" if "tokens_reasoning" in columns else "NULL"
                rows = connection.execute(
                    f"""
                    SELECT id, directory, title, model, time_created, time_updated,
                           time_busy, time_idle, time_archived,
                           tokens_input, tokens_output, {reasoning},
                           tokens_cache_read, tokens_cache_write
                    FROM session_v2
                    WHERE time_updated >= ?
                    ORDER BY time_updated DESC
                    """,
                    (since_ms,),
                ).fetchall()
                now = utcnow()
                sessions = [
                    session for row in rows
                    if (session := self._session_from_row(row, now, real_path)) is not None
                ]
                if cache is None:
                    self._attach_last_messages(connection, sessions)
                else:
                    # Don't label an older read snapshot with a newer file identity.
                    generation = _generation(real_path)
                    if generation is None or generation != before:
                        self._attach_last_messages(connection, sessions)
                        for session in sessions:
                            cache.mark_seen(NAME, real_path, member=session.id)
                    else:
                        self._cached_sessions(connection, real_path, rows, sessions, cache, generation)
                    if since_ms > 0:
                        # Windowed exports finish (and prune) the shared cache.
                        for (sid,) in connection.execute(
                            "SELECT id FROM session_v2 WHERE time_updated < ?", (since_ms,)
                        ):
                            cache.mark_seen(NAME, real_path, member=str(sid))
        except sqlite3.Error as exc:
            raise AdapterError(f"cannot read sessions: {exc}") from exc
        if cache is not None and since_ms <= 0:
            cache.mark_adapter_complete(NAME)
        yield from sessions

    def _cached_sessions(
        self, connection: sqlite3.Connection, real_path: Path, rows: list[tuple],
        sessions: list[Session], cache: ParseCache, generation: list,
    ) -> None:
        columns = _table_columns(connection, "session_part")
        stamps = _session_stamps(connection, rows, generation[0], columns)
        misses = []
        changed = []
        records = {}
        for session in sessions:
            sid = session.id
            record = cache.get(NAME, real_path, None, member=sid, stamp=stamps[sid])
            if record is None or record.meta["id"] != sid:
                misses.append(session)
                continue
            extra = record.meta["extra"]
            role = extra.get("last_message_role")
            if role not in ("", "assistant", "user"):
                misses.append(session)
                continue
            # An edit in place can leave every covering-index value unchanged.
            # Only recheck the bounded message tail when the DB or WAL changed.
            if extra.get("generation") != generation:
                current = self._last_message(connection, sid, columns)
                if current != (record.meta["last_message"], role):
                    session.last_message, session.last_message_role = current
                    changed.append(session)
                    continue
                extra["generation"] = generation
                record.dirty = True
            session.last_message = record.meta["last_message"]
            session.last_message_role = role
            records[sid] = record

        if misses:
            self._attach_last_messages(connection, misses)
        for session in misses + changed:
            sid = session.id
            meta = encode_meta(
                session_id=sid, last_message=session.last_message,
                extra={"last_message_role": session.last_message_role, "generation": generation},
            )
            records[sid] = cache.put(NAME, real_path, None, meta, member=sid, stamp=stamps[sid])

        for session in sessions:
            session.events_loader = partial(self._cached_events, real_path, cache, records[session.id])

    def _attach_last_messages(
        self, connection: sqlite3.Connection, sessions: list[Session]
    ) -> None:
        columns = _table_columns(connection, "session_part")
        for session in sessions:
            if not session.last_message:
                session.last_message, session.last_message_role = self._last_message(
                    connection, session.id, columns
                )

    def _last_message(
        self, connection: sqlite3.Connection, sid: str, columns: set[str],
    ) -> tuple[str, str]:
        cursor = connection.execute(
            """SELECT id, type, data FROM session_message
               WHERE session_id = ? ORDER BY time_created DESC, id DESC""",
            (sid,),
        )
        try:
            while page := cursor.fetchmany(8):
                candidates = []
                inline = None
                for mid, kind, raw in page:
                    if kind in _NON_CONVERSATION_TYPES:
                        continue
                    role = kind if kind in ("assistant", "user") else ""
                    text = self._message_text(raw)
                    if text:
                        inline = (text, role)
                        break
                    candidates.append((mid, role))

                if candidates and {"message_id", "data"} <= columns:
                    texts = self._candidate_texts(connection, sid, columns, candidates)
                    for mid, role in candidates:
                        if mid in texts:
                            return texts[mid], role
                if inline:
                    return inline
            return "", ""
        finally:
            cursor.close()

    def _candidate_texts(
        self, connection: sqlite3.Connection, sid: str, columns: set[str],
        candidates: list[tuple[str, str]],
    ) -> dict[str, str]:
        ids = [mid for mid, _ in candidates]
        where = f"message_id IN ({','.join('?' * len(ids))})"
        if "type" in columns:
            where += " AND type = 'text'"
        if "session_id" in columns:
            where += " AND session_id = ?"
            ids.append(sid)
        # Walk the PK backwards. Mixing ASC and DESC forces a temporary
        # sort for multi-ID lookups. Message priority comes from the page.
        rows = _part_rows(connection, columns, where, ids, descending=True)
        texts = {}
        best = {}
        for row in rows:
            mid, _, _, raw = row
            key = _part_order(row)
            if mid in best and key <= best[mid]:
                continue
            text = self._part_text(raw, require_type="type" not in columns)
            if text:
                best[mid] = key
                texts[mid] = text
        return texts

    def _cached_events(
        self, real_path: Path, cache: ParseCache, record: CacheRecord,
    ) -> list[SessionEvent]:
        # collect_sessions can flush metadata before a caller requests events.
        flushed = not record.dirty
        events = self._load_events(real_path, cache, record)
        if flushed and record.dirty:
            cache.flush(only=record)
        return events

    def _load_events(
        self, real_path: Path, cache: ParseCache, record: CacheRecord,
    ) -> list[SessionEvent]:
        sid = record.meta["id"]
        extra = record.meta["extra"]
        generation = extra["generation"]
        if record.has_events:
            valid = extra.get("event_generation") == generation
            if not valid:
                # Validate same-count edits lazily, without parsing historical JSON.
                try:
                    with _reader(real_path) as connection:
                        digest = hashlib.sha256()
                        for rows in _event_rows(connection, sid):
                            for _ in _hashed_rows(rows, digest):
                                pass
                    valid = digest.hexdigest() == extra.get("event_digest")
                except sqlite3.Error:
                    return []
                if valid:
                    extra["event_generation"] = generation
                    record.dirty = True
            if valid:
                events = cache.decode_events(record)
                if events is not None:
                    return events
        return self._events_for(sid, real_path=real_path, cache=cache, record=record)

    def _events_for(
        self, session_id: str, *, real_path: Path | None = None, cache: ParseCache | None = None,
        record: CacheRecord | None = None,
    ) -> list[SessionEvent]:
        """Timestamped, body-free events for one session (read-only)."""
        if real_path is None:
            real_path = Path(os.path.realpath(self.db_path()))
        digest = hashlib.sha256() if record is not None else None
        parts_by_message: dict[str, list[str]] = {}
        try:
            with _reader(real_path) as connection:
                messages, parts = _event_rows(connection, session_id)
                rows = list(_hashed_rows(messages, digest))
                for mid, group in groupby(_hashed_rows(parts, digest), itemgetter(0)):
                    items = []
                    for _, _, _, raw in sorted(group, key=_part_order):
                        parsed = _json_dict(raw)
                        if parsed is not None:
                            items.append(parsed)
                    if items:
                        parts_by_message[str(mid)] = _evidence_from_parts(items)
        except sqlite3.Error:
            return []
        events: list[SessionEvent] = []
        for message_id, msg_type, created_ms, raw in rows:
            data = _json_dict(raw)
            if data is None:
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
                parts.extend(parts_by_message[str(message_id)])
            elif kind not in _NON_CONVERSATION_TYPES:
                text = data.get("text")
                if isinstance(text, str) and text:
                    parts.append(evidence_text("", None, text))
            usage = _usage_from_tokens(data.get("tokens"))
            if parts or usage is not None:
                events.append(
                    SessionEvent(stamp, _utf8_text(" ".join(filter(None, parts))), usage)
                )
        if cache is not None and record is not None and digest is not None:
            extra = record.meta["extra"]
            if _generation(real_path) == extra["generation"]:
                extra["event_digest"] = digest.hexdigest()
                extra["event_generation"] = extra["generation"]
                cache.set_events(record, events)
        return events

    def _part_text(self, raw, *, require_type: bool = False) -> str:
        data = _json_dict(raw)
        if data is None:
            return ""
        kind = data.get("type")
        if (require_type or isinstance(kind, str)) and kind != "text":
            return ""
        text = data.get("text")
        return summarize(_utf8_text(text)) if isinstance(text, str) else ""

    def _message_text(self, raw) -> str:
        data = _json_dict(raw)
        if data is None:
            return ""
        content = data.get("content")
        if isinstance(content, list):
            content = [
                item for item in content
                if not (
                    isinstance(item, dict)
                    and isinstance(item.get("type"), str)
                    and item.get("type") not in ("text", "output_text", "input_text")
                )
            ]
        text = text_from_content(content)
        if not text and isinstance(data.get("text"), str):
            text = data["text"]
        return summarize(_utf8_text(text))

    def _session_from_row(self, row, now: datetime, real_path: Path) -> Session | None:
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
            except (ValueError, TypeError, RecursionError):
                model = pretty_model(str(model_raw))

        busy: bool | None = None
        busy_ms = _safe_int(time_busy)
        idle_ms = _safe_int(time_idle)
        if busy_ms is not None and idle_ms is not None:
            busy = busy_ms > idle_ms
        # the session row carries cumulative token counters; include reasoning
        # tokens in output so generation-side tokens match the per-message ledger
        totals, present = usage_bucket()
        add_usage(totals, present, "input", _safe_int(tokens_input))
        add_usage(totals, present, "output", _safe_int(tokens_output))
        add_usage(totals, present, "output", _safe_int(tokens_reasoning))
        add_usage(totals, present, "cache_read", _safe_int(tokens_cache_read))
        add_usage(totals, present, "cache_write", _safe_int(tokens_cache_write))
        usage = finish_usage(totals, present)

        session = Session(
            adapter=NAME,
            id=str(session_id),
            cwd=str(directory or ""),
            started_at=started,
            last_active_at=last_active,
            state=classify_state(busy=busy, last_active=last_active, now=now),
            model=_utf8_text(model),
            last_message="",
            usage=usage,
            events_loader=partial(self._events_for, str(session_id), real_path=real_path),
        )
        if time_archived is not None:
            session.extra["archived"] = True
        return session

