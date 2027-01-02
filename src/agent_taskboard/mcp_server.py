"""Zero-dependency Model Context Protocol (MCP) stdio server (``atb mcp``).

Speaks JSON-RPC 2.0 over ``stdin``/``stdout`` (supporting both newline-delimited
JSON and ``Content-Length`` framing) so Claude Code, Cursor, Antigravity,
Codex, OpenCode, and any MCP-compatible host can inspect tasks, check scope and
conflicts, post milestone notes, and manage task sheets natively without shell
scraping or third-party dependencies.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from ._lazy import LazyModule
from .errors import AtbError, CheckError

archive = LazyModule("archive", globals())
config = LazyModule("config", globals())
doctor = LazyModule("doctor", globals())
history = LazyModule("history", globals())
issues = LazyModule("issues", globals())
lint = LazyModule("lint", globals())
mcp_scan = LazyModule("mcp_scan", globals())
next_cmd = LazyModule("next_cmd", globals())
notes = LazyModule("notes", globals())
pr = LazyModule("pr", globals())
serve = LazyModule("serve", globals())
sheet = LazyModule("sheet", globals())
standup = LazyModule("standup", globals())


def __getattr__(name: str) -> Any:
    """Preserve explicit imports of the original MCP re-exports."""
    if name == "to_dict":
        return sheet.to_dict
    if name == "scan":
        from importlib import import_module

        return import_module(".scan", __package__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOLS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
_MODERN = "2026-07-28"
_META = "io.modelcontextprotocol/"
_INFO = {"name": "agent-taskboard", "version": __version__}
_CAPABILITIES = {"tools": {}, "resources": {}, "prompts": {}}
_MAX_MESSAGE_BYTES = 4 * 1024 * 1024
_EOF = object()


class _FrameError(ValueError):
    """Malformed or oversized JSON-RPC stdio frame."""

    def __init__(
        self, message: str, *, framing: str = "line", fatal: bool = False
    ) -> None:
        super().__init__(message)
        self.framing = framing
        self.fatal = fatal


class _UnknownToolError(Exception):
    """Raised when a client invokes an unknown MCP tool name."""

_READ_ONLY_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "atb_status",
        "description": "Show the taskboard status summary and task list (optionally only stale tasks).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "stale_only": {
                    "type": "boolean",
                    "description": "When true, return only doing tasks flagged as stale.",
                }
            },
        },
    },
    {
        "name": "atb_next",
        "description": "Read-only coordinator triage: tasks awaiting review, in progress, and dispatchable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "Optional agent name filter.",
                }
            },
        },
    },
    {
        "name": "atb_show",
        "description": "Inspect one task sheet (metadata, allow/deny scope, body, readiness evidence).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."}
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_prompt",
        "description": "Generate the self-contained agent handoff prompt for a started task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "lang": {
                    "type": "string",
                    "enum": ["en", "zh"],
                    "description": "Prompt language (default: en).",
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_conflicts",
        "description": "Detect cross-task file overlaps, real git merge-tree conflicts, and baseline drift.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "atb_lint",
        "description": "Validate task sheets for common mistakes before dispatch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional task IDs (default: all todo sheets).",
                }
            },
        },
    },
    {
        "name": "atb_doctor",
        "description": "Run one-shot read-only repository, worktree, and agent adapter health checks.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "atb_log",
        "description": "Show chronological history for a task (status changes, tests, notes, merges).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."}
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_diff",
        "description": "Inspect bounded structured unified git diff (committed + uncommitted) for a task or single file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "file": {
                    "type": "string",
                    "description": "Optional repository-relative file path to narrow the diff.",
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_stats",
        "description": "Per-agent throughput, rework rate, median/P90 cycle time, test failure rate, and token budgets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {
                    "type": "string",
                    "description": "Optional start date YYYY-MM-DD.",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional agent name filter.",
                },
            },
        },
    },
    {
        "name": "atb_pr",
        "description": "Generate an evidence-backed GitHub Pull Request Markdown description and readiness report (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "lang": {
                    "type": "string",
                    "enum": ["en", "zh"],
                    "description": "Markdown language (default: en).",
                },
                "include_notes": {
                    "type": "boolean",
                    "description": "Include collapsible progress notes section (default: true).",
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_standup",
        "description": "Generate a daily multi-agent standup digest (shipped, ready, blocked, in-progress, stale, conflicts) as JSON + Markdown (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {
                    "type": "string",
                    "description": "Activity window for shipped tasks: 12h / 24h / 3d / YYYY-MM-DD (default: 24h).",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional agent name filter.",
                },
                "lang": {
                    "type": "string",
                    "enum": ["en", "zh"],
                    "description": "Rendered digest language (default: en).",
                },
            },
        },
    },
    {
        "name": "atb_archive_list",
        "description": "Preview eligible done/dropped archive candidates and list already archived task sheets (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "before": {
                    "type": "string",
                    "description": "Optional YYYY-MM-DD or ISO-8601 cutoff; select tasks created before this timestamp.",
                },
                "older_than_days": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional age threshold in days (>= 0).",
                },
                "keep_recent": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional number of most recent eligible finished tasks to keep active (default: 0).",
                },
            },
        },
    },
)

_WRITE_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "atb_new",
        "description": "Create a new task sheet with allow/deny scope globs, optional [templates.<name>], optional GitHub Issue import (from_issue), and automatic lint report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Task title (required unless from_issue is provided).",
                },
                "agent": {"type": "string", "description": "Target agent name (optional when template defines one)."},
                "template": {"type": "string", "description": "Optional [templates.<name>] preset from config.toml."},
                "from_issue": {
                    "type": "string",
                    "description": "Optional GitHub issue reference (#42, 42, owner/repo#42, or issue URL) fetched via read-only gh CLI.",
                },
                "issue_repo": {
                    "type": "string",
                    "description": "Optional GitHub repository override ('owner/repo') when using from_issue.",
                },
                "allow": {"type": "array", "items": {"type": "string"}},
                "deny": {"type": "array", "items": {"type": "string"}},
                "depends": {"type": "array", "items": {"type": "string"}},
                "body": {"type": "string", "description": "Optional Markdown body."},
            },
        },
    },
    {
        "name": "atb_start",
        "description": "Validate dependencies and create/resume an isolated git worktree for a task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "force": {"type": "boolean", "description": "Skip unmet dependency refusal."},
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_check",
        "description": "Scope-check committed and uncommitted changes for a task, optionally running tests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "run_tests": {"type": "boolean", "description": "Run the configured test command."},
                "strict": {"type": "boolean", "description": "Fail when uncommitted files exist."},
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_note",
        "description": "Append a short milestone note to a task, or list notes when text is omitted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "text": {"type": "string", "description": "Note text (omit to list notes)."},
                "by": {"type": "string", "description": "Optional author name."},
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_review",
        "description": "Move a doing/rework task into review and return its structured readiness report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."}
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_rework",
        "description": "Send a task back to rework with review notes hoisted on the next handoff prompt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "note": {"type": "string", "description": "Rework feedback note."},
            },
            "required": ["id", "note"],
        },
    },
    {
        "name": "atb_sync",
        "description": "Preview (dry_run=true by default) or sync a task branch with the target branch via rebase or merge.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "mode": {
                    "type": "string",
                    "enum": ["rebase", "merge"],
                    "description": "Sync strategy (default: rebase).",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "When true (default), predict conflicts via git merge-tree without modifying the worktree.",
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "atb_archive_apply",
        "description": "Move eligible finished (done/dropped) task sheets into .taskboard/archive/, or restore an archived sheet when restore_id is given.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of specific task IDs to archive.",
                },
                "before": {
                    "type": "string",
                    "description": "Optional YYYY-MM-DD or ISO-8601 cutoff; archive tasks created before this timestamp.",
                },
                "older_than_days": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional age threshold in days (>= 0).",
                },
                "keep_recent": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional number of most recent eligible finished tasks to keep active (default: 0).",
                },
                "restore_id": {
                    "type": "string",
                    "description": "When provided, restore this archived task ID back into .taskboard/tasks/ instead of archiving.",
                },
            },
        },
    },
    {
        "name": "atb_edit",
        "description": "Edit an active or todo task sheet (title, agent, allow/deny scope, depends, body).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Task ID, e.g. T001."},
                "title": {"type": "string", "description": "Updated task title."},
                "agent": {"type": "string", "description": "Updated target agent name."},
                "allow": {"type": "array", "items": {"type": "string"}},
                "deny": {"type": "array", "items": {"type": "string"}},
                "depends": {"type": "array", "items": {"type": "string"}},
                "body": {"type": "string", "description": "Updated Markdown body."},
            },
            "required": ["id"],
        },
    },
)

_READ_ONLY_TOOL_NAMES = frozenset(tool["name"] for tool in _READ_ONLY_TOOLS)
_WRITE_TOOL_NAMES = frozenset(tool["name"] for tool in _WRITE_TOOLS)


def _unwrap_action(
    result: tuple[int, dict[str, Any]],
    *,
    default_error: str = "action failed",
    error_cls: type[Exception] = AtbError,
) -> dict[str, Any]:
    status_code, payload = result
    if status_code >= 400:
        msg = (
            str(payload.get("error") or default_error)
            if isinstance(payload, dict)
            else default_error
        )
        raise error_cls(msg)
    return payload


def _cli():
    from . import cli

    return cli


def _parse_archive_filters(args: dict[str, Any]) -> tuple[Any, int | None, int]:
    raw_before = args.get("before")
    if raw_before is None:
        before_dt = None
    elif isinstance(raw_before, str):
        cleaned_before = raw_before.strip()
        before_dt = (
            archive.parse_before_date(cleaned_before) if cleaned_before else None
        )
    else:
        raise AtbError("before must be a YYYY-MM-DD or ISO-8601 string")

    raw_older = args.get("older_than_days")
    if raw_older is None:
        older_than_days = None
    elif isinstance(raw_older, bool) or not isinstance(raw_older, int) or raw_older < 0:
        raise AtbError("older_than_days must be a non-negative integer")
    else:
        older_than_days = raw_older

    raw_keep = args.get("keep_recent")
    if raw_keep is None:
        keep_recent = 0
    elif isinstance(raw_keep, bool) or not isinstance(raw_keep, int) or raw_keep < 0:
        raise AtbError("keep_recent must be a non-negative integer")
    else:
        keep_recent = raw_keep

    return before_dt, older_than_days, keep_recent


def _strict_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    if key not in args:
        return default
    val = args[key]
    if not isinstance(val, bool):
        raise AtbError(f"{key} must be a boolean")
    return val


class McpServer:
    """One local checkout. Keep the selected tool boundary fixed until restart."""

    def __init__(
        self, repo_root: Path, *, read_only: bool = False, scan_only: bool = False,
        sample: bool = False, checkout_root: Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.checkout_root = checkout_root or self.repo_root
        self.sample = sample
        self.scan_only = sample or scan_only or config.read_board_config(self.repo_root) is None
        self.read_only = read_only or self.scan_only

    def _tools(self) -> list[dict[str, Any]]:
        tools = mcp_scan.tools(self.scan_only)
        if not self.scan_only:
            tools.extend(_READ_ONLY_TOOLS)
        if not self.read_only:
            tools.extend(_WRITE_TOOLS)
        return tools

    def _validate_id(self, task_id: Any) -> str:
        if not isinstance(task_id, str):
            raise AtbError(f"invalid task id: {task_id!r}")
        tid = task_id.strip()
        if not tid or not _cli()._TASK_ID_RE.fullmatch(tid):
            raise AtbError(f"invalid task id: {task_id!r}")
        return tid

    def _optional_str(self, args: dict[str, Any], key: str, default: str | None = None) -> str | None:
        if key not in args or args[key] is None:
            return default
        val = args[key]
        if not isinstance(val, str):
            raise AtbError(f"{key} must be a string")
        cleaned = val.strip()
        return cleaned if cleaned else default

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name in ("atb_scan", "atb_handoff"):
            return mcp_scan.call(self.checkout_root, name, args, scan_only=self.scan_only,
                                 sample=self.sample, board_root=self.repo_root)
        if self.scan_only:
            raise AtbError("Only atb_scan and atb_handoff are available in read-only scan mode.")
        if self.read_only and name in _WRITE_TOOL_NAMES:
            raise AtbError(f"tool {name!r} is disabled in --read-only mode")
        if name not in _READ_ONLY_TOOL_NAMES and name not in _WRITE_TOOL_NAMES:
            raise _UnknownToolError(f"unknown tool: {name}")

        cli = _cli()
        cfg = config.load_config(self.repo_root)

        if name == "atb_status":
            stale_only = _strict_bool(args, "stale_only", False)
            sheets = cli._load_tasks(self.repo_root)
            payload = serve._payload_tasks(self.repo_root, cfg, sheets)
            if stale_only:
                payload["tasks"] = [row for row in payload["tasks"] if row.get("stale")]
            return payload

        if name == "atb_next":
            agent_filter = self._optional_str(args, "agent")
            sheets = cli._load_tasks(self.repo_root)
            return next_cmd.collect_next(
                self.repo_root, cfg, sheets, agent=agent_filter
            )

        if name == "atb_show":
            tid = self._validate_id(args.get("id"))
            task = cli._load_task(self.repo_root, tid)
            if task.branch and task.base:
                return serve._payload_task(self.repo_root, cfg, tid, task=task)
            data = sheet.to_dict(task)
            data["body"] = task.body or ""
            return data

        if name == "atb_prompt":
            tid = self._validate_id(args.get("id"))
            lang = self._optional_str(args, "lang", "en") or "en"
            return serve._task_prompt(self.repo_root, cfg, tid, lang=lang)

        if name == "atb_conflicts":
            sheets = cli._load_tasks(self.repo_root)
            return serve._payload_conflicts(self.repo_root, cfg, sheets)

        if name == "atb_lint":
            ids = args.get("ids")
            validated_ids: list[str] | None = None
            if ids is not None:
                if not isinstance(ids, list):
                    raise AtbError("ids must be a list of task IDs")
                if ids:
                    validated_ids = [self._validate_id(raw_id) for raw_id in ids]
            sheet_files: dict[int, str] = {}
            sheets = cli._load_tasks(self.repo_root, sheet_files=sheet_files)
            if validated_ids is not None:
                by_id = {
                    s.id: s for s in sheets
                    if sheet_files.get(id(s)) == f"{s.id}.md"
                }
                targets = [
                    by_id[valid] if valid in by_id else cli._load_task(self.repo_root, valid)
                    for valid in validated_ids
                ]
            else:
                targets = [s for s in sheets if s.status == "todo"]
            known_ids = {s.id for s in sheets} | set(sheet.load_archived_statuses(self.repo_root))
            tree_cache: dict[str, tuple[set[str], set[str]] | None] = {}
            lint_issues = []
            for task in targets:
                lint_issues.extend(
                    lint.lint_sheet(
                        task, self.repo_root, known_ids=known_ids, id_prefix=cfg.id_prefix,
                        lang=config.resolve_lang(cfg=cfg), tree_cache=tree_cache,
                    )
                )
            return {
                "checked": [s.id for s in targets],
                "ok": not any(i.level == "error" for i in lint_issues),
                "issues": [i.to_dict() for i in lint_issues],
            }

        if name == "atb_doctor":
            payload, _rc = doctor.run_doctor(self.repo_root)
            return payload

        if name == "atb_log":
            tid = self._validate_id(args.get("id"))
            task = cli._load_task(self.repo_root, tid)
            return history.collect_task_history(self.repo_root, cfg, task)

        if name == "atb_diff":
            tid = self._validate_id(args.get("id"))
            file_path = self._optional_str(args, "file")
            return serve._payload_diff(self.repo_root, cfg, tid, file_path=file_path)

        if name == "atb_stats":
            since_raw = self._optional_str(args, "since")
            agent_filter = self._optional_str(args, "agent")
            sheets = cli._load_tasks(self.repo_root)
            return serve._payload_stats(
                self.repo_root, cfg, sheets, since_raw=since_raw, agent=agent_filter
            )

        if name == "atb_pr":
            tid = self._validate_id(args.get("id"))
            include_notes = _strict_bool(args, "include_notes", True)
            task = cli._load_task(self.repo_root, tid)
            lang = self._optional_str(args, "lang", "en") or "en"
            return pr.build_pr(
                self.repo_root, cfg, task, include_notes=include_notes, lang=lang
            )

        if name == "atb_standup":
            since_raw = self._optional_str(args, "since", "24h") or "24h"
            agent_filter = self._optional_str(args, "agent")
            lang = self._optional_str(args, "lang", "en") or "en"
            if lang not in ("en", "zh"):
                lang = "en"
            sheets = cli._load_tasks(self.repo_root)
            digest = standup.collect_standup(
                self.repo_root, cfg, sheets, since=since_raw, agent=agent_filter
            )
            digest["markdown"] = standup.render_standup(digest, lang=lang, fmt="markdown")
            digest["text"] = standup.render_standup(digest, lang=lang, fmt="text")
            return digest

        if name == "atb_archive_list":
            before_dt, older_than_days, keep_recent = _parse_archive_filters(args)
            sheets = cli._load_tasks(self.repo_root)
            plan = archive.collect_archive_candidates(
                self.repo_root,
                cfg,
                sheets,
                before=before_dt,
                older_than_days=older_than_days,
                keep_recent=keep_recent,
            )
            archived = archive.list_archived(self.repo_root)
            candidates = plan["candidates"]
            return {
                "candidates": candidates,
                "skipped": plan["skipped"],
                "archived": archived,
                "count": len(archived),
                "candidate_count": len(candidates),
            }

        if self.read_only:
            if name in _WRITE_TOOL_NAMES:
                raise AtbError(f"tool {name!r} is disabled in --read-only mode")
            raise _UnknownToolError(f"unknown tool: {name}")

        if name == "atb_new":
            if "test" in args:
                raise AtbError(serve._CUSTOM_TEST_DENIED_MSG)
            raw_from_issue = args.get("from_issue")
            has_from_issue = raw_from_issue is not None and not (
                isinstance(raw_from_issue, str) and not raw_from_issue.strip()
            )
            if not has_from_issue:
                if not str(args.get("title") or "").strip():
                    raise AtbError("title is required (or pass from_issue)")
                return _unwrap_action(
                    serve._action_create_task(self.repo_root, cfg, args)
                )

            if not isinstance(raw_from_issue, str):
                raise AtbError("from_issue must be a string")
            raw_issue_repo = args.get("issue_repo")
            if raw_issue_repo is None:
                issue_repo = None
            elif isinstance(raw_issue_repo, str):
                issue_repo = raw_issue_repo.strip() or None
            else:
                raise AtbError("issue_repo must be a string in 'owner/repo' format")

            try:
                issue_data = issues.fetch_issue(
                    raw_from_issue,
                    repo=issue_repo,
                    cwd=self.repo_root,
                )
            except (AtbError, ValueError) as exc:
                raise AtbError(issues.sanitize_issue_error(exc)) from exc
            create_args = {
                k: v for k, v in args.items() if k not in ("from_issue", "issue_repo")
            }
            if not str(args.get("title") or "").strip():
                issue_title = str(issue_data.get("title") or "").strip()
                create_args["title"] = (
                    f"#{issue_data['number']} {issue_title}"
                    if issue_title
                    else f"#{issue_data['number']}"
                )
            raw_body = args.get("body")
            if not (isinstance(raw_body, str) and raw_body.strip()):
                create_args["body"] = issues.render_issue_body(issue_data)

            issue_ref = str(issue_data.get("ref") or "").strip()
            raw_issue_url = str(issue_data.get("url") or "").strip()
            issue_url = serve._sanitize_github_issue_url(raw_issue_url) or ""
            if issue_ref:
                create_args["issue"] = issue_ref
            if issue_url:
                create_args["issue_url"] = issue_url

            payload = _unwrap_action(
                serve._action_create_task(self.repo_root, cfg, create_args)
            )
            if issue_ref:
                payload["issue"] = issue_ref
            if issue_url:
                payload["issue_url"] = issue_url
            return payload

        if name == "atb_start":
            tid = self._validate_id(args.get("id"))
            return _unwrap_action(
                serve._action_start_task(self.repo_root, cfg, tid, args)
            )

        if name == "atb_check":
            tid = self._validate_id(args.get("id"))
            return _unwrap_action(
                serve._action_check_task(self.repo_root, cfg, tid, args)
            )

        if name == "atb_note":
            tid = self._validate_id(args.get("id"))
            text = args.get("text")
            if text is None or not str(text).strip():
                cli._load_task(self.repo_root, tid)
                return {"id": tid, "notes": notes.load_notes(self.repo_root, tid)}
            return _unwrap_action(
                serve._action_add_note(self.repo_root, cfg, tid, args)
            )

        if name == "atb_review":
            tid = self._validate_id(args.get("id"))
            return _unwrap_action(
                serve._action_review_task(self.repo_root, cfg, tid)
            )

        if name == "atb_rework":
            tid = self._validate_id(args.get("id"))
            return _unwrap_action(
                serve._action_rework_task(self.repo_root, cfg, tid, args)
            )

        if name == "atb_sync":
            tid = self._validate_id(args.get("id"))
            sync_args = {
                "mode": args.get("mode", "rebase"),
                "dry_run": args.get("dry_run", True),
            }
            return _unwrap_action(
                serve._action_sync_task(self.repo_root, cfg, tid, sync_args),
                default_error="sync failed",
                error_cls=CheckError,
            )

        if name == "atb_archive_apply":
            if args.get("restore_id") is not None:
                restore_raw = args.get("restore_id")
                if not isinstance(restore_raw, str):
                    raise AtbError("restore_id must be a string")
                restore_id = self._validate_id(restore_raw)
                return archive.restore_archived(self.repo_root, restore_id)

            raw_ids = args.get("ids")
            ids: list[str] | None = None
            if raw_ids is not None:
                if not isinstance(raw_ids, list):
                    raise AtbError("ids must be a list of strings")
                validated_ids: list[str] = []
                for item in raw_ids:
                    if not isinstance(item, str):
                        raise AtbError("ids entries must be strings")
                    validated_ids.append(self._validate_id(item))
                ids = validated_ids

            before_dt, older_than_days, keep_recent = _parse_archive_filters(args)
            if ids is not None and len(ids) == 0:
                return {
                    "applied": True,
                    "moved": [],
                    "candidates": [],
                    "skipped": [],
                    "errors": [],
                }
            sheets = cli._load_tasks(self.repo_root)
            return archive.apply_archive(
                self.repo_root,
                cfg,
                sheets,
                before=before_dt,
                older_than_days=older_than_days,
                keep_recent=keep_recent,
                ids=ids,
                apply=True,
            )

        if name == "atb_edit":
            if "test" in args:
                raise AtbError(serve._CUSTOM_TEST_DENIED_MSG)
            tid = self._validate_id(args.get("id"))
            edit_args = {k: v for k, v in args.items() if k != "id"}
            return _unwrap_action(
                serve._action_edit_task(self.repo_root, cfg, tid, edit_args)
            )

        raise _UnknownToolError(f"unknown tool: {name}")

    def _list_resources(self) -> list[dict[str, Any]]:
        if self.scan_only:
            return [mcp_scan.RESOURCE]
        sheets = _cli()._load_tasks(self.repo_root)
        resources = [
            mcp_scan.RESOURCE,
            {
                "uri": "atb://status",
                "name": "Taskboard status",
                "description": "Live summary and board rows for all tasks.",
                "mimeType": "application/json",
            },
            {
                "uri": "atb://conflicts",
                "name": "Cross-task conflicts",
                "description": "git merge-tree conflict and drift report across active tasks.",
                "mimeType": "application/json",
            },
            {
                "uri": "atb://stats",
                "name": "Per-agent statistics",
                "description": "Throughput, rework rate, cycle time, and token budgets per agent.",
                "mimeType": "application/json",
            },
            {
                "uri": "atb://standup",
                "name": "Daily standup digest",
                "description": "24h multi-agent standup digest (shipped, ready, blocked, in-progress, conflicts) with Markdown.",
                "mimeType": "application/json",
            },
        ]
        for sheet in sheets:
            resources.append(
                {
                    "uri": f"atb://tasks/{sheet.id}",
                    "name": f"{sheet.id}: {sheet.title}",
                    "description": f"[{sheet.status}] agent={sheet.agent}",
                    "mimeType": "application/json",
                }
            )
        return resources

    def _read_resource(self, uri: str) -> dict[str, Any]:
        if uri == mcp_scan.RESOURCE["uri"]:
            data = self._call_tool("atb_scan", {})
            return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data)}]}
        if self.scan_only:
            raise AtbError("Only atb://scan is available in read-only scan mode.")
        if uri == "atb://status":
            cfg = config.load_config(self.repo_root)
            sheets = _cli()._load_tasks(self.repo_root)
            data = serve._payload_tasks(self.repo_root, cfg, sheets)
        elif uri == "atb://conflicts":
            cfg = config.load_config(self.repo_root)
            sheets = _cli()._load_tasks(self.repo_root)
            data = serve._payload_conflicts(self.repo_root, cfg, sheets)
        elif uri == "atb://stats":
            cfg = config.load_config(self.repo_root)
            sheets = _cli()._load_tasks(self.repo_root)
            data = serve._payload_stats(self.repo_root, cfg, sheets)
        elif uri == "atb://standup":
            cfg = config.load_config(self.repo_root)
            sheets = _cli()._load_tasks(self.repo_root)
            data = standup.collect_standup(self.repo_root, cfg, sheets, since="24h")
            data["markdown"] = standup.render_standup(data, lang="en", fmt="markdown")
            data["text"] = standup.render_standup(data, lang="en", fmt="text")
        elif uri.startswith("atb://tasks/"):
            tid = self._validate_id(uri[len("atb://tasks/"):])
            cfg = config.load_config(self.repo_root)
            task = _cli()._load_task(self.repo_root, tid)
            data = (
                serve._payload_task(self.repo_root, cfg, tid, task=task)
                if (task.branch and task.base)
                else {**sheet.to_dict(task), "body": task.body or ""}
            )
        else:
            raise AtbError(f"unknown resource URI: {uri}")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, ensure_ascii=False, indent=2),
                }
            ]
        }

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification; return response or None."""
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request")
        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params", {})

        # Per JSON-RPC 2.0, id must be str, number (excluding bool / non-finite), or null.
        valid_id = (
            req_id is None
            or isinstance(req_id, str)
            or (
                isinstance(req_id, (int, float))
                and not isinstance(req_id, bool)
                and (not isinstance(req_id, float) or (req_id == req_id and abs(req_id) < float("inf")))
            )
        )
        if has_id and not valid_id:
            return _jsonrpc_error(None, -32600, "Invalid Request: id must be a string, number, or null")
        if not isinstance(method, str):
            return _jsonrpc_error(req_id if valid_id else None, -32600, "Invalid Request")
        # Per JSON-RPC 2.0, any message without "id" is a notification and
        # must never produce a response. Also ignore id=None notifications.
        if not has_id or req_id is None:
            return None
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "params must be an object")

        # Newer stdio clients send the revision and capabilities on every request.
        # Never infer a modern request's identity or permissions from a prior call.
        meta = params.get("_meta", {})
        if not isinstance(meta, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid request metadata")
        modern = _META + "protocolVersion" in meta
        if modern:
            version = meta[_META + "protocolVersion"]
            if not isinstance(version, str):
                return _jsonrpc_error(req_id, -32602, "Invalid protocol version")
            if version != _MODERN:
                err = _jsonrpc_error(req_id, -32022, "Unsupported protocol version")
                err["error"]["data"] = {"requested": version, "supported": [_MODERN]}
                return err
            if not isinstance(meta.get(_META + "clientCapabilities"), dict):
                return _jsonrpc_error(req_id, -32602, "Client capabilities required")
        if method == "server/discover" and not modern:
            return _jsonrpc_error(req_id, -32602, "Request metadata required for server/discover")
        reply = self._respond(req_id, method, params, modern)
        if modern and "result" in reply:
            result = reply["result"]
            result["resultType"] = "complete"
            if method in ("server/discover", "tools/list", "prompts/list", "resources/list",
                          "resources/templates/list", "resources/read"):
                result.update(ttlMs=0, cacheScope="private")
        return reply

    def _respond(self, req_id: Any, method: str, params: dict, modern: bool) -> dict:
        try:
            if method == "server/discover":
                return _jsonrpc_result(req_id, {
                    "supportedVersions": [_MODERN],
                    "capabilities": _CAPABILITIES,
                    "_meta": {_META + "serverInfo": _INFO},
                })
            if method == "initialize" and not modern:
                requested = params.get("protocolVersion")
                version = requested if isinstance(requested, str) and requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
                return _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": version,
                        "capabilities": _CAPABILITIES,
                        "serverInfo": _INFO,
                    },
                )
            if method == "ping" and not modern:
                return _jsonrpc_result(req_id, {})
            if method == "prompts/list":
                return _jsonrpc_result(req_id, {"prompts": [mcp_scan.review_prompt(self.sample)]})
            if method == "prompts/get":
                return _jsonrpc_result(req_id, mcp_scan.get_prompt(params, sample=self.sample))
            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": self._tools()})
            if method == "tools/call":
                raw_name = params.get("name")
                if not isinstance(raw_name, str) or not raw_name.strip():
                    return _jsonrpc_error(req_id, -32602, "tool name must be a non-empty string")
                tool_name = raw_name
                tool_args = params.get("arguments")
                if tool_args is None:
                    tool_args = {}
                if not isinstance(tool_args, dict):
                    return _jsonrpc_error(req_id, -32602, "arguments must be an object")
                try:
                    result = self._call_tool(tool_name, tool_args)
                    structured = tool_name in ("atb_scan", "atb_handoff")
                    return _jsonrpc_result(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(result, ensure_ascii=False, indent=None if structured else 2),
                                }
                            ],
                            "isError": False,
                            **({"structuredContent": result} if structured else {}),
                        },
                    )
                except _UnknownToolError as exc:
                    return _jsonrpc_error(req_id, -32601, str(exc))
                except (AtbError, CheckError) as exc:
                    return _jsonrpc_result(
                        req_id,
                        {
                            "content": [{"type": "text", "text": str(exc)}],
                            "isError": True,
                        },
                    )
            if method == "resources/list":
                return _jsonrpc_result(req_id, {"resources": self._list_resources()})
            if method == "resources/templates/list":
                return _jsonrpc_result(req_id, {"resourceTemplates": []})
            if method == "resources/read":
                uri = str(params.get("uri") or "")
                return _jsonrpc_result(req_id, self._read_resource(uri))
            return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
        except AtbError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except Exception:
            return _jsonrpc_error(req_id, -32603, "internal server error")


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _read_exact(stream: BinaryIO, length: int) -> bytes:
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _drain_line(stream: BinaryIO) -> None:
    while True:
        chunk = stream.readline(64 * 1024)
        if not chunk or chunk.endswith(b"\n"):
            return


