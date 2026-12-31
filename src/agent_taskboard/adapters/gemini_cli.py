"""Gemini CLI sessions (read-only): ``~/.gemini/tmp/**``.

Each scratch directory under ``~/.gemini/tmp`` holds a ``.project_root`` file
(the working directory) and ``chats/session-*.json`` files. A chat file is a
single JSON object: ``sessionId``, ``startTime``, ``lastUpdated`` and
``messages``; assistant messages carry ``model`` and a ``tokens`` object.
The files are plain JSON (a few MB at most), so they are parsed whole with a
32 MiB guard — they cannot be tail-parsed safely. Token usage sums the
``tokens`` object of every assistant message (``input``/``output``/
``cached``); Gemini records no cache-write counter, so that key is absent.
Override the root with ``ATB_GEMINI_HOME``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING

from ..paths import basename_any, is_abs_any
from . import _paths
from ._files import _is_junction
from .base import (
    AdapterError,
    Session,
    SessionEvent,
    TranscriptRead,
    open_transcript,
    token_value,
    adapter_home as home,
    add_usage,
    classify_state,
    evidence_text,
    finish_usage,
    parse_iso,
    pretty_model,
    usage_bucket,
    summarize,
    utcnow,
)

if TYPE_CHECKING:
    from ..cache import ParseCache

NAME = "gemini-cli"

#: Whole-parse guard: a chat file above this size is skipped, not loaded.
MAX_CHAT_BYTES = 32 * 1024 * 1024

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _load_projects_map(gemini_root: Path) -> dict[str, str | None]:
    """Read ``<gemini_root>/projects.json`` -> ``{abs_project_path: name}``."""
    path = gemini_root / "projects.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    entries = raw.get("projects") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    projects: dict[str, str | None] = {}
    for project, name in entries.items():
        if isinstance(project, str) and is_abs_any(project):
            projects[project] = name if isinstance(name, str) else None
    return projects


def _cwd_from_projects(folder: str, projects: dict[str, str | None]) -> str:
    """Resolve a ``~/.gemini/tmp/<folder>`` name via ``projects.json``."""
    if not folder or not projects:
        return ""
    if _SHA256_RE.fullmatch(folder):
        for project in projects:
            if hashlib.sha256(project.encode("utf-8")).hexdigest() == folder:
                return project
        return ""
    for project, name in projects.items():
        if folder == name or folder == basename_any(project):
            return project
    return ""


def _chat_files(store: Path, cache: ParseCache | None = None) -> list[Path]:
    """Only tmp/chats and tmp/<scratch>/chats can contain sessions."""
    def incomplete() -> None:
        if cache is not None:
            cache.mark_adapter_incomplete(NAME)

    folders = [store / "chats"]
    try:
        with os.scandir(store) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False) and not _is_junction(entry):
                        folders.append(Path(entry.path) / "chats")
                except OSError:
                    incomplete()
                    continue
    except (FileNotFoundError, NotADirectoryError):
        incomplete()
        return []
    except OSError as exc:
        incomplete()
        raise AdapterError(f"cannot scan {store}: {exc}") from exc

    paths = []
    for folder in folders:
        try:
            # Only the literal terminal component may be a directory symlink.
            if os.name == "nt" and not folder.is_symlink() and _is_junction(folder):
                continue
            stream = os.scandir(folder)
        except (FileNotFoundError, NotADirectoryError):
            continue  # Not every scratch directory has a chats folder.
        except OSError:
            incomplete()
            continue
        try:
            with stream as entries:
                for entry in entries:
                    try:
                        if fnmatch(entry.name, "session-*.json") and entry.is_file():
                            paths.append(Path(entry.path))
                    except OSError:
                        incomplete()
                        continue
        except OSError:
            incomplete()
    return sorted(paths)


class GeminiCliAdapter:
    name = NAME

    def __init__(self, root: Path | None = None):
        self._root = root

    def store(self) -> Path:
        if self._root is None:
            self._root = _paths.gemini_cli_root(get_home=home)
        return _paths.gemini_cli_store(self._root)

    def available(self) -> bool:
        return _paths.gemini_cli_available(self.store())

    def sessions(
        self, since: datetime, *, cache: ParseCache | None = None
    ) -> Iterator[Session]:
        store = self.store()
        paths = _chat_files(store, cache)
        if not paths:
            return
        now = utcnow()
        project_roots: dict[Path, str] = {}
        projects_map = _load_projects_map(store.parent)
        for path in paths:
            if cache is not None:
                cache.mark_seen(NAME, path)
            try:
                session = self._session_from_file(
                    path,
                    since,
                    now,
                    cache=cache,
                    project_roots=project_roots,
                    projects_map=projects_map,
                )
            except OSError as exc:
                if cache is not None:
                    cache.mark_adapter_incomplete(NAME)
                raise AdapterError(f"cannot read {path.name}: {exc}") from exc
            if session is not None:
                yield session

    def _project_root(
        self,
        scratch: Path,
        project_roots: dict[Path, str] | None = None,
        projects_map: dict[str, str | None] | None = None,
    ) -> str:
        if project_roots is not None and scratch in project_roots:
            return project_roots[scratch]
        marker = scratch / ".project_root"
        try:
            root = marker.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            root = ""
        if not root:
            mapping = (
                projects_map
                if projects_map is not None
                else _load_projects_map(self.store().parent)
            )
            root = _cwd_from_projects(scratch.name, mapping)
        if project_roots is not None:
            project_roots[scratch] = root
        return root

    def _read_chat(self, path: Path, source: TranscriptRead | None) -> dict:
        with open_transcript(path, source) as handle:
            raw = handle.read(MAX_CHAT_BYTES + 1)
            if source is not None:
                source.check_handle(path, handle, consumed=len(raw))
        if len(raw) > MAX_CHAT_BYTES:
            raise OSError("chat exceeds size limit")
        return json.loads(raw.decode("utf-8", errors="replace"))

    def _events_from_messages(self, messages: list) -> list[SessionEvent]:
        """Tool-call evidence and per-message tokens from the chat JSON."""
        events: list[SessionEvent] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            stamp = parse_iso(message.get("timestamp"))
            parts: list[str] = []
            calls = message.get("toolCalls")
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict):
                    continue
                args = call.get("args") or call.get("params") or call.get("input")
                parts.append(evidence_text(
                    str(call.get("name") or ""),
                    args if isinstance(args, dict) else None,
                ))
            text = message.get("content")
            if isinstance(text, str) and text:
                parts.append(evidence_text("", None, text))
            usage = None
            tokens = message.get("tokens")
            if isinstance(tokens, dict):
                totals, present = usage_bucket()
                add_usage(totals, present, "input", tokens.get("input"))
                add_usage(totals, present, "output", tokens.get("output"))
                add_usage(totals, present, "cache_read", tokens.get("cached"))
                total = tokens.get("total")
                usage = finish_usage(
                    totals, present,
                    token_value(total),
                )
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
        project_roots: dict[Path, str] | None = None,
        projects_map: dict[str, str | None] | None = None,
    ) -> Session | None:
        st = path.stat()
        if st.st_size > MAX_CHAT_BYTES:
            return None

        source = cache.pin_transcript(NAME, path, st) if cache is not None else None
        record = (
            cache.get(NAME, source.canonical, st, stamp=source.cache_stamp)
            if source is not None else None
        )
        messages: list | None = None
        if record is not None:
            meta = record.meta
            usage = dict(record.usage) if record.usage is not None else None
        else:
            try:
                data = self._read_chat(path, source)
            except (json.JSONDecodeError, ValueError) as exc:
                raise AdapterError(f"{path.name} is not valid JSON: {exc}") from exc
            if not isinstance(data, dict):
                return None

            started = parse_iso(data.get("startTime"))
            last_active = parse_iso(data.get("lastUpdated"))
            raw_messages = data.get("messages")
            messages = raw_messages if isinstance(raw_messages, list) else []
            if last_active is None:
                for message in reversed(messages):
                    if isinstance(message, dict):
                        last_active = parse_iso(message.get("timestamp"))
                        if last_active is not None:
                            break

            model = ""
            last_text = ""
            last_text_role = ""
            last_role = ""
            for message in reversed(messages):
                if not isinstance(message, dict):
                    continue
                kind = message.get("type")
                if not model and message.get("model"):
                    model = pretty_model(str(message["model"]))
                if not last_role and kind in ("user", "gemini"):
                    last_role = str(kind)
                    text = summarize(str(message.get("content") or ""))
                    if text:
                        last_text = text
                    last_text_role = "assistant" if kind == "gemini" else ("user" if kind == "user" else "")
                if model and last_role:
                    break  # newest message and model are all in hand

            # token usage: sum every message's tokens (the chat file is parsed
            # whole, so no streaming needed); cached -> cache_read, no cache_write
            totals, present = usage_bucket()
            usage_total: int | None = None
            for message in messages:
                if not isinstance(message, dict):
                    continue
                tokens = message.get("tokens")
                if not isinstance(tokens, dict):
                    continue
                add_usage(totals, present, "input", tokens.get("input"))
                add_usage(totals, present, "output", tokens.get("output"))
                add_usage(totals, present, "cache_read", tokens.get("cached"))
                total = token_value(tokens.get("total"))
                if total is not None:
                    usage_total = (usage_total or 0) + total
            usage = finish_usage(totals, present, usage_total)

            meta = {
                "id": str(data.get("sessionId") or path.stem),
                "cwd": "",
                "branch": "",
                "started_at": started,
                "last_active_at": last_active,
                "pending_user_turn": last_role == "user",
                "model": model,
                "last_message": last_text,
                "last_message_role": last_text_role,
                "extra": {},
            }
            if source is not None and source.matches([path]):
                record = cache.put(
                    NAME, source.canonical, st, meta, stamp=source.cache_stamp,
                    has_usage=True,
                    usage=usage,
                )

        last_active = meta["last_active_at"]
        if last_active is None or last_active < since:
            return None

        state = classify_state(
            last_user_after_reply=meta["pending_user_turn"],
            last_active=last_active,
            now=now,
        )

        if cache is not None and record is not None:
            def _load_events(
                path=path,
                messages=messages,
                record=record,
                cache=cache,
            ) -> list[SessionEvent]:
                stable = source.matches([path])
                if stable:
                    decoded = cache.decode_events(record)
                    if decoded is not None:
                        return decoded
                loaded = messages
                if loaded is None or not stable:
                    try:
                        data = self._read_chat(path, source)
                    except (ValueError, RecursionError) as exc:
                        raise OSError("invalid chat JSON") from exc
                    if not isinstance(data, dict) or not isinstance(data.get("messages", []), list):
                        raise OSError("invalid chat messages")
                    loaded = data.get("messages", [])
                events = self._events_from_messages(loaded)
                if stable and source.matches([path]):
                    cache.set_events(record, events)
                return events

            events_loader = _load_events
        else:
            events_loader = (
                lambda messages=messages: self._events_from_messages(
                    messages if messages is not None else []
                )
            )

        return Session(
            adapter=NAME,
            id=meta["id"],
            cwd=self._project_root(
                path.parent.parent, project_roots, projects_map
            ),
            started_at=meta["started_at"],
            last_active_at=last_active,
            state=state,
            model=meta["model"],
            last_message=meta["last_message"],
            last_message_role=meta.get("last_message_role", ""),
            usage=usage,
            events_loader=events_loader,
        )
