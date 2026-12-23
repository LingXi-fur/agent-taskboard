"""Windsurf (Codeium Cascade) sessions (read-only).

Supports both Windsurf storage layouts:

1. Cascade directory (``~/.codeium/windsurf/cascade``): JSON trajectory/session
   files (``*.json``) and binary ``*.pb`` trajectory snapshots (read safely via
   mtime + bounded UTF-8 workspace URI scan).
2. VS Code-fork ``workspaceStorage/<hash>/state.vscdb`` (SQLite ``ItemTable``,
   opened strictly read-only via ``mode=ro`` + ``PRAGMA query_only = ON``)
   alongside ``workspace.json`` for the workspace folder path.

Set ``ATB_WINDSURF_HOME`` to override the root directory (used in tests or
custom installations). Locked, empty, or malformed stores are skipped softly
so a running editor never breaks ``atb sessions`` or ``atb serve``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote, urlparse

from .base import (
    AdapterError,
    Session,
    add_usage,
    classify_state,
    epoch_ms,
    finish_usage,
    home,
    parse_iso,
    pretty_model,
    summarize,
    usage_bucket,
)

NAME = "windsurf"

_SQLITE_KEYS = (
    "windsurf.cascadeData",
    "codeium.cascadeData",
    "composer.composerData",
    "workbench.panel.aichat.view.aichat.chatdata",
)
_BUSY_STATUSES = frozenset(
    {"running", "generating", "streaming", "in_progress", "active", "cascade_running"}
)
_PB_URI_RE = re.compile(rb"file:///[A-Za-z0-9_./:%+~ -]{2,260}")
_PB_SCAN_BYTES = 65536


def _default_stores() -> list[Path]:
    override = os.environ.get("ATB_WINDSURF_HOME")
    if override:
        return _stores_under(Path(override))

    candidates: list[Path] = [home() / ".codeium" / "windsurf" / "cascade"]
    if sys.platform == "darwin":
        candidates.append(
            home()
            / "Library"
            / "Application Support"
            / "Windsurf"
            / "User"
            / "workspaceStorage"
        )
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home() / "AppData" / "Roaming"
        candidates.append(base / "Windsurf" / "User" / "workspaceStorage")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else home() / ".config"
        candidates.append(base / "Windsurf" / "User" / "workspaceStorage")
    return candidates


def _stores_under(root: Path) -> list[Path]:
    found: list[Path] = []
    for sub in (
        root / "cascade",
        root / "windsurf" / "cascade",
        root / "User" / "workspaceStorage",
        root / "workspaceStorage",
    ):
        if sub.is_dir() and sub not in found:
            found.append(sub)
    if not found and root.is_dir():
        found.append(root)
    return found


def _file_uri_to_path(uri: str) -> str:
    if not isinstance(uri, str) or not uri.strip():
        return ""
    raw = uri.strip()
    if not raw.lower().startswith("file://"):
        return raw
    parsed = urlparse(raw)
    path = unquote(parsed.path or "")
    if re.match(r"^/[A-Za-z]:[\\/]", path):
        path = path[1:]
    return path


def _workspace_cwd(ws_dir: Path) -> str:
    ws_json = ws_dir / "workspace.json"
    if not ws_json.is_file():
        return ""
    try:
        data = json.loads(ws_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    folder = data.get("folder") or data.get("workspace") or ""
    return _file_uri_to_path(str(folder))


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        if num > 10_000_000_000:
            return epoch_ms(int(num))
        return datetime.fromtimestamp(num, tz=timezone.utc)
    if isinstance(value, str):
        return parse_iso(value)
    return None


def _extract_model(entry: dict[str, Any]) -> str:
    for key in ("model", "modelName", "requestedModel", "modelId"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return pretty_model(val.strip())
    cfg = entry.get("modelConfig") or entry.get("metadata")
    if isinstance(cfg, dict):
        for key in ("modelName", "model", "id"):
            val = cfg.get(key)
            if isinstance(val, str) and val.strip():
                return pretty_model(val.strip())
    return ""


def _extract_usage(entry: dict[str, Any]) -> dict[str, int] | None:
    raw = entry.get("usageData") or entry.get("usage") or entry.get("tokenUsage")
    if not isinstance(raw, dict):
        return None
    totals, present = usage_bucket()
    add_usage(
        totals,
        present,
        "input",
        raw.get("inputTokens")
        if raw.get("inputTokens") is not None
        else raw.get("input_tokens"),
    )
    add_usage(
        totals,
        present,
        "output",
        raw.get("outputTokens")
        if raw.get("outputTokens") is not None
        else raw.get("output_tokens"),
    )
    add_usage(
        totals,
        present,
        "cache_read",
        raw.get("cacheReadTokens")
        if raw.get("cacheReadTokens") is not None
        else raw.get("cache_read_tokens"),
    )
    add_usage(
        totals,
        present,
        "cache_write",
        raw.get("cacheWriteTokens")
        if raw.get("cacheWriteTokens") is not None
        else raw.get("cache_write_tokens"),
    )
    total = (
        raw.get("totalTokens")
        if raw.get("totalTokens") is not None
        else raw.get("total_tokens")
    )
    return finish_usage(
        totals,
        present,
        total=int(total) if isinstance(total, (int, float)) else None,
    )


def _extract_cwd(entry: dict[str, Any], fallback: str = "") -> str:
    for key in ("cwd", "workspacePath", "workspaceUri", "workspace", "folder", "repoPath"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return _file_uri_to_path(val.strip())
    workspaces = entry.get("workspaces") or entry.get("workspaceUris")
    if isinstance(workspaces, list):
        for item in workspaces:
            if isinstance(item, str) and item.strip():
                return _file_uri_to_path(item.strip())
            if isinstance(item, dict):
                uri = item.get("uri") or item.get("path") or item.get("folder")
                if isinstance(uri, str) and uri.strip():
                    return _file_uri_to_path(uri.strip())
    return fallback


def _session_from_record(
    item: dict[str, Any],
    *,
    fallback_id: str,
    fallback_cwd: str,
    since: datetime,
    fallback_mtime: datetime,
) -> Session | None:
    sid = str(
        item.get("cascadeId")
        or item.get("trajectoryId")
        or item.get("composerId")
        or item.get("sessionId")
        or item.get("id")
        or fallback_id
    ).strip()
    if not sid:
        return None
    started = _parse_timestamp(
        item.get("createdAt") or item.get("startedAt") or item.get("timestamp")
    )
    last_active = (
        _parse_timestamp(
            item.get("lastUpdatedAt")
            or item.get("updatedAt")
            or item.get("lastActiveAt")
            or item.get("lastSendTime")
        )
        or started
        or fallback_mtime
    )
    if last_active is not None and last_active < since:
        return None

    status_raw = str(item.get("status") or "").strip().lower()
    busy = status_raw in _BUSY_STATUSES or bool(item.get("isGenerating")) or bool(
        item.get("running")
    )
    last_role = ""
    last_user_after_reply = False
    last_text = str(
        item.get("lastMessage")
        or item.get("title")
        or item.get("name")
        or item.get("summary")
        or ""
    ).strip()

    steps = item.get("steps") or item.get("messages") or item.get("bubbles")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            role = str(step.get("role") or step.get("type") or "").strip().lower()
            text = str(
                step.get("text")
                or step.get("rawText")
                or step.get("content")
                or step.get("message")
                or ""
            ).strip()
            if role in ("user", "human"):
                last_role = "user"
                last_user_after_reply = True
                if text:
                    last_text = text
            elif role in ("assistant", "ai", "cascade", "model"):
                last_role = "assistant"
                last_user_after_reply = False
                if text:
                    last_text = text

    state = classify_state(
        busy=busy,
        last_user_after_reply=last_user_after_reply,
        last_active=last_active,
    )
    mode = item.get("mode") or item.get("unifiedMode") or item.get("type")
    extra: dict[str, Any] = {}
    if isinstance(mode, str) and mode.strip():
        extra["mode"] = mode.strip()
    return Session(
        adapter=NAME,
        id=sid,
        cwd=_extract_cwd(item, fallback=fallback_cwd),
        started_at=started or last_active,
        last_active_at=last_active,
        state=state,
        model=_extract_model(item),
        last_message=summarize(last_text) if last_text else "",
        last_message_role=last_role,
        usage=_extract_usage(item),
        extra=extra,
    )


def _scan_pb_cwd(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(_PB_SCAN_BYTES)
    except OSError:
        return ""
    match = _PB_URI_RE.search(chunk)
    if not match:
        return ""
    try:
        return _file_uri_to_path(match.group(0).decode("utf-8", errors="ignore"))
    except Exception:
        return ""


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _sessions_from_sqlite_payload(
    raw: Any, cwd: str, since: datetime, fallback_mtime: datetime
) -> list[Session]:
    if not isinstance(raw, dict):
        return []
    records: list[dict[str, Any]] = []
    for list_key in ("cascades", "trajectories", "sessions", "allComposers", "tabs"):
        val = raw.get(list_key)
        if isinstance(val, list):
            records.extend(item for item in val if isinstance(item, dict))
    if not records and any(k in raw for k in ("cascadeId", "trajectoryId", "id")):
        records.append(raw)

    out: list[Session] = []
    for item in records:
        sess = _session_from_record(
            item,
            fallback_id="",
            fallback_cwd=cwd,
            since=since,
            fallback_mtime=fallback_mtime,
        )
        if sess is not None:
            out.append(sess)
    return out


class WindsurfAdapter:
    """Read-only observer over Windsurf / Codeium Cascade local stores."""

    name = NAME

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else None

    def stores(self) -> list[Path]:
        if self._root is not None:
            return _stores_under(self._root)
        return _default_stores()

    def available(self) -> bool:
        return any(path.is_dir() for path in self.stores())

    def _iter_cascade_dir(
        self, root: Path, since: datetime, seen: set[str]
    ) -> Iterator[Session]:
        try:
            entries = sorted(root.iterdir())
        except OSError as exc:
            raise AdapterError(f"cannot list Windsurf cascade dir: {exc}") from exc

        json_stems: set[str] = set()
        for entry in entries:
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.suffix != ".json":
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            if mtime < since:
                continue
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            json_stems.add(entry.stem)
            items = data if isinstance(data, list) else [data]
            for item in items:
                if not isinstance(item, dict):
                    continue
                sess = _session_from_record(
                    item,
                    fallback_id=entry.stem,
                    fallback_cwd="",
                    since=since,
                    fallback_mtime=mtime,
                )
                if sess is not None and sess.id not in seen:
                    seen.add(sess.id)
                    yield sess

        for entry in entries:
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".pb":
                continue
            if entry.stem in json_stems or entry.stem in seen:
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            if mtime < since:
                continue
            seen.add(entry.stem)
            yield Session(
                adapter=NAME,
                id=entry.stem,
                cwd=_scan_pb_cwd(entry),
                started_at=mtime,
                last_active_at=mtime,
                state=classify_state(last_active=mtime),
                extra={"source": "cascade-pb"},
            )

    def _iter_workspace_storage(
        self, root: Path, since: datetime, seen: set[str]
    ) -> Iterator[Session]:
        try:
            ws_dirs = sorted(entry for entry in root.iterdir() if entry.is_dir())
        except OSError as exc:
            raise AdapterError(f"cannot list Windsurf workspaceStorage: {exc}") from exc

        for ws_dir in ws_dirs:
            db_path = ws_dir / "state.vscdb"
            if not db_path.is_file():
                continue
            try:
                stat = db_path.stat()
            except OSError:
                continue
            mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            if mtime < since:
                continue
            cwd = _workspace_cwd(ws_dir)
            try:
                conn = _connect_ro(db_path)
            except sqlite3.Error:
                continue
            try:
                placeholders = ",".join("?" for _ in _SQLITE_KEYS)
                rows = conn.execute(
                    f"SELECT key, value FROM ItemTable WHERE key IN ({placeholders})",
                    _SQLITE_KEYS,
                ).fetchall()
            except sqlite3.Error:
                continue
            finally:
                conn.close()

            for _key, raw_val in rows:
                if isinstance(raw_val, bytes):
                    raw_val = raw_val.decode("utf-8", errors="replace")
                if not isinstance(raw_val, str):
                    continue
                try:
                    parsed = json.loads(raw_val)
                except json.JSONDecodeError:
                    continue
                for sess in _sessions_from_sqlite_payload(parsed, cwd, since, mtime):
                    if sess.id not in seen:
                        seen.add(sess.id)
                        yield sess

    def sessions(self, since: datetime) -> Iterator[Session]:
        seen: set[str] = set()
        for store in self.stores():
            if not store.is_dir():
                continue
            # Detect whether this store contains workspaceStorage subdirectories or cascade files.
            has_vscdb = any(
                (child / "state.vscdb").is_file()
                for child in store.iterdir()
                if child.is_dir()
            )
            if has_vscdb or store.name == "workspaceStorage":
                yield from self._iter_workspace_storage(store, since, seen)
            else:
                yield from self._iter_cascade_dir(store, since, seen)