def _read_framed_message(stream: BinaryIO) -> tuple[Any, str]:
    """Read one JSON-RPC message; returns ``(msg, framing)`` or ``(_EOF, framing)`` on EOF."""
    while True:
        raw_line = stream.readline(_MAX_MESSAGE_BYTES + 1)
        if not raw_line:
            return _EOF, "line"
        if len(raw_line) > _MAX_MESSAGE_BYTES and not raw_line.endswith(b"\n"):
            _drain_line(stream)
            raise _FrameError(
                f"Parse error: message exceeds {_MAX_MESSAGE_BYTES} byte limit",
                framing="line",
            )
        if len(raw_line) > _MAX_MESSAGE_BYTES:
            raise _FrameError(
                f"Parse error: message exceeds {_MAX_MESSAGE_BYTES} byte limit",
                framing="line",
            )
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped[:1] in (b"{", b"[", b'"') or b":" not in raw_line:
            try:
                text = stripped.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _FrameError("Parse error: invalid UTF-8", framing="line") from exc
            try:
                return json.loads(text), "line"
            except (json.JSONDecodeError, RecursionError) as exc:
                raise _FrameError("Parse error: invalid JSON", framing="line") from exc
        # Header-framed (Content-Length: N)
        headers: dict[str, str] = {}
        line = raw_line.decode("latin-1", "replace").strip()
        header_count = 0
        while line:
            header_count += 1
            if header_count > 64:
                raise _FrameError(
                    "Parse error: too many headers", framing="header", fatal=True
                )
            if ":" not in line:
                raise _FrameError(
                    "Parse error: malformed header", framing="header", fatal=True
                )
            k, v = line.split(":", 1)
            key = k.strip().lower()
            if key == "content-length" and key in headers:
                raise _FrameError(
                    "Parse error: duplicate Content-Length", framing="header", fatal=True
                )
            headers[key] = v.strip()
            next_raw = stream.readline(_MAX_MESSAGE_BYTES + 1)
            if not next_raw:
                return _EOF, "header"
            if len(next_raw) > _MAX_MESSAGE_BYTES:
                if not next_raw.endswith(b"\n"):
                    _drain_line(stream)
                raise _FrameError(
                    "Parse error: header line too large", framing="header", fatal=True
                )
            line = next_raw.decode("latin-1", "replace").strip()
        raw_len = headers.get("content-length")
        if raw_len is None:
            raise _FrameError("Parse error: missing Content-Length", framing="header")
        stripped_len = raw_len.strip()
        if stripped_len.startswith("+"):
            stripped_len = stripped_len[1:]
        if stripped_len.isascii() and stripped_len.isdigit():
            trimmed = stripped_len.lstrip("0") or "0"
            if len(trimmed) > len(str(_MAX_MESSAGE_BYTES)):
                raise _FrameError(
                    f"Parse error: Content-Length exceeds {_MAX_MESSAGE_BYTES} byte limit",
                    framing="header",
                    fatal=True,
                )
            length = int(trimmed)
        else:
            raise _FrameError("Parse error: invalid Content-Length", framing="header")
        if length <= 0:
            raise _FrameError("Parse error: invalid Content-Length", framing="header")
        if length > _MAX_MESSAGE_BYTES:
            raise _FrameError(
                f"Parse error: Content-Length {length} exceeds {_MAX_MESSAGE_BYTES} byte limit",
                framing="header",
                fatal=True,
            )
        body = _read_exact(stream, length)
        if not body:
            return _EOF, "header"
        if len(body) < length:
            raise _FrameError(
                "Parse error: truncated message body", framing="header", fatal=True
            )
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _FrameError("Parse error: invalid UTF-8", framing="header") from exc
        try:
            return json.loads(text), "header"
        except (json.JSONDecodeError, RecursionError) as exc:
            raise _FrameError("Parse error: invalid JSON", framing="header") from exc


