"""``atb serve``: local live console and JSON API v1 over ``.taskboard/``.

Standard library only (``http.server``), vanilla JS and CSS from
``agent_taskboard/web`` — no build step, no CDN, fully offline. The JSON API
under ``/api/v1`` reuses the same payload builders and task operations as the
CLI (``status``, ``conflicts``, ``review --json``, ``log``, ``sessions``,
``new``, ``start``, ``check``, ``note``, ``rework``, ``done``).

Security posture:
- Binds to ``127.0.0.1`` unless ``--host`` says otherwise (with a printed
  warning; non-loopback hosts force ``--read-only``).
- Every request is Host-checked (DNS-rebinding guard), Origin-checked, and
  ``Sec-Fetch-Site: cross-site`` rejected with 403.
- Interactive write actions (``POST /api/v1/...``) are disabled when
  ``read_only=True`` (returning 501) and, when enabled, require a per-run
  cryptographic ``X-ATB-Token`` header delivered only in the same-origin HTML.
- Never pushes to any git remote.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import select
import socket
import socketserver
import stat
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any

from . import adopt, archive, budgets, checks, config, diffview, doctor, gitops, handoff, history, issues, lint, notes, pr, prompts, render, runner, scan, scope, standup, stats, storage, usage
from . import workspace as workspace_mod
from .adapters.base import AdapterError  # noqa: F401  (documented contract)
from .errors import AtbError, CheckError, ConfigError, GitError, SheetError
from .live import BoardFiles, ConcurrentReads, LiveSummaries, linked_activity
from .paths import local_record, open_local_record
from .storage import RevisionConflictError
from .sheet import (
    STATUSES,
    TEMPLATE_BODY,
    Sheet,
    append_rework_note,
    dump,
    load_archived_statuses,
    next_id,
    normalize_body,
    parse,
    slugify,
    to_dict,
)

#: The static files served from agent_taskboard/web.
STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/locales/en.json": ("locales/en.json", "application/json; charset=utf-8"),
    "/locales/zh.json": ("locales/zh.json", "application/json; charset=utf-8"),
}

_WEB_DIR = files("agent_taskboard").joinpath("web")

_DEFAULT_HOST = "127.0.0.1"
_SERVER_VERSION = "atb-serve"
_MIN_EVENTS_DAYS = 1
_MAX_EVENTS_DAYS = 3650
_DEFAULT_REQUEST_TIMEOUT = 10.0
_DEFAULT_MAX_CONNECTIONS = 32
_DEFAULT_MAX_SSE_CONNECTIONS = 8
_MAX_HEADER_BYTES = 64 * 1024
_MAX_POST_BODY_BYTES = 64 * 1024
_DEFAULT_SESSIONS_TTL = 15.0
_GZIP_MIN_BYTES = 1024

_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_CACHE: dict[str, tuple[tuple[int, int] | None, bytes, bytes, str, str]] = {}

_QVALUE_RE = re.compile(r"^(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)$")
_ETAG_TOKEN_RE = re.compile(r'(?:W/)?"(?:[^"\\]|\\.)*"')


def _join_header_values(headers_obj: Any, name: str) -> str | None:
    if headers_obj is None:
        return None
    get_all = getattr(headers_obj, "get_all", None)
    if callable(get_all):
        vals = get_all(name)
        if not vals:
            return None
        return ", ".join(vals)
    return headers_obj.get(name)


def _accepts_gzip(header: str | None) -> bool:
    """Return True when Accept-Encoding permits gzip per RFC 9110 §12.4.2/12.5.3."""
    if not header:
        return False
    gzip_q: float | None = None
    star_q: float | None = None
    for raw_item in header.split(","):
        parts = [p.strip() for p in raw_item.split(";") if p.strip()]
        if not parts:
            continue
        coding = parts[0].lower()
        if coding not in ("gzip", "x-gzip", "*"):
            continue
        q = 1.0
        valid = True
        for param in parts[1:]:
            if "=" in param:
                k, v = param.split("=", 1)
                if k.strip().lower() == "q":
                    q_str = v.strip()
                    if not _QVALUE_RE.fullmatch(q_str):
                        valid = False
                    else:
                        q = float(q_str)
                    break
        if not valid:
            continue
        if coding in ("gzip", "x-gzip"):
            if q <= 0.0:
                gzip_q = 0.0
            elif gzip_q is None:
                gzip_q = q
            elif gzip_q > 0.0:
                gzip_q = max(gzip_q, q)
        elif coding == "*":
            if q <= 0.0:
                star_q = 0.0
            elif star_q is None:
                star_q = q
            elif star_q > 0.0:
                star_q = max(star_q, q)
    if gzip_q is not None:
        return gzip_q > 0.0
    if star_q is not None:
        return star_q > 0.0
    return False


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison for If-None-Match on safe GET/HEAD requests."""
    if not if_none_match:
        return False
    stripped = if_none_match.strip()
    if stripped == "*":
        return True
    for match in _ETAG_TOKEN_RE.finditer(stripped):
        tag = match.group(0)
        if tag.startswith("W/"):
            tag = tag[2:]
        if tag == etag:
            return True
    return False


def _get_static_asset(filename: str) -> tuple[bytes, bytes, str, str]:
    """Return cached (raw, gz, raw_etag, gz_etag) for a static web asset."""
    resource = _WEB_DIR.joinpath(*filename.split("/"))
    stamp: tuple[int, int] | None = None
    try:
        st = os.stat(resource)  # type: ignore[arg-type]
        stamp = (st.st_mtime_ns, st.st_size)
    except (TypeError, OSError):
        stamp = None

    with _STATIC_CACHE_LOCK:
        cached = _STATIC_CACHE.get(filename)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2], cached[3], cached[4]
        raw = resource.read_bytes()
        gz = gzip.compress(raw, compresslevel=6)
        raw_etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
        gz_etag = f'"{hashlib.sha256(gz).hexdigest()[:16]}-gzip"'
        _STATIC_CACHE[filename] = (stamp, raw, gz, raw_etag, gz_etag)
        return raw, gz, raw_etag, gz_etag

_ADAPTER_ENV_KEYS: tuple[str, ...] = (
    "ATB_ANTIGRAVITY_DIR",
    "ATB_CLAUDE_HOME",
    "ATB_CLINE_HOME",
    "ATB_CODEX_HOME",
    "ATB_CURSOR_HOME",
    "ATB_GEMINI_HOME",
    "ATB_OPENCODE_HOME",
    "ATB_WINDSURF_HOME",
    "ATB_NO_CACHE",
    "ATB_CACHE_DIR",
)

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cross-Origin-Resource-Policy", "same-origin"),
    (
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)

_CUSTOM_TEST_DENIED_MSG = (
    "custom test commands are not allowed over HTTP/MCP; "
    "configure test in .taskboard/config.toml or a named [templates.<name>]"
)

_MAX_WORKTREE_STAT_PATHS = 64

_GITHUB_ISSUE_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues/[1-9][0-9]*(?:/?)$"
)
_MAX_ISSUE_REF_CHARS = 120


def _sanitize_github_issue_url(value: Any) -> str | None:
    """Return ``value`` if it is a valid GitHub issue HTTPS URL, else None."""
    if value is None or isinstance(value, bool):
        return None
    candidate = str(value).strip()
    if not candidate:
        return None
    match = _GITHUB_ISSUE_URL_RE.fullmatch(candidate)
    if (
        match is not None
        and match.group(1) not in (".", "..")
        and match.group(2) not in (".", "..")
    ):
        return candidate
    return None


def _pull_request_url(sheet: Sheet | None) -> str | None:
    """A link from the local sheet, without a GitHub request or status claim."""
    raw = sheet.extra.get("pr_url") if sheet and isinstance(sheet.extra, dict) else None
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(
        r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/[1-9][0-9]*/?", raw,
    )
    if match and not any(part in (".", "..") for part in match.groups()):
        return raw
    return None


def _extract_issue_meta(sheet: Sheet | None) -> tuple[str | None, str | None]:
    """Extract and sanitize optional GitHub issue metadata from ``sheet.extra``."""
    if sheet is None or not isinstance(sheet.extra, dict):
        return None, None
    raw_issue = sheet.extra.get("issue")
    if raw_issue is None or isinstance(raw_issue, bool):
        issue = None
    else:
        issue = str(raw_issue).strip() or None
    issue_url = _sanitize_github_issue_url(sheet.extra.get("issue_url"))
    return issue, issue_url


# --------------------------------------------------------------------------- #
# payload builders (thin adapters over the existing CLI logic)
# --------------------------------------------------------------------------- #

def _cli():
    """Import cli lazily: cmd_serve imports this module, so a top-level
    import would be circular. Inside a request handler the module is loaded
    anyway."""
    from . import cli

    return cli


def _sheets(repo_root: Path) -> list[Sheet]:
    return _cli()._load_tasks(repo_root, match_id=True)


def _note_preview(note_dir: Path | None, task_id: str) -> dict | None:
    if note_dir is None or not _cli()._TASK_ID_RE.fullmatch(task_id):
        return None
    recent = notes.latest_note(note_dir / f"{task_id}.jsonl")
    if not recent:
        return None
    return {"text": recent["text"][:160], "timestamp": recent["timestamp"]}


def _progress_rows(sheets: list[Sheet], note_dir: Path | None) -> list[dict]:
    """A sheet-only snapshot, intentionally without readiness or conflict claims."""
    return [
        {
            "id": s.id, "title": s.title, "agent": s.agent, "branch": s.branch,
            "status": s.status, "depends": s.depends, "pr_url": _pull_request_url(s),
            "latest_note": _note_preview(note_dir, s.id) if s.status in checks.ACTIVE_STATUSES else None,
        }
        for s in sheets
    ]


