"""Opt-in agent runner (``atb run``) configured via ``[runners.<agent>]``.

By default ``atb`` is strictly manual (copy handoff prompt via ``atb prompt``).
Users who want ``atb`` to invoke an agent CLI headlessly inside the task's
isolated git worktree opt in by adding a ``[runners.<agent>]`` table in
``.taskboard/config.toml`` (or passing ``--cmd`` explicitly)::

    [runners.claude]
    command = "claude -p --file {prompt_file}"
    timeout = 1800

Placeholders (safely shell-quoted): ``{prompt_file}``, ``{worktree}``,
``{branch}``, ``{id}``, ``{title}``.

Ephemeral prompt files and captured agent logs live under
``.taskboard/agent-runs/`` (gitignored) so they never dirty the repository.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config, prompts
from .errors import AtbError, ConfigError
from .paths import local_record
from .sheet import Sheet

#: Ready-to-paste runner presets shown by ``atb run --list-presets`` (opt-in only).
PRESETS: dict[str, dict[str, str]] = {
    "claude": {
        "command": 'claude -p "$(cat {prompt_file})"',
        "note": "Claude Code headless prompt (add --allowedTools / permission flags as desired)",
    },
    "codex": {
        "command": "codex exec - < {prompt_file}",
        "note": "Codex CLI non-interactive execution from stdin",
    },
    "opencode": {
        "command": 'opencode run "$(cat {prompt_file})"',
        "note": "OpenCode headless run inside the task worktree",
    },
    "gemini": {
        "command": 'gemini -p "$(cat {prompt_file})"',
        "note": "Gemini CLI prompt mode",
    },
    "antigravity": {
        "command": "agy --no-server --mode plan --model gemini-4-neon-medium",
        "protocol": "agy",
        "note": "Antigravity CLI, Gemini planning mode. Pick an available model with agy models.",
    },
    "aider": {
        "command": "aider --message-file {prompt_file} --yes",
        "note": "Aider non-interactive run using the generated prompt file",
    },
}

ALLOWED_PLACEHOLDERS = frozenset({"prompt_file", "worktree", "branch", "id", "title"})
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_MAX_LOG_BYTES = 256 * 1024
_DEFAULT_TIMEOUT = 1800


@dataclass(frozen=True)
class RunnerSpec:
    """One configured ``[runners.<agent>]`` template."""

    agent: str
    command: str
    timeout: int = _DEFAULT_TIMEOUT
    protocol: str = "shell"


def parse_runners(raw: Any) -> tuple[dict[str, RunnerSpec], list[str]]:
    """Parse ``[runners.<agent>]`` entries from config extra keys."""
    runners: dict[str, RunnerSpec] = {}
    errors: list[str] = []
    if raw is None:
        return runners, errors
    if not isinstance(raw, dict):
        return {}, ["[runners] must be a table of agent runner tables"]
    for agent, table in raw.items():
        if isinstance(table, str):
            cmd = table.strip()
            if not cmd:
                errors.append(f"runners.{agent} command must not be empty")
                continue
            runners[str(agent)] = RunnerSpec(agent=str(agent), command=cmd)
            continue
        if not isinstance(table, dict):
            errors.append(f"runners.{agent} must be a table or command string")
            continue
        cmd = table.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            errors.append(f"runners.{agent}.command must be a non-empty string")
            continue
        timeout = table.get("timeout", _DEFAULT_TIMEOUT)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
            errors.append(f"runners.{agent}.timeout must be a positive integer")
            continue
        protocol = table.get("protocol", "shell")
        if protocol not in ("shell", "agy"):
            errors.append(f"runners.{agent}.protocol must be shell or agy")
            continue
        if protocol == "agy":
            try:
                _agy_argv(cmd)
            except ConfigError as exc:
                errors.append(f"runners.{agent}: {exc}")
                continue
        runners[str(agent)] = RunnerSpec(
            agent=str(agent), command=cmd.strip(), timeout=timeout, protocol=protocol,
        )
    return runners, errors


def configured_runners(cfg: config.Config) -> tuple[dict[str, RunnerSpec], list[str]]:
    """Return configured runners from ``cfg``."""
    return parse_runners(cfg.extra.get("runners"))


def _quote_arg(value: str) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline([value])
    return shlex.quote(value)


def render_command(template: str, context: dict[str, str]) -> str:
    """Substitute allowed placeholders with shell-quoted values."""
    unknown = sorted({
        match.group(1)
        for match in _PLACEHOLDER_RE.finditer(template)
        if match.group(1) not in ALLOWED_PLACEHOLDERS
    })
    if unknown:
        allowed = ", ".join(sorted(ALLOWED_PLACEHOLDERS))
        raise ConfigError(
            f"unknown runner placeholder(s): {', '.join(unknown)} (allowed: {allowed})"
        )

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return _quote_arg(context.get(key, ""))

    return _PLACEHOLDER_RE.sub(_replace, template)


def agent_runs_dir(repo_root: Path) -> Path:
    return repo_root / ".taskboard" / "agent-runs"


def _agy_argv(command: str) -> list[str]:
    """The local Antigravity client accepts a single user event over stdin."""
    try:
        args = shlex.split(command)
    except ValueError as exc:
        raise ConfigError("invalid Antigravity argument quoting") from exc
    if not args or Path(args[0]).name.lower() not in ("agy", "agy.exe"):
        raise ConfigError("the agy protocol requires an agy executable")
    if _PLACEHOLDER_RE.search(command) or any(
        arg.split("=", 1)[0] in ("-p", "--prompt", "--print", "--input-format", "--output-format")
        for arg in args
    ):
        raise ConfigError("the agy protocol handles prompt input and stream formats automatically")
    return [*args, "--input-format", "stream-json", "--output-format", "stream-json"]


def preview_command(spec: RunnerSpec, context: dict[str, str]) -> str:
    """Render the same executable and arguments for an unstarted task."""
    if spec.protocol == "agy":
        return shlex.join(_agy_argv(spec.command))
    return render_command(spec.command, context)


def _agy_result(stdout: str, code: int) -> tuple[int, str]:
    """Only retain the final answer. Step events can include sensitive tool data."""
    if code != 0:
        return code, "Antigravity exited with an error. Check agy login and agy models."
    for line in reversed(stdout.splitlines()):
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict) or item.get("event") != "result":
            continue
        result = item.get("result")
        if not isinstance(result, dict):
            break
        response = result.get("response")
        if result.get("status") == "SUCCESS" and isinstance(response, str) and response.strip():
            return code, response
        break
    return 1, "Antigravity returned no successful answer. Check agy login and agy models."


def write_prompt_file(
    repo_root: Path, cfg: config.Config, sheet: Sheet, worktree: Path, *, lang: str = "en"
) -> Path:
    runs_dir = agent_runs_dir(repo_root)
    prompt_path = runs_dir / f"{sheet.id}-prompt.md"
    if not local_record(prompt_path, allow_missing=True):
        raise AtbError("runner prompts must use a regular local file")
    runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = prompts.render_prompt(
        sheet, str(worktree), sheet.branch, sheet.test or cfg.test, lang=lang
    )
    prompt_path.write_text(text, encoding="utf-8")
    return prompt_path


def run_agent(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    cmd_override: str | None = None,
    preset: str | None = None,
    lang: str = "en",
    timeout: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Resolve and optionally execute the configured agent runner for ``sheet``."""
    if not sheet.branch or not sheet.base:
        raise AtbError(
            f"task {sheet.id} is not started yet; run 'atb start {sheet.id}' first (or pass --start)"
        )
    worktree = config.resolve_worktree_root(cfg) / sheet.id
    if not worktree.is_dir():
        raise AtbError(f"worktree {worktree} does not exist")

    runners, _errs = configured_runners(cfg)
    spec = runners.get(sheet.agent)
    if preset:
        if cmd_override or preset not in PRESETS:
            raise AtbError("choose one existing preset or an explicit command")
        spec = parse_runners({preset: PRESETS[preset]})[0][preset]
    template = cmd_override.strip() if (cmd_override and cmd_override.strip()) else (spec.command if spec else "")
    if not template:
        example = PRESETS.get(sheet.agent)
        hint = (
            f"\n  see 'atb run --list-presets' for the [runners.{sheet.agent}] example"
            if example
            else "\n  run 'atb run --list-presets' to see example [runners.<agent>] configs"
        )
        raise AtbError(
            f"no runner configured for agent {sheet.agent!r} "
            f"(configure [runners.{sheet.agent}] in .taskboard/config.toml or pass --cmd){hint}"
        )

    effective_timeout = timeout if timeout is not None else (spec.timeout if spec else _DEFAULT_TIMEOUT)
    prompt_path = write_prompt_file(repo_root, cfg, sheet, worktree, lang=lang)
    agy = _agy_argv(template) if spec and spec.protocol == "agy" and not cmd_override else None
    rendered = render_command(
        template,
        {
            "prompt_file": str(prompt_path),
            "worktree": str(worktree),
            "branch": sheet.branch,
            "id": sheet.id,
            "title": sheet.title,
        },
    )

    if agy:
        rendered = shlex.join(agy)
    log_path = agent_runs_dir(repo_root) / f"{sheet.id}-agent.log"
    meta_path = agent_runs_dir(repo_root) / f"{sheet.id}-agent.jsonl"
    if not all(local_record(p, allow_missing=True) for p in (log_path, meta_path)):
        raise AtbError("runner logs must use regular local files")
    if dry_run:
        return {
            "id": sheet.id,
            "agent": preset or sheet.agent,
            "dry_run": True,
            "worktree": str(worktree),
            "prompt_file": str(prompt_path),
            "command": rendered,
            "timeout": effective_timeout,
            "log_file": str(log_path),
        }

    stdin = None
    if agy:
        content = prompt_path.read_text(encoding="utf-8")
        stdin = json.dumps({"event": "user", "message": {"content": content}}) + "\n"
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            agy or rendered,
            shell=not agy,
            input=stdin,
            cwd=str(worktree),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if agy else subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=effective_timeout,
            check=False,
        )
        exit_code = proc.returncode
        output = proc.stdout or ""
        if agy:
            exit_code, output = _agy_result(output, exit_code)
    except FileNotFoundError as exc:
        if not agy:
            raise
        raise AtbError("Antigravity CLI not found. Check that agy is on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        raw_out = "" if agy else (exc.stdout or "")
        if isinstance(raw_out, bytes):
            raw_out = raw_out.decode("utf-8", errors="replace")
        output = raw_out + f"\n[atb run: timed out after {effective_timeout}s]\n"
    duration = round(time.monotonic() - started, 2)

    encoded = output.encode("utf-8", errors="replace")
    if len(encoded) > _MAX_LOG_BYTES:
        encoded = encoded[-_MAX_LOG_BYTES:]
    if not all(local_record(p, allow_missing=True) for p in (log_path, meta_path)):
        raise AtbError("runner logs must use regular local files")
    log_path.write_bytes(encoded)

    record = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "id": sheet.id,
        "agent": preset or sheet.agent,
        "command": rendered,
        "exit_code": exit_code,
        "duration": duration,
        "timed_out": timed_out,
        "log_file": str(log_path),
    }
    with meta_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    tail = output[-4096:] if len(output) > 4096 else output
    return {
        **record,
        "dry_run": False,
        "worktree": str(worktree),
        "prompt_file": str(prompt_path),
        "output_tail": tail,
    }


def last_run_record(repo_root: Path, task_id: str) -> dict[str, Any] | None:
    """Read the most recent exit record without touching the output log."""
    meta_path = agent_runs_dir(repo_root) / f"{task_id}-agent.jsonl"
    last_record: dict[str, Any] | None = None
    if local_record(meta_path):
        try:
            for line in meta_path.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped:
                    last_record = json.loads(stripped)
        except (OSError, json.JSONDecodeError):
            last_record = None
    return last_record if isinstance(last_record, dict) else None


def read_last_run_log(repo_root: Path, task_id: str, *, max_chars: int = 8192) -> dict[str, Any]:
    """Read the last captured agent run metadata and log tail (read-only)."""
    log_path = agent_runs_dir(repo_root) / f"{task_id}-agent.log"
    last_record = last_run_record(repo_root, task_id)
    tail = ""
    if local_record(log_path):
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            tail = text[-max_chars:] if len(text) > max_chars else text
        except OSError:
            tail = ""
    return {
        "id": task_id,
        "has_run": last_record is not None or bool(tail),
        "last_run": last_record,
        "log_tail": tail,
    }