def _write_framed_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    if framing == "header":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(
    repo_root: Path,
    *,
    read_only: bool = False,
    scan_only: bool = False,
    sample: bool = False,
    checkout_root: Path | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    """Run the MCP JSON-RPC loop over stdio until EOF."""
    server = McpServer(repo_root, read_only=read_only, scan_only=scan_only, sample=sample,
                       checkout_root=checkout_root)
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    while True:
        try:
            try:
                msg, framing = _read_framed_message(in_stream)
            except _FrameError as exc:
                _write_framed_message(
                    out_stream,
                    _jsonrpc_error(None, -32700, str(exc) or "Parse error"),
                    exc.framing,
                )
                if exc.fatal:
                    return 0
                continue
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValueError):
                _write_framed_message(
                    out_stream, _jsonrpc_error(None, -32700, "Parse error"), "line"
                )
                continue
            if msg is _EOF:
                return 0
            response = server.handle_message(msg)
            if response is not None:
                _write_framed_message(out_stream, response, framing)
        except (BrokenPipeError, ConnectionResetError):
            return 0


# Keep discovery independent of config. Tests enforce exact CLI parity.
PRINT_CONFIG_CLIENTS: tuple[str, ...] = (
    "claude", "cursor", "codex", "antigravity", "opencode", "opencode-v1", "all",
)