def _payload_overview(
    repo_root: Path,
    cfg: config.Config,
    rows: list[dict],
    *,
    paused: bool = False,
    merged_today: int | None = None,
    budgets_payload: list[dict] | None = None,
) -> dict:
    summary = {status: 0 for status in STATUSES}
    for row in rows:
        if row["status"] in summary:
            summary[row["status"]] += 1
    return {
        "mode": "task",
        "target": cfg.target,
        "repo_root": str(repo_root),
        "upstream": gitops.upstream_status(cfg.target, cwd=repo_root),
        "summary": summary,
        "active": sum(
            summary[status] for status in ("doing", "review", "rework")
        ),
        "awaiting_review": summary["review"],
        "merged_today": _merged_today(repo_root, cfg) if merged_today is None else merged_today,
        "budgets": (
            []
            if paused
            else (budgets.compute(cfg) if budgets_payload is None else budgets_payload)
        ),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _payload_observe_overview() -> dict:
    """Overview for ``--observe``: sessions only, no repository at all."""
    return {
        "mode": "observe",
        "repo_root": None,
        "budgets": [],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _merged_today(repo_root: Path, cfg: config.Config, *, _strict: bool = False) -> int | None:
    """Count today's task merges on the target (one git log call)."""
    midnight = datetime.now().astimezone().replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    try:
        target_ref = gitops.local_branch_ref(cfg.target, repo_root)
        proc = subprocess.run(
            [
                "git",
                "log",
                f"--since={int(midnight.timestamp())}",
                "--format=%s",
                "--end-of-options",
                target_ref,
                "--",
            ],
            cwd=str(repo_root),
            env=gitops.git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, gitops.GitError):
        return None if _strict else 0
    if proc.returncode != 0:
        return None if _strict else 0
    pattern = re.compile(
        rf"^Merge \S+ \({re.escape(cfg.id_prefix)}\d{{3,}}: "
    )
    return sum(1 for line in proc.stdout.splitlines() if pattern.match(line))


def _payload_tasks(
    repo_root: Path, cfg: config.Config, sheets: list[Sheet], *,
    activity: dict | None = None, activity_state: str = "ready", note_dir: Path | None = None,
) -> dict:
    cli = _cli()
    # Show collisions before the first task enters review, too.
    rows, conflicts = cli._build_board_rows(
        sheets, cfg, repo_root, lang="en", live=True, session_activity=activity,
    )
    by_id = {sheet.id: sheet for sheet in sheets}
    for row in rows:
        sheet = by_id.get(row["id"])
        row["depends"] = list(sheet.depends or []) if sheet is not None else []
        issue, issue_url = _extract_issue_meta(sheet)
        row["issue"] = issue
        row["issue_url"] = issue_url
        if pr_url := _pull_request_url(sheet):
            row["pr_url"] = pr_url
        if activity_state != "ready" and row.get("stale"):
            # Do not declare an agent idle while evidence is still arriving.
            row.update(stale=False, stale_reason=None)
        if note_dir and row["status"] in checks.ACTIVE_STATUSES:
            preview = _note_preview(note_dir, row["id"])
            if preview:
                row["latest_note"] = preview
    summary = {status: 0 for status in STATUSES}
    for row in rows:
        if row["status"] in summary:
            summary[row["status"]] += 1
    return {
        "tasks": rows,
        "summary": summary,
        "conflicts": conflicts,
        "upstream": gitops.upstream_status(cfg.target, cwd=repo_root),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _payload_conflicts(repo_root: Path, cfg: config.Config, sheets: list[Sheet]) -> dict:
    active = [s for s in sheets if s.status in checks.ACTIVE_STATUSES]
    result = checks.compute_conflicts(active, cfg, repo_root)
    return {
        "conflicts": result["conflicts"],
        "mergeable": result["mergeable"],
        "pending": result["pending"],
        "drift": result["drift"],
        "errors": result["errors"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _payload_workspace(
    repos: list[workspace_mod.WorkspaceRepo],
    active_name: str | None,
) -> dict:
    return workspace_mod.collect_workspace_summary(repos, active_name=active_name)


def _payload_task(
    repo_root: Path, cfg: config.Config, task_id: str, *, usage_data: dict | None = None,
    all_sheets: list[Sheet] | None = None, task: Sheet | None = None,
) -> dict:
    cli = _cli()
    sheet = task if task is not None else cli._load_task(repo_root, task_id)
    if all_sheets is None:
        all_sheets = cli._load_tasks(repo_root)
    if sheet.base and sheet.branch and gitops.branch_exists(sheet.branch, cwd=repo_root):
        payload = cli._review_payload(
            sheet, cfg, repo_root, lang="en", usage_data=usage_data, with_events=True, all_sheets=all_sheets,
        )
    else:
        # An empty right side in "target..." would silently compare the main
        # checkout's HEAD. Never attribute those changes to an unrelated sheet.
        record = cli._review_record(sheet, cfg, repo_root, all_sheets, usage_data)
        info = dict(
            record, denied=[], outside=[], uncommitted=[], conflicts=[], mergeable=[],
            drift=[], missing_reason="task branch unavailable",
        )
        payload = render.build_review_json(info, lang="en")
        payload.update(history_only=True, events=record["events"])
    payload["body"] = sheet.body or ""
    payload["allow"] = list(sheet.allow or [])
    payload["deny"] = list(sheet.deny or [])
    payload["depends"] = list(sheet.depends or [])
    payload["blocks"] = sorted(
        other.id for other in all_sheets if task_id in (other.depends or [])
    )
    runners_map, _errs = runner.configured_runners(cfg)
    payload["has_runner"] = bool(runners_map.get(sheet.agent))
    payload["last_agent_run"] = runner.last_run_record(repo_root, task_id)
    issue, issue_url = _extract_issue_meta(sheet)
    payload["issue"] = issue
    payload["issue_url"] = issue_url
    if pr_url := _pull_request_url(sheet):
        payload["pr_url"] = pr_url
    return payload


def _payload_diff(
    repo_root: Path, cfg: config.Config, task_id: str, *, file_path: str | None = None
) -> dict:
    sheet = _cli()._load_task(repo_root, task_id)
    return diffview.task_diff(repo_root, cfg, sheet, file_path=file_path)


def _payload_run_log(
    repo_root: Path, task_id: str, *, running: bool = False
) -> dict:
    _cli()._load_task(repo_root, task_id)
    payload = runner.read_last_run_log(repo_root, task_id)
    payload["running"] = bool(running) or bool(payload.get("running"))
    return payload


def _payload_pr(
    repo_root: Path, cfg: config.Config, task_id: str, *, lang: str = "en"
) -> dict:
    sheet = _cli()._load_task(repo_root, task_id)
    chosen = lang if lang in ("en", "zh") else "en"
    return pr.build_pr(repo_root, cfg, sheet, include_notes=True, lang=chosen)


def _payload_templates(cfg: config.Config) -> dict:
    templates, errors = config.configured_templates(cfg)
    return {
        "templates": [templates[name].to_dict() for name in sorted(templates)],
        "errors": errors,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _payload_archive(
    repo_root: Path, cfg: config.Config, sheets: list[Sheet]
) -> dict[str, Any]:
    plan = archive.collect_archive_candidates(repo_root, cfg, sheets)
    archived = archive.list_archived(repo_root)
    return {
        "candidates": plan["candidates"],
        "skipped": plan["skipped"],
        "archived": archived,
        "count": len(archived),
        "candidate_count": len(plan["candidates"]),
    }


def _payload_runners(cfg: config.Config) -> dict[str, Any]:
    runners_map, _errors = runner.configured_runners(cfg)
    configured = [
        {
            "agent": name,
            "timeout": spec.timeout,
            "has_command": bool(spec.command),
            **({"protocol": "agy"} if spec.protocol == "agy" else {}),
        }
        for name, spec in sorted(runners_map.items())
    ]
    return {
        "configured": configured,
        "presets": sorted(runner.PRESETS.keys()),
    }


def _payload_batch_sync_preview(
    repo_root: Path, cfg: config.Config, sheets: list[Sheet]
) -> dict[str, Any]:
    """Read-only dry-run sync prediction across active tasks against ``cfg.target``."""
    active = [s for s in sheets if s.status in checks.ACTIVE_STATUSES]
    preview = checks.batch_sync_preview(
        repo_root, cfg, active, require_worktree=False
    )
    results = [
        {
            "id": item["id"],
            "branch": item["branch"],
            "ahead": item["ahead"],
            "behind": item["behind"],
            "state": item["state"],
            "conflicts": sorted(set(item["conflicts"])),
        }
        for item in preview
    ]
    return {
        "target": cfg.target,
        "total": len(results),
        "clean": sum(1 for item in results if item["state"] == "clean"),
        "conflicts": sum(1 for item in results if item["state"] == "conflict"),
        "up_to_date": sum(1 for item in results if item["state"] == "up_to_date"),
        "results": results,
    }


def _payload_stats(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    since_raw: str | None = None,
    agent: str | None = None,
    include_tokens: bool = False,
    paused: bool = False,
) -> dict:
    since_ts = None
    if since_raw:
        since_ts = _cli()._parse_since(since_raw)
    if paused:
        summary = stats.summarize(
            repo_root,
            sheets,
            since=since_ts,
            agent=agent or None,
            cfg=None,
        )
        summary["budgets"] = []
    else:
        summary, budget_entries = stats.summarize_with_budgets(
            repo_root,
            cfg,
            sheets,
            since=since_ts,
            agent=agent or None,
            include_tokens=include_tokens,
        )
        summary["budgets"] = budget_entries
    summary["generated_at"] = datetime.now(timezone.utc).isoformat()
    return summary


def _task_prompt(
    repo_root: Path, cfg: config.Config, task_id: str, *, lang: str = "en"
) -> dict:
    cli = _cli()
    sheet = cli._load_task(repo_root, task_id)
    if not sheet.branch:
        raise AtbError(f"task {task_id} has no branch; run 'atb start' first")
    worktree = checks.resolve_worktree(cfg, sheet)
    chosen = lang if lang in ("en", "zh") else "en"
    text = prompts.render_prompt(
        sheet, str(worktree), sheet.branch, sheet.test or cfg.test, lang=chosen
    )
    return {"id": task_id, "lang": chosen, "text": text}


def _payload_events(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    day: str | None,
    days: int | None,
    task_id: str | None,
) -> dict:
    """Every task's history events, filtered to a local day or a day range."""
    items: list[dict[str, Any]] = []
    if task_id is not None:
        selected = [sheet for sheet in sheets if sheet.id == task_id]
        if not selected:
            raise AtbError(f"task {task_id!r} not found")
        sheets = selected

    if day is not None:
        wanted = {day}
    elif days is not None:
        if not (_MIN_EVENTS_DAYS <= days <= _MAX_EVENTS_DAYS):
            raise ValueError(
                f"days must be between {_MIN_EVENTS_DAYS} and {_MAX_EVENTS_DAYS}"
            )
        today = datetime.now().astimezone()
        wanted = {
            (today - timedelta(offset)).strftime("%Y-%m-%d")
            for offset in range(days)
        }
    else:
        wanted = None

    if len(sheets) > 1:
        collected_by_id = history.collect_tasks_history(
            repo_root, cfg, sheets, skip_errors=True
        )
    else:
        collected_by_id = {}
        for sheet in sheets:
            try:
                collected_by_id[sheet.id] = history.collect_task_history(
                    repo_root, cfg, sheet
                )
            except (AtbError, OSError):
                continue  # one unreadable task must not break the timeline

    for sheet in sheets:
        collected = collected_by_id.get(sheet.id)
        if collected is None:
            continue
        for event in collected["events"]:
            if event.get("kind") not in (
                "status", "test", "rework", "merge", "note"
            ):
                continue
            if wanted is not None:
                stamp = _parse_iso_local(event.get("timestamp"))
                if stamp is None or stamp.strftime("%Y-%m-%d") not in wanted:
                    continue
            items.append({
                "task": sheet.id,
                "title": sheet.title,
                "agent": sheet.agent,
                "kind": event["kind"],
                "timestamp": event.get("timestamp"),
                "time_local": event.get("time_local"),
                "text": event.get("text", ""),
                "from": event.get("from"),
                "to": event.get("to"),
                "exit_code": event.get("exit_code"),
                "commit": event.get("commit"),
                "by": event.get("by"),
                "note": event.get("note"),
            })
    items.sort(key=lambda item: item.get("timestamp") or "")
    if day is not None:
        range_info = {"from": day, "to": day, "days": 1}
    elif days is not None:
        range_info = {
            "from": min(wanted),
            "to": max(wanted),
            "days": max(1, days),
        }
    else:
        range_info = {"from": None, "to": None, "days": None}
    return {"events": items, "count": len(items), "range": range_info}


def _parse_iso_local(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    raw = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone()
    except (ValueError, OverflowError, OSError):
        return None


def _payload_sessions(
    repo_root: Path | None, cfg: config.Config | None, sheets: list[Sheet],
    since_spec: str | None, adapter: str | None,
    *,
    redact: bool = False,
) -> dict:
    """The same data ``atb sessions --json`` prints (accelerated via parse cache)."""
    cli = _cli()
    since, spec = cli._parse_sessions_since(since_spec)
    if not config.sessions_enabled(cfg):
        return {
            "since": since.isoformat(),
            "since_spec": spec,
            "redacted": bool(redact),
            "adapters": [],
            "sessions": [],
            "unmapped": 0,
            "disabled": True,
        }
    sessions, entries = cli._collect_sessions(since, adapter)
    if cfg is None:
        worktrees, branches = [], {}
    else:
        worktrees, branches = cli._session_task_maps(cfg, sheets)
    rows = []
    for session in sessions:
        task_id = cli._map_session_to_task(session, worktrees, branches)
        rows.append(cli._session_to_row(session, task_id, redact=redact))
    rows.sort(
        key=lambda row: row["last_active_at"] or row["started_at"] or "",
        reverse=True,
    )
    return {
        "since": since.isoformat(),
        "since_spec": spec,
        "redacted": bool(redact),
        "adapters": entries,
        "sessions": rows,
        "unmapped": sum(1 for row in rows if not row["mapped"]),
    }


_WORKTREE_ID_RE = re.compile(r"^W[1-9][0-9]*$")
_FINDING_ID_RE = re.compile(r"^[0-9a-f]{20}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_MAX_ADOPT_TITLE_CHARS = 200
_MAX_ADOPT_AGENT_CHARS = 64


def _resolve_scan_target(repo_root: Path, cfg: config.Config | None) -> str | None:
    """Use the board's configured target branch when it exists in Git."""
    if cfg is None or not cfg.target:
        return None
    branch = cfg.target.removeprefix("refs/heads/")
    if branch and gitops.branch_exists(branch, cwd=repo_root):
        return branch
    return None


def _payload_scan(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    file_filter: str | None = None,
    include_lines: bool = True,
    demo: bool = False,
) -> dict[str, Any]:
    """Build live worktree scan, line-range overlap, and adoptability payload.

    Never exposes server-resolved host worktree root paths (only safe checkout
    basenames).
    """
    if file_filter is not None:
        try:
            scan.validate_file(file_filter)
        except AtbError as exc:
            raise AtbError(f"invalid file: {exc}") from exc

    worktree_paths: dict[str, str] = {}
    data = scan.collect_scan(
        repo_root,
        target=_resolve_scan_target(repo_root, cfg),
        lines=include_lines,
        file=file_filter,
        with_tasks=True,
        sample=demo,
        worktree_paths=worktree_paths,
    )

    by_branch: dict[str, Sheet] = {}
    by_path: dict[Path, Sheet] = {}
    for sheet in sheets:
        if sheet.status not in ("todo", "doing", "review", "rework"):
            continue
        if sheet.branch:
            by_branch[sheet.branch.removeprefix("refs/heads/")] = sheet
        try:
            by_path[checks.resolve_worktree(cfg, sheet).resolve()] = sheet
        except OSError:
            pass

    main_path = (
        Path(worktree_paths["W1"]).resolve()
        if "W1" in worktree_paths
        else repo_root.resolve()
    )
    target_branch = cfg.target.removeprefix("refs/heads/")

    for row in data["worktrees"]:
        branch = row.get("branch")
        wt_raw = worktree_paths.get(row["id"])
        wt_resolved: Path | None = None
        if wt_raw:
            try:
                wt_resolved = Path(wt_raw).resolve()
            except OSError:
                wt_resolved = None
        matched = (by_branch.get(branch) if branch else None) or (
            by_path.get(wt_resolved) if wt_resolved is not None else None
        )
        row["task_id"] = matched.id if matched else None
        row["task_title"] = matched.title if matched else None
        row["task_status"] = matched.status if matched else None
        row["task_agent"] = matched.agent if matched else None

        if row["id"] == "W1" or (wt_resolved is not None and wt_resolved == main_path):
            adoptable, adopt_reason = False, "main"
        elif row.get("error"):
            adoptable, adopt_reason = False, str(row["error"])
        elif matched is not None:
            adoptable, adopt_reason = False, "tracked"
        elif not branch:
            adoptable, adopt_reason = False, "detached"
        elif branch == target_branch:
            adoptable, adopt_reason = False, "target_branch"
        elif wt_resolved is None:
            adoptable, adopt_reason = False, "scan_incomplete"
        else:
            adoptable, adopt_reason = True, None
        row["adoptable"] = adoptable
        row["adopt_reason"] = adopt_reason

    reviews = data.get("reviews", [])
    for item in reviews:
        item["location_en"] = handoff.location(item, "en")
        item["location_zh"] = handoff.location(item, "zh")

    counts = scan.summary_counts(data)
    counts["conflicts"] = counts["conflicting_pairs"]
    counts["pending"] = counts["pending_pairs"]
    counts["mergeable"] = counts["mergeable_pairs"]
    counts["unmerged"] = counts["unmerged_worktrees"]
    counts["tracked"] = sum(1 for r in data["worktrees"] if r.get("task_id"))
    counts["adoptable"] = sum(1 for r in data["worktrees"] if r.get("adoptable"))

    return {
        "target": data["target"],
        "counts": counts,
        "exit_code": scan.exit_code(data, "conflict"),
        "demo": bool(demo),
        "worktrees": data["worktrees"],
        "reviews": reviews,
        "unreviewed": data.get("unreviewed", 0),
        "errors": data.get("errors", []),
        "generated_at": data["generated_at"],
    }


def _payload_handoff(
    repo_root: Path,
    cfg: config.Config | None = None,
    *,
    finding: str,
    file_path: str,
    owner: str | None = None,
    lang: str = "en",
    demo: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Revalidate one scan finding against live Git state and draft a handoff."""
    if not isinstance(finding, str) or not _FINDING_ID_RE.fullmatch(finding):
        return 400, {"error": "invalid finding id"}
    try:
        scan.validate_file(file_path)
    except AtbError:
        return 400, {"error": "invalid file path"}
    clean_owner: str | None = None
    if owner is not None and owner != "":
        if not isinstance(owner, str) or not _WORKTREE_ID_RE.fullmatch(owner):
            return 400, {"error": "invalid owner"}
        clean_owner = owner
    if lang not in ("en", "zh"):
        return 400, {"error": "invalid lang: must be en or zh"}

    data = scan.collect_scan(
        repo_root,
        target=_resolve_scan_target(repo_root, cfg),
        lines=True,
        file=file_path,
        with_tasks=True,
        sample=demo,
    )
    try:
        result = handoff.find_draft(data, finding, clean_owner, lang)
    except AtbError as exc:
        msg = str(exc)
        if msg.startswith("Owner must be"):
            return 400, {"error": msg}
        return 409, {"error": msg, "stale": True}
    return 200, {**result, "file": file_path, "lang": lang}


_MCP_UI_CLIENTS: tuple[str, ...] = (
    "claude",
    "codex",
    "cursor",
    "opencode",
    "opencode-v1",
    "antigravity",
)

_ABS_HOST_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s'\"`=({\[]))"
    r"(?:"
    r"[A-Za-z]:[\\/][^\s'\"`),;\]}]+"
    r"|\\\\[^\s'\"`),;\]}]+"
    r"|/(?!api/v\d+/)[^\s'\"`),;\]}]+"
    r")"
)


def _doctor_replacements(
    repo_root: Path,
    cfg: config.Config | None,
    sheets: list[Sheet] | None = None,
    *,
    demo: bool = False,
    worktree_entries: list[dict[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """Build longest-first host-path replacements for doctor API diagnostics."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(path: Path | None, label: str) -> None:
        if path is None:
            return
        candidates = [path]
        try:
            resolved = path.resolve()
            if resolved != path:
                candidates.append(resolved)
        except OSError:
            pass
        for cand in candidates:
            for text in (str(cand), cand.as_posix()):
                if text and text not in ("/", "\\", ".") and text not in seen:
                    seen.add(text)
                    pairs.append((text, label))

    if cfg is not None:
        try:
            _add(config.resolve_worktree_root(cfg, repo_root), "<worktree-root>")
        except OSError:
            pass
        for sheet in sheets or ():
            try:
                _add(checks.resolve_worktree(cfg, sheet), f"<worktree:{sheet.id}>")
            except (OSError, ValueError):
                pass
    try:
        entries = (
            worktree_entries
            if worktree_entries is not None
            else gitops.worktree_list(cwd=repo_root)
        )
        for entry in entries:
            wt_path = entry.get("path")
            if wt_path:
                p = Path(wt_path)
                if p.resolve() != repo_root.resolve():
                    _add(p, f"<worktree:{p.name}>")
    except (GitError, OSError):
        pass
    _add(repo_root, ".")
    if demo:
        _add(repo_root.parent, "<demo-root>")
    for env_key in _ADAPTER_ENV_KEYS:
        env_val = os.environ.get(env_key)
        if env_val and (os.sep in env_val or "/" in env_val):
            _add(Path(env_val), "<adapter-home>")
    try:
        _add(Path.home(), "~")
    except RuntimeError:
        pass
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


def _sanitize_doctor_text(
    text: str | None, replacements: list[tuple[str, str]]
) -> str | None:
    if text is None:
        return None
    out = str(text)
    for raw, label in replacements:
        if raw in out:
            out = out.replace(raw, label)
    out = _ABS_HOST_PATH_RE.sub("<path>", out)
    return out


def _payload_doctor(
    repo_root: Path,
    cfg: config.Config | None = None,
    sheets: list[Sheet] | None = None,
    *,
    demo: bool = False,
) -> dict[str, Any]:
    """Run read-only repository & adapter health checks in a single pass."""
    worktree_entries: list[dict[str, str]] = []
    raw, exit_code, loaded_cfg, loaded_sheets = doctor._run_doctor_with_context(
        repo_root, worktrees_out=worktree_entries,
    )
    if cfg is None:
        cfg = loaded_cfg
    if sheets is None:
        sheets = loaded_sheets
    replacements = _doctor_replacements(
        repo_root,
        cfg,
        sheets,
        demo=demo,
        worktree_entries=worktree_entries if loaded_cfg is not None else None,
    )
    checks_out: list[dict[str, Any]] = []
    adapters_out: list[dict[str, Any]] = []
    ok_count = info_count = warn_count = fail_count = 0

    for item in raw.get("checks", []):
        status = str(item.get("status") or "OK")
        if status == "FAIL":
            fail_count += 1
        elif status == "WARN":
            warn_count += 1
        elif status == "INFO":
            info_count += 1
        else:
            ok_count += 1
        entry = {
            "name": str(item.get("name") or ""),
            "status": status,
            "message": _sanitize_doctor_text(item.get("message"), replacements) or "",
            "hint": _sanitize_doctor_text(item.get("hint"), replacements),
        }
        if entry["name"].startswith("adapter:"):
            entry["name"] = entry["name"][len("adapter:"):]
            adapters_out.append(entry)
        else:
            checks_out.append(entry)

    return {
        "status": raw.get("status", "OK"),
        "exit_code": int(exit_code),
        "demo": bool(demo),
        "counts": {
            "ok": ok_count,
            "info": info_count,
            "warn": warn_count,
            "fail": fail_count,
            "total": ok_count + info_count + warn_count + fail_count,
        },
        "checks": checks_out,
        "adapters": adapters_out,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _payload_mcp_config(
    *,
    client: str = "claude",
    read_only: bool = False,
    scan_only: bool = False,
    demo: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Render portable, copy-ready MCP client config snippet (strictly read-only)."""
    from . import mcp_scan, mcp_server

    chosen = (client or "claude").strip().lower()
    if chosen not in _MCP_UI_CLIENTS:
        return 400, {"error": "invalid client"}

    effective_scan_only = bool(demo or scan_only)
    effective_read_only = bool(read_only or effective_scan_only)
    snippet = mcp_server.format_client_config(
        chosen,
        None,
        read_only=bool(read_only),
        scan_only=bool(scan_only),
        sample=bool(demo),
    )

    tools = mcp_scan.tools(effective_scan_only)
    if not effective_scan_only:
        tools.extend(mcp_server._READ_ONLY_TOOLS)
    if not effective_read_only:
        tools.extend(mcp_server._WRITE_TOOLS)

    return 200, {
        "client": chosen,
        "clients": list(_MCP_UI_CLIENTS),
        "read_only": False if demo else bool(read_only),
        "scan_only": False if demo else bool(scan_only),
        "demo": bool(demo),
        "tool_count": len(tools),
        "prompt_count": 1,
        "snippet": snippet,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# --------------------------------------------------------------------------- #
# interactive write actions (loopback + CSRF token protected, never pushes)
# --------------------------------------------------------------------------- #

def _clean_str_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        if "\x00" in value:
            raise AtbError(f"{field} must not contain NUL bytes")
        raw_items: list[Any] = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    elif isinstance(value, list):
        raw_items = value
    else:
        raise AtbError(f"{field} must be a list of strings")
    out: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            raise AtbError(f"{field} entries must be strings")
        if "\x00" in item:
            raise AtbError(f"{field} entries must not contain NUL bytes")
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in item):
            raise AtbError(f"{field} entries must not contain control characters")
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


def _clean_str_field(
    data: dict[str, Any],
    key: str,
    *,
    required: bool = False,
    allow_control: bool = False,
    default: str = "",
) -> str:
    if key not in data or data[key] is None:
        if required:
            raise AtbError(f"{key} is required")
        return default
    raw = data[key]
    if not isinstance(raw, str):
        raise AtbError(f"{key} must be a string")
    if "\x00" in raw:
        raise AtbError(f"{key} must not contain NUL bytes")
    if not allow_control and any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in raw):
        raise AtbError(f"{key} must not contain control characters")
    cleaned = raw.strip() if not allow_control else raw
    if required and not cleaned.strip():
        raise AtbError(f"{key} is required")
    return cleaned


def _dedup_list(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _action_create_task(repo_root: Path, cfg: config.Config, data: dict[str, Any]) -> tuple[int, dict]:
    if "test" in data:
        return 400, {"error": _CUSTOM_TEST_DENIED_MSG}

    cli = _cli()
    title = _clean_str_field(data, "title", required=True)

    tpl: config.TaskTemplate | None = None
    tpl_name = _clean_str_field(data, "template")
    if tpl_name:
        templates_map, _tpl_errs = config.configured_templates(cfg)
        tpl = templates_map.get(tpl_name)
        if tpl is None:
            raise AtbError(f"unknown task template {tpl_name!r}")

    agent = _clean_str_field(data, "agent") or (tpl.agent if tpl else "")
    if not agent:
        raise AtbError("agent is required")

    allow = _clean_str_list(data.get("allow"), "allow") if "allow" in data and data.get("allow") is not None else (list(tpl.allow) if tpl else [])
    deny = _clean_str_list(data.get("deny"), "deny") if "deny" in data and data.get("deny") is not None else (list(tpl.deny) if tpl else [])
    depends = _dedup_list(_clean_str_list(data.get("depends"), "depends"))
    raw_body = _clean_str_field(data, "body", allow_control=True) if "body" in data and data.get("body") is not None else None
    if raw_body is not None and raw_body.strip():
        body = normalize_body(raw_body)
    elif tpl and tpl.body.strip():
        body = normalize_body(tpl.body)
    else:
        body = TEMPLATE_BODY
    test_cmd = tpl.test if tpl else ""

    raw_issue = data.get("issue")
    issue_val: str | None = None
    if raw_issue is not None:
        if not isinstance(raw_issue, str):
            return 400, {"error": "issue must be a string"}
        cleaned_issue = raw_issue.strip()
        if len(cleaned_issue) > _MAX_ISSUE_REF_CHARS:
            return 400, {
                "error": f"issue must be at most {_MAX_ISSUE_REF_CHARS} characters"
            }
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned_issue):
            return 400, {"error": "issue must not contain control characters"}
        if cleaned_issue:
            issue_val = cleaned_issue

    raw_issue_url = data.get("issue_url")
    issue_url_val: str | None = None
    if raw_issue_url is not None:
        if not isinstance(raw_issue_url, str):
            return 400, {"error": "issue_url must be a string"}
        cleaned_url = raw_issue_url.strip()
        if cleaned_url:
            sanitized_url = _sanitize_github_issue_url(cleaned_url)
            if sanitized_url is None:
                return 400, {
                    "error": (
                        "issue_url must be a valid "
                        "https://github.com/<owner>/<repo>/issues/<n> URL"
                    )
                }
            issue_url_val = sanitized_url

    tasks_dir = cli._tasks_dir(repo_root)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    archived_statuses = load_archived_statuses(repo_root) if depends else {}
    for dep in depends:
        if not cli._TASK_ID_RE.fullmatch(dep):
            raise AtbError(f"dependency task {dep!r} not found")
        dep_path = tasks_dir / f"{dep}.md"
        if os.path.lexists(dep_path):
            if dep_path.is_symlink() or not dep_path.is_file():
                raise AtbError(f"dependency task {dep!r} not found")
        elif dep not in archived_statuses:
            raise AtbError(f"dependency task {dep!r} not found")

    existing_ids = [s.id for s in cli._load_tasks(repo_root)]
    extra: dict[str, Any] = {}
    if issue_val is not None:
        extra["issue"] = issue_val
    if issue_url_val is not None:
        extra["issue_url"] = issue_url_val

    created_at = datetime.now(timezone.utc)

    def _factory(task_id: str) -> Sheet:
        candidate = Sheet(
            id=task_id,
            title=title,
            agent=agent,
            status="todo",
            allow=allow,
            deny=deny,
            depends=depends,
            test=test_cmd,
            created=created_at,
            body=body,
            extra=dict(extra),
        )
        cli._dump_checked(candidate)
        return candidate

    sheet, _path = storage.create_task_sheet(
        repo_root, _factory, prefix=cfg.id_prefix
    )
    task_id = sheet.id

    lint_issues = lint.lint_sheet(
        sheet,
        repo_root,
        known_ids=set(existing_ids) | set(archived_statuses) | {task_id},
        id_prefix=cfg.id_prefix,
    )
    return 201, {
        "task": to_dict(sheet),
        "lint": {
            "ok": not any(item.level == "error" for item in lint_issues),
            "issues": [item.to_dict() for item in lint_issues],
        },
    }


def _load_task_with_revision(repo_root: Path, task_id: str) -> tuple[Sheet, Path, str]:
    """Load a task sheet and its exact byte SHA-256 revision from one read."""
    cli = _cli()
    if not isinstance(task_id, str) or not cli._TASK_ID_RE.fullmatch(task_id):
        raise AtbError("invalid task id")
    board_dir = repo_root / ".taskboard"
    tasks_dir = cli._tasks_dir(repo_root)
    try:
        if storage._is_linked(board_dir) or storage._is_linked(tasks_dir):
            raise AtbError(f"task {task_id!r} not found")
        path = tasks_dir / f"{task_id}.md"
        if storage._is_linked(path):
            raise AtbError(f"task {task_id!r} not found")
        resolved_repo = repo_root.resolve()
        resolved_root = tasks_dir.resolve()
        resolved_path = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise SheetError(f"{task_id}.md: cannot read task sheet") from exc
    if not resolved_root.is_relative_to(resolved_repo) or not resolved_path.is_relative_to(resolved_root):
        raise AtbError(f"task {task_id!r} not found")
    if not path.is_file():
        raise AtbError(f"task {task_id!r} not found")
    try:
        raw = storage._read_regular_bytes(path)
    except FileNotFoundError as exc:
        raise AtbError(f"task {task_id!r} not found") from exc
    except OSError as exc:
        raise SheetError(f"{path.name}: cannot read task sheet") from exc
    revision = hashlib.sha256(raw).hexdigest()
    try:
        sheet = parse(raw.decode("utf-8"))
    except SheetError as exc:
        raise SheetError(f"{path.name}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise SheetError(f"{path.name}: cannot read task sheet") from exc
    if sheet.id != task_id:
        raise SheetError(
            f"{path.name}: task id mismatch: expected {task_id!r}, found {sheet.id!r}"
        )
    return sheet, path, revision


def _parse_bool(data: dict[str, Any], key: str, default: bool = False) -> bool:
    """Strictly parse an optional JSON boolean flag; reject null, strings, and ints."""
    if key not in data:
        return default
    val = data[key]
    if not isinstance(val, bool):
        raise AtbError(f"{key} must be a boolean")
    return val


def _action_start_task(
    repo_root: Path,
    cfg: config.Config,
    task_id: str,
    data: dict[str, Any],
    *,
    base_ref: str | None = None,
) -> tuple[int, dict]:
    cli = _cli()
    cli._require_commits(repo_root)
    sheet, sheet_path, expected_revision = _load_task_with_revision(repo_root, task_id)
    tasks_dir = cli._tasks_dir(repo_root)

    if sheet.status not in ("todo", "rework"):
        raise AtbError(
            f"task {task_id} has status {sheet.status!r}; only 'todo' or 'rework' can start"
        )

    force = _parse_bool(data, "force", False)
    archived_statuses = load_archived_statuses(repo_root) if sheet.depends else {}
    unmet: list[str] = []
    for dep in sheet.depends:
        if not cli._TASK_ID_RE.fullmatch(dep):
            unmet.append(dep)
            continue
        dep_path = tasks_dir / f"{dep}.md"
        if os.path.lexists(dep_path):
            try:
                if storage._is_linked(dep_path) or not dep_path.is_file():
                    unmet.append(dep)
                    continue
            except OSError:
                unmet.append(dep)
                continue
        else:
            if archived_statuses.get(dep) != "done":
                unmet.append(dep)
            continue
        try:
            dep_sheet = parse(storage._read_regular_bytes(dep_path).decode("utf-8"))
        except (AtbError, UnicodeDecodeError, OSError):
            unmet.append(dep)
            continue
        if dep_sheet.status != "done":
            unmet.append(dep)
    if unmet and not force:
        raise CheckError(f"task {task_id} depends on unfinished task(s): {', '.join(unmet)}")

    if base_ref:
        base = gitops.rev_parse(base_ref, cwd=repo_root)
    elif sheet.base:
        base = sheet.base
    else:
        base = gitops.rev_parse(cfg.target, cwd=repo_root)
    branch = sheet.branch or cli._render_branch(
        cfg.branch_pattern, sheet.agent, slugify(sheet.title, sheet.id)
    )
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)

    created_worktree = False
    if sheet.status == "todo":
        if gitops.branch_exists(branch, cwd=repo_root):
            raise AtbError(f"branch {branch!r} already exists")
        if worktree.exists():
            raise AtbError(f"worktree path for {sheet.id} already exists")
        gitops.worktree_add(worktree, branch, base, cwd=repo_root)
        created_worktree = True
    elif not worktree.exists():
        raise AtbError(f"worktree for {sheet.id} does not exist (cannot rework)")

    sheet.base = base
    sheet.branch = branch
    sheet.status = "doing"
    try:
        storage.update_task_sheet(
            sheet_path, sheet, expected_revision=expected_revision
        )
    except BaseException:
        if created_worktree:
            try:
                gitops.worktree_remove(worktree, cwd=repo_root)
            except GitError:
                pass
            try:
                gitops.branch_delete(branch, cwd=repo_root)
            except GitError:
                pass
        raise
    return 200, {
        "id": sheet.id,
        "status": sheet.status,
        "base": base,
        "branch": branch,
    }


@gitops.per_worktree()
def _action_check_task(
    repo_root: Path,
    cfg: config.Config,
    task_id: str,
    data: dict[str, Any],
    *,
    write_lock: threading.Lock | None = None,
    sheet: Sheet | None = None,
    branches: dict[str, dict] | None = None,
    target_tip: str | None = None,
    commits_verified: bool = False,
) -> tuple[int, dict]:
    cli = _cli()
    run_tests = _parse_bool(data, "run_tests", False)
    strict = _parse_bool(data, "strict", False)
    if not commits_verified:
        cli._require_commits(repo_root)
    if sheet is None:
        sheet = cli._load_task(repo_root, task_id)
    if not sheet.base or not sheet.branch:
        raise AtbError(f"task {task_id} is not started yet")

    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    present = worktree.is_dir()
    if present and (strict or run_tests):
        checks.require_task_worktree(repo_root, worktree, sheet.branch)
    branch_entry = None
    if branches is not None:
        branch_ref = checks.resolve_snapshot_local_branch(
            sheet.branch, branches, repo_root, allow_full_ref=False
        )
        if branch_ref is not None:
            branch_entry = branches[branch_ref[0]]
    if branch_entry is not None:
        ahead, behind = checks.snapshot_counts(
            branch_entry, target_tip or "", sheet.base, repo_root, gitops.rev_list_count
        )
        committed = checks.snapshot_committed(
            branch_entry, target_tip or "", sheet.base, ahead, repo_root
        )
    else:
        committed = checks.task_committed(sheet, cfg, repo_root)
        ahead, behind = checks.task_ahead_behind(sheet, cfg, repo_root)
    uncommitted = checks.task_uncommitted(sheet, cfg, repo_root=repo_root) if present else []
    all_paths = cli._dedup(committed + uncommitted)
    classification = scope.classify(all_paths, sheet.allow, sheet.deny)
    denied = [p for p in all_paths if classification[p] == "denied"]
    outside = [p for p in all_paths if classification[p] == "outside"]

    ok = not (denied or outside)
    test_result: dict | None = None
    test_skipped: str | None = None
    if run_tests:
        if not present:
            raise AtbError(f"worktree for {task_id} does not exist")
        command = checks.effective_test_command(sheet, cfg)
        if not command:
            test_skipped = "no test command configured"
        else:
            expected_head = (
                branch_entry["tip"]
                if branch_entry is not None
                else gitops.rev_parse(f"refs/heads/{sheet.branch}", cwd=repo_root)
            )
            identity = dict(
                repo_root=repo_root,
                expected_branch=sheet.branch,
                expected_head=expected_head,
            )
            if cfg.isolate_home:
                test_result, home_files = cli._run_test_isolated(
                    command, worktree, cfg.test_timeout, **identity
                )
                test_result["home_writes"] = bool(home_files)
                test_result["home_files"] = home_files[:20]
                test_result["home_files_more"] = max(0, len(home_files) - 20)
            else:
                test_result = cli._run_test(
                    command, worktree, cfg.test_timeout, **identity
                )
            if write_lock is not None:
                with write_lock:
                    cli._append_run(repo_root, sheet.id, command, test_result)
            else:
                cli._append_run(repo_root, sheet.id, command, test_result)
            if test_result["exit_code"] != 0 or test_result.get("home_writes"):
                ok = False

    if strict and (uncommitted or not present):
        ok = False

    payload: dict[str, Any] = {
        "id": sheet.id,
        "ahead": ahead,
        "behind": behind,
        "changed_files": len(all_paths),
        "denied": denied,
        "outside": outside,
        "uncommitted": uncommitted,
        "ok": ok,
    }
    if not present and strict:
        payload["missing_worktree"] = True
    if test_result is not None:
        payload["test"] = test_result
    if test_skipped is not None:
        payload["test_skipped"] = test_skipped
    return 200, payload


def _action_add_note(
    repo_root: Path, cfg: config.Config, task_id: str, data: dict[str, Any]
) -> tuple[int, dict]:
    cli = _cli()
    sheet = cli._load_task(repo_root, task_id)
    text = _clean_str_field(data, "text", allow_control=True).strip()
    if not text:
        raise AtbError("note text is required")
    by = _clean_str_field(data, "by") or sheet.agent or "coordinator"
    entry = notes.append_note(repo_root, sheet.id, text, by=by)
    return 201, {"id": sheet.id, "note": entry}


def _action_review_task(
    repo_root: Path, cfg: config.Config, task_id: str
) -> tuple[int, dict]:
    cli = _cli()
    cli._require_commits(repo_root)
    sheet, sheet_path, expected_revision = _load_task_with_revision(repo_root, task_id)
    if not sheet.base or not sheet.branch:
        raise AtbError(f"task {task_id} is not started yet")
    if sheet.status in ("doing", "rework"):
        sheet.status = "review"
        storage.update_task_sheet(
            sheet_path, sheet, expected_revision=expected_revision
        )
    return 200, _payload_task(repo_root, cfg, task_id)


def _action_rework_task(
    repo_root: Path, cfg: config.Config, task_id: str, data: dict[str, Any]
) -> tuple[int, dict]:
    sheet, sheet_path, expected_revision = _load_task_with_revision(repo_root, task_id)
    if sheet.status not in ("doing", "review", "rework"):
        raise AtbError(
            f"task {task_id} has status {sheet.status!r}; "
            "only doing/review/rework can be sent to rework"
        )
    note = _clean_str_field(data, "note", allow_control=True).strip()
    if not note:
        raise AtbError("rework note is required")
    timestamp = datetime.now(timezone.utc).isoformat()
    sheet.status = "rework"
    sheet.body = append_rework_note(sheet.body, note, timestamp)
    storage.update_task_sheet(
        sheet_path, sheet, expected_revision=expected_revision
    )
    return 200, {"id": sheet.id, "status": "rework", "note": note}


@gitops.per_worktree()
def _action_done_task(
    repo_root: Path, cfg: config.Config, task_id: str, data: dict[str, Any]
) -> tuple[int, dict]:
    cli = _cli()
    cli._require_commits(repo_root)
    sheet, sheet_path, expected_revision = _load_task_with_revision(repo_root, task_id)
    merge = _parse_bool(data, "merge", True)
    clean = _parse_bool(data, "clean", False)
    force = _parse_bool(data, "force", False)

    if clean and not merge:
        raise AtbError("clean requires merge=true")
    if sheet.status == "review":
        pass
    elif sheet.status == "doing" and force:
        pass
    else:
        raise AtbError(
            f"task {task_id} has status {sheet.status!r}; only 'review' can be finished"
        )
    if not sheet.base or not sheet.branch:
        raise AtbError(f"task {task_id} has no base/branch")

    if not merge:
        blockers = cli._done_blockers(sheet, cfg, repo_root)
        if blockers:
            return 409, {
                "error": "task is not ready to finish",
                "blockers": [{"code": "check_failed", "message": b} for b in blockers],
            }
        sheet.status = "done"
        sheet.extra["done_at"] = datetime.now(timezone.utc).replace(microsecond=0)
        storage.update_task_sheet(
            sheet_path, sheet, expected_revision=expected_revision
        )
        return 200, {"id": sheet.id, "status": "done", "merged": False, "cleaned": False}

    task_head = gitops.rev_parse(f"refs/heads/{sheet.branch}", cwd=repo_root)
    merge_blockers, merge_warnings = cli._done_readiness(sheet, cfg, repo_root)
    if merge_blockers and not force and cfg.require_ready_for_done:
        return 409, {
            "error": f"task {task_id} is not ready; refusing to merge",
            "blockers": merge_blockers,
            "warnings": merge_warnings,
        }

    if not gitops.is_main_worktree(repo_root):
        raise AtbError("merge must be run from the main worktree")
    clean_worktree: Path | None = None
    if clean:
        clean_worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
        if not clean_worktree.exists():
            raise AtbError(
                f"cannot clean {sheet.id}: worktree does not exist ({clean_worktree})"
            )
        if gitops._same_directory(repo_root, clean_worktree):
            raise AtbError("refusing to remove the invoking checkout")
    target_branch = cfg.target.removeprefix("refs/heads/")
    current = gitops.current_branch(cwd=repo_root)
    if current != target_branch:
        raise AtbError(
            f"merge requires current branch {target_branch!r} (currently on {current!r})"
        )
    target_head = gitops.rev_parse(f"refs/heads/{target_branch}", cwd=repo_root)
    merge_files = gitops.changed_files(target_head, task_head, cwd=repo_root)
    dirty = gitops.uncommitted_files(repo_root)
    overlap = sorted(set(merge_files) & set(dirty))
    if overlap:
        raise AtbError("merge would overwrite uncommitted files: " + ", ".join(overlap))

    if storage.sheet_revision(sheet_path) != expected_revision:
        raise RevisionConflictError(
            f"revision conflict for task {sheet.id}. Reload and retry."
        )
    # Revalidate evidence and merge the exact pinned SHA so concurrent commits cannot slip in.
    evidence = checks.evaluate_test_evidence(repo_root, cfg, sheet)
    if evidence["current_head"] != task_head:
        raise CheckError(
            f"task HEAD changed during readiness checks. Run atb check {sheet.id} --test"
        )
    if not evidence["passed"] and not any(
        b["code"] == "test_not_passed" for b in merge_blockers
    ):
        raise CheckError(
            f"cannot merge: {evidence['reason']}. Run {evidence['next_step']}"
        )
    message = config.format_merge_message(
        cfg.merge_message, branch=sheet.branch, task_id=sheet.id, title=sheet.title
    )
    proc = gitops.merge_no_ff(task_head, message, cwd=repo_root)
    if proc.returncode != 0:
        gitops.merge_abort(cwd=repo_root)
        raise CheckError(f"merge of {sheet.branch!r} into {cfg.target!r} conflicted; aborted")

    cleaned = False
    if clean and clean_worktree is not None:
        if not clean_worktree.exists():
            raise AtbError(
                f"cannot clean {sheet.id}: worktree does not exist ({clean_worktree})"
            )
        if gitops._same_directory(repo_root, clean_worktree):
            raise AtbError("refusing to remove the invoking checkout")
        gitops.worktree_remove(clean_worktree, cwd=repo_root)
        if gitops.branch_exists(sheet.branch, cwd=repo_root):
            gitops.branch_delete(sheet.branch, cwd=repo_root)
        cleaned = True

    sheet.status = "done"
    sheet.extra["done_at"] = datetime.now(timezone.utc).replace(microsecond=0)
    storage.update_task_sheet(
        sheet_path, sheet, expected_revision=expected_revision
    )
    return 200, {
        "id": sheet.id,
        "status": "done",
        "merged": True,
        "cleaned": cleaned,
        "warnings": merge_warnings,
    }


def _has_dep_cycle(graph: dict[str, list[str]], start: str) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in graph.get(node, ()):
            if _dfs(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return _dfs(start)


def _action_edit_task(
    repo_root: Path, cfg: config.Config, task_id: str, data: dict[str, Any]
) -> tuple[int, dict]:
    if "test" in data:
        return 400, {"error": _CUSTOM_TEST_DENIED_MSG}

    cli = _cli()
    sheet, sheet_path, loaded_revision = _load_task_with_revision(repo_root, task_id)
    if sheet.status in ("done", "dropped"):
        raise AtbError(f"cannot edit task {task_id} in status {sheet.status!r}")

    raw_expected = data.get("expected_revision")
    if raw_expected is not None:
        if not isinstance(raw_expected, str) or not raw_expected.strip():
            raise AtbError("expected_revision must be a non-empty string")
        expected_revision = raw_expected.strip()
    else:
        expected_revision = loaded_revision
    all_sheets = cli._load_tasks(repo_root)
    known_ids = {s.id for s in all_sheets} | set(load_archived_statuses(repo_root))

    if "title" in data:
        title = _clean_str_field(data, "title")
        if not title:
            raise AtbError("title must not be empty")
        sheet.title = title
    if "agent" in data:
        agent = _clean_str_field(data, "agent")
        if not agent:
            raise AtbError("agent must not be empty")
        sheet.agent = agent
    if "allow" in data:
        sheet.allow = _clean_str_list(data.get("allow"), "allow")
    if "deny" in data:
        sheet.deny = _clean_str_list(data.get("deny"), "deny")
    if "depends" in data:
        depends = _dedup_list(_clean_str_list(data.get("depends"), "depends"))
        for dep in depends:
            if dep == task_id:
                raise AtbError("task cannot depend on itself")
            if not cli._TASK_ID_RE.fullmatch(dep) or dep not in known_ids:
                raise AtbError(f"dependency task {dep!r} not found")
        dep_graph = {s.id: list(s.depends or []) for s in all_sheets}
        dep_graph[task_id] = depends
        if _has_dep_cycle(dep_graph, task_id):
            raise AtbError("dependency cycle detected")
        sheet.depends = depends
    if "body" in data and data.get("body") is not None:
        raw_body = _clean_str_field(data, "body", allow_control=True)
        sheet.body = normalize_body(raw_body) if raw_body.strip() else TEMPLATE_BODY

    cli._dump_checked(sheet)
    storage.update_task_sheet(
        sheet_path, sheet, expected_revision=expected_revision
    )
    lint_issues = lint.lint_sheet(
        sheet, repo_root, known_ids=known_ids, id_prefix=cfg.id_prefix
    )
    return 200, {
        "task": to_dict(sheet),
        "lint": {
            "ok": not any(item.level == "error" for item in lint_issues),
            "issues": [item.to_dict() for item in lint_issues],
        },
    }


@gitops.per_worktree()
def _action_sync_task(
    repo_root: Path, cfg: config.Config, task_id: str, data: dict[str, Any]
) -> tuple[int, dict]:
    cli = _cli()
    cli._require_commits(repo_root)
    sheet = cli._load_task(repo_root, task_id)
    if not sheet.branch:
        raise AtbError(f"task {task_id} has no branch; run 'atb start {task_id}' first")
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not worktree.is_dir():
        raise AtbError(f"worktree for {task_id} does not exist")

    mode = str(data.get("mode") or "rebase").strip().lower()
    if mode not in ("rebase", "merge"):
        raise AtbError("mode must be 'rebase' or 'merge'")
    dry_run = _parse_bool(data, "dry_run", False)

    if not dry_run:
        if not (worktree / ".git").exists():
            return 409, {
                "error": f"no Git worktree for {sheet.id}",
                "id": sheet.id,
            }
        registry = checks.RegisteredWorktrees(repo_root)
        if (
            not registry.contains(worktree.resolve())
            or registry.unversioned
            or gitops._same_directory(repo_root, worktree)
        ):
            return 409, {
                "error": f"worktree for {sheet.id} is not a registered worktree of this repository",
                "id": sheet.id,
            }
        _, _, git_dir = config._checkout_info(worktree)
        if git_dir is None:
            try:
                raw_gd = gitops._run(
                    ["rev-parse", "--absolute-git-dir"], cwd=worktree
                ).stdout.strip()
                git_dir = Path(raw_gd) if raw_gd else None
            except (GitError, OSError):
                git_dir = None
        if git_dir is None:
            return 409, {
                "error": f"no Git worktree for {sheet.id}",
                "id": sheet.id,
            }
        for marker, operation in (
            ("MERGE_HEAD", "merge"),
            ("rebase-merge", "rebase"),
            ("rebase-apply", "rebase"),
        ):
            if (git_dir / marker).exists():
                return 409, {
                    "error": f"cannot sync {task_id}: {operation} already in progress in worktree",
                    "id": sheet.id,
                    "in_progress": operation,
                }
        try:
            checked_out = gitops.current_branch(cwd=worktree)
        except GitError:
            return 409, {
                "error": (
                    f"worktree for {task_id} is on a detached HEAD; "
                    f"expected branch {sheet.branch!r}"
                ),
                "id": sheet.id,
                "expected_branch": sheet.branch,
                "current_branch": None,
            }
        if checked_out != sheet.branch:
            return 409, {
                "error": (
                    f"worktree for {task_id} is on branch {checked_out!r}; "
                    f"expected {sheet.branch!r}"
                ),
                "id": sheet.id,
                "expected_branch": sheet.branch,
                "current_branch": checked_out,
            }

    branch_ref = f"refs/heads/{sheet.branch}"
    ahead, behind = gitops.rev_list_count(cfg.target, branch_ref, cwd=repo_root)
    if behind == 0:
        return 200, {
            "id": sheet.id,
            "branch": sheet.branch,
            "target": cfg.target,
            "mode": mode,
            "dry_run": dry_run,
            "ahead": ahead,
            "behind": 0,
            "up_to_date": True,
            "synced": False,
            "clean": True,
            "conflicts": [],
        }

    if dry_run:
        conflicts = gitops.merge_tree_conflicts(branch_ref, cfg.target, cwd=repo_root)
        return 200, {
            "id": sheet.id,
            "branch": sheet.branch,
            "target": cfg.target,
            "mode": mode,
            "dry_run": True,
            "ahead": ahead,
            "behind": behind,
            "up_to_date": False,
            "synced": False,
            "clean": not conflicts,
            "conflicts": conflicts,
        }

    uncommitted = gitops.uncommitted_files(worktree)
    if uncommitted:
        raise AtbError(
            "worktree has uncommitted files; commit or stash before syncing: "
            + ", ".join(uncommitted[:10])
        )

    before = gitops.rev_parse("HEAD", cwd=worktree)
    proc = (
        gitops.rebase(cfg.target, cwd=worktree)
        if mode == "rebase"
        else gitops.merge_branch(cfg.target, cwd=worktree)
    )
    if proc.returncode != 0:
        conflicts: list[str] = []
        try:
            conflicts = gitops.conflicted_files(cwd=worktree)
        finally:
            if mode == "rebase":
                gitops.rebase_abort(cwd=worktree)
            else:
                gitops.merge_abort(cwd=worktree)
        restored = gitops.rev_parse("HEAD", cwd=worktree) == before
        return 409, {
            "error": f"{mode} of {cfg.target!r} into {sheet.branch!r} conflicted; aborted",
            "id": sheet.id,
            "mode": mode,
            "conflicts": conflicts,
            "restored": restored,
        }

    after = gitops.rev_parse("HEAD", cwd=worktree)
    return 200, {
        "id": sheet.id,
        "branch": sheet.branch,
        "target": cfg.target,
        "mode": mode,
        "dry_run": False,
        "ahead": ahead,
        "behind": behind,
        "up_to_date": False,
        "synced": True,
        "clean": True,
        "before": before[:12],
        "after": after[:12],
        "conflicts": [],
    }


def _action_archive_apply(
    repo_root: Path, cfg: config.Config, data: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    cli = _cli()
    ids: list[str] | None = None
    if "ids" in data and data.get("ids") is not None:
        raw_ids = data.get("ids")
        if not isinstance(raw_ids, list) or not all(
            isinstance(item, str) for item in raw_ids
        ):
            raise AtbError("ids must be a list of strings")
        for item in raw_ids:
            if (
                not cli._TASK_ID_RE.fullmatch(item)
                or not archive._TASK_ID_RE.fullmatch(item)
            ):
                raise AtbError("invalid task id")
        ids = list(raw_ids)

    raw_older = data.get("older_than_days")
    older_than_days: int | None
    if raw_older is None:
        older_than_days = None
    elif (
        not isinstance(raw_older, int)
        or isinstance(raw_older, bool)
        or raw_older < 0
    ):
        raise AtbError("older_than_days must be a non-negative integer")
    else:
        older_than_days = raw_older

    raw_keep = data.get("keep_recent", 0)
    if raw_keep is None:
        keep_recent = 0
    elif (
        not isinstance(raw_keep, int)
        or isinstance(raw_keep, bool)
        or raw_keep < 0
    ):
        raise AtbError("keep_recent must be a non-negative integer")
    else:
        keep_recent = raw_keep

    if ids is not None and len(ids) == 0:
        return 200, {
            "applied": True,
            "moved": [],
            "candidates": [],
            "skipped": [],
            "errors": [],
        }

    sheets = _sheets(repo_root)
    result = archive.apply_archive(
        repo_root,
        cfg,
        sheets,
        older_than_days=older_than_days,
        keep_recent=keep_recent,
        ids=ids,
        apply=True,
    )
    return 200, result


def _action_archive_restore(
    repo_root: Path, data: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    cli = _cli()
    task_id = data.get("id")
    if (
        not isinstance(task_id, str)
        or not cli._TASK_ID_RE.fullmatch(task_id)
        or not archive._TASK_ID_RE.fullmatch(task_id)
    ):
        raise AtbError("invalid task id")
    return 200, archive.restore_archived(repo_root, task_id)


def _action_batch_check(
    repo_root: Path,
    cfg: config.Config,
    data: dict[str, Any],
    *,
    write_lock: threading.Lock | None = None,
) -> tuple[int, dict[str, Any]]:
    cli = _cli()
    run_tests = _parse_bool(data, "run_tests", False)
    strict = _parse_bool(data, "strict", False)
    sheet_files: dict[int, str] = {}
    sheets = cli._load_tasks(repo_root, match_id=True, sheet_files=sheet_files)
    active = [s for s in sheets if s.status in checks.ACTIVE_STATUSES]

    commits_verified = False
    branches: dict[str, dict] | None = None
    target_tip: str | None = None
    if active:
        try:
            commits_verified = gitops.has_commits(repo_root)
        except (GitError, OSError):
            commits_verified = False
    if commits_verified and not run_tests:
        try:
            branches = gitops.branch_snapshot(
                cfg.target,
                cwd=repo_root,
                ahead_behind=True,
                count_local_target=True,
            )
        except (GitError, ValueError):
            try:
                branches = gitops.branch_snapshot(cwd=repo_root)
            except (GitError, OSError, ValueError):
                branches = None
        except OSError:
            branches = None
        if branches is not None:
            try:
                target_tip = checks.snapshot_target_tip(cfg.target, branches, repo_root)
            except (GitError, OSError):
                branches = None
                target_tip = None

    results: list[dict[str, Any]] = []
    for sheet in active:
        canonical = sheet if sheet_files.get(id(sheet)) == f"{sheet.id}.md" else None
        try:
            _status_code, payload = _action_check_task(
                repo_root,
                cfg,
                sheet.id,
                {"run_tests": run_tests, "strict": strict},
                write_lock=write_lock,
                sheet=canonical,
                branches=branches,
                target_tip=target_tip,
                commits_verified=commits_verified,
            )
            entry: dict[str, Any] = {
                "id": sheet.id,
                "status": sheet.status,
                "ok": bool(payload["ok"]),
                "ahead": payload["ahead"],
                "behind": payload["behind"],
                "changed_files": payload["changed_files"],
                "denied": payload["denied"],
                "outside": payload["outside"],
                "uncommitted": payload["uncommitted"],
                "error": None,
            }
            if payload.get("missing_worktree"):
                entry["missing_worktree"] = True
            if "test" in payload:
                entry["test"] = payload["test"]
            if "test_skipped" in payload:
                entry["test_skipped"] = payload["test_skipped"]
            results.append(entry)
        except (AtbError, GitError) as exc:
            msg = str(exc)
            if os.sep in msg or (os.altsep and os.altsep in msg):
                msg = "check failed"
            results.append({
                "id": sheet.id,
                "status": sheet.status,
                "ok": False,
                "denied": [],
                "outside": [],
                "uncommitted": [],
                "error": msg,
            })

    total = len(results)
    ok_count = sum(1 for item in results if item["ok"])
    return 200, {
        "total": total,
        "ok": ok_count,
        "failed": total - ok_count,
        "results": results,
    }


def _parse_adopt_globs(value: Any, field: str) -> list[str]:
    """Validate raw adopt scope globs without trimming or hiding control chars."""
    if not isinstance(value, list):
        raise AtbError(f"{field} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise AtbError(f"{field} entries must be strings")
        if not item:
            raise AtbError(f"{field} entries must be non-empty strings")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in item):
            raise AtbError(f"{field} entries must not contain control characters")
        out.append(item)
    return out


def _action_adopt_worktree(
    repo_root: Path, cfg: config.Config, data: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Preview or adopt an existing registered linked worktree by scan ID.

    Never accepts arbitrary host filesystem paths; resolves only live registered
    worktrees by ``worktree_id`` (``W<n>``) paired with ``expected_branch``.
    """
    if "test" in data:
        return 400, {"error": _CUSTOM_TEST_DENIED_MSG}
    if "worktree" in data or "path" in data:
        return 400, {
            "error": "adopt requires worktree_id from /api/v1/scan, not a filesystem path"
        }

    wt_id = data.get("worktree_id")
    if not isinstance(wt_id, str) or not _WORKTREE_ID_RE.fullmatch(wt_id):
        return 400, {"error": "worktree_id must match W<n>"}

    raw_branch = data.get("expected_branch")
    if not isinstance(raw_branch, str) or not raw_branch.strip():
        return 400, {"error": "expected_branch is required"}
    expected_branch = raw_branch.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in expected_branch):
        return 400, {"error": "expected_branch must not contain control characters"}

    dry_run = _parse_bool(data, "dry_run", False)

    raw_agent = data.get("agent")
    if raw_agent is None or raw_agent == "":
        agent = "codex"
    elif not isinstance(raw_agent, str):
        return 400, {"error": "agent must be a string"}
    else:
        agent = raw_agent.strip()
        if not agent:
            agent = "codex"
        elif len(agent) > _MAX_ADOPT_AGENT_CHARS:
            return 400, {"error": f"agent must be at most {_MAX_ADOPT_AGENT_CHARS} characters"}
        elif any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in agent):
            return 400, {"error": "agent must not contain control characters"}

    raw_title = data.get("title")
    title: str | None = None
    if raw_title is not None:
        if not isinstance(raw_title, str):
            return 400, {"error": "title must be a string"}
        cleaned_title = raw_title.strip()
        if len(cleaned_title) > _MAX_ADOPT_TITLE_CHARS:
            return 400, {"error": f"title must be at most {_MAX_ADOPT_TITLE_CHARS} characters"}
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned_title):
            return 400, {"error": "title must not contain control characters"}
        if cleaned_title:
            title = cleaned_title

    raw_head = data.get("expected_head")
    expected_head: str | None = None
    if raw_head is not None and raw_head != "":
        if not isinstance(raw_head, str) or not _COMMIT_SHA_RE.fullmatch(raw_head.strip()):
            return 400, {"error": "expected_head must be a lowercase hex commit SHA"}
        expected_head = raw_head.strip()

    allow = (
        _parse_adopt_globs(data.get("allow"), "allow")
        if "allow" in data and data.get("allow") is not None
        else None
    )
    deny = (
        _parse_adopt_globs(data.get("deny"), "deny")
        if "deny" in data and data.get("deny") is not None
        else None
    )
    depends: list[str] | None = None
    if "depends" in data and data.get("depends") is not None:
        depends = _dedup_list(_clean_str_list(data.get("depends"), "depends"))
        cli = _cli()
        tasks_dir = cli._tasks_dir(repo_root)
        archived_statuses = load_archived_statuses(repo_root) if depends else {}
        for dep in depends:
            if not cli._TASK_ID_RE.fullmatch(dep):
                return 400, {"error": "invalid or unknown dependency task"}
            dep_path = tasks_dir / f"{dep}.md"
            if os.path.lexists(dep_path):
                if dep_path.is_symlink() or not dep_path.is_file():
                    return 400, {"error": "invalid or unknown dependency task"}
            elif dep not in archived_statuses:
                return 400, {"error": "invalid or unknown dependency task"}

    entries = [e for e in gitops.worktree_list(cwd=repo_root) if not e.get("bare")]
    idx = int(wt_id[1:]) - 1
    if idx < 0 or idx >= len(entries):
        return 404, {"error": "worktree not found — rescan", "stale": True}
    entry = entries[idx]
    if entry is entries[0]:
        return 400, {"error": "cannot adopt the main worktree"}
    live_branch = entry.get("branch") or ""
    if live_branch != expected_branch:
        return 409, {
            "error": "worktree branch changed since last scan — rescan",
            "stale": True,
        }
    if expected_head is not None and (entry.get("head") or "") != expected_head:
        return 409, {
            "error": "worktree HEAD changed since preview — rescan",
            "stale": True,
        }

    try:
        plan = adopt.adopt_worktree(
            repo_root,
            cfg,
            Path(entry["path"]),
            agent=agent,
            title=title,
            allow=allow,
            deny=deny,
            depends=depends,
            dry_run=dry_run,
            expected_branch=expected_branch,
            expected_head=expected_head,
        )
    except AtbError as exc:
        msg = str(exc)
        lower = msg.lower()
        if "already belongs to active task" in lower:
            return 409, {"error": "worktree or branch already belongs to an active task"}
        if "changed during inspection" in lower:
            return 409, {"error": "worktree changed during inspection — rescan", "stale": True}
        if os.sep in msg or (os.altsep and os.altsep in msg):
            return 400, {"error": "cannot adopt this worktree"}
        return 400, {"error": msg}

    task_id = plan.get("id")
    return (200 if dry_run else 201), {
        "id": task_id,
        "sheet_path": f".taskboard/tasks/{task_id}.md" if task_id else None,
        "worktree_name": Path(plan["worktree"]).name,
        "branch": plan["branch"],
        "base": plan["base"],
        "head": plan["head"],
        "agent": plan["agent"],
        "title": plan["title"],
        "allow": plan["allow"],
        "deny": plan["deny"],
        "depends": plan["depends"],
        "changed_files": plan["changed_files"],
        "committed_files": plan["committed_files"],
        "uncommitted_files": plan["uncommitted_files"],
        "dirty": plan["dirty"],
        "warnings": plan["warnings"],
        "dry_run": plan["dry_run"],
        "adopted": plan["adopted"],
    }


def _record_runner_error(repo_root: Path, sheet: Sheet, exc: Exception) -> None:
    """Persist an unexpected runner exception to agent-runs so run-log reflects it."""
    try:
        runs_dir = runner.agent_runs_dir(repo_root)
        log_path = runs_dir / f"{sheet.id}-agent.log"
        meta_path = runs_dir / f"{sheet.id}-agent.jsonl"
        if not all(local_record(p, allow_missing=True) for p in (log_path, meta_path)):
            return
        runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        msg = str(exc)
        if os.sep in msg or (os.altsep and os.altsep in msg):
            msg = f"{type(exc).__name__}: runner execution failed"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "id": sheet.id,
            "agent": sheet.agent,
            "command": "",
            "exit_code": 1,
            "duration": 0.0,
            "timed_out": False,
            "log_file": str(log_path),
        }
        line_bytes = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        with storage._directory_lock(runs_dir):
            if not all(local_record(p, allow_missing=True) for p in (log_path, meta_path)):
                return
            runner._write_text_atomic(log_path, f"[atb run error] {msg}\n")
            with open_local_record(meta_path, "ab", mode_bits=0o600) as handle:
                handle.write(line_bytes)
                handle.flush()
    except (OSError, AtbError):
        pass


def _action_run_task(
    server: _ServeServer,
    repo_root: Path,
    cfg: config.Config,
    task_id: str,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    cli = _cli()
    if not cli._TASK_ID_RE.fullmatch(task_id):
        return 400, {"error": "invalid task id"}

    # Critical security boundary: never allow command overrides over HTTP.
    if any(key in data for key in ("cmd", "command", "cmd_override", "preset", "protocol")):
        return 400, {
            "error": (
                "custom command overrides are not allowed over HTTP; "
                "configure [runners.<agent>] in .taskboard/config.toml"
            )
        }

    raw_dry_run = data.get("dry_run", True)
    if raw_dry_run is None:
        dry_run = True
    elif not isinstance(raw_dry_run, bool):
        return 400, {"error": "dry_run must be a boolean"}
    else:
        dry_run = raw_dry_run

    raw_start = data.get("start", False)
    if raw_start is None:
        start = False
    elif not isinstance(raw_start, bool):
        return 400, {"error": "start must be a boolean"}
    else:
        start = raw_start

    raw_lang = data.get("lang")
    lang = raw_lang if raw_lang in ("en", "zh") else "en"

    # Never spawn external processes in --demo mode.
    if server.demo and not dry_run:
        return 400, {
            "error": (
                "live runner execution is disabled in --demo mode; "
                "use dry_run=true to preview"
            )
        }

    sheet = cli._load_task(repo_root, task_id)

    runners_map, _errs = runner.configured_runners(cfg)
    spec = runners_map.get(sheet.agent)
    if spec is None:
        return 400, {
            "error": (
                f"no [runners.{sheet.agent}] configured in "
                ".taskboard/config.toml"
            )
        }

    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)

    if dry_run:
        try:
            preview = runner.plan_run(
                repo_root,
                cfg,
                sheet,
                lang=lang,
                worktree_override=worktree,
            )
        except ConfigError as exc:
            return 400, {"error": str(exc)}
        if spec.protocol == "agy" and "prompt_preview" not in preview:
            # A local preview never invokes agy or writes a new prompt file.
            branch_preview = sheet.branch or cli._render_branch(
                cfg.branch_pattern, sheet.agent, slugify(sheet.title, sheet.id)
            )
            preview["prompt_preview"] = prompts.render_prompt(
                sheet,
                str(worktree),
                branch_preview,
                sheet.test or cfg.test,
                lang=lang,
            )
        return 200, preview

    if sheet.status in ("done", "dropped"):
        return 400, {
            "error": (
                f"task {task_id} has status {sheet.status!r}; "
                "finished tasks cannot run"
            )
        }

    if (
        server.is_run_active(repo_root, task_id)
        or runner.read_run_status(repo_root, task_id)["running"]
    ):
        return 409, {"error": f"runner already active for {task_id}"}

    will_start = start and sheet.status in ("todo", "rework")
    if not will_start and (not sheet.branch or not sheet.base):
        return 400, {
            "error": (
                f"task {task_id} is not started yet; "
                "start the task first or pass start=true"
            )
        }

    # Validate runner files, shell syntax, binary availability, and task worktree
    # BEFORE mutating git/sheet via start=true (matches cli.cmd_run).
    preview_worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if (
        (sheet.status != "todo" and sheet.branch and not preview_worktree.is_dir())
        or (will_start and sheet.status == "rework" and not sheet.branch)
    ):
        return 400, {"error": f"worktree for {task_id} does not exist"}

    def _host_tokens(*items: Path) -> tuple[str, ...]:
        tokens: set[str] = set()
        for item in items:
            raw = str(item)
            if raw:
                tokens.add(raw)
            try:
                resolved = str(item.resolve())
            except OSError:
                resolved = ""
            if resolved:
                tokens.add(resolved)
        return tuple(sorted(tokens, key=len, reverse=True))

    wt_root = config.resolve_worktree_root(cfg)
    preview_tokens = _host_tokens(repo_root, preview_worktree, wt_root)

    def _format_worktree_git_error(exc: GitError, tokens: tuple[str, ...], branch_name: str, is_started: bool) -> str:
        msg = str(exc)
        if any(tok in msg for tok in tokens):
            if is_started and branch_name:
                return f"worktree for {task_id} is not valid for branch {branch_name!r}"
            for tok in tokens:
                msg = msg.replace(tok, "<path>")
        return msg

    if sheet.status != "todo" and sheet.branch:
        try:
            checks.require_task_worktree(repo_root, preview_worktree, sheet.branch)
        except GitError as exc:
            return 409, {"error": _format_worktree_git_error(exc, preview_tokens, sheet.branch, True)}

    try:
        pinned_base = runner.validate_start(
            repo_root,
            cfg,
            sheet,
            lang=lang,
            worktree_override=preview_worktree,
        )
    except GitError as exc:
        return 409, {
            "error": _format_worktree_git_error(
                exc, preview_tokens, sheet.branch, sheet.status != "todo"
            )
        }
    except (ConfigError, AtbError) as exc:
        msg = str(exc)
        if any(tok in msg for tok in preview_tokens):
            msg = "runner configuration or local files are invalid"
        return 400, {"error": msg}

    worktree_started = False
    if will_start:
        _action_start_task(repo_root, cfg, task_id, {}, base_ref=pinned_base)
        sheet = cli._load_task(repo_root, task_id)
        worktree_started = True

    if not sheet.branch or not sheet.base:
        return 400, {
            "error": (
                f"task {task_id} is not started yet; "
                "start the task first or pass start=true"
            )
        }
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not worktree.is_dir():
        return 400, {"error": f"worktree for {task_id} does not exist"}
    try:
        checks.require_task_worktree(repo_root, worktree, sheet.branch)
    except GitError as exc:
        final_tokens = _host_tokens(repo_root, worktree, wt_root)
        return 409, {"error": _format_worktree_git_error(exc, final_tokens, sheet.branch, True)}

    key = server._run_key(repo_root, task_id)
    started_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cancel_event = threading.Event()

    def _cancel_hook() -> dict[str, Any] | None:
        cancel_event.set()
        cancel_fn = getattr(runner, "cancel_run", None)
        if callable(cancel_fn):
            return cancel_fn(repo_root, task_id)
        return None

    def _worker() -> None:
        try:
            if cancel_event.is_set() or server._stop_event.is_set():
                return
            runner.run_agent(
                repo_root,
                cfg,
                sheet,
                lang=lang,
                dry_run=False,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            if not (isinstance(exc, AtbError) and "already active" in str(exc).lower()):
                _record_runner_error(repo_root, sheet, exc)
        finally:
            with server._runner_lock:
                server._active_runs.pop(key, None)

    thread = threading.Thread(
        target=_worker,
        name=f"atb-runner-{task_id}",
        daemon=True,
    )
    with server._runner_lock:
        if (
            key in server._active_runs
            or runner.read_run_status(repo_root, task_id)["running"]
        ):
            return 409, {"error": f"runner already active for {task_id}"}
        server._active_runs[key] = {
            "id": task_id,
            "agent": sheet.agent,
            "started_at": started_at,
            "thread": thread,
            "cancel_event": cancel_event,
            "cancel": _cancel_hook,
        }
    try:
        thread.start()
    except BaseException:
        with server._runner_lock:
            server._active_runs.pop(key, None)
        raise

    return 200, {
        "id": sheet.id,
        "agent": sheet.agent,
        "dry_run": False,
        "started": True,
        "running": True,
        "worktree_started": worktree_started,
    }


def _action_cancel_run_task(
    server: _ServeServer,
    repo_root: Path,
    task_id: str,
) -> tuple[int, dict[str, Any]]:
    """Cooperatively cancel an active agent runner for ``task_id`` if supported."""
    cli = _cli()
    if not cli._TASK_ID_RE.fullmatch(task_id):
        return 400, {"error": "invalid task id"}
    cli._load_task(repo_root, task_id)

    key = server._run_key(repo_root, task_id)
    local_entry: dict[str, Any] | None = None
    with server._runner_lock:
        raw_entry = server._active_runs.get(key)
        if isinstance(raw_entry, dict):
            local_entry = raw_entry

    cancel_fn = getattr(runner, "cancel_run", None)
    if not callable(cancel_fn):
        if local_entry is None:
            return 409, {"error": f"no active run for {task_id}"}
        return 501, {"error": "runner cancellation is unavailable"}

    local_cancel_event = (
        local_entry.get("cancel_event") if isinstance(local_entry, dict) else None
    )
    if isinstance(local_cancel_event, threading.Event):
        local_cancel_event.set()

    try:
        result = cancel_fn(repo_root, task_id)
    except AtbError as exc:
        msg = str(exc)
        lower = msg.lower()
        if "no active" in lower or "not running" in lower:
            return 409, {"error": msg}
        raise

    if isinstance(result, bool):
        if not result:
            if isinstance(local_cancel_event, threading.Event):
                thread = local_entry.get("thread") if isinstance(local_entry, dict) else None
                if isinstance(thread, threading.Thread):
                    thread.join(timeout=0.5)
                return 200, {"id": task_id, "cancelled": True, "was_running": True, "pid": None}
            return 409, {
                "error": f"no active run for {task_id}",
                "id": task_id,
                "cancelled": False,
            }
        return 200, {"id": task_id, "cancelled": True}

    if isinstance(result, dict):
        if result.get("cancelled") is False or result.get("canceled") is False:
            if (
                result.get("was_running") is False
                and isinstance(local_cancel_event, threading.Event)
            ):
                thread = local_entry.get("thread") if isinstance(local_entry, dict) else None
                if isinstance(thread, threading.Thread):
                    thread.join(timeout=0.5)
                return 200, {
                    "id": task_id,
                    "cancelled": True,
                    "was_running": True,
                    "pid": None,
                }
            err_msg = str(
                result.get("error")
                or result.get("reason")
                or f"no active run for {task_id}"
            )
            return 409, {"id": task_id, **result, "error": err_msg}
        return 200, {"id": task_id, "cancelled": True, **result}

    return 200, {"id": task_id, "cancelled": True}


def _sanitize_issue_error(exc: Exception) -> str:
    return issues.sanitize_issue_error(exc)


def _action_preview_issue(
    server: _ServeServer,
    repo_root: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Fetch a read-only GitHub Issue preview via ``gh`` (disabled in ``--demo``)."""
    # Offline safety: never invoke gh or touch the network in --demo mode.
    if server.demo:
        return 400, {
            "error": "GitHub Issue import via gh CLI is disabled in --demo mode"
        }

    raw_ref = data.get("ref")
    if raw_ref is None:
        return 400, {"error": "ref is required"}
    if not isinstance(raw_ref, str):
        return 400, {"error": "ref must be a string"}
    ref = raw_ref.strip()
    if not ref:
        return 400, {"error": "ref is required"}

    raw_issue_repo = data.get("issue_repo")
    if raw_issue_repo is None:
        issue_repo: str | None = None
    elif not isinstance(raw_issue_repo, str):
        return 400, {"error": "issue_repo must be a string"}
    else:
        issue_repo = raw_issue_repo.strip() or None

    raw_lang = data.get("lang")
    lang = raw_lang if raw_lang in ("en", "zh") else "en"

    try:
        issue_data = issues.fetch_issue(ref, repo=issue_repo, cwd=repo_root)
    except (AtbError, ValueError) as exc:
        return 400, {"error": _sanitize_issue_error(exc)}

    raw_number = issue_data.get("number")
    number = (
        raw_number
        if isinstance(raw_number, int) and not isinstance(raw_number, bool)
        else None
    )
    issue_ref = str(issue_data.get("ref") or "").strip()
    if not issue_ref and number is not None:
        issue_ref = f"#{number}"

    issue_url = _sanitize_github_issue_url(issue_data.get("url"))
    raw_title = str(issue_data.get("title") or "").strip()
    if number is not None and raw_title:
        suggested_title = f"#{number} {raw_title}"
    elif number is not None:
        suggested_title = f"#{number}"
    else:
        suggested_title = raw_title

    raw_labels = issue_data.get("labels")
    labels = (
        [
            str(label).strip()
            for label in raw_labels
            if isinstance(label, str) and label.strip()
        ]
        if isinstance(raw_labels, list)
        else []
    )
    state = str(issue_data.get("state") or "").strip()

    sanitized_issue = dict(issue_data)
    sanitized_issue["ref"] = issue_ref
    sanitized_issue["url"] = issue_url or ""
    body = (
        issues.render_issue_body(sanitized_issue, lang=lang)
        if lang != "en"
        else issues.render_issue_body(sanitized_issue)
    )

    return 200, {
        "issue": issue_ref,
        "issue_url": issue_url,
        "number": number,
        "title": raw_title,
        "suggested_title": suggested_title,
        "body": body,
        "labels": labels,
        "state": state,
    }


# --------------------------------------------------------------------------- #
# change detection for the SSE stream
# --------------------------------------------------------------------------- #

_FAST_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_BOARD_STATE_SUBDIRS = ("tasks", "notes", "runs", "archive", "agent-runs")


def _is_plain_stat(info: os.stat_result) -> bool:
    return not (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_reparse_tag", 0)
        or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _fast_loose_ref_oid(repo_root: Path, ref_name: str) -> str | None:
    """Resolve a loose Git ref or HEAD without forking Git; return None on any ambiguity."""
    if any(k in os.environ for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_NAMESPACE")):
        return None
    git_dir = repo_root / ".git"
    try:
        ginfo = git_dir.lstat()
    except OSError:
        return None
    if not _is_plain_stat(ginfo) or not stat.S_ISDIR(ginfo.st_mode):
        return None
    for sentinel in ("commondir", "reftable"):
        try:
            (git_dir / sentinel).lstat()
            return None
        except FileNotFoundError:
            pass
        except OSError:
            return None

    cur = ref_name
    seen: set[str] = set()
    for _ in range(8):
        if cur in seen:
            return None
        seen.add(cur)
        if cur == "HEAD":
            target = git_dir / "HEAD"
        else:
            if not cur.startswith("refs/") or not config._valid_git_ref_name(cur):
                return None
            parts = cur.split("/")
            if any(not part or part in (".", "..") or ":" in part or "\\" in part for part in parts):
                return None
            base = git_dir
            for folder in parts[:-1]:
                base = base / folder
                try:
                    dinfo = base.lstat()
                except OSError:
                    return None
                if not _is_plain_stat(dinfo) or not stat.S_ISDIR(dinfo.st_mode):
                    return None
            target = base / parts[-1]
        try:
            finfo = target.lstat()
            if not _is_plain_stat(finfo) or not stat.S_ISREG(finfo.st_mode) or finfo.st_size > 512:
                return None
            raw = target.read_bytes()
        except OSError:
            return None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if text.endswith("\r\n"):
            text = text[:-2]
        elif text.endswith("\n"):
            text = text[:-1]
        if "\n" in text or "\r" in text or "\x00" in text:
            return None
        if text.startswith("ref: "):
            cur = text[5:].strip()
            continue
        return text if _FAST_OID_RE.fullmatch(text) else None
    return None


def _state_checksum(
    repo_root: Path | None,
    *,
    observe_bucket_seconds: float = _DEFAULT_SESSIONS_TTL,
) -> str:
    """A cheap fingerprint of .taskboard/ plus the target's HEAD."""
    if repo_root is None:
        bucket = int(time.monotonic() // max(1.0, float(observe_bucket_seconds)))
        env_sig = "|".join(f"{k}={v}" for k, v in _adapter_env_fingerprint())
        raw = f"observe:{bucket}:{env_sig}"
        return f"observe:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"
    parts: list[str] = []
    head_oid = _fast_loose_ref_oid(repo_root, "HEAD")
    if head_oid is not None:
        parts.append(head_oid)
    else:
        try:
            parts.append(gitops.rev_parse("HEAD", cwd=repo_root))
        except gitops.GitError:
            parts.append("(no commits)")
    board = repo_root / ".taskboard"
    entries: list[tuple[str, int, int]] = []
    try:
        binfo = board.lstat()
        board_ok = _is_plain_stat(binfo) and stat.S_ISDIR(binfo.st_mode)
    except OSError:
        board_ok = False
    if board_ok:
        try:
            with os.scandir(board) as scan:
                for entry in scan:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if _is_plain_stat(info) and stat.S_ISREG(info.st_mode):
                        entries.append((entry.name, info.st_mtime_ns, info.st_size))
        except OSError:
            pass
        for subdir in _BOARD_STATE_SUBDIRS:
            subpath = board / subdir
            try:
                sinfo = subpath.lstat()
                if not _is_plain_stat(sinfo) or not stat.S_ISDIR(sinfo.st_mode):
                    continue
                with os.scandir(subpath) as scan:
                    for entry in scan:
                        if subdir == "agent-runs" and entry.name.endswith(".log"):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if _is_plain_stat(info) and stat.S_ISREG(info.st_mode):
                            entries.append(
                                (f"{subdir}/{entry.name}", info.st_mtime_ns, info.st_size)
                            )
            except OSError:
                continue
    entries.sort(key=lambda item: item[0])
    for rel, mtime_ns, size in entries:
        parts.append(f"{rel}:{mtime_ns}:{size}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# HTTP plumbing
# --------------------------------------------------------------------------- #

def _dirty_stamps(worktree: Path, entries: list, limit: int = 256) -> list:
    """Notice another save of an already modified file without reading its contents."""
    stamps: list = []
    root = worktree.resolve()
    for _, paths in entries:
        for name in paths:
            if len(stamps) >= limit:
                # Bound metadata I/O even for a generated tree. Refresh the tail
                # periodically so edits beyond the limit cannot stay invisible.
                stamps.append(int(time.monotonic() // 15))
                return stamps
            path = root / name
            try:
                if not path.parent.resolve().is_relative_to(root):
                    stamps.append(None)
                    continue
                info = path.lstat()
                stamps.append((info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino))
            except (OSError, RuntimeError):
                stamps.append(None)
    return stamps


def _other_worktree_count(repo_root: Path, cfg: config.Config, sheets: list[Sheet]) -> int | None:
    """Count linked checkouts without a task directory. Never inspect their files."""
    try:
        root = config.resolve_worktree_root(cfg).resolve()
        known = {checks.resolve_worktree(cfg, s).resolve() for s in sheets}
        known.add(root)
        known.add(repo_root.resolve())
        return sum(
            1 for wt in gitops.worktree_list(cwd=repo_root)
            if wt.get("path") and not wt.get("bare") and not wt.get("prunable")
            and Path(wt["path"]).resolve() not in known
        )
    except (AtbError, OSError, RuntimeError):
        return None


@gitops.per_worktree()
def _worktree_checksum(
    repo_root: Path, cfg: config.Config, sheets: list[Sheet] | None = None,
) -> str:
    """Fingerprint registered checkouts, the target and live task edits."""
    parts = []
    try:
        if sheets is None:
            sheets = _sheets(repo_root)
        active = [s for s in sheets if s.status in checks.ACTIVE_STATUSES]
        branches = gitops.branch_snapshot(cwd=repo_root)
        target_ref = checks.resolve_snapshot_local_branch(cfg.target, branches, repo_root)
        parts.append(target_ref[1] if target_ref else None)
        wt_entries = gitops.worktree_list(cwd=repo_root)
        registry = checks.RegisteredWorktrees(repo_root)
        registry.set_entries(wt_entries)
        for sheet in active:
            wt = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
            try:
                entries = (
                    gitops.uncommitted_entries(wt)
                    if wt.exists() and (wt / ".git").exists() and registry.contains(wt.resolve())
                    else None
                )
                stamps = _dirty_stamps(wt, entries) if entries else []
            except (AtbError, OSError, RuntimeError):
                entries, stamps = None, []
            branch_ref = (
                checks.resolve_snapshot_local_branch(
                    sheet.branch, branches, repo_root, allow_full_ref=False
                )
                if sheet.branch
                else None
            )
            parts.append((sheet.id, branch_ref[1] if branch_ref else None, entries, stamps))
        parts.append(wt_entries)
    except (AtbError, OSError):
        parts.append("unavailable")
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def _parse_ip_address(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def normalize_host(host: str) -> str:
    """Normalize a ``--host`` value once for bind, Host allow-list and warnings."""
    normalized = (host or "").strip().lower()
    if not normalized:
        return _DEFAULT_HOST
    if normalized.startswith("[") and normalized.endswith("]"):
        inner = normalized[1:-1].strip()
        ip = _parse_ip_address(inner)
        if isinstance(ip, ipaddress.IPv6Address):
            return str(ip)
        return normalized
    ip = _parse_ip_address(normalized)
    if ip is not None:
        return str(ip)
    return normalized


def _is_loopback_host(normalized: str) -> bool:
    if normalized == "localhost":
        return True
    ip = _parse_ip_address(normalized)
    return ip is not None and ip.is_loopback


def _format_host_token(normalized: str) -> str:
    ip = _parse_ip_address(normalized)
    if isinstance(ip, ipaddress.IPv6Address):
        return f"[{normalized}]"
    return normalized


def _adapter_env_fingerprint() -> tuple[tuple[str, str], ...]:
    return tuple((key, os.environ.get(key, "")) for key in _ADAPTER_ENV_KEYS)


def _sheet_worktree_key(sheet: Sheet) -> str:
    raw = sheet.extra.get("worktree") if isinstance(sheet.extra, dict) else None
    return raw if isinstance(raw, str) else ""


class _ServeServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        """Bind without the reverse-DNS lookup ``HTTPServer`` performs."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def __init__(
        self,
        address,
        handler,
        *,
        repo_root: Path | None,
        observe: bool = False,
        redact: bool = False,
        read_only: bool = True,
        demo: bool = False,
        workspace: list[workspace_mod.WorkspaceRepo] | None = None,
        poll: float,
        allowed_hosts: set[str],
        max_connections: int = _DEFAULT_MAX_CONNECTIONS,
        max_sse_connections: int = _DEFAULT_MAX_SSE_CONNECTIONS,
        request_timeout: float = _DEFAULT_REQUEST_TIMEOUT,
        max_header_bytes: int = _MAX_HEADER_BYTES,
        sessions_ttl: float = _DEFAULT_SESSIONS_TTL,
    ):
        self.workspace: list[workspace_mod.WorkspaceRepo] = list(workspace or [])
        if repo_root is None and self.workspace:
            first = workspace_mod.resolve_repo(self.workspace, None)
            if first is not None and first.available:
                repo_root = first.path
        self.repo_root = repo_root
        self.observe = bool(observe) or (repo_root is None and not self.workspace)
        self.redact = bool(redact)
        self.read_only = bool(read_only) or self.observe
        self.demo = bool(demo)
        self.enable_antigravity = False
        self.low_resource = False
        self.csrf_token = "" if self.read_only else secrets.token_hex(32)
        self.poll = poll
        self.allowed_hosts = allowed_hosts
        self.max_connections = max(1, int(max_connections))
        self.max_sse_connections = max(1, int(max_sse_connections))
        self.request_timeout = float(request_timeout)
        self.max_header_bytes = int(max_header_bytes)
        self.sessions_ttl = max(0.0, float(sessions_ttl))
        self._conn_sem = threading.BoundedSemaphore(self.max_connections)
        self._sse_sem = threading.BoundedSemaphore(self.max_sse_connections)
        self._stop_event = threading.Event()
        self._repo_locks_guard = threading.Lock()
        self._repo_locks: dict[str, threading.Lock] = {}
        self._runner_lock = threading.Lock()
        self._active_runs: dict[tuple[str, str], dict[str, Any]] = {}
        self._sessions_cache_lock = threading.Lock()
        self._sessions_cache: dict[tuple, tuple[float, dict]] = {}
        self._events_cache_lock = threading.Lock()
        self._events_cache: dict[tuple, dict] = {}
        self._worktree_cache: dict[Path, tuple[float, str]] = {}
        roots = {entry.path for entry in self.workspace if entry.available}
        if repo_root is not None:
            roots.add(repo_root)
        self._worktree_locks = {root: threading.Lock() for root in roots}
        self.files = {root: BoardFiles(root, self.poll) for root in roots}
        self.reads = ConcurrentReads()
        self.summaries = LiveSummaries()
        # Keep the sheet clock fast. Only repeated, identical Git checks back
        # off. At --poll 1, an idle repository needs about one probe per 5 s.
        self.stream_probes = LiveSummaries(
            ttl=min(1.0, max(0.05, self.poll / 2)), max_ttl=4.0,
        )
        self._stats_cache_lock = threading.Lock()
        self._stats_cache: dict[tuple, tuple[float, dict]] = {}
        self._budgets_cache_lock = threading.Lock()
        self._budgets_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._merged_today_cache_lock = threading.Lock()
        self._merged_today_cache: dict[tuple, int] = {}
        if isinstance(_parse_ip_address(address[0]), ipaddress.IPv6Address):
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)

    @staticmethod
    def _run_key(repo_root: Path, task_id: str) -> tuple[str, str]:
        return (str(repo_root.resolve()), task_id)

    def repo_lock(self, repo_root: Path) -> threading.Lock:
        key = str(repo_root.resolve())
        with self._repo_locks_guard:
            lock = self._repo_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._repo_locks[key] = lock
            return lock

    def is_run_active(self, repo_root: Path, task_id: str) -> bool:
        key = self._run_key(repo_root, task_id)
        with self._runner_lock:
            return key in self._active_runs

    def running_tasks(self, repo_root: Path) -> list[str]:
        root = str(repo_root.resolve())
        with self._runner_lock:
            return sorted(task for repo, task in self._active_runs if repo == root)

    def _cancel_active_runs(self) -> None:
        runner_lock = getattr(self, "_runner_lock", None)
        active_runs = getattr(self, "_active_runs", None)
        if runner_lock is None or active_runs is None:
            return
        with runner_lock:
            entries = list(active_runs.items())
        cancel_fn = getattr(runner, "cancel_run", None)
        threads: list[threading.Thread] = []
        for (repo_str, task_id), meta in entries:
            cancel_event = meta.get("cancel_event") if isinstance(meta, dict) else None
            if isinstance(cancel_event, threading.Event):
                cancel_event.set()
            cancel_hook = meta.get("cancel") if isinstance(meta, dict) else None
            if callable(cancel_hook):
                try:
                    cancel_hook()
                except Exception:
                    pass
            elif callable(cancel_fn):
                try:
                    cancel_fn(Path(repo_str), task_id)
                except Exception:
                    pass
            thread = meta.get("thread") if isinstance(meta, dict) else None
            if isinstance(thread, threading.Thread) and thread.is_alive():
                threads.append(thread)
        for thread in threads:
            thread.join(timeout=2.0)

    def stream_checksum(self, repo_root: Path | None) -> str:
        if repo_root is None:
            return _state_checksum(None, observe_bucket_seconds=self.sessions_ttl)
        state = _state_checksum(repo_root)
        # Share the more expensive Git checks across tabs. Keep fast sheet
        # updates independent of this throttle and out of stats cache keys.
        with self._worktree_locks[repo_root]:
            cached = self._worktree_cache.get(repo_root)
            if cached is None or time.monotonic() >= cached[0]:
                try:
                    tip = _worktree_checksum(
                        repo_root, config.load_config(repo_root),
                        self.files[repo_root].sheets(_sheets),
                    )
                except (AtbError, OSError):
                    tip = "unavailable"
                cached = (time.monotonic() + min(5.0, max(0.5, self.poll)), tip)
                self._worktree_cache[repo_root] = cached
        revision = self.summaries.revision(repo_root)
        running = self.running_tasks(repo_root)
        return hashlib.sha256(f"{state}:{cached[1]}:{revision}:{running}".encode()).hexdigest()

    def deferred_summary(
        self, repo_root: Path, cfg: config.Config, sheets: list[Sheet], kind: str,
    ) -> tuple[str, dict]:
        if not config.sessions_enabled(cfg):
            self.summaries.clear(repo_root, kind)
            return "ready", {}
        if kind == "activity" and not any(s.status in checks.ACTIVE_STATUSES for s in sheets):
            self.summaries.clear(repo_root, kind)
            return "ready", {}
        usage_days = os.environ.get("ATB_USAGE_DAYS", "") if kind == "usage" else ""
        mapping = (
            cfg.target,
            config.resolve_worktree_root(cfg),
            _adapter_env_fingerprint(),
            usage_days,
            tuple(
                (s.id, s.branch, s.created, s.status, _sheet_worktree_key(s))
                for s in sheets
            ),
        )

        def collect() -> dict:
            if kind == "usage":
                return usage.task_usage(repo_root, cfg, sheets)
            return linked_activity(cfg, sheets)

        return self.summaries.get(repo_root, kind, mapping, collect)

    def progress_revision(self, repo_root: Path) -> str:
        # A slow Git subprocess must not block the *next* note or sheet
        # either. Probe once across tabs; the stream independently watches the
        # small set of progress files, even when the previous probe is busy.
        self.stream_probes.get(
            repo_root, "git", (), lambda: {"checksum": self.stream_checksum(repo_root)},
        )
        # Worker state and fresh summaries must not wait for a quiet Git probe.
        version = (
            self.stream_probes.revision(repo_root),
            self.summaries.revision(repo_root),
            tuple(self.running_tasks(repo_root)),
        )
        return hashlib.sha256(repr(version).encode()).hexdigest()

    def cached_stats(
        self,
        repo_root: Path,
        cfg: config.Config,
        sheets: list[Sheet],
        *,
        since_raw: str | None = None,
        agent: str | None = None,
        include_tokens: bool = False,
        paused: bool = False,
    ) -> dict:
        checksum = _state_checksum(repo_root)
        sessions_on = config.sessions_enabled(cfg)
        configured_budgets, _ = config.configured_budgets(cfg)
        budgets_fp = tuple(
            (name, spec.tokens_per_day, spec.tokens_per_week)
            for name, spec in sorted(configured_budgets.items())
        )
        uses_sessions = (
            not paused
            and sessions_on
            and (bool(include_tokens) or bool(configured_budgets))
        )
        local_day = (
            datetime.now().astimezone().strftime("%Y-%m-%d%z")
            if (not paused and configured_budgets)
            else ""
        )
        usage_days = (
            os.environ.get("ATB_USAGE_DAYS", "")
            if (uses_sessions and include_tokens and not since_raw)
            else ""
        )
        key = (
            str(repo_root),
            checksum,
            since_raw or "",
            agent or "",
            bool(include_tokens),
            bool(paused),
            bool(sessions_on),
            budgets_fp,
            local_day,
            usage_days,
            _adapter_env_fingerprint() if uses_sessions else (),
        )
        if uses_sessions and self.sessions_ttl <= 0:
            return self.reads.run(("stats", key), lambda: _payload_stats(
                repo_root, cfg, sheets,
                since_raw=since_raw, agent=agent,
                include_tokens=include_tokens, paused=paused,
            ))
        now = time.monotonic()
        with self._stats_cache_lock:
            hit = self._stats_cache.get(key)
            if hit is not None and (not uses_sessions or (now - hit[0]) < self.sessions_ttl):
                return hit[1]

        def _compute_and_store() -> dict:
            computed_at = time.monotonic()
            result = _payload_stats(
                repo_root, cfg, sheets,
                since_raw=since_raw, agent=agent,
                include_tokens=include_tokens, paused=paused,
            )
            with self._stats_cache_lock:
                if len(self._stats_cache) > 16:
                    self._stats_cache.clear()
                self._stats_cache[key] = (computed_at, result)
            return result

        return self.reads.run(("stats", key), _compute_and_store)

    def cached_budgets(self, repo_root: Path, cfg: config.Config) -> list[dict]:
        configured_budgets, _ = config.configured_budgets(cfg)
        sessions_on = config.sessions_enabled(cfg)
        if not configured_budgets or not sessions_on:
            return budgets.compute(cfg)
        budgets_fp = tuple(
            (name, spec.tokens_per_day, spec.tokens_per_week)
            for name, spec in sorted(configured_budgets.items())
        )
        local_day = datetime.now().astimezone().strftime("%Y-%m-%d%z")
        key = (str(repo_root), budgets_fp, local_day, _adapter_env_fingerprint())
        if self.sessions_ttl <= 0:
            return self.reads.run(("budgets", key), lambda: budgets.compute(cfg))
        now = time.monotonic()
        with self._budgets_cache_lock:
            hit = self._budgets_cache.get(key)
            if hit is not None and (now - hit[0]) < self.sessions_ttl:
                return hit[1]

        def _compute_and_store() -> list[dict]:
            computed_at = time.monotonic()
            result = budgets.compute(cfg)
            with self._budgets_cache_lock:
                if len(self._budgets_cache) > 16:
                    self._budgets_cache.clear()
                self._budgets_cache[key] = (computed_at, result)
            return result

        return self.reads.run(("budgets", key), _compute_and_store)

    def cached_merged_today(self, repo_root: Path, cfg: config.Config) -> int:
        local_day = datetime.now().astimezone().strftime("%Y-%m-%d%z")
        ref_probe = (
            "HEAD"
            if cfg.target in ("HEAD", "@")
            else f"refs/heads/{cfg.target.removeprefix('refs/heads/')}"
        )
        target_tip = _fast_loose_ref_oid(repo_root, ref_probe)
        if target_tip is None:
            return self.reads.run(
                ("merged_today", str(repo_root), cfg.target, cfg.id_prefix, local_day),
                lambda: int(_merged_today(repo_root, cfg) or 0),
            )
        key = (str(repo_root), cfg.target, cfg.id_prefix, target_tip, local_day)
        with self._merged_today_cache_lock:
            hit = self._merged_today_cache.get(key)
            if hit is not None:
                return hit

        def _compute_and_store() -> int:
            count = _merged_today(repo_root, cfg, _strict=True)
            if count is None:
                return 0
            with self._merged_today_cache_lock:
                if len(self._merged_today_cache) > 16:
                    self._merged_today_cache.clear()
                self._merged_today_cache[key] = count
            return count

        return self.reads.run(("merged_today", key), _compute_and_store)

    def cached_events(
        self,
        repo_root: Path,
        cfg: config.Config,
        sheets: list[Sheet],
        *,
        day: str | None,
        days: int | None,
        task_id: str | None,
    ) -> dict:
        checksum = _state_checksum(repo_root)
        local_day = (
            datetime.now().astimezone().strftime("%Y-%m-%d%z")
            if days is not None
            else ""
        )
        key = (
            str(repo_root),
            checksum,
            day or "",
            days if days is not None else -1,
            task_id or "",
            local_day,
        )
        with self._events_cache_lock:
            hit = self._events_cache.get(key)
            if hit is not None:
                return hit
        payload = self.reads.run(("events", key), lambda: _payload_events(
            repo_root, cfg, sheets, day=day, days=days, task_id=task_id,
        ))
        with self._events_cache_lock:
            # Do not retain a full copy of each old timeline after every save.
            for old in list(self._events_cache):
                if old[0] == key[0] and old[1] != checksum:
                    del self._events_cache[old]
            if len(self._events_cache) >= 8:
                self._events_cache.pop(next(iter(self._events_cache)))
            self._events_cache[key] = payload
        return payload

    def cached_sessions(
        self,
        repo_root: Path | None,
        cfg: config.Config | None,
        sheets: list[Sheet],
        since_spec: str | None,
        adapter: str | None,
        *,
        fresh: bool = False,
    ) -> dict:
        enabled = config.sessions_enabled(cfg)
        repo_key = str(repo_root) if repo_root else ""
        if not enabled:
            with self._sessions_cache_lock:
                for old in [k for k in self._sessions_cache if k[0] == repo_key]:
                    del self._sessions_cache[old]
            return _payload_sessions(
                repo_root, cfg, sheets, since_spec, adapter, redact=self.redact
            )
        if self.sessions_ttl <= 0 or fresh:
            return _payload_sessions(
                repo_root, cfg, sheets, since_spec, adapter, redact=self.redact
            )
        key = (
            repo_key,
            since_spec or "",
            adapter or "",
            bool(self.redact),
            bool(enabled),
            tuple((s.id, s.branch, _sheet_worktree_key(s)) for s in sheets),
            config.resolve_worktree_root(cfg) if cfg else None,
            _adapter_env_fingerprint(),
        )
        now = time.monotonic()
        with self._sessions_cache_lock:
            hit = self._sessions_cache.get(key)
            if hit is not None and (now - hit[0]) < self.sessions_ttl:
                return hit[1]
        payload = self.reads.run(("sessions", key), lambda: _payload_sessions(
            repo_root, cfg, sheets, since_spec, adapter, redact=self.redact,
        ))
        if config.sessions_enabled(cfg):
            with self._sessions_cache_lock:
                if key not in self._sessions_cache and len(self._sessions_cache) >= 16:
                    self._sessions_cache.clear()
                self._sessions_cache[key] = (time.monotonic(), payload)
        return payload

    def _reject_too_many_connections(self, request) -> None:
        body = json.dumps(
            {"error": "too many connections"}, ensure_ascii=False
        ).encode("utf-8")
        headers = [
            "HTTP/1.0 503 Service Unavailable",
            f"Server: {_SERVER_VERSION}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
            *(f"{name}: {value}" for name, value in _SECURITY_HEADERS),
            "",
            "",
        ]
        response = "\r\n".join(headers).encode("ascii") + body
        try:
            request.settimeout(0.05)
            try:
                request.recv(4096)
            except OSError:
                pass
            request.settimeout(1.0)
            request.sendall(response)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def process_request(self, request, client_address) -> None:
        if not self._conn_sem.acquire(blocking=False):
            self._reject_too_many_connections(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def shutdown(self) -> None:
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        super().shutdown()

    def server_close(self) -> None:
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        self._cancel_active_runs()
        if hasattr(self, "socket"):
            super().server_close()


def _allowed_hosts(host: str, port: int) -> set[str]:
    """The Host headers this server answers, given its bind address."""
    normalized = normalize_host(host)
    token = _format_host_token(normalized)
    hosts = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"[::1]:{port}",
        f"{token}:{port}",
    }
    if port in (80, 443):
        hosts.update({"127.0.0.1", "localhost", "[::1]", token})
    return hosts


class _RequestHandler(BaseHTTPRequestHandler):
    server: _ServeServer
    server_version = _SERVER_VERSION
    sys_version = ""

    def version_string(self) -> str:
        return self.server_version

    def setup(self) -> None:
        self.timeout = self.server.request_timeout
        super().setup()

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    # -- security -------------------------------------------------------- #

    def _host_allowed(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            return False
        host = (hosts[0] or "").strip().lower()
        return host in self.server.allowed_hosts

    def _origin_allowed(self) -> bool:
        origins = self.headers.get_all("Origin") or []
        if not origins:
            return True
        if len(origins) != 1:
            return False
        origin = (origins[0] or "").strip()
        parsed = urllib.parse.urlparse(origin)
        if parsed.scheme.lower() != "http":
            return False
        if parsed.path or parsed.params or parsed.query or parsed.fragment:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if origin.lower() != f"http://{parsed.netloc.lower()}":
            return False
        return parsed.netloc.lower() in self.server.allowed_hosts

    def _fetch_site_allowed(self) -> bool:
        sites = self.headers.get_all("Sec-Fetch-Site") or []
        return all((site or "").strip().lower() != "cross-site" for site in sites)

    def _headers_too_large(self) -> bool:
        total = 0
        for name, value in self.headers.items():
            total += (
                len(name.encode("latin-1", "replace"))
                + len(value.encode("latin-1", "replace"))
                + 4
            )
            if total > self.server.max_header_bytes:
                return True
        return False

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if self._headers_too_large():
            self._send_json(
                {"error": "request headers too large"}, status=431
            )
            self.close_connection = True
            return False
        if not self._host_allowed():
            self._send_json({"error": "host not allowed"}, status=403)
            self.close_connection = True
            return False
        if not self._origin_allowed():
            self._send_json({"error": "origin not allowed"}, status=403)
            self.close_connection = True
            return False
        if not self._fetch_site_allowed():
            self._send_json(
                {"error": "cross-site request not allowed"}, status=403
            )
            self.close_connection = True
            return False
        return True

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        shortmsg = self.responses.get(code, ("error",))[0]
        self.log_error("code %d, message %s", code, shortmsg)
        self.close_connection = True
        self._send_json({"error": shortmsg}, status=code)

    # -- helpers --------------------------------------------------------- #

    def _send_security_headers(self) -> None:
        for name, value in _SECURITY_HEADERS:
            self.send_header(name, value)

    def _send(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        *,
        cache_control: str = "no-store",
        etag: str | None = None,
        compress: bool = False,
        precompressed: bytes | None = None,
        already_encoded: bool = False,
        vary_encoding: bool = False,
    ) -> None:
        try:
            payload = body
            encoded = bool(already_encoded)
            vary = bool(vary_encoding)
            if compress and status == 200 and not encoded:
                vary = True
                accept_enc = _join_header_values(
                    getattr(self, "headers", None), "Accept-Encoding"
                )
                if _accepts_gzip(accept_enc):
                    if precompressed is not None:
                        if len(precompressed) < len(body):
                            payload = precompressed
                            encoded = True
                    elif len(body) >= _GZIP_MIN_BYTES:
                        gz = gzip.compress(body, compresslevel=1)
                        if len(gz) < len(body):
                            payload = gz
                            encoded = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", cache_control)
            if etag is not None:
                self.send_header("ETag", etag)
            if vary:
                self.send_header("Vary", "Accept-Encoding")
            if encoded:
                self.send_header("Content-Encoding", "gzip")
            self._send_security_headers()
            self.end_headers()
            if getattr(self, "command", "") != "HEAD":
                self.wfile.write(payload)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_not_modified(self, etag: str) -> None:
        try:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Vary", "Accept-Encoding")
            self._send_security_headers()
            self.end_headers()
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_json(self, payload: Any, status: int = 200) -> None:
        self._send(
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            "application/json; charset=utf-8",
            status,
            compress=(status == 200),
        )

    def _resolve_repo(self, query: dict[str, list[str]]) -> tuple[Path, str | None]:
        requested = (query.get("repo") or [None])[0]
        if self.server.workspace:
            resolved = workspace_mod.resolve_repo(self.server.workspace, requested)
            if resolved is None:
                raise AtbError("unknown workspace repository")
            if not resolved.available:
                raise AtbError(f"workspace repository unavailable: {resolved.error or 'missing'}")
            return resolved.path, resolved.name
        if requested is not None and self.server.repo_root is not None:
            if requested != self.server.repo_root.name:
                raise AtbError("unknown workspace repository")
        assert self.server.repo_root is not None
        return self.server.repo_root, self.server.repo_root.name

    def _repo_config(
        self, query: dict[str, list[str]]
    ) -> tuple[Path, config.Config, str | None]:
        repo_root, active_name = self._resolve_repo(query)
        cfg = config.load_config(repo_root)
        if self.server.enable_antigravity:
            # This flag never edits the checkout or replaces an existing runner.
            runners = cfg.extra.setdefault("runners", {})
            if isinstance(runners, dict):
                runners.setdefault("antigravity", runner.PRESETS["antigravity"].copy())
        return repo_root, cfg, active_name

    def _context(
        self, query: dict[str, list[str]]
    ) -> tuple[Path, config.Config, list[Sheet], str | None]:
        repo_root, cfg, active_name = self._repo_config(query)
        sheets = (self.server.files[repo_root].sheets(_sheets)
                  if self.command == "GET" else _sheets(repo_root))
        return repo_root, cfg, sheets, active_name

    def _live_tasks(self, query: dict[str, list[str]]) -> dict:
        """Share overlapping console reads. Keep full API and write paths independent."""
        repo_root, _ = self._resolve_repo(query)
        server = self.server
        paused = query["activity"] == ["paused"]
        note_dir = None
        if not server.redact and not server.read_only:
            note_dir = notes.storage_root(repo_root) / ".taskboard/notes"
        running = tuple(server.running_tasks(repo_root))
        key = (
            "tasks", repo_root, paused, server.files[repo_root].read_key(note_dir),
            running, server.stream_probes.revision(repo_root), server.summaries.revision(repo_root),
        )

        def collect() -> dict:
            _, cfg, sheets, _ = self._context(query)
            if paused:
                status, activity = "paused", {}
            else:
                status, activity = server.deferred_summary(repo_root, cfg, sheets, "activity")
            payload = _payload_tasks(
                repo_root, cfg, sheets, activity=activity, activity_state=status, note_dir=note_dir,
            )
            payload["activity_state"] = status
            payload["activity_source"] = "none" if paused else "worktree_or_branch"
            payload["other_worktrees"] = _other_worktree_count(repo_root, cfg, sheets)
            for row in payload["tasks"]:
                if row["id"] in running:
                    row.update(runner_active=True, stale=False, stale_reason=None)
                elif row["status"] in checks.ACTIVE_STATUSES:
                    last = runner.last_run_record(repo_root, row["id"])
                    if last and isinstance(last.get("exit_code"), int):
                        row["runner_exit"] = last["exit_code"]
            return payload

        return server.reads.run(key, collect)

    def _has_header(self, name: str) -> bool:
        get_all = getattr(self.headers, "get_all", None)
        if callable(get_all):
            return bool(get_all(name))
        return self.headers.get(name) is not None

    def _drain_small_body(self) -> None:
        """Drain a small unread POST body before an early HTTP error reply.

        On Windows (Winsock), closing a socket while unread request bytes sit
        in the receive buffer sends TCP RST, causing ``http.client`` /
        ``urllib`` clients to raise ``ConnectionAbortedError (WinError 10053)``
        instead of reading the 400/403/404/501 JSON error response.
        """
        if self._has_header("Transfer-Encoding"):
            self.close_connection = True
            return
        get_all = getattr(self.headers, "get_all", None)
        lengths = get_all("Content-Length") if callable(get_all) else None
        if lengths is None:
            single = self.headers.get("Content-Length")
            lengths = [single] if single is not None else []
        if not lengths:
            return
        if len(lengths) != 1:
            self.close_connection = True
            return
        raw_len = lengths[0].strip()
        if not raw_len or not raw_len.isascii() or not raw_len.isdigit():
            self.close_connection = True
            return
        trimmed = raw_len.lstrip("0") or "0"
        if len(trimmed) > len(str(_MAX_POST_BODY_BYTES)):
            self.close_connection = True
            return
        length = int(trimmed)
        if length == 0:
            return
        if length > _MAX_POST_BODY_BYTES:
            self.close_connection = True
            return
        conn = getattr(self, "connection", None)
        old_timeout = None
        timeout_changed = False
        if conn is not None and hasattr(conn, "gettimeout") and hasattr(conn, "settimeout"):
            try:
                old_timeout = conn.gettimeout()
                if old_timeout is None or old_timeout > 0.25:
                    conn.settimeout(0.25)
                    timeout_changed = True
            except OSError:
                pass
        try:
            drained = self.rfile.read(length)
            if len(drained) < length:
                self.close_connection = True
        except OSError:
            self.close_connection = True
        finally:
            if timeout_changed and conn is not None:
                try:
                    conn.settimeout(old_timeout)
                except OSError:
                    pass

    def _read_json_body(self) -> dict[str, Any]:
        if self._has_header("Transfer-Encoding"):
            self.close_connection = True
            raise AtbError("Transfer-Encoding is not supported")
        get_all = getattr(self.headers, "get_all", None)
        lengths = get_all("Content-Length") if callable(get_all) else None
        if lengths is None:
            single = self.headers.get("Content-Length")
            lengths = [single] if single is not None else []
        if not lengths:
            return {}
        if len(lengths) != 1:
            self.close_connection = True
            raise AtbError("duplicate Content-Length header")
        raw_len = lengths[0].strip()
        if not raw_len or not raw_len.isascii() or not raw_len.isdigit():
            self.close_connection = True
            raise AtbError("invalid Content-Length")
        trimmed = raw_len.lstrip("0") or "0"
        if len(trimmed) > len(str(_MAX_POST_BODY_BYTES)):
            self.close_connection = True
            raise _PayloadTooLargeError("request body too large")
        length = int(trimmed)
        if length > _MAX_POST_BODY_BYTES:
            self.close_connection = True
            raise _PayloadTooLargeError("request body too large")
        if length == 0:
            return {}
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype and ctype != "application/json":
            self._drain_small_body()
            raise AtbError("Content-Type must be application/json")
        raw = self.rfile.read(length)
        if len(raw) < length:
            self.close_connection = True
            raise AtbError("truncated request body")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise AtbError("invalid JSON body") from exc
        if not isinstance(parsed, dict):
            raise AtbError("JSON body must be an object")
        return parsed

    # -- routing --------------------------------------------------------- #

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            if path in STATIC_FILES:
                self._serve_static(path)
            elif path == "/favicon.ico":
                self._send(b"", "image/x-icon", status=204)
            elif path == "/api/v1/workspace":
                active = (query.get("repo") or [None])[0]
                if not active and self.server.workspace:
                    picked = workspace_mod.resolve_repo(self.server.workspace, None)
                    active = picked.name if picked else None
                ws_key = ("workspace", active or "", bool(self.server.read_only), bool(self.server.demo))

                def _build_workspace() -> dict:
                    payload = _payload_workspace(self.server.workspace, active)
                    payload["read_only"] = bool(self.server.read_only)
                    payload["demo"] = bool(self.server.demo)
                    payload["repo_name"] = (
                        active
                        or (self.server.repo_root.name if self.server.repo_root else None)
                    )
                    return payload

                ws_payload = self.server.reads.run(ws_key, _build_workspace)
                self._send_json(ws_payload)
            elif self.server.observe and path not in (
                "/api/v1/overview",
                "/api/v1/sessions",
                "/api/v1/stream",
            ):
                self._send_json(
                    {
                        "error": "task endpoints are unavailable in observe "
                                 "mode (no .taskboard/); only /api/v1/overview, "
                                 "/api/v1/sessions and /api/v1/stream work"
                    },
                    status=404,
                )
            elif path == "/api/v1/overview" and self.server.observe:
                self._send_json(_payload_observe_overview())
            elif path == "/api/v1/overview":
                repo_root, cfg, sheets, _ = self._context(query)
                paused = query.get("activity") == ["paused"]
                merged_today = self.server.cached_merged_today(repo_root, cfg)
                budgets_payload = None if paused else self.server.cached_budgets(repo_root, cfg)
                # Overview only needs status counts. Avoid a second full review,
                # session scan and pairwise merge simulation on every refresh.
                overview = _payload_overview(
                    repo_root,
                    cfg,
                    [{"status": s.status} for s in sheets],
                    paused=paused,
                    merged_today=merged_today,
                    budgets_payload=budgets_payload,
                )
                self._send_json(overview)
            elif path == "/api/v1/tasks":
                if query.get("activity") in (["deferred"], ["paused"]):
                    self._send_json(self._live_tasks(query))
                else:
                    repo_root, cfg, sheets, _ = self._context(query)
                    self._send_json(_payload_tasks(repo_root, cfg, sheets))
            elif path == "/api/v1/conflicts":
                repo_root, cfg, sheets, _ = self._context(query)
                self._send_json(_payload_conflicts(repo_root, cfg, sheets))
            elif path == "/api/v1/scan":
                repo_root, cfg, sheets, _ = self._context(query)
                file_filter = (query.get("file") or [None])[0]
                if file_filter == "":
                    file_filter = None
                lines_raw = (query.get("lines") or ["1"])[0]
                if lines_raw not in ("0", "1"):
                    self._send_json(
                        {"error": "invalid lines parameter: must be 0 or 1"},
                        status=400,
                    )
                    return
                self._send_json(
                    _payload_scan(
                        repo_root,
                        cfg,
                        sheets,
                        file_filter=file_filter,
                        include_lines=(lines_raw == "1"),
                        demo=bool(self.server.demo),
                    )
                )
            elif path == "/api/v1/handoff":
                repo_root, cfg, _ = self._repo_config(query)
                finding_id = (query.get("finding") or [""])[0]
                file_path = (query.get("file") or [""])[0]
                owner = (query.get("owner") or [None])[0]
                lang = (query.get("lang") or ["en"])[0]
                status, payload = _payload_handoff(
                    repo_root,
                    cfg,
                    finding=finding_id,
                    file_path=file_path,
                    owner=owner,
                    lang=lang,
                    demo=bool(self.server.demo),
                )
                self._send_json(payload, status=status)
            elif path == "/api/v1/doctor":
                repo_root, _ = self._resolve_repo(query)
                self._send_json(
                    _payload_doctor(repo_root, demo=bool(self.server.demo))
                )
            elif path == "/api/v1/mcp-config":
                self._resolve_repo(query)
                strict_query = urllib.parse.parse_qs(
                    parsed.query, keep_blank_values=True
                )
                if "client" in strict_query:
                    client_vals = strict_query["client"]
                    if len(client_vals) != 1 or not client_vals[0].strip():
                        self._send_json({"error": "invalid client"}, status=400)
                        return
                    client_name = client_vals[0]
                else:
                    client_name = "claude"
                flags: dict[str, bool] = {}
                for flag_name in ("read_only", "scan_only"):
                    if flag_name not in strict_query:
                        flags[flag_name] = False
                        continue
                    vals = strict_query[flag_name]
                    if len(vals) != 1 or vals[0] not in ("0", "1"):
                        self._send_json(
                            {
                                "error": (
                                    f"invalid {flag_name} parameter: "
                                    "must be a single 0 or 1 value"
                                )
                            },
                            status=400,
                        )
                        return
                    flags[flag_name] = vals[0] == "1"
                status, payload = _payload_mcp_config(
                    client=client_name,
                    read_only=flags["read_only"],
                    scan_only=flags["scan_only"],
                    demo=bool(self.server.demo),
                )
                self._send_json(payload, status=status)
            elif path == "/api/v1/templates":
                repo_root, cfg, _ = self._repo_config(query)
                self._send_json(_payload_templates(cfg))
            elif path == "/api/v1/archive":
                repo_root, cfg, sheets, _ = self._context(query)
                self._send_json(_payload_archive(repo_root, cfg, sheets))
            elif path == "/api/v1/batch/sync-preview":
                repo_root, cfg, sheets, _ = self._context(query)
                self._send_json(_payload_batch_sync_preview(repo_root, cfg, sheets))
            elif path == "/api/v1/runners":
                repo_root, cfg, _ = self._repo_config(query)
                self._send_json(_payload_runners(cfg))
            elif path == "/api/v1/standup":
                repo_root, cfg, sheets, _ = self._context(query)
                since_raw = (query.get("since") or ["24h"])[0]
                agent_filter = (query.get("agent") or [None])[0]
                lang = (query.get("lang") or ["en"])[0]
                if lang not in ("en", "zh"):
                    lang = "en"
                digest = standup.collect_standup(
                    repo_root,
                    cfg,
                    sheets,
                    since=since_raw,
                    agent=agent_filter,
                )
                digest["markdown"] = standup.render_standup(
                    digest, lang=lang, fmt="markdown"
                )
                digest["text"] = standup.render_standup(
                    digest, lang=lang, fmt="text"
                )
                self._send_json(digest)
            elif path == "/api/v1/stats":
                repo_root, cfg, sheets, _ = self._context(query)
                since_raw = (query.get("since") or [None])[0]
                agent_filter = (query.get("agent") or [None])[0]
                include_tokens = (query.get("tokens") or ["0"])[0] == "1"
                paused = query.get("activity") == ["paused"]
                self._send_json(
                    self.server.cached_stats(
                        repo_root,
                        cfg,
                        sheets,
                        since_raw=since_raw,
                        agent=agent_filter,
                        include_tokens=include_tokens,
                        paused=paused,
                    )
                )
            elif path.startswith("/api/v1/tasks/"):
                rest = path[len("/api/v1/tasks/"):]
                sub: str | None = None
                task_id = rest
                for suffix, sub_name in (
                    ("/prompt", "prompt"),
                    ("/diff", "diff"),
                    ("/run-log", "run-log"),
                    ("/pr", "pr"),
                ):
                    if rest.endswith(suffix):
                        task_id = rest[: -len(suffix)]
                        sub = sub_name
                        break
                if not _cli()._TASK_ID_RE.fullmatch(task_id):
                    self._send_json({"error": "invalid task id"}, status=400)
                    return
                if sub is None:
                    repo_root, cfg, sheets, _ = self._context(query)
                    if query.get("activity") in (["deferred"], ["paused"]):
                        if query.get("activity") == ["paused"]:
                            status, totals = "paused", {}
                        else:
                            status, totals = self.server.deferred_summary(repo_root, cfg, sheets, "usage")
                        detail = _payload_task(
                            repo_root, cfg, task_id, usage_data=totals.get(task_id, {}), all_sheets=sheets,
                        )
                        detail["usage_state"] = status
                        self._send_json(detail)
                    else:
                        self._send_json(_payload_task(repo_root, cfg, task_id, all_sheets=sheets))
                else:
                    repo_root, cfg, _ = self._repo_config(query)
                    if sub == "prompt":
                        lang = (query.get("lang") or ["en"])[0]
                        self._send_json(_task_prompt(repo_root, cfg, task_id, lang=lang))
                    elif sub == "diff":
                        file_path = (query.get("file") or [None])[0]
                        self._send_json(
                            _payload_diff(repo_root, cfg, task_id, file_path=file_path)
                        )
                    elif sub == "run-log":
                        running = self.server.is_run_active(repo_root, task_id)
                        self._send_json(
                            _payload_run_log(repo_root, task_id, running=running)
                        )
                    elif sub == "pr":
                        lang = (query.get("lang") or ["en"])[0]
                        self._send_json(_payload_pr(repo_root, cfg, task_id, lang=lang))
            elif path == "/api/v1/events":
                day = (query.get("day") or [None])[0]
                if day is not None:
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                        self._send_json(
                            {"error": "day must be a valid YYYY-MM-DD date"},
                            status=400,
                        )
                        return
                    try:
                        datetime.fromisoformat(day)
                    except ValueError:
                        self._send_json(
                            {"error": "day must be a valid YYYY-MM-DD date"},
                            status=400,
                        )
                        return
                days_raw = (query.get("days") or [None])[0]
                days = None
                if days_raw is not None:
                    try:
                        days = int(days_raw)
                    except ValueError:
                        self._send_json(
                            {
                                "error": (
                                    f"days must be an integer between "
                                    f"{_MIN_EVENTS_DAYS} and {_MAX_EVENTS_DAYS}"
                                )
                            },
                            status=400,
                        )
                        return
                    if not (_MIN_EVENTS_DAYS <= days <= _MAX_EVENTS_DAYS):
                        self._send_json(
                            {
                                "error": (
                                    f"days must be between "
                                    f"{_MIN_EVENTS_DAYS} and {_MAX_EVENTS_DAYS}"
                                )
                            },
                            status=400,
                        )
                        return
                task_id = (query.get("task") or [None])[0]
                if task_id is not None and not _cli()._TASK_ID_RE.fullmatch(task_id):
                    self._send_json({"error": "invalid task id"}, status=400)
                    return
                repo_root, cfg, sheets, _ = self._context(query)
                self._send_json(
                    self.server.cached_events(
                        repo_root, cfg, sheets, day=day, days=days,
                        task_id=task_id,
                    )
                )
            elif path == "/api/v1/sessions":
                fresh = (query.get("fresh") or ["0"])[0] == "1"
                since_spec = (query.get("since") or [None])[0]
                adapter_name = (query.get("adapter") or [None])[0]
                if self.server.observe:
                    self._send_json(
                        self.server.cached_sessions(
                            None, None, [], since_spec, adapter_name, fresh=fresh
                        )
                    )
                else:
                    repo_root, cfg, sheets, _ = self._context(query)
                    self._send_json(
                        self.server.cached_sessions(
                            repo_root, cfg, sheets, since_spec, adapter_name, fresh=fresh
                        )
                    )
            elif path == "/api/v1/stream":
                self._serve_stream(query)
            else:
                self._send_json({"error": "not found"}, status=404)
        except SheetError:
            self._send_json({"error": "invalid task sheet"}, status=404)
        except (ConfigError, GitError):
            self._send_json({"error": "repository error"}, status=500)
        except AtbError as exc:
            msg = str(exc)
            is_invalid = msg.lower().startswith("invalid ")
            if os.sep in msg or (os.altsep and os.altsep in msg):
                msg = "invalid request" if is_invalid else "request failed"
            self._send_json({"error": msg}, status=400 if is_invalid else 404)
        except Exception:  # one broken payload must never kill a request
            self._send_json({"error": "internal server error"}, status=500)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        if self.server.observe:
            self._drain_small_body()
            self._send_json(
                {
                    "error": "task endpoints are unavailable in observe "
                             "mode (no .taskboard/); only /api/v1/overview, "
                             "/api/v1/sessions and /api/v1/stream work"
                },
                status=404,
            )
            return
        if self.server.read_only:
            self._drain_small_body()
            self._send_json(
                {"error": "write endpoints are disabled in read-only mode"},
                status=501,
            )
            return

        provided = (self.headers.get("X-ATB-Token") or "").strip()
        if not provided or not hmac.compare_digest(provided, self.server.csrf_token):
            self._drain_small_body()
            self._send_json({"error": "invalid or missing action token"}, status=403)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            body = self._read_json_body()
            repo_root, cfg, _ = self._repo_config(query)
            if path == "/api/v1/issues/preview":
                status, payload = _action_preview_issue(self.server, repo_root, body)
                self._send_json(payload, status=status)
                return

            if path == "/api/v1/batch/check":
                status, payload = _action_batch_check(
                    repo_root,
                    cfg,
                    body,
                    write_lock=self.server.repo_lock(repo_root),
                )
                self._send_json(payload, status=status)
                return

            if path == "/api/v1/tasks":
                with self.server.repo_lock(repo_root):
                    status, payload = _action_create_task(repo_root, cfg, body)
                self._send_json(payload, status=status)
                return

            if path == "/api/v1/adopt":
                with self.server.repo_lock(repo_root):
                    status, payload = _action_adopt_worktree(repo_root, cfg, body)
                self._send_json(payload, status=status)
                return

            if path == "/api/v1/archive":
                with self.server.repo_lock(repo_root):
                    status, payload = _action_archive_apply(repo_root, cfg, body)
                self._send_json(payload, status=status)
                return

            if path == "/api/v1/archive/restore":
                with self.server.repo_lock(repo_root):
                    status, payload = _action_archive_restore(repo_root, body)
                self._send_json(payload, status=status)
                return

            if path.startswith("/api/v1/tasks/"):
                rest = path[len("/api/v1/tasks/"):]
                action: str | None = None
                task_id = rest
                for suffix, act in (
                    ("/run/cancel", "run_cancel"),
                    ("/start", "start"),
                    ("/check", "check"),
                    ("/note", "note"),
                    ("/review", "review"),
                    ("/rework", "rework"),
                    ("/done", "done"),
                    ("/edit", "edit"),
                    ("/sync", "sync"),
                    ("/run", "run"),
                ):
                    if rest.endswith(suffix):
                        task_id = rest[: -len(suffix)]
                        action = act
                        break
                if action is not None:
                    if not _cli()._TASK_ID_RE.fullmatch(task_id):
                        self._send_json({"error": "invalid task id"}, status=400)
                        return
                    if action == "check":
                        status, payload = _action_check_task(
                            repo_root,
                            cfg,
                            task_id,
                            body,
                            write_lock=self.server.repo_lock(repo_root),
                        )
                    elif action == "run_cancel":
                        status, payload = _action_cancel_run_task(
                            self.server, repo_root, task_id
                        )
                    else:
                        with self.server.repo_lock(repo_root):
                            if action == "start":
                                status, payload = _action_start_task(repo_root, cfg, task_id, body)
                            elif action == "note":
                                status, payload = _action_add_note(repo_root, cfg, task_id, body)
                            elif action == "review":
                                status, payload = _action_review_task(repo_root, cfg, task_id)
                            elif action == "rework":
                                status, payload = _action_rework_task(repo_root, cfg, task_id, body)
                            elif action == "done":
                                status, payload = _action_done_task(repo_root, cfg, task_id, body)
                            elif action == "edit":
                                status, payload = _action_edit_task(repo_root, cfg, task_id, body)
                            elif action == "sync":
                                status, payload = _action_sync_task(repo_root, cfg, task_id, body)
                            elif action == "run":
                                status, payload = _action_run_task(
                                    self.server, repo_root, cfg, task_id, body
                                )
                    self._send_json(payload, status=status)
                    return

            self._send_json({"error": "not found"}, status=404)
        except _PayloadTooLargeError as exc:
            self._send_json({"error": str(exc)}, status=413)
        except RevisionConflictError as exc:
            self._send_json({"error": str(exc)}, status=409)
        except CheckError as exc:
            msg = str(exc)
            if os.sep in msg or (os.altsep and os.altsep in msg):
                msg = "check failed"
            self._send_json({"error": msg}, status=409)
        except SheetError:
            self._send_json({"error": "invalid task sheet"}, status=400)
        except (ConfigError, GitError) as exc:
            msg = str(exc)
            if os.sep in msg or (os.altsep and os.altsep in msg):
                msg = "repository error"
            self._send_json({"error": msg}, status=500)
        except AtbError as exc:
            msg = str(exc)
            if os.sep in msg or (os.altsep and os.altsep in msg):
                msg = "request failed"
            status_code = 404 if "not found" in msg.lower() else 400
            self._send_json({"error": msg}, status=status_code)
        except Exception:
            self._send_json({"error": "internal server error"}, status=500)

    def _serve_static(self, path: str) -> None:
        filename, content_type = STATIC_FILES[path]
        try:
            raw, gz, raw_etag, gz_etag = _get_static_asset(filename)
        except (KeyError, OSError):
            self._send_json({"error": "internal server error"}, status=500)
            return
        if path == "/":
            # Dynamic HTML injects per-server CSRF token / low-resource meta:
            # NEVER attach an ETag or cacheable Cache-Control to '/'.
            body = raw
            if self.server.low_resource and not self.server.observe:
                body = body.replace(
                    b"</head>",
                    b'  <meta name="atb-low-resource" content="1">\n</head>',
                    1,
                )
            if not self.server.read_only and self.server.csrf_token:
                meta = f'  <meta name="atb-token" content="{self.server.csrf_token}">\n</head>'
                body = body.decode("utf-8").replace("</head>", meta, 1).encode("utf-8")
            self._send(
                body,
                content_type,
                cache_control="no-store",
                compress=True,
                precompressed=gz if body is raw else None,
            )
            return

        # Select representation BEFORE conditional validation so gzip and
        # identity representations carry distinct strong ETags (RFC 9110 §8.8.3.3).
        accept_enc = _join_header_values(getattr(self, "headers", None), "Accept-Encoding")
        use_gzip = _accepts_gzip(accept_enc) and len(gz) < len(raw)
        selected_body = gz if use_gzip else raw
        selected_etag = gz_etag if use_gzip else raw_etag

        inm = _join_header_values(getattr(self, "headers", None), "If-None-Match")
        if _etag_matches(inm, selected_etag):
            self._send_not_modified(selected_etag)
            return
        self._send(
            selected_body,
            content_type,
            cache_control="no-cache",
            etag=selected_etag,
            already_encoded=use_gzip,
            vary_encoding=True,
        )

    def _client_disconnected(self) -> bool:
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _serve_stream(self, query: dict[str, list[str]]) -> None:
        """SSE: one ``refresh`` event whenever .taskboard/ or HEAD changes."""
        if not self.server._sse_sem.acquire(blocking=False):
            self._send_json(
                {"error": "too many stream connections"}, status=503
            )
            return
        try:
            if self.server.observe:
                repo_root = None
            else:
                try:
                    repo_root, _ = self._resolve_repo(query)
                except AtbError:
                    self._send_json({"error": "unknown workspace repository"}, status=404)
                    return

            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            try:
                poll = max(0.05, float(self.server.poll))
                stop_event = self.server._stop_event
                last = None
                progress = repo_root is not None and query.get("progress") == ["1"]
                note_dir = None
                if progress and not self.server.redact and not self.server.read_only:
                    note_dir = notes.storage_root(repo_root) / ".taskboard/notes"
                previous_stamp = None
                if progress:
                    files = self.server.files[repo_root]

                    def encode_progress() -> bytes:
                        rows = _progress_rows(files.sheets(_sheets), note_dir)
                        data = json.dumps({"tasks": rows}, ensure_ascii=False, separators=(",", ":"))
                        return f"event: progress\ndata: {data}\n\n".encode("utf-8")

                last_write = time.monotonic()
                while not stop_event.is_set():
                    if self._client_disconnected():
                        break
                    if progress:
                        stamp, wire = files.sample(
                            note_dir, encode_progress, fresh=previous_stamp is None,
                        )
                        if stamp != previous_stamp:
                            if previous_stamp is None or stamp[:3] != previous_stamp[:3]:
                                self.wfile.write(wire)
                                self.wfile.flush()
                            # A test receipt can change readiness without a sheet edit.
                            previous_stamp = stamp
                            last = None
                    checksum = (
                        self.server.progress_revision(repo_root) if progress
                        else self.server.stream_checksum(repo_root)
                    )
                    now = time.monotonic()
                    if checksum != last:
                        last = checksum
                        payload = json.dumps(
                            {"type": "refresh", "checksum": checksum}
                        )
                        self.wfile.write(
                            f"event: refresh\ndata: {payload}\n\n".encode("utf-8")
                        )
                        self.wfile.flush()
                        last_write = now
                    elif now - last_write >= 30.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_write = now
                    if stop_event.wait(poll):
                        break
            except Exception:
                return
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            self.server._sse_sem.release()


class _PayloadTooLargeError(Exception):
    pass


def nonlocal_host_warning(host: str) -> str | None:
    """The warning printed when --host is not a loopback address."""
    normalized = normalize_host(host)
    if _is_loopback_host(normalized):
        return None
    warning = (
        f"warning: atb serve is bound to {normalized!r}, which other machines can "
        "reach; the console shows local task data. Keep it on 127.0.0.1 "
        "unless you know why not."
    )
    if _parse_ip_address(normalized) is None:
        warning += (
            " Requests must also send a Host header matching the Host "
            f"allow-list (including '{normalized}:<port>') or they will be "
            "rejected with 403."
        )
    return warning


def build_server(
    repo_root: Path | None,
    *,
    host: str = _DEFAULT_HOST,
    port: int = 8766,
    poll: float = 5.0,
    observe: bool = False,
    redact: bool = False,
    read_only: bool = True,
    demo: bool = False,
    workspace: list[workspace_mod.WorkspaceRepo] | None = None,
    max_connections: int = _DEFAULT_MAX_CONNECTIONS,
    max_sse_connections: int = _DEFAULT_MAX_SSE_CONNECTIONS,
    request_timeout: float = _DEFAULT_REQUEST_TIMEOUT,
    max_header_bytes: int = _MAX_HEADER_BYTES,
    sessions_ttl: float = _DEFAULT_SESSIONS_TTL,
) -> _ServeServer:
    normalized_host = normalize_host(host)
    effective_read_only = bool(read_only) or not _is_loopback_host(normalized_host)
    server = _ServeServer(
        (normalized_host, port),
        _RequestHandler,
        repo_root=repo_root,
        observe=observe or (repo_root is None and not workspace),
        redact=redact,
        read_only=effective_read_only,
        demo=demo,
        workspace=workspace,
        poll=poll,
        allowed_hosts=set(),
        max_connections=max_connections,
        max_sse_connections=max_sse_connections,
        request_timeout=request_timeout,
        max_header_bytes=max_header_bytes,
        sessions_ttl=sessions_ttl,
    )
    server.allowed_hosts = _allowed_hosts(
        normalized_host, server.server_address[1]
    )
    return server


def run(
    repo_root: Path | None = None,
    *,
    host: str = _DEFAULT_HOST,
    port: int = 8766,
    poll: float = 5.0,
    read_only: bool = True,
    observe: bool = False,
    redact: bool = False,
    open_browser: bool = False,
    demo: bool = False,
    workspace: list[workspace_mod.WorkspaceRepo] | None = None,
    enable_antigravity: bool = False,
    low_resource: bool = False,
) -> int:
    """Serve the console until interrupted; returns the exit code."""
    if os.environ.get("ATB_TEST_FAULTHANDLER") == "1":
        import faulthandler

        faulthandler.dump_traceback_later(10, exit=False, repeat=False)
    if repo_root is None and not workspace:
        observe = True
    normalized_host = normalize_host(host)
    warning = nonlocal_host_warning(normalized_host)
    if warning:
        import sys

        print(warning, file=sys.stderr)

    effective_read_only = bool(read_only) or observe or not _is_loopback_host(normalized_host)
    if enable_antigravity and (effective_read_only or demo or workspace):
        raise AtbError("--enable-antigravity requires one writable loopback repository")
    build_kwargs: dict[str, Any] = {
        "host": normalized_host,
        "port": port,
        "poll": poll,
        "observe": observe,
        "redact": redact,
    }
    if not effective_read_only:
        build_kwargs["read_only"] = False
    if demo:
        build_kwargs["demo"] = True
    if workspace is not None:
        build_kwargs["workspace"] = workspace

    try:
        server = build_server(repo_root, **build_kwargs)
        if low_resource:
            server.low_resource = True
        if enable_antigravity:
            server.enable_antigravity = True
    except OSError as exc:
        display_host = _format_host_token(normalized_host)
        raise AtbError(
            f"cannot listen on {display_host}:{port}: {exc.strerror or exc} "
            "(is another process using this port? try --port <other>)"
        ) from exc
    address = server.server_address
    bound_host = _format_host_token(address[0])
    url = f"http://{bound_host}:{address[1]}"
    print(f"atb serve: {url} (poll {poll:g}s, Ctrl-C to stop)")
    if observe:
        print("observe mode: local agent sessions only (no .taskboard/)")
    elif demo:
        print("demo mode: temporary showcase repository (auto-cleaned on exit)")
    elif effective_read_only:
        print("read-only mode: write actions disabled")
    else:
        print("interactive mode: local actions enabled (CSRF-protected; pass --read-only to disable)")
    if workspace:
        names = ", ".join(r.name for r in workspace)
        print(f"workspace: {len(workspace)} repo(s) ({names})")

    timer = None
    if open_browser:
        timer = threading.Timer(0.25, webbrowser.open, args=[url])
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if timer is not None:
            timer.cancel()
        server.server_close()
    return 0
