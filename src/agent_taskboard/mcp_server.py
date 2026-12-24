"""Zero-dependency Model Context Protocol (MCP) stdio server (``atb mcp``).

Speaks JSON-RPC 2.0 over ``stdin``/``stdout`` (supporting both newline-delimited
JSON and ``Content-Length`` framing) so Claude Code, Cursor, Antigravity,
Codex, OpenCode, and any MCP-compatible host can inspect tasks, check scope and
conflicts, post milestone notes, and manage task sheets natively without shell
scraping or third-party dependencies.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__, checks, config, doctor, history, lint, next_cmd, notes, pr, serve, standup
from .errors import AtbError, CheckError
from .sheet import to_dict

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOLS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})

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
)

_WRITE_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "atb_new",
        "description": "Create a new task sheet with allow/deny scope globs, optional [templates.<name>], and automatic lint report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Task title."},
                "agent": {"type": "string", "description": "Target agent name (optional when template defines one)."},
                "template": {"type": "string", "description": "Optional [templates.<name>] preset from config.toml."},
                "allow": {"type": "array", "items": {"type": "string"}},
                "deny": {"type": "array", "items": {"type": "string"}},
                "depends": {"type": "array", "items": {"type": "string"}},
                "body": {"type": "string", "description": "Optional Markdown body."},
            },
            "required": ["title"],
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
)


def _cli():
    from . import cli

    return cli


class McpServer:
    """In-process JSON-RPC 2.0 MCP handler over one initialized atb repository."""

    def __init__(self, repo_root: Path, *, read_only: bool = False) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.read_only = bool(read_only)

    def _tools(self) -> list[dict[str, Any]]:
        if self.read_only:
            return list(_READ_ONLY_TOOLS)
        return list(_READ_ONLY_TOOLS) + list(_WRITE_TOOLS)

    def _validate_id(self, task_id: Any) -> str:
        tid = str(task_id or "").strip()
        if not tid or not _cli()._TASK_ID_RE.fullmatch(tid):
            raise AtbError(f"invalid task id: {task_id!r}")
        return tid

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        cli = _cli()
        cfg = config.load_config(self.repo_root)
        sheets = cli._load_tasks(self.repo_root)

        if name == "atb_status":
            payload = serve._payload_tasks(self.repo_root, cfg, sheets)
            if bool(args.get("stale_only", False)):
                payload["tasks"] = [row for row in payload["tasks"] if row.get("stale")]
            return payload

        if name == "atb_next":
            agent_filter = str(args.get("agent") or "").strip() or None
            return next_cmd.collect_next(
                self.repo_root, cfg, sheets, agent=agent_filter
            )

        if name == "atb_show":
            tid = self._validate_id(args.get("id"))
            sheet = cli._load_task(self.repo_root, tid)
            if sheet.branch and sheet.base:
                return serve._payload_task(self.repo_root, cfg, tid)
            data = to_dict(sheet)
            data["body"] = sheet.body or ""
            return data

        if name == "atb_prompt":
            tid = self._validate_id(args.get("id"))
            lang = str(args.get("lang") or "en")
            return serve._task_prompt(self.repo_root, cfg, tid, lang=lang)

        if name == "atb_conflicts":
            return serve._payload_conflicts(self.repo_root, cfg, sheets)

        if name == "atb_lint":
            ids = args.get("ids")
            if isinstance(ids, list) and ids:
                targets = [cli._load_task(self.repo_root, self._validate_id(i)) for i in ids]
            else:
                targets = [s for s in sheets if s.status == "todo"]
            known_ids = {s.id for s in sheets}
            issues = []
            for sheet in targets:
                issues.extend(
                    lint.lint_sheet(
                        sheet, self.repo_root, known_ids=known_ids, id_prefix=cfg.id_prefix
                    )
                )
            return {
                "checked": [s.id for s in targets],
                "ok": not any(i.level == "error" for i in issues),
                "issues": [i.to_dict() for i in issues],
            }

        if name == "atb_doctor":
            payload, _rc = doctor.run_doctor(self.repo_root)
            return payload

        if name == "atb_log":
            tid = self._validate_id(args.get("id"))
            sheet = cli._load_task(self.repo_root, tid)
            return history.collect_task_history(self.repo_root, cfg, sheet)

        if name == "atb_diff":
            tid = self._validate_id(args.get("id"))
            file_path = str(args.get("file") or "").strip() or None
            return serve._payload_diff(self.repo_root, cfg, tid, file_path=file_path)

        if name == "atb_stats":
            since_raw = str(args.get("since") or "").strip() or None
            agent_filter = str(args.get("agent") or "").strip() or None
            return serve._payload_stats(
                self.repo_root, cfg, sheets, since_raw=since_raw, agent=agent_filter
            )

        if name == "atb_pr":
            tid = self._validate_id(args.get("id"))
            sheet = cli._load_task(self.repo_root, tid)
            lang = str(args.get("lang") or "en")
            include_notes = bool(args.get("include_notes", True))
            return pr.build_pr(
                self.repo_root, cfg, sheet, include_notes=include_notes, lang=lang
            )

        if name == "atb_standup":
            since_raw = str(args.get("since") or "24h").strip() or "24h"
            agent_filter = str(args.get("agent") or "").strip() or None
            lang = str(args.get("lang") or "en")
            if lang not in ("en", "zh"):
                lang = "en"
            digest = standup.collect_standup(
                self.repo_root, cfg, sheets, since=since_raw, agent=agent_filter
            )
            digest["markdown"] = standup.render_standup(digest, lang=lang, fmt="markdown")
            digest["text"] = standup.render_standup(digest, lang=lang, fmt="text")
            return digest

        if self.read_only:
            raise AtbError(f"tool {name!r} is disabled in --read-only mode")

        if name == "atb_new":
            _status, payload = serve._action_create_task(self.repo_root, cfg, args)
            return payload

        if name == "atb_start":
            tid = self._validate_id(args.get("id"))
            _status, payload = serve._action_start_task(self.repo_root, cfg, tid, args)
            return payload

        if name == "atb_check":
            tid = self._validate_id(args.get("id"))
            _status, payload = serve._action_check_task(self.repo_root, cfg, tid, args)
            return payload

        if name == "atb_note":
            tid = self._validate_id(args.get("id"))
            text = args.get("text")
            if text is None or not str(text).strip():
                cli._load_task(self.repo_root, tid)
                return {"id": tid, "notes": notes.load_notes(self.repo_root, tid)}
            _status, payload = serve._action_add_note(self.repo_root, cfg, tid, args)
            return payload

        if name == "atb_review":
            tid = self._validate_id(args.get("id"))
            _status, payload = serve._action_review_task(self.repo_root, cfg, tid)
            return payload

        if name == "atb_rework":
            tid = self._validate_id(args.get("id"))
            _status, payload = serve._action_rework_task(self.repo_root, cfg, tid, args)
            return payload

        if name == "atb_sync":
            tid = self._validate_id(args.get("id"))
            sync_args = {
                "mode": args.get("mode", "rebase"),
                "dry_run": args.get("dry_run", True),
            }
            status_code, payload = serve._action_sync_task(
                self.repo_root, cfg, tid, sync_args
            )
            if status_code >= 400:
                raise CheckError(str(payload.get("error") or "sync failed"))
            return payload

        raise KeyError(f"unknown tool: {name}")

    def _list_resources(self) -> list[dict[str, Any]]:
        sheets = _cli()._load_tasks(self.repo_root)
        resources = [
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
        cfg = config.load_config(self.repo_root)
        sheets = _cli()._load_tasks(self.repo_root)
        if uri == "atb://status":
            data = serve._payload_tasks(self.repo_root, cfg, sheets)
        elif uri == "atb://conflicts":
            data = serve._payload_conflicts(self.repo_root, cfg, sheets)
        elif uri == "atb://stats":
            data = serve._payload_stats(self.repo_root, cfg, sheets)
        elif uri == "atb://standup":
            data = standup.collect_standup(self.repo_root, cfg, sheets, since="24h")
            data["markdown"] = standup.render_standup(data, lang="en", fmt="markdown")
            data["text"] = standup.render_standup(data, lang="en", fmt="text")
        elif uri.startswith("atb://tasks/"):
            tid = self._validate_id(uri[len("atb://tasks/"):])
            sheet = _cli()._load_task(self.repo_root, tid)
            data = (
                serve._payload_task(self.repo_root, cfg, tid)
                if (sheet.branch and sheet.base)
                else {**to_dict(sheet), "body": sheet.body or ""}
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
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications carry no id and must never produce a response.
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None
        if not isinstance(method, str):
            return _jsonrpc_error(req_id, -32600, "Invalid Request")

        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
                return _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": version,
                        "capabilities": {
                            "tools": {},
                            "resources": {},
                        },
                        "serverInfo": {
                            "name": "agent-taskboard",
                            "version": __version__,
                        },
                    },
                )
            if method == "ping":
                return _jsonrpc_result(req_id, {})
            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": self._tools()})
            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                tool_args = params.get("arguments")
                if tool_args is None:
                    tool_args = {}
                if not isinstance(tool_args, dict):
                    return _jsonrpc_error(req_id, -32602, "arguments must be an object")
                try:
                    result = self._call_tool(tool_name, tool_args)
                    return _jsonrpc_result(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(result, ensure_ascii=False, indent=2),
                                }
                            ],
                            "isError": False,
                        },
                    )
                except KeyError as exc:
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
            if method == "resources/read":
                uri = str(params.get("uri") or "")
                return _jsonrpc_result(req_id, self._read_resource(uri))
            return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
        except AtbError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except Exception as exc:
            return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _read_framed_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message; returns ``(msg, framing)`` where framing is ``line`` or ``header``."""
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None, "line"
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{") or stripped.startswith(b"["):
            return json.loads(stripped.decode("utf-8")), "line"
        # Header-framed (Content-Length: N)
        headers: dict[str, str] = {}
        line = raw_line.decode("latin-1", "replace").strip()
        while line:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            next_raw = stream.readline()
            if not next_raw:
                return None, "header"
            line = next_raw.decode("latin-1", "replace").strip()
        length = int(headers.get("content-length", "0"))
        if length <= 0:
            continue
        body = stream.read(length)
        if not body:
            return None, "header"
        return json.loads(body.decode("utf-8")), "header"


def _write_framed_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    """Run the MCP JSON-RPC loop over stdio until EOF."""
    server = McpServer(repo_root, read_only=read_only)
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_framed_message(in_stream)
        except json.JSONDecodeError:
            _write_framed_message(
                out_stream, _jsonrpc_error(None, -32700, "Parse error"), "line"
            )
            continue
        if msg is None:
            return 0
        response = server.handle_message(msg)
        if response is not None:
            _write_framed_message(out_stream, response, framing)


PRINT_CONFIG_CLIENTS: tuple[str, ...] = (
    "claude",
    "cursor",
    "codex",
    "antigravity",
    "opencode",
    "all",
)


def _mcp_args(repo_root: Path | None, *, read_only: bool = False) -> list[str]:
    args = ["mcp"]
    if repo_root is not None:
        args.extend(["--repo", str(repo_root)])
    if read_only:
        args.append("--read-only")
    return args


def format_client_config(
    client: str,
    repo_root: Path | None = None,
    *,
    read_only: bool = False,
) -> str:
    """Render ready-to-paste MCP client configuration snippet(s)."""
    chosen = (client or "all").strip().lower()
    if chosen not in PRINT_CONFIG_CLIENTS:
        allowed = ", ".join(PRINT_CONFIG_CLIENTS)
        raise AtbError(f"unknown MCP client {client!r} (expected one of: {allowed})")

    args = _mcp_args(repo_root, read_only=read_only)
    json_entry = {
        "mcpServers": {
            "agent-taskboard": {
                "command": "atb",
                "args": args,
            }
        }
    }
    opencode_entry = {
        "mcp": {
            "agent-taskboard": {
                "type": "local",
                "command": ["atb", *args],
            }
        }
    }
    toml_args = ", ".join(json.dumps(item) for item in args)
    codex_snippet = (
        "# ~/.codex/config.toml\n"
        "[mcp_servers.agent-taskboard]\n"
        'command = "atb"\n'
        f"args = [{toml_args}]\n"
    )
    cli_args = " ".join(json.dumps(item) if " " in item else item for item in args)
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
    opencode_snippet = (
        "# opencode.json\n"
        + json.dumps(opencode_entry, ensure_ascii=False, indent=2)
        + "\n"
    )

    snippets = {
        "claude": claude_snippet,
        "cursor": cursor_snippet,
        "codex": codex_snippet,
        "antigravity": antigravity_snippet,
        "opencode": opencode_snippet,
    }
    if chosen != "all":
        return snippets[chosen]
    return "\n".join(snippets[name] for name in ("claude", "cursor", "codex", "antigravity", "opencode"))