def _mcp_args(
    repo_root: Path | None, *, read_only: bool = False, scan_only: bool = False, sample: bool = False,
) -> list[str]:
    if sample:
        return ["mcp", "--demo"]
    args = ["mcp"]
    if repo_root is not None:
        args.extend(["--repo", str(repo_root)])
    if read_only:
        args.append("--read-only")
    if scan_only:
        args.append("--scan-only")
    return args


def client_config_entry(client: str, args: list[str], *, command: str = "atb") -> dict[str, Any]:
    """Shared server value for printed snippets and config file edits."""
    if client in ("opencode", "opencode-v1"):
        return {"type": "local", "command": [command, *args]}
    return {"command": command, "args": args}


def codex_table(args: list[str], *, command: str = "atb") -> str:
    toml_args = ", ".join(json.dumps(item, ensure_ascii=False) for item in args)
    return (
        "[mcp_servers.agent-taskboard]\n"
        f'command = {json.dumps(command, ensure_ascii=False)}\n'
        f"args = [{toml_args}]\n"
    )


def format_client_config(
    client: str,
    repo_root: Path | None = None,
    *,
    read_only: bool = False,
    scan_only: bool = False,
    sample: bool = False,
) -> str:
    """Render ready-to-paste MCP client configuration snippet(s)."""
    chosen = (client or "all").strip().lower()
    if chosen not in PRINT_CONFIG_CLIENTS:
        allowed = ", ".join(PRINT_CONFIG_CLIENTS)
        raise AtbError(f"unknown MCP client {client!r} (expected one of: {allowed})")

    args = _mcp_args(repo_root, read_only=read_only, scan_only=scan_only, sample=sample)
    json_entry = {"mcpServers": {"agent-taskboard": client_config_entry("claude", args)}}
    # OpenCode 2 nests servers under mcp.servers. Keep the v1 shape opt-in
    # so a client never sees two entries for the same process.
    opencode_servers = {"agent-taskboard": client_config_entry("opencode", args)}
    codex_snippet = "# ~/.codex/config.toml\n" + codex_table(args)
    cli_args = shlex.join(args)
    claude_snippet = (
        f"# Claude Code CLI one-liner:\n"
        f"#   claude mcp add agent-taskboard -- atb {cli_args}\n"
        "# Or add to .mcp.json / ~/.claude.json:\n"
        + json.dumps(json_entry, ensure_ascii=False, indent=2)
        + "\n"
    )
    cursor_snippet = (
        "# .cursor/mcp.json (project) or ~/.cursor/mcp.json (global)\n"
        + json.dumps(json_entry, ensure_ascii=False, indent=2)
        + "\n"
    )
    antigravity_snippet = (
        "# Antigravity MCP config (mcp_config.json)\n"
        + json.dumps(json_entry, ensure_ascii=False, indent=2)
        + "\n"
    )
    opencode_v2 = json.dumps({"mcp": {"servers": opencode_servers}}, ensure_ascii=False, indent=2)
    if chosen == "opencode-v1":
        return json.dumps({"mcp": opencode_servers}, ensure_ascii=False, indent=2) + "\n"
    if chosen == "opencode":
        return opencode_v2 + "\n"

    snippets = {
        "claude": claude_snippet,
        "cursor": cursor_snippet,
        "codex": codex_snippet,
        "antigravity": antigravity_snippet,
        "opencode": "# opencode.json (OpenCode 2, use --print-config opencode-v1 for v1)\n" + opencode_v2 + "\n",
    }
    if chosen != "all":
        return snippets[chosen]
    return "\n".join(snippets[name] for name in config.MCP_CLIENTS)
