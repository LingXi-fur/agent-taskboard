"""Cursor sessions (read-only): local workspaceStorage SQLite databases.

Cursor stores per-workspace Composer / Agent and AI chat state inside
``workspaceStorage/<hash>/state.vscdb`` (SQLite ``ItemTable``) alongside a
``workspace.json`` file carrying the workspace ``folder`` URI.

Default store locations (overridable with ``ATB_CURSOR_HOME``):
- macOS: ``~/Library/Application Support/Cursor/User/workspaceStorage``
- Windows: ``%APPDATA%/Cursor/User/workspaceStorage``
- Linux/POSIX: ``~/.config/Cursor/User/workspaceStorage`` (or ``$XDG_CONFIG_HOME``)

Every database is opened strictly read-only (``mode=ro`` + ``PRAGMA query_only``).
Locked, empty, or malformed workspace databases are skipped so a running Cursor
editor never breaks ``atb sessions`` or ``atb serve``.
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

NAME = "cursor"

_COMPOSER_KEY = "composer.composerData"
_AICHAT_KEY = "workbench.panel.aichat.view.aichat.chatdata"
_BUSY_STATUSES = frozenset({"running", "generating", "streaming", "in_progress", "active"})


def _default_store() -> Path:
    override = os.environ.get("ATB_CURSOR_HOME")
    if override:
        base = Path(override)
        for candidate in (
            base / "User" / "workspaceStorage",
            base / "workspaceStorage",
            base,
        ):
            if candidate.is_dir():
                return candidate
        return base / "workspaceStorage"

    if sys.platform == "darwin":
        return home() / "Library" / "Application Support" / "Cursor" / "User" / "workspaceStorage"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home() / "AppData" / "Roaming"
        return base / "Cursor" / "User" / "workspaceStorage"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else home() / ".config"
    return base / "Cursor" / "User" / "workspaceStorage"


def _file_uri_to_path(uri: str) -> str:
    if not isinstance(uri, str) or not uri.strip():
        return ""
    raw = uri.strip()
    if not raw.lower().startswith("file://"):
        return raw
    parsed = urlparse(raw)
    path = unquote(parsed.path or "")
    # file:///C:/repo or file:///c%3A/repo -> C:/repo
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
        # Cursor stores JS milliseconds; handle seconds defensively.
        if num > 10_000_000_000:
            return epoch_ms(int(num))
        return datetime.fromtimestamp(num, tz=timezone.utc)
    if isinstance(value, str):
        return parse_iso(value)
    return None


def _extract_model(entry: dict[str, Any]) -> str:
    for key in ("model", "modelName"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return pretty_model(val.strip())
    cfg = entry.get("modelConfig")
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
    add_usage(totals, present, "input", raw.get("inputTokens") if raw.get("inputTokens") is not None else raw.get("input_tokens"))
    add_usage(totals, present, "output", raw.get("outputTokens") if raw.get("outputTokens") is not None else raw.get("output_tokens"))
    add_usage(totals, present, "cache_read", raw.get("cacheReadTokens") if raw.get("cacheReadTokens") is not None else raw.get("cache_read_tokens"))
    add_usage(totals, present, "cache_write", raw.get("cacheWriteTokens") if raw.get("cacheWriteTokens") is not None else raw.get("cache_write_tokens"))
    total = raw.get("totalTokens") if raw.get("totalTokens") is not None else raw.get("total_tokens")
    return finish_usage(totals, present, total=int(total) if isinstance(total, (int, float)) else None)


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _sessions_from_composer_data(
    raw: Any, cwd: str, since: datetime, fallback_mtime: datetime
) -> list[Session]:
    if not isinstance(raw, dict):
        return []
    composers = raw.get("allComposers")
    if not isinstance(composers, list):
        return []
    results: list[Session] = []
    for item in composers:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("composerId") or item.get("id") or "").strip()
        if not cid:
            continue
        started = _parse_timestamp(item.get("createdAt"))
        last_active = _parse_timestamp(item.get("lastUpdatedAt")) or started or fallback_mtime
        if last_active is not None and last_active < since:
            continue
        status_raw = str(item.get("status") or "").strip().lower()
        busy = status_raw in _BUSY_STATUSES or bool(item.get("isGenerating"))
        state = classify_state(busy=busy, last_active=last_active)
        title = str(item.get("name") or item.get("subtitle") or "").strip()
        results.append(
            Session(
                adapter=NAME,
                id=cid,
                cwd=cwd,
                started_at=started,
                last_active_at=last_active,
                state=state,
                model=_extract_model(item),
                last_message=summarize(title) if title else "",
                usage=_extract_usage(item),
                extra={
                    k: v
                    for k, v in (
                        ("mode", item.get("unifiedMode") or item.get("type")),
                    )
                    if v
                },
            )
        )
    return results


def _sessions_from_aichat_data(
    raw: Any, cwd: str, since: datetime, fallback_mtime: datetime, seen_ids: set[str]
) -> list[Session]:
    if not isinstance(raw, dict):
        return []
    tabs = raw.get("tabs")
    if not isinstance(tabs, list):
        return []
    results: list[Session] = []
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        tid = str(tab.get("tabId") or tab.get("id") or "").strip()
        if not tid or tid in seen_ids:
            continue
        last_active = _parse_timestamp(tab.get("lastSendTime")) or fallback_mtime
        if last_active is not None and last_active < since:
            continue
        bubbles = tab.get("bubbles") if isinstance(tab.get("bubbles"), list) else []
        last_text = str(tab.get("chatTitle") or "").strip()
        last_role = ""
        last_user_after_reply = False
        model = ""
        for bubble in bubbles:
            if not isinstance(bubble, dict):
                continue
            btype = str(bubble.get("type") or "").lower()
            text = str(bubble.get("rawText") or bubble.get("text") or "").strip()
            if btype == "user":
                last_role = "user"
                last_user_after_reply = True
                if text:
                    last_text = text
            elif btype in ("ai", "assistant"):
                last_role = "assistant"
                last_user_after_reply = False
                if text:
                    last_text = text
            bmodel = bubble.get("modelType") or bubble.get("model")
            if isinstance(bmodel, str) and bmodel.strip():
                model = pretty_model(bmodel.strip())
        state = classify_state(
            last_user_after_reply=last_user_after_reply,
            last_active=last_active,
        )
        results.append(
            Session(
                adapter=NAME,
                id=tid,
                cwd=cwd,
                started_at=_parse_timestamp(tab.get("timestamp")) or last_active,
                last_active_at=last_active,
                state=state,
                model=model,
                last_message=summarize(last_text) if last_text else "",
                last_message_role=last_role,
            )
        )
    return results


class CursorAdapter:
    """Read-only observer over Cursor's local workspaceStorage SQLite stores."""

    name = NAME

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else None

    def store(self) -> Path:
        if self._root is not None:
            for candidate in (
                self._root / "User" / "workspaceStorage",
                self._root / "workspaceStorage",
                self._root,
            ):
                if candidate.is_dir():
                    return candidate
            return self._root
        return _default_store()

    def available(self) -> bool:
        return self.store().is_dir()

    def sessions(self, since: datetime) -> Iterator[Session]:
        root = self.store()
        if not root.is_dir():
            return
        try:
            ws_dirs = sorted(entry for entry in root.iterdir() if entry.is_dir())
        except OSError as exc:
            raise AdapterError(f"cannot list Cursor workspaceStorage: {exc}") from exc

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
                rows = conn.execute(
                    "SELECT key, value FROM ItemTable WHERE key IN (?, ?)",
                    (_COMPOSER_KEY, _AICHAT_KEY),
                ).fetchall()
            except sqlite3.Error:
                continue
            finally:
                conn.close()

            by_key: dict[str, Any] = {}
            for key, raw_val in rows:
                if isinstance(raw_val, bytes):
                    raw_val = raw_val.decode("utf-8", errors="replace")
                if not isinstance(raw_val, str):
                    continue
                try:
                    by_key[str(key)] = json.loads(raw_val)
                except json.JSONDecodeError:
                    continue

            seen_ids: set[str] = set()
            if _COMPOSER_KEY in by_key:
                for sess in _sessions_from_composer_data(
                    by_key[_COMPOSER_KEY], cwd, since, mtime
                ):
                    seen_ids.add(sess.id)
                    yield sess
            if _AICHAT_KEY in by_key:
                for sess in _sessions_from_aichat_data(
                    by_key[_AICHAT_KEY], cwd, since, mtime, seen_ids
                ):
                    yield sess
