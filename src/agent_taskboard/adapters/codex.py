"""Codex sessions (read-only): ``~/.codex/sessions/**``.

The desktop app and the CLI share the same store, laid out as
``sessions/YYYY/MM/DD/rollout-<timestamp>-<uuid>.jsonl[.zst]``. Each file is
a JSONL rollout: line 1 is ``session_meta`` (session id, start time, cwd,
originator), ``turn_context`` lines carry the model and the current cwd,
``event_msg/token_count`` lines the cumulative token usage, and
``response_item`` lines the messages. Files are zstd-compressed in newer
versions, so the reader shells out to the ``zstd`` binary and keeps only a
small head/tail window in memory. Token usage comes from the cumulative
``total_token_usage`` (``event_msg/token_count``) or ``thread_token_usage``
(``token_usage_record``); when only per-turn ``usage`` is recorded the turns
are summed with a ``response_id``/``turn_id`` de-duplication. Override the
root with ``ATB_CODEX_HOME``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import _paths
from ._files import session_files
from .base import (
    TAIL_BYTES,
    USAGE_SCAN_LIMIT,
    AdapterError,
    Session,
    SessionEvent,
    TranscriptRead,
    token_value,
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
    scan_zstd,
    summarize,
    utcnow,
)

if TYPE_CHECKING:
    from ..cache import ParseCache

NAME = "codex"

_TOKEN_COUNT_SIG_KEYS = (
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


class CodexAdapter:
    name = NAME

    def __init__(self, root: Path | None = None):
        self._root = root

    def _base_root(self) -> Path:
        if self._root is None:
            self._root = _paths.codex_root(get_home=home)
        return self._root

    def store(self) -> Path:
        return _paths.codex_store(self._base_root())

    def _stores(self) -> list[Path]:
        return _paths.codex_stores(self._base_root())

    def available(self) -> bool:
        return _paths.codex_available(self._stores())

    def sessions(
        self, since: datetime, *, cache: ParseCache | None = None
    ) -> Iterator[Session]:
        def incomplete() -> None:
            if cache is not None:
                cache.mark_adapter_incomplete(NAME)

        now = utcnow()
        seen: set[tuple[int, int] | str] = set()
        found_store = False
        for store in self._stores():
            try:
                store.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue  # The archive is optional.
            except OSError:
                incomplete()
                continue
            found_store = True
            for path in session_files(store, "rollout-*.jsonl*", on_error=incomplete):
                try:
                    st = path.stat()
                    # FAT and some Windows stores report zero for every file.
                    key = (
                        (st.st_dev, st.st_ino) if st.st_ino
                        else os.path.normcase(os.path.realpath(path))
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                except OSError:
                    incomplete()
                    continue
                if cache is not None:
                    cache.mark_seen(NAME, path)
                try:
                    session = self._session_from_file(path, since, now, cache=cache)
                except AdapterError:
                    incomplete()
                    raise
                except OSError:
                    incomplete()
                    continue
                if session is not None:
                    yield session
        if not found_store:
            incomplete()

    def _session_meta(self, head: str) -> dict:
        """Parse the ``session_meta`` line out of the head window.

        That line often exceeds any sane head window because it embeds the
        (huge) base instructions, so when full JSON parsing fails the few
        scalar string fields we need are pulled straight out of the
        truncated text with anchored patterns.
        """
        for obj in json_lines(head):
            if obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
                return obj["payload"]
        meta: dict = {}
        for key in ("session_id", "timestamp", "cwd", "originator", "model"):
            match = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % key, head)
            if match is not None:
                raw_val = match.group(1)
                try:
                    meta[key] = json.loads(f'"{raw_val}"')
                except json.JSONDecodeError:
                    meta[key] = raw_val
        return meta

    @staticmethod
    def _native_total(raw: dict) -> int | None:
        """Total for one Codex usage dict, counted the way Codex counts it.

        Codex's ``input_tokens`` already includes ``cached_input_tokens``, so
        the generic component sum in :func:`finish_usage` would count cache
        reads twice. Prefer the native ``total_tokens``; without it use
        ``input_tokens + output_tokens`` (the same rule tokens applies).
        Returns ``None`` when neither input nor output was recorded.
        """
        native = token_value(raw.get("total_tokens"))
        if native is not None and native >= 0:
            return native
        inp = token_value(raw.get("input_tokens"))
        out = token_value(raw.get("output_tokens"))
        if inp is None and out is None:
            return None
        return int(inp or 0) + int(out or 0)

    @classmethod
    def _usage_from(cls, total: dict) -> dict[str, int] | None:
        """Map codex token fields to the shared usage keys (only present ones).

        ``input`` keeps the native ``input_tokens`` (cache reads included);
        see :meth:`_native_total` for why ``total`` is not the component sum.
        """
        if not isinstance(total, dict):
            return None
        totals, present = usage_bucket()
        add_usage(totals, present, "input", total.get("input_tokens"))
        add_usage(totals, present, "output", total.get("output_tokens"))
        add_usage(totals, present, "cache_read", total.get("cached_input_tokens"))
        add_usage(
            totals, present, "cache_write", total.get("cache_write_input_tokens")
        )
        return finish_usage(totals, present, cls._native_total(total))

    def _consume_event_line(
        self,
        raw: str | bytes,
        tagged_events: list[tuple[str, SessionEvent]],
        seen_turns: set[str],
        seen_token_counts: set[tuple],
    ) -> None:
        if isinstance(raw, bytes):
            if (
                b'"function_call"' not in raw
                and b'"custom_tool_call"' not in raw
                and b'"token_usage_record"' not in raw
                and b'"token_count"' not in raw
            ):
                return
            raw = raw.decode("utf-8", errors="replace")
        elif (
            '"function_call"' not in raw
            and '"custom_tool_call"' not in raw
            and '"token_usage_record"' not in raw
            and '"token_count"' not in raw
        ):
            return
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        stamp = parse_iso(obj.get("timestamp"))
        kind = obj.get("type")
        payload = obj.get("payload") or {}
        if not isinstance(payload, dict):
            return
        if kind == "response_item":
            ptype = payload.get("type")
            if ptype in ("function_call", "custom_tool_call") or payload.get("name"):
                arguments = payload.get("arguments")
                parsed = None
                if isinstance(arguments, str):
                    try:
                        parsed = json.loads(arguments)
                    except (ValueError, RecursionError):
                        parsed = None
                elif isinstance(arguments, dict):
                    parsed = arguments
                tagged_events.append((
                    "tool",
                    SessionEvent(
                        stamp,
                        evidence_text(
                            str(payload.get("name") or ptype or ""), parsed
                        ),
                    ),
                ))
        elif kind == "token_usage_record":
            per_turn = payload.get("usage")
            record_id = str(
                payload.get("response_id") or payload.get("turn_id") or ""
            )
            if isinstance(per_turn, dict) and (
                record_id == "" or record_id not in seen_turns
            ):
                usage = self._usage_from(per_turn)
                if usage is None:
                    return
                if record_id:
                    seen_turns.add(record_id)
                tagged_events.append(("tur", SessionEvent(stamp, "", usage)))
        elif kind == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict):
                return
            last_usage = info.get("last_token_usage")
            if not isinstance(last_usage, dict) or not last_usage:
                return
            usage = self._usage_from(last_usage)
            if usage is None:
                return
            cumulative = info.get("total_token_usage")
            if isinstance(cumulative, dict) and cumulative:
                sig = tuple(cumulative.get(k, 0) for k in _TOKEN_COUNT_SIG_KEYS)
                if all(token_value(value) is not None for value in sig):
                    if sig in seen_token_counts:
                        return
                    seen_token_counts.add(sig)
            tagged_events.append(("tc", SessionEvent(stamp, "", usage)))

    @staticmethod
    def _finalize_events(
        tagged_events: list[tuple[str, SessionEvent]]
    ) -> list[SessionEvent]:
        """Prefer modern ``token_usage_record`` over legacy ``token_count``."""
        has_tur = any(tag == "tur" for tag, _ in tagged_events)
        if not has_tur:
            return [event for _, event in tagged_events]
        return [event for tag, event in tagged_events if tag != "tc"]

    def _events_for_file(
        self, path: Path, *, strict: bool = False, source: TranscriptRead | None = None,
    ) -> list[SessionEvent]:
        """Function-call evidence and per-turn usage from a rollout."""
        tagged_events: list[tuple[str, SessionEvent]] = []
        seen_turns: set[str] = set()
        seen_token_counts: set[tuple] = set()
        for raw in iter_raw_lines_bounded(path, strict=strict, source=source):
            self._consume_event_line(
                raw, tagged_events, seen_turns, seen_token_counts
            )
        return self._finalize_events(tagged_events)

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

        source = cache.pin_transcript(NAME, path, st) if cache is not None else None
        record = (
            cache.get(NAME, source.canonical, st, stamp=source.cache_stamp)
            if source is not None else None
        )
        eager_events: list[SessionEvent] | None = None
        if record is not None:
            meta = record.meta
            usage = dict(record.usage) if record.usage is not None else None
        else:
            if path.suffix == ".zst":
                zst_events: list[tuple[str, SessionEvent]] = []
                zst_seen_turns: set[str] = set()
                zst_seen_token_counts: set[tuple] = set()

                def _on_raw_line(raw_bytes: bytes) -> None:
                    self._consume_event_line(
                        raw_bytes,
                        zst_events,
                        zst_seen_turns,
                        zst_seen_token_counts,
                    )

                head, tail = scan_zstd(
                    path,
                    head_limit=256 * 1024,
                    tail_limit=TAIL_BYTES,
                    line_limit=USAGE_SCAN_LIMIT,
                    on_raw_line=_on_raw_line, source=source,
                )
                if not tail:
                    return None
                eager_events = self._finalize_events(zst_events)
            else:
                head = read_head(path, limit=256 * 1024, source=source)
                tail = read_tail(path, source=source)

            session_id = ""
            started: datetime | None = None
            cwd = ""
            originator = ""
            meta_model = ""
            parsed_meta = self._session_meta(head)
            if parsed_meta:
                session_id = str(parsed_meta.get("session_id") or path.stem)
                started = parse_iso(parsed_meta.get("timestamp"))
                cwd = str(parsed_meta.get("cwd") or "")
                originator = str(parsed_meta.get("originator") or "")
                meta_model = str(parsed_meta.get("model") or "")

            model = ""
            usage = None
            turn_totals, turn_present = usage_bucket()
            turn_total: int | None = None
            seen_turns: set[str] = set()
            last_active: datetime | None = None
            last_text = ""
            last_role = ""

            for obj in json_lines(tail):
                stamp = parse_iso(obj.get("timestamp"))
                if stamp is not None:
                    last_active = stamp
                kind = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                if kind == "turn_context":
                    if isinstance(payload.get("cwd"), str) and payload["cwd"]:
                        cwd = payload["cwd"]
                    if payload.get("model"):
                        model = pretty_model(str(payload["model"]))
                elif kind == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue
                    total = info.get("total_token_usage")
                    if isinstance(total, dict):
                        usage = self._usage_from(total) or usage
                elif kind == "token_usage_record":
                    cumulative = payload.get("thread_token_usage")
                    if isinstance(cumulative, dict):
                        # cumulative for the thread: last one wins
                        usage = self._usage_from(cumulative) or usage
                    else:
                        per_turn = payload.get("usage")
                        if self._usage_from(per_turn) is not None:
                            record_id = str(
                                payload.get("response_id")
                                or payload.get("turn_id")
                                or ""
                            )
                            if record_id == "" or record_id not in seen_turns:
                                seen_turns.add(record_id)
                                add_usage(turn_totals, turn_present, "input",
                                          per_turn.get("input_tokens"))
                                add_usage(turn_totals, turn_present, "output",
                                          per_turn.get("output_tokens"))
                                add_usage(turn_totals, turn_present, "cache_read",
                                          per_turn.get("cached_input_tokens"))
                                add_usage(turn_totals, turn_present, "cache_write",
                                          per_turn.get("cache_write_input_tokens"))
                                native = self._native_total(per_turn)
                                if native is not None:
                                    turn_total = (turn_total or 0) + native
                elif kind == "response_item":
                    role = payload.get("role")
                    if role in ("user", "assistant"):
                        last_role = role
                        content = payload.get("content")
                        text = summarize(
                            "\n".join(
                                part.get("text", "")
                                for part in content
                                if isinstance(part, dict) and isinstance(part.get("text"), str)
                            )
                            if isinstance(content, list)
                            else str(content or "")
                        )
                        if text:
                            last_text = text

            if usage is None:
                usage = finish_usage(turn_totals, turn_present, turn_total)
            meta = {
                "id": session_id,
                "cwd": cwd,
                "branch": "",
                "started_at": started,
                "last_active_at": last_active,
                "pending_user_turn": last_role == "user",
                "model": model or pretty_model(meta_model),
                "last_message": last_text,
                "last_message_role": last_role,
                "extra": {"originator": originator} if originator else {},
            }
            if source is not None and source.matches([path]):
                record = cache.put(
                    NAME, source.canonical, st, meta, stamp=source.cache_stamp,
                    has_usage=True,
                    usage=usage,
                    has_events=eager_events is not None,
                    events=eager_events,
                )

        last_active = meta["last_active_at"]
        if last_active is None or last_active < since:
            return None

        if eager_events is not None:
            events = eager_events
            events_loader = None
        elif cache is not None and record is not None:
            events = []

            def _load_events(
                path=path, record=record, cache=cache
            ) -> list[SessionEvent]:
                stable = source.matches([path])
                if stable:
                    decoded = cache.decode_events(record)
                    if decoded is not None:
                        return decoded
                parsed = self._events_for_file(path, strict=True, source=source)
                if stable and source.matches([path]):
                    cache.set_events(record, parsed)
                return parsed

            events_loader = _load_events
        else:
            events = []
            events_loader = lambda path=path: self._events_for_file(path, strict=True)

        return Session(
            adapter=NAME,
            id=meta["id"],
            cwd=meta["cwd"],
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
            events=events,
            events_loader=events_loader,
            extra=dict(meta.get("extra") or {}),
        )
