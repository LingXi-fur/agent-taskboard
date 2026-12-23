"""Cline & Roo Code sessions (read-only).

Cline (``saoudrizwan.claude-dev``) and Roo Code (``rooveterinaryinc.roo-cline``)
store per-task conversation history and UI messages under VS Code / Cursor /
Windsurf ``User/globalStorage/<extension-id>/tasks/<task-id>/``:

- ``ui_messages.json`` — chronological UI events (including ``api_req_started``
  token/cost payloads, user prompts, assistant replies, and approval asks)
- ``api_conversation_history.json`` — full LLM message turns (used to recover
  working directory from ``<environment_details>`` and model fallback)
- ``task_metadata.json`` — optional task metadata (files, model, cwd)

Set ``ATB_CLINE_HOME`` to point directly at a ``tasks/`` directory, an
extension directory containing ``tasks/``, or a ``globalStorage/`` directory.
Strictly read-only; malformed task folders are skipped without raising.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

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

NAME = "cline"

_EDITORS = ("Code", "Cursor", "Windsurf", "Code - Insiders")
_EXTENSION_VARIANTS: tuple[tuple[str, str], ...] = (
    ("saoudrizwan.claude-dev", "cline"),
    ("rooveterinaryinc.roo-cline", "roo-code"),
)
_CWD_RE = re.compile(r"#\s*Current Working Directory\s*\(([^)\r\n]+)\)")
_WAITING_ASKS = frozenset(
    {
        "followup",
        "command",
        "tool",
        "completion_result",
        "resume_task",
        "resume_completed_task",
        "plan_mode_respond",
    }
)


def _tasks_dirs_under(root: Path) -> list[tuple[Path, str]]:
    """Discover ``(tasks_dir, variant)`` pairs under an explicit root."""
    results: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    def _add(path: Path, variant: str) -> None:
        if path.is_dir() and path not in seen:
            seen.add(path)
            results.append((path, variant))

    for ext_id, variant in _EXTENSION_VARIANTS:
        _add(root / ext_id / "tasks", variant)
        _add(root / "globalStorage" / ext_id / "tasks", variant)
        _add(root / "User" / "globalStorage" / ext_id / "tasks", variant)

    if (root / "tasks").is_dir():
        variant = "roo-code" if "roo" in root.name.lower() else "cline"
        _add(root / "tasks", variant)

    if not results and root.is_dir():
        variant = "roo-code" if "roo" in str(root).lower() else "cline"
        _add(root, variant)
    return results


def _default_task_dirs() -> list[tuple[Path, str]]:
    override = os.environ.get("ATB_CLINE_HOME")
    if override:
        return _tasks_dirs_under(Path(override))

    if sys.platform == "darwin":
        base = home() / "Library" / "Application Support"
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home() / "AppData" / "Roaming"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else home() / ".config"

    dirs: list[tuple[Path, str]] = []
    for editor in _EDITORS:
        gs = base / editor / "User" / "globalStorage"
        for ext_id, variant in _EXTENSION_VARIANTS:
            dirs.append((gs / ext_id / "tasks", variant))
    return dirs


def _parse_ts(value: Any) -> datetime | None:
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
        stripped = value.strip()
        if stripped.isdigit():
            num = int(stripped)
            return epoch_ms(num) if num > 10_000_000_000 else datetime.fromtimestamp(num, tz=timezone.utc)
        return parse_iso(stripped)
    return None


def _read_json(path: Path) -> Any:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _extract_cwd_from_text(text: str) -> str:
    match = _CWD_RE.search(text)
    if match:
        return match.group(1).strip()
    return ""


def _parse_task_dir(
    task_dir: Path, *, variant: str, since: datetime
) -> Session | None:
    ui_path = task_dir / "ui_messages.json"
    hist_path = task_dir / "api_conversation_history.json"
    meta_path = task_dir / "task_metadata.json"

    existing = [p for p in (ui_path, hist_path, meta_path) if p.is_file() and not p.is_symlink()]
    if not existing:
        return None

    mtimes: list[float] = []
    for p in existing:
        try:
            mtimes.append(p.stat().st_mtime)
        except OSError:
            continue
    if not mtimes:
        return None
    fallback_mtime = datetime.fromtimestamp(max(mtimes), tz=timezone.utc)
    if fallback_mtime < since:
        return None

    ui_messages = _read_json(ui_path)
    history = _read_json(hist_path)
    metadata = _read_json(meta_path)

    started_at: datetime | None = _parse_ts(task_dir.name)
    last_active: datetime | None = None
    cwd = ""
    model = ""
    last_message = ""
    last_role = ""
    last_user_after_reply = False
    busy = False

    totals, present = usage_bucket()

    if isinstance(metadata, dict):
        for key in ("cwd", "workspace", "workspacePath", "projectPath"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                cwd = val.strip()
                break
        for key in ("model", "modelId", "modelName"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                model = pretty_model(val.strip())
                break
        model_usage = metadata.get("model_usage")
        if isinstance(model_usage, list):
            for entry in reversed(model_usage):
                if isinstance(entry, dict):
                    mid = entry.get("model_id") or entry.get("model")
                    if isinstance(mid, str) and mid.strip():
                        model = pretty_model(mid.strip())
                        break

    if isinstance(ui_messages, list):
        for msg in ui_messages:
            if not isinstance(msg, dict):
                continue
            ts = _parse_ts(msg.get("ts"))
            if ts is not None:
                if started_at is None or ts < started_at:
                    started_at = ts
                if last_active is None or ts > last_active:
                    last_active = ts

            mtype = str(msg.get("type") or "").strip().lower()
            say = str(msg.get("say") or "").strip().lower()
            ask = str(msg.get("ask") or "").strip().lower()
            text = str(msg.get("text") or "").strip()

            if say == "api_req_started":
                busy = True
                if text:
                    try:
                        req_info = json.loads(text)
                    except json.JSONDecodeError:
                        req_info = None
                    if isinstance(req_info, dict):
                        add_usage(totals, present, "input", req_info.get("tokensIn"))
                        add_usage(totals, present, "output", req_info.get("tokensOut"))
                        add_usage(totals, present, "cache_read", req_info.get("cacheReads"))
                        add_usage(totals, present, "cache_write", req_info.get("cacheWrites"))
                        req_model = req_info.get("model") or req_info.get("modelId")
                        if isinstance(req_model, str) and req_model.strip():
                            model = pretty_model(req_model.strip())
                        if req_info.get("cost") is not None or req_info.get("cancelReason"):
                            busy = False
                continue

            if say in ("task", "user_feedback"):
                last_role = "user"
                last_user_after_reply = True
                if text:
                    last_message = text
                    if not cwd:
                        cwd = _extract_cwd_from_text(text)
            elif say in ("text", "completion_result", "reasoning"):
                busy = False
                last_role = "assistant"
                last_user_after_reply = False
                if text:
                    last_message = text
            elif mtype == "ask" and ask in _WAITING_ASKS:
                busy = False
                last_user_after_reply = False
                if text and not last_message:
                    last_message = text

    if isinstance(history, list):
        for turn in history:
            if not isinstance(turn, dict):
                continue
            role = str(turn.get("role") or "").strip().lower()
            flat = _flatten_content(turn.get("content"))
            if not cwd and flat:
                cwd = _extract_cwd_from_text(flat)
            if not last_message and flat.strip():
                # Strip <environment_details> noise when extracting fallback summary.
                cleaned = flat.split("<environment_details>", 1)[0].strip()
                if cleaned:
                    last_message = cleaned
                    last_role = "assistant" if role in ("assistant", "model") else "user"

    effective_last = last_active or fallback_mtime
    if effective_last < since:
        return None

    state = classify_state(
        busy=busy,
        last_user_after_reply=last_user_after_reply,
        last_active=effective_last,
    )
    return Session(
        adapter=NAME,
        id=task_dir.name,
        cwd=cwd,
        started_at=started_at or effective_last,
        last_active_at=effective_last,
        state=state,
        model=model,
        last_message=summarize(last_message) if last_message else "",
        last_message_role=last_role,
        usage=finish_usage(totals, present),
        extra={"variant": variant},
    )


class ClineAdapter:
    """Read-only observer over Cline & Roo Code local task stores."""

    name = NAME

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else None

    def task_dirs(self) -> list[tuple[Path, str]]:
        if self._root is not None:
            return _tasks_dirs_under(self._root)
        return _default_task_dirs()

    def available(self) -> bool:
        return any(path.is_dir() for path, _ in self.task_dirs())

    def sessions(self, since: datetime) -> Iterator[Session]:
        seen: set[str] = set()
        for tasks_dir, variant in self.task_dirs():
            if not tasks_dir.is_dir():
                continue
            try:
                entries = sorted(
                    entry
                    for entry in tasks_dir.iterdir()
                    if entry.is_dir() and not entry.is_symlink()
                )
            except OSError as exc:
                raise AdapterError(f"cannot list Cline tasks dir: {exc}") from exc

            for task_dir in entries:
                sess = _parse_task_dir(task_dir, variant=variant, since=since)
                if sess is not None and sess.id not in seen:
                    seen.add(sess.id)
                    yield sess
