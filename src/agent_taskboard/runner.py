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

import errno
import json
import os
import re
import secrets
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gitops, prompts, storage
from .errors import AtbError, ConfigError
from .paths import local_record, open_local_record
from .records import last_json_object, log_tail
from .sheet import Sheet, slugify, validate_task_id


def _presets() -> dict[str, dict[str, str]]:
    """Ready-to-paste opt-in presets for the native command shell."""
    windows = os.name == "nt"
    return {
        "claude": {
            "command": 'claude -p < {prompt_file}' if windows else 'claude -p "$(cat {prompt_file})"',
            "note": "Claude Code headless prompt (add --allowedTools / permission flags as desired)",
        },
        "codex": {
            "command": "codex exec - < {prompt_file}",
            "note": "Codex CLI non-interactive execution from stdin",
        },
        "opencode": {
            "command": 'opencode run < {prompt_file}' if windows else 'opencode run "$(cat {prompt_file})"',
            "note": "OpenCode headless run inside the task worktree",
        },
        "gemini": {
            "command": 'gemini -p "Follow the instructions on stdin." < {prompt_file}' if windows else 'gemini -p "$(cat {prompt_file})"',
            "note": "Gemini CLI prompt mode",
        },
        "antigravity": {
            "command": "agy --no-server --mode plan < {prompt_file}",
            "protocol": "agy",
            "note": "Antigravity CLI, planning mode. Pick an available model with agy models.",
        },
        "aider": {
            "command": "aider --message-file {prompt_file} --yes",
            "note": "Aider non-interactive run using the generated prompt file",
        },
    }


PRESETS = _presets()

ALLOWED_PLACEHOLDERS = frozenset({"prompt_file", "worktree", "branch", "id", "title"})
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_WIN_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9_./:\\@+-]+$")
_MAX_LOG_BYTES = 256 * 1024
_AGY_NOT_FOUND = "Antigravity CLI not found. Check that agy is on PATH."
_DEFAULT_TIMEOUT = 1800
_COMPACT_INTERVAL_SECONDS = 0.25
_MACOS_CODEX_FALLBACKS: tuple[Path, ...] = (
    Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
    Path(
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    ),
)


def _first_macos_codex_fallback(
    codex_fallbacks: tuple[Path, ...] | None = None,
) -> str | None:
    fallbacks = _MACOS_CODEX_FALLBACKS if codex_fallbacks is None else codex_fallbacks
    for candidate in fallbacks:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


def find_runner_binary(
    binary: str,
    *,
    platform: str | None = None,
    codex_fallbacks: tuple[Path, ...] | None = None,
    path: str | None = None,
    expand_tilde: bool = True,
) -> str | None:
    """Resolve a runner executable via PATH, with macOS ChatGPT.app codex fallback."""
    probe = os.path.expanduser(binary) if expand_tilde and binary.startswith("~") else binary
    found = shutil.which(probe, path=path) if path is not None else shutil.which(probe)
    if found:
        return found
    plat = sys.platform if platform is None else platform
    if plat == "darwin" and binary == "codex":
        return _first_macos_codex_fallback(codex_fallbacks)
    return None


def _mac_bundled_codex_dir(
    *,
    platform: str | None = None,
    codex_fallbacks: tuple[Path, ...] | None = None,
    path: str | None = None,
) -> str | None:
    """Return the macOS bundled codex directory when bare ``codex`` is absent from PATH."""
    plat = sys.platform if platform is None else platform
    if plat != "darwin":
        return None
    in_path = shutil.which("codex", path=path) if path is not None else shutil.which("codex")
    if in_path:
        return None
    resolved = _first_macos_codex_fallback(codex_fallbacks)
    if not resolved:
        return None
    return str(Path(resolved).parent)


def _runner_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment aligned with :func:`find_runner_binary`."""
    env = gitops.worktree_env(base_env)
    extra_dir = _mac_bundled_codex_dir(path=env.get("PATH"))
    if extra_dir:
        current_path = env.get("PATH")
        if current_path is None:
            current_path = os.defpath
        parts = [entry for entry in current_path.split(os.pathsep) if entry]
        if extra_dir not in parts:
            env["PATH"] = f"{extra_dir}{os.pathsep}{current_path}" if current_path else extra_dir
    return env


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


def _quote_windows_cmd_arg(value: str) -> str:
    """Quote ``value`` safely for Windows ``cmd.exe`` (``shell=True``).

    Prevents command injection (``&``, ``|``, ``<``, ``>``, ``^``, ``(``, ``)``,
    CR/LF/NUL, embedded ``"``) and environment-variable expansion (``%VAR%``,
    ``!VAR!``) while staying synchronized with Windows C runtime
    ``CommandLineToArgvW`` argument parsing.
    """
    clean = (
        value.replace("\x00", "")
        .replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
    )
    if not clean:
        return '""'
    if _WIN_SAFE_ARG_RE.fullmatch(clean):
        return clean

    parts: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if not buf:
            return
        segment = "".join(buf)
        buf.clear()
        trailing_bs = len(segment) - len(segment.rstrip("\\"))
        if trailing_bs:
            segment += "\\" * trailing_bs
        parts.append(f'"{segment}"')

    for ch in clean:
        if ch == '"':
            _flush()
            # Outside quotes in cmd.exe, \^" emits \" without toggling cmd
            # quote state; CommandLineToArgvW parses \" as a literal quote.
            parts.append(r'\^"')
        elif ch == "%":
            _flush()
            # Closing quotes + ^% breaks any %VAR% span in cmd.exe Phase 1
            # and emits a literal % in Phase 2.
            parts.append("^%")
        elif ch == "!":
            _flush()
            # Breaks !VAR! delayed expansion and emits a literal !.
            parts.append("^!")
        else:
            buf.append(ch)
    _flush()
    return "".join(parts) if parts else '""'


def quote_arg(value: str, *, is_windows: bool | None = None) -> str:
    """Shell-quote one placeholder value for POSIX ``sh`` or Windows ``cmd.exe``."""
    windows = (os.name == "nt") if is_windows is None else bool(is_windows)
    if windows:
        return _quote_windows_cmd_arg(value)
    return shlex.quote(value)


# Backward-compatible internal alias.
_quote_arg = quote_arg


def _validate_placeholder_contexts(template: str, *, is_windows: bool = os.name == "nt") -> None:
    """Reject placeholders inside quoted shell contexts (nested-quote injection)."""
    placeholders = {
        match.start(): (match.end(), match.group(1))
        for match in _PLACEHOLDER_RE.finditer(template)
    }
    if not placeholders:
        return
    stack: list[str] = ["unquoted"]
    cmd_double = False
    cmd_single = False
    checked_until = 0
    idx = 0
    total = len(template)
    while idx < total:
        ctx = stack[-1]
        if idx in placeholders:
            end, key = placeholders[idx]
            if cmd_double or cmd_single or ctx in ("single", "double"):
                raise ConfigError(
                    "placeholders are shell-quoted automatically; "
                    f"remove surrounding quotes around {{{key}}}"
                )
            idx = end
            continue
        ch = template[idx]
        if is_windows:
            # cmd.exe has no command substitution. Only a caret outside
            # double quotes escapes a quote. Apostrophes are literal, so
            # reject wrapped placeholders without masking any double quotes.
            if not cmd_double and ch == "^" and template[idx + 1:idx + 2] in ('"', "^"):
                idx += 2
                continue
            if ch == '"':
                cmd_double = not cmd_double
            elif not cmd_double and ch == "'":
                cmd_single = not cmd_single
            elif cmd_double and idx >= checked_until and template.startswith("$(", idx):
                # Count even quoted parentheses. An unclosed span covers the
                # remainder. Keep scanning quotes, but don't rescan nested spans.
                end = idx + 2
                depth = 1
                while end < total and depth:
                    if template[end] == "(":
                        depth += 1
                    elif template[end] == ")":
                        depth -= 1
                    end += 1
                checked_until = end
                if _PLACEHOLDER_RE.search(template, idx, end):
                    raise ConfigError(
                        "placeholders are shell-quoted automatically; "
                        "quoted command substitution is unsupported by cmd.exe"
                    )
            idx += 1
            continue
        if ctx == "single":
            if ch == "'":
                stack.pop()
            idx += 1
            continue
        if ctx == "double":
            if ch == "\\" and idx + 1 < total and template[idx + 1] in ('"', "\\", "$"):
                idx += 2
                continue
            if ch == '"':
                stack.pop()
                idx += 1
                continue
            if ch == "$" and idx + 1 < total and template[idx + 1] == "(":
                stack.append("cmdsub")
                idx += 2
                continue
            idx += 1
            continue
        # ctx is "unquoted" or "cmdsub"
        if ch == "\\" and idx + 1 < total and template[idx + 1] in ('"', "'", "\\", "$"):
            idx += 2
            continue
        if ch == "'":
            stack.append("single")
            idx += 1
            continue
        if ch == '"':
            stack.append("double")
            idx += 1
            continue
        if ch == "$" and idx + 1 < total and template[idx + 1] == "(":
            stack.append("cmdsub")
            idx += 2
            continue
        if ch == ")" and ctx == "cmdsub":
            stack.pop()
            idx += 1
            continue
        idx += 1


def render_command(
    template: str,
    context: dict[str, str],
    *,
    is_windows: bool | None = None,
) -> str:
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
    windows = os.name == "nt" if is_windows is None else is_windows
    _validate_placeholder_contexts(template, is_windows=windows)

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return quote_arg(context.get(key, ""), is_windows=windows)

    return _PLACEHOLDER_RE.sub(_replace, template)


def agent_runs_dir(repo_root: Path) -> Path:
    return repo_root / ".taskboard" / "agent-runs"


def _agy_argv(command: str) -> list[str]:
    """The local Antigravity client accepts a single user event over stdin."""
    # The preset declares its stdin source like the shell presets. The agy
    # transport encodes that input as a user event, never as a shell redirect.
    command = command.strip().removesuffix(" < {prompt_file}")
    try:
        if os.name == "nt":
            from .cli import _split_windows_command
            args = _split_windows_command(command)
        else:
            args = shlex.split(command)
    except ValueError as exc:
        raise ConfigError("invalid Antigravity argument quoting") from exc
    if not args or os.path.basename(args[0].replace("\\", "/")).lower() not in ("agy", "agy.exe"):
        raise ConfigError("the agy protocol requires an agy executable")
    if _PLACEHOLDER_RE.search(command) or any(
        arg.split("=", 1)[0] in ("-p", "--prompt", "--print", "--input-format", "--output-format")
        for arg in args
    ):
        raise ConfigError("the agy protocol handles prompt input and stream formats automatically")
    return [*args, "--input-format", "stream-json", "--output-format", "stream-json"]


def preview_command(spec: RunnerSpec, context: dict[str, str]) -> str:
    """Render the same executable and arguments for an unstarted task."""
    if "\x00" in spec.command:
        raise ConfigError("runner command contains a NUL character")
    if spec.protocol == "agy":
        args = _agy_argv(spec.command)
        return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
    rendered = render_command(spec.command, context)
    if "\x00" in rendered:
        raise ConfigError("runner command contains a NUL character")
    return rendered


def _agy_result(stdout: str, code: int) -> tuple[int, str]:
    """Only retain the final answer. Step events can include sensitive tool data."""
    if code == 127:
        return code, _AGY_NOT_FOUND
    if code != 0:
        return code, "Antigravity exited with an error. Check agy login and agy models."
    for line in reversed(stdout.splitlines()):
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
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


def _active_path(repo_root: Path, task_id: str) -> Path:
    return agent_runs_dir(repo_root) / f"{task_id}-active.json"


def _cancel_flag_path(repo_root: Path, task_id: str, run_id: str) -> Path:
    return agent_runs_dir(repo_root) / f"{task_id}-{run_id}.cancel"


def _new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(16)}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False))


def _write_text_atomic(path: Path, text: str) -> None:
    storage._require_plain_dir(path.parent, allow_missing=True)
    if storage._is_linked(path):
        raise OSError(errno.ELOOP, "refusing to overwrite symlinked runner file", str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    storage._require_plain_dir(path.parent)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        if os.name != "nt":
            # Create the temp file as 0600 before writing any content so
            # active records and prompts are never briefly world-readable,
            # while still writing via Path.write_text().
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        tmp.write_text(text, encoding="utf-8")
        storage.replace_atomic(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _windows_process_start(pid: int) -> str | None:
    """Return creation FILETIME ticks for a live process, or None if gone."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel.OpenProcess(0x100000 | 0x1000, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: no such PID
            return None
        raise ctypes.WinError(error)
    try:
        status = kernel.WaitForSingleObject(handle, 0)
        if status == 0:  # WAIT_OBJECT_0: already exited
            return None
        if status != 258:  # WAIT_TIMEOUT: still running
            raise ctypes.WinError(ctypes.get_last_error())
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, created, exited, system, user):
            raise ctypes.WinError(ctypes.get_last_error())
        return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


_PROC_DEAD_STATES = frozenset({"Z", "X", "x"})


def _proc_fields(pid: int) -> list[str]:
    # comm is parenthesized and may itself contain spaces and closing parentheses.
    text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    return text.rpartition(")")[2].split() if ")" in text else []


def _linux_identity(pid: int) -> dict[str, Any]:
    try:
        fields = _proc_fields(pid)
        if len(fields) < 20 or fields[0] in _PROC_DEAD_STATES or not fields[19].isdigit():
            return {}
        # Field 3 is state. Field 22 is ticks since boot, unlike ps lstart.
        root = Path(f"/proc/{pid}")
        uid = root.stat().st_uid
        args = (root / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        current = _proc_fields(pid)
        if len(current) >= 20 and current[0] not in _PROC_DEAD_STATES and current[19] == fields[19]:
            return {"proc_start": "ticks:" + fields[19], "proc_uid": uid, "proc_args": args.strip()}
    except OSError:
        pass
    return {}


def _process_identity(pid: int) -> dict[str, Any]:
    """Capture comparable birth data. A missing fingerprint never authorizes a kill."""
    try:
        if os.name == "nt":
            start = _windows_process_start(pid)
            return {"proc_start": start} if start else {}
        # Use the system ps, independent of the configured runner PATH and
        # the caller's locale/TZ. GNU and BSD ps pad lstart differently.
        result = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "stat=", "-o", "uid=,lstart=,args="],
            env={"LC_ALL": "C", "TZ": "UTC", "PATH": os.defpath},
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False, timeout=2,
        )
        if result.returncode:
            return _linux_identity(pid) if sys.platform.startswith("linux") else {}
        line = result.stdout.rstrip("\n").strip()
        if not line:
            return {}
        head, _, tail = line.partition(" ")
        if head and not head.isdigit():
            if head[0] in _PROC_DEAD_STATES:
                return {}
            fields = tail.lstrip().split(maxsplit=6)
        else:
            fields = line.split(maxsplit=6)
        if len(fields) == 7:
            args = fields[6]
            if args.rstrip().endswith("<defunct>"):
                return {}
            if sys.platform.startswith("linux"):
                try:
                    pfields = _proc_fields(pid)
                    if pfields and pfields[0] in _PROC_DEAD_STATES:
                        return {}
                except OSError:
                    pass
            return {
                "proc_uid": int(fields[0]),
                "proc_start": " ".join(fields[1:6]),
                "proc_args": args,
            }
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return _linux_identity(pid) if os.name != "nt" and sys.platform.startswith("linux") else {}


def _pid_alive(pid: int) -> bool:
    """Return True if process pid exists and is not a terminated zombie."""
    if type(pid) is not int or not 0 < pid <= 0x7FFFFFFF:
        return False
    if os.name == "nt":
        try:
            return _windows_process_start(pid) is not None
        except OSError:
            # An inaccessible PID isn't evidence of a stale claim.
            return True

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True

    # On Linux, os.kill(pid, 0) still succeeds for unreaped zombies.
    if sys.platform.startswith("linux"):
        try:
            fields = _proc_fields(pid)
            if fields and fields[0] in _PROC_DEAD_STATES:
                return False
        except OSError:
            pass  # Without procfs, keep the successful kill(pid, 0) result.
    return True


def _pgid_alive(pgid: int) -> bool:
    """Return True if any process in POSIX process group ``pgid`` still exists."""
    if os.name == "nt" or not isinstance(pgid, int) or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True  # Access errors cannot confirm that the group exited.


def _proc_group_only_zombies(pgid: int) -> bool:
    found = False
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = _proc_fields(int(entry.name))
            except FileNotFoundError:
                continue  # Exited during enumeration.
            if len(fields) < 3:
                return False
            if fields[2] == str(pgid):
                if fields[0] not in _PROC_DEAD_STATES:
                    return False
                found = True
    except OSError:
        return False
    return found


def _linux_group_only_zombies(pgid: int) -> bool:
    """A container's PID 1 may leave dead, orphaned group members unreaped."""
    try:
        result = subprocess.run(
            ["/bin/ps", "-e", "-o", "pgid=,stat="],
            env={"LC_ALL": "C", "TZ": "UTC", "PATH": os.defpath},
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return _proc_group_only_zombies(pgid)
    if result.returncode:
        return _proc_group_only_zombies(pgid)
    found = False
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            return False
        if fields[0] == str(pgid):
            if fields[1][0] not in _PROC_DEAD_STATES:
                return False
            found = True
    return found


def _is_valid_runner_pid(pid: Any) -> bool:
    """Return True if ``pid`` is a plausible subprocess PID (never init or self)."""
    return (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and 1 < pid <= 0x7FFFFFFF
        and pid != os.getpid()
    )


def _verify_runner_process(pid: int | None, record: dict[str, Any], task_id: str) -> str | None:
    """Verify run ownership. A starting record permits only a cooperative marker."""
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        return "invalid runner run_id"
    if record.get("task_id") != task_id or record.get("id", task_id) != task_id:
        return "active runner record task id mismatch"
    if pid is None and record.get("state") == "starting" and record.get("pid") is None:
        return None
    if not _is_valid_runner_pid(pid) or record.get("pid") != pid:
        return "invalid runner pid"
    if type(record.get("pgid")) is not int or record["pgid"] != pid:
        return "invalid runner process group"
    if os.name != "nt":
        try:
            if os.getpgid(pid) != pid or pid == os.getpgrp():
                return "process outside its own runner group"
        except OSError:
            return "cannot verify runner process group"
    start = record.get("proc_start")
    if not isinstance(start, str) or not start.strip():
        return "missing runner process identity"
    identity = _process_identity(pid)
    if identity.get("proc_start") != " ".join(start.split()):
        return "cannot verify runner process start time"
    if os.name != "nt":
        uid = record.get("proc_uid")
        if type(uid) is not int or uid != os.getuid() or uid != identity.get("proc_uid"):
            return "runner process owner mismatch"
        args = identity.get("proc_args")
        if not isinstance(args, str) or f"atb-run-{run_id}" not in args.split():
            return "runner process identity marker mismatch"
        if sys.platform.startswith("linux"):
            try:
                env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
            except OSError:
                pass  # The live argv marker is mandatory even with restricted /proc.
            else:
                if (
                    f"ATB_RUN_ID={run_id}".encode() not in env
                    or f"ATB_TASK_ID={task_id}".encode() not in env
                ):
                    return "runner process environment mismatch"
    return None


def _validated_log_path(
    repo_root: Path, task_id: str, candidate: Any = None
) -> Path:
    """Resolve a runner log path strictly inside ``.taskboard/agent-runs``."""
    runs_dir = agent_runs_dir(repo_root)
    default_log = runs_dir / f"{task_id}-agent.log"
    try:
        resolved_runs = runs_dir.resolve()
    except (OSError, RuntimeError):
        return default_log
    if isinstance(candidate, str) and candidate.strip():
        cand = Path(candidate.strip())
        try:
            if not storage._is_linked(cand):
                resolved_cand = cand.resolve()
                if (
                    resolved_cand != resolved_runs
                    and resolved_cand.is_relative_to(resolved_runs)
                ):
                    return resolved_cand
        except (OSError, RuntimeError, ValueError):
            pass
    return default_log


_MAX_ACTIVE_JSON_BYTES = 256 * 1024


def _read_active_json(active_path: Path, *, retries: int = 0) -> tuple[bool, Any]:
    """Read and parse ``active_path`` safely (refuses symlinks/reparse/FIFOs/oversized)."""
    try:
        if storage._is_linked(active_path) or not active_path.is_file():
            return False, None
    except OSError:
        return False, None
    attempts = max(1, retries + 1)
    for attempt in range(attempts):
        try:
            raw = storage._read_regular_bytes(
                active_path, max_bytes=_MAX_ACTIVE_JSON_BYTES
            ).decode("utf-8", errors="replace")
            return True, json.loads(raw)
        except json.JSONDecodeError:
            if attempt + 1 < attempts:
                try:
                    age = time.time() - active_path.lstat().st_mtime
                except OSError:
                    return False, None
                if age < 0.5:
                    time.sleep(0.02)
                    continue
            return False, None
        except (OSError, RecursionError, ValueError):
            return False, None
    return False, None


def _active_record_is_live(data: dict[str, Any]) -> bool:
    """Return True when an active-run JSON record represents a live runner or launcher."""
    pid = data.get("pid")
    if _is_valid_runner_pid(pid):
        return _pid_alive(pid)
    if pid is None and data.get("state") == "starting":
        launcher_pid = data.get("launcher_pid")
        if (
            isinstance(launcher_pid, int)
            and not isinstance(launcher_pid, bool)
            and launcher_pid > 1
        ):
            return _pid_alive(launcher_pid)
    return False


def _live_active_record(active_path: Path) -> dict[str, Any] | None:
    """Inspect and reap stale records only while holding the runs directory lock."""
    try:
        if storage._is_linked(active_path) or not active_path.is_file():
            return None
    except OSError:
        return None
    ok, data = _read_active_json(active_path, retries=2)
    if ok and isinstance(data, dict) and _active_record_is_live(data):
        return data
    try:
        active_path.unlink(missing_ok=True)
    except OSError:
        pass
    return None


def _claim_active_file(
    active_path: Path, payload: dict[str, Any], task_id: str
) -> None:
    """Serialize stale recovery and exclusive creation before touching logs."""
    try:
        storage._require_plain_dir(active_path.parent.parent, allow_missing=True)
        storage._require_plain_dir(active_path.parent, allow_missing=True)
    except OSError as exc:
        raise AtbError(f"refusing to use symlinked runner directory: {active_path.parent}") from exc
    active_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        storage._require_plain_dir(active_path.parent)
    except OSError as exc:
        raise AtbError(f"refusing to use symlinked runner directory: {active_path.parent}") from exc
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    with storage._directory_lock(active_path.parent):
        try:
            storage._require_plain_dir(active_path.parent)
        except OSError as exc:
            raise AtbError(f"refusing to use symlinked runner directory: {active_path.parent}") from exc
        if storage._is_linked(active_path):
            raise AtbError(f"refusing to use symlinked runner state file: {active_path}")
        if _live_active_record(active_path) is not None:
            raise AtbError(f"runner already active for {task_id}")
        try:
            fd = os.open(active_path, flags, 0o600)
        except FileExistsError as exc:
            raise AtbError(f"runner already active for {task_id}") from exc

        try:
            try:
                view = memoryview(encoded)
                while view:
                    written = os.write(fd, view)
                    if written == 0:
                        raise OSError(errno.EIO, "short write", str(active_path))
                    view = view[written:]
            finally:
                os.close(fd)
            return
        except BaseException:
            try:
                active_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _terminate_process_group(
    pid: int,
    pgid: int | None = None,
    *,
    proc: subprocess.Popen[bytes] | None = None,
    grace: float = 0.5,
) -> bool:
    """Terminate a runner tree and confirm exit, including surviving group members."""
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
            taskkill_ok = res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            taskkill_ok = False
        if proc is not None and proc.poll() is None:
            if not taskkill_ok:
                # Killing just the shell cannot confirm tree termination.
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                return False
            return taskkill_ok and proc.poll() is not None
        deadline = time.monotonic() + max(0.05, grace)
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return True
            time.sleep(0.02)
        return not _pid_alive(pid)

    target_pgid = pgid or pid

    def _alive() -> bool:
        # poll reaps our own child. Its exit alone says nothing about the group.
        leader = proc.poll() is None if proc is not None else _pid_alive(pid)
        return leader or _pgid_alive(target_pgid)

    for sig, delay in ((signal.SIGTERM, grace), (signal.SIGKILL, 1.0)):
        if not _alive():
            return True
        try:
            os.killpg(target_pgid, sig)
        except ProcessLookupError:
            # The process group is already gone, but a dying child can briefly
            # remain unreaped before poll()/kill(pid, 0) observes its exit.
            pass
        except OSError:
            # Never fall back to signalling a potentially reused bare PID.
            return False
        deadline = time.monotonic() + max(0.05, delay)
        while time.monotonic() < deadline:
            if not _alive():
                return True
            time.sleep(0.02)
    if not _alive():
        return True
    return (
        sys.platform.startswith("linux")
        and not _pid_alive(pid)
        and _linux_group_only_zombies(target_pgid)
    )


def _resolve_runner_template(
    cfg: config.Config,
    sheet: Sheet,
    *,
    cmd_override: str | None = None,
    preset: str | None = None,
    timeout: int | float | None = None,
) -> tuple[RunnerSpec, int | float]:
    validate_task_id(sheet.id)
    if preset is not None:
        if cmd_override is not None or preset not in PRESETS:
            raise AtbError("choose one existing preset or an explicit command")
        spec = parse_runners({preset: PRESETS[preset]})[0][preset]
    else:
        runners, _errs = configured_runners(cfg)
        spec = runners.get(sheet.agent)
        if cmd_override is not None:
            if not cmd_override.strip():
                raise ConfigError("runner command must not be empty")
            spec = RunnerSpec(
                sheet.agent, cmd_override.strip(), spec.timeout if spec else _DEFAULT_TIMEOUT,
            )
    if spec is None:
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
    return spec, timeout if timeout is not None else spec.timeout


def _check_run_files(*paths: Path) -> None:
    if not all(local_record(path, allow_missing=True) for path in paths):
        raise AtbError("runner prompts and logs must use regular local files")


def write_prompt_file(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    worktree: Path,
    *,
    lang: str = "en",
    run_id: str | None = None,
) -> Path:
    runs_dir = agent_runs_dir(repo_root)
    validate_task_id(sheet.id)
    filename = f"{sheet.id}-{run_id}-prompt.md" if run_id else f"{sheet.id}-prompt.md"
    prompt_path = runs_dir / filename
    _check_run_files(prompt_path)
    runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = prompts.render_prompt(
        sheet, str(worktree), sheet.branch, checks.effective_test_command(sheet, cfg), lang=lang
    )
    _write_text_atomic(prompt_path, text)
    return prompt_path


def plan_run(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    cmd_override: str | None = None,
    preset: str | None = None,
    lang: str = "en",
    timeout: int | float | None = None,
    worktree_override: Path | None = None,
) -> dict[str, Any]:
    """Compute a strictly read-only run preview with zero disk writes.

    Does not create ``.taskboard/agent-runs/`` and never writes or overwrites
    any prompt file on disk.
    """
    worktree = (
        Path(worktree_override)
        if worktree_override is not None
        else checks.resolve_worktree(cfg, sheet)
    )
    worktree_exists = bool(sheet.branch and sheet.base and worktree.is_dir())
    spec, effective_timeout = _resolve_runner_template(
        cfg, sheet, cmd_override=cmd_override, preset=preset, timeout=timeout
    )
    branch_preview = sheet.branch or cfg.branch_pattern.replace(
        "{agent}", slugify(sheet.agent, "agent")
    ).replace("{slug}", slugify(sheet.title, sheet.id))
    runs_dir = agent_runs_dir(repo_root)
    prompt_path = runs_dir / f"{sheet.id}-prompt.md"
    log_path = runs_dir / f"{sheet.id}-agent.log"
    _check_run_files(prompt_path, log_path, runs_dir / f"{sheet.id}-agent.jsonl")
    rendered = preview_command(
        spec,
        {
            "prompt_file": str(prompt_path),
            "worktree": str(worktree),
            "branch": branch_preview,
            "id": sheet.id,
            "title": sheet.title,
        },
    )
    plan = {
        "id": sheet.id,
        "agent": spec.agent,
        "command": rendered,
        "worktree": str(worktree),
        "worktree_exists": worktree_exists,
        "prompt_path": str(prompt_path),
        "prompt_file": str(prompt_path),
        "log_file": str(log_path),
        "timeout": effective_timeout,
        "dry_run": True,
    }
    if spec.protocol == "agy":
        plan["prompt_preview"] = prompts.render_prompt(
            sheet, str(worktree), branch_preview, checks.effective_test_command(sheet, cfg), lang=lang,
        )
    return plan


@gitops.per_worktree()
def validate_start(repo_root: Path, cfg: config.Config, sheet: Sheet, **options: Any) -> str | None:
    """Preflight before mutation. Pin the revision when checking a local binary."""
    from .doctor import _extract_runner_invocation

    plan = plan_run(repo_root, cfg, sheet, **options)
    root = Path(plan["worktree"])
    if sheet.status == "rework":
        checks.require_task_worktree(repo_root, root, sheet.branch)
    command = plan["command"]
    posix = os.name != "nt"
    if posix:
        try:
            syntax = subprocess.run(
                ["/bin/sh", "-n", "-c", command], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=gitops.worktree_env(),
            )
        except OSError as exc:
            raise ConfigError("cannot validate runner command with /bin/sh") from exc
        if syntax.returncode:
            raise ConfigError("invalid runner shell syntax")
    launch_env: dict[str, str] | None = None
    if posix:
        launch_env = {**_runner_subprocess_env(), "ATB_TASK_ID": sheet.id}
        launch_env.pop("ATB_RUN_ID", None)
    try:
        steps = _extract_runner_invocation(
            command, posix=posix, syntax_checked=posix, expand_env=posix, env=launch_env,
        )
    except ValueError as exc:
        raise ConfigError(f"invalid runner command: {exc}") from exc

    pinned_base: str | None = None
    resolved_root = root.resolve()

    def _resolve_pinned_rel(rel: Path) -> tuple[Path | None, bool]:
        """Walk ``rel`` against ``pinned_base`` without collapsing invalid ``..`` steps.

        Returns ``(resolved_rel, escaped_checkout)``.
        """
        nonlocal pinned_base
        stack: list[str] = []
        for part in rel.parts:
            if part in ("", "."):
                continue
            if part == "..":
                if not stack:
                    return None, True
                if pinned_base is None:
                    pinned_base = gitops.resolve_commit(sheet.base or cfg.target, repo_root)
                parent_entry = gitops._run(
                    ["--literal-pathspecs", "ls-tree", "-d", "-z", pinned_base, "--", "/".join(stack)],
                    cwd=repo_root,
                ).stdout
                if not parent_entry.startswith("040000 tree "):
                    return None, False
                stack.pop()
            else:
                stack.append(part)
        if not stack:
            return None, False
        return Path(*stack), False

    def _check_checkout_rel(rel: Path) -> bool:
        nonlocal pinned_base
        if sheet.status == "todo":
            resolved, _ = _resolve_pinned_rel(rel)
            if resolved is None:
                return False
            if pinned_base is None:
                pinned_base = gitops.resolve_commit(sheet.base or cfg.target, repo_root)
            entry = gitops._run(
                ["--literal-pathspecs", "ls-tree", "-z", pinned_base, "--", resolved.as_posix()],
                cwd=repo_root,
            ).stdout
            modes = ("100755 blob ",) if posix else ("100755 blob ", "100644 blob ")
            return entry.startswith(modes)
        return bool(find_runner_binary(str(root / rel), expand_tilde=False))

    def _resolve_in_path(binary: str, path_str: str) -> bool:
        if not path_str:
            return False
        for entry in path_str.split(os.pathsep):
            if entry and os.path.isabs(entry):
                if shutil.which(binary, path=entry):
                    return True
            elif _check_checkout_rel(Path(entry or ".") / binary):
                return True
        return False

    def _validate_one(raw_binary: str, *, allow_builtin: bool, search_path: str | None) -> None:
        if allow_builtin and "/" not in raw_binary and "\\" not in raw_binary:
            if not posix:
                if raw_binary.lower() in {"echo", "cd", "set", "exit", "if", "for", "type", "dir", "start"}:
                    return
            elif raw_binary in {"echo", "cd", "set", "exit", "if", "for", "export", ":", "type", "printf", "."}:
                return
        binary = raw_binary if posix else os.path.expanduser(os.path.expandvars(raw_binary))
        raw_norm = binary.replace("\\", "/")
        if raw_norm.endswith(("/", "/.", "/..")) or raw_norm in (".", ".."):
            raise ConfigError("runner executable path must name a file, not a directory")
        path = Path(binary)
        rel_checkout_path: Path | None = None
        if not path.is_absolute() and os.path.dirname(binary):
            rel_checkout_path = path
        elif sheet.status == "todo" and path.is_absolute():
            # {worktree}/path/to/bin expands beneath a prospective worktree that
            # does not exist yet; keep intermediate `..` intact before tree check.
            if len(path.parts) >= len(root.parts) and path.parts[: len(root.parts)] == root.parts:
                rel_checkout_path = Path(*path.parts[len(root.parts) :])
            elif (
                len(path.parts) >= len(resolved_root.parts)
                and path.parts[: len(resolved_root.parts)] == resolved_root.parts
            ):
                rel_checkout_path = Path(*path.parts[len(resolved_root.parts) :])
        if rel_checkout_path is not None:
            if sheet.status == "todo":
                resolved, escaped = _resolve_pinned_rel(rel_checkout_path)
                if escaped:
                    raise ConfigError("relative runner executable must be inside the task checkout")
                if resolved is None or not _check_checkout_rel(resolved):
                    raise ConfigError("runner executable missing or not executable in the task base revision")
                return
            binary = str(root / rel_checkout_path)
        is_bare = not Path(binary).is_absolute() and not os.path.dirname(binary)
        if is_bare:
            if search_path is not None:
                if not _resolve_in_path(binary, search_path):
                    raise ConfigError("runner executable not found. Check the command and PATH")
                return
            effective_path = launch_env.get("PATH") if launch_env is not None else None
            if posix and effective_path is not None:
                has_relative = (effective_path == "") or any(
                    (not e or not os.path.isabs(e)) for e in effective_path.split(os.pathsep)
                )
                if has_relative:
                    if not _resolve_in_path(binary, effective_path):
                        raise ConfigError("runner executable not found. Check the command and PATH")
                    return
        found = (
            find_runner_binary(binary, expand_tilde=False)
            if posix and binary.startswith("~")
            else find_runner_binary(binary)
        )
        if (
            not found
            and is_bare
            and posix
            and launch_env is not None
            and launch_env.get("PATH")
            and launch_env.get("PATH") != os.environ.get("PATH")
        ):
            found = shutil.which(binary, path=launch_env["PATH"])
        if not found:
            raise ConfigError("runner executable not found. Check the command and PATH")

    for raw_binary, search_path, allow_builtin in steps:
        _validate_one(
            raw_binary,
            allow_builtin=allow_builtin,
            search_path=search_path,
        )
    return pinned_base


def _append_bounded(buf: bytearray, data: bytes, cap: int) -> None:
    if cap <= 0 or not data:
        if cap <= 0:
            buf.clear()
        return
    if len(data) >= cap:
        buf[:] = data[-cap:]
    else:
        overflow = len(buf) + len(data) - cap
        if overflow > 0:
            del buf[:overflow]
        buf.extend(data)


def _remove_active_if_owned(active_path: Path, run_id: str) -> None:
    try:
        with storage._directory_lock(active_path.parent):
            ok, data = _read_active_json(active_path)
            if ok and isinstance(data, dict) and data.get("run_id") == run_id:
                active_path.unlink(missing_ok=True)
    except OSError:
        pass


def execute_run(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    cmd_override: str | None = None,
    preset: str | None = None,
    lang: str = "en",
    timeout: int | float | None = None,
    max_log_bytes: int = _MAX_LOG_BYTES,
    _raise_on_missing_agy: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute the configured agent runner with streaming logs and process-group control."""
    if not sheet.branch or not sheet.base:
        raise AtbError(
            f"task {sheet.id} is not started yet; run 'atb start {sheet.id}' first (or pass --start)"
        )
    worktree = checks.resolve_worktree(cfg, sheet)
    if not worktree.is_dir():
        raise AtbError(f"worktree {worktree} does not exist")

    spec, effective_timeout = _resolve_runner_template(
        cfg, sheet, cmd_override=cmd_override, preset=preset, timeout=timeout
    )
    checks.require_task_worktree(repo_root, worktree, sheet.branch)
    agy = _agy_argv(spec.command) if spec.protocol == "agy" else None
    cap = max(1, int(max_log_bytes))
    run_id = _new_run_id()
    runs_dir = agent_runs_dir(repo_root)

    # Validate placeholders and quoting contexts before touching disk.
    preview_prompt = runs_dir / f"{sheet.id}-{run_id}-prompt.md"
    rendered = preview_command(
        spec,
        {
            "prompt_file": str(preview_prompt),
            "worktree": str(worktree),
            "branch": sheet.branch,
            "id": sheet.id,
            "title": sheet.title,
        },
    )

    log_path = runs_dir / f"{sheet.id}-agent.log"
    meta_path = runs_dir / f"{sheet.id}-agent.jsonl"
    _check_run_files(preview_prompt, log_path, meta_path)
    runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    active_path = _active_path(repo_root, sheet.id)
    cancel_flag = _cancel_flag_path(repo_root, sheet.id, run_id)

    started_iso = _utc_now_iso()
    started = time.monotonic()
    initial_record = {
        "task_id": sheet.id,
        "run_id": run_id,
        "id": sheet.id,
        "agent": spec.agent,
        "pid": None,
        "pgid": None,
        "launcher_pid": os.getpid(),
        "state": "starting",
        "started_at": started_iso,
        "log_file": str(log_path),
        "command": rendered,
    }
    # Claim exclusive run ownership BEFORE creating prompts, truncating logs, or spawning.
    _claim_active_file(active_path, initial_record, sheet.id)

    proc: subprocess.Popen[bytes] | None = None
    pgid: int | None = None
    log_fh = None
    reader: threading.Thread | None = None
    tail_buf = bytearray()
    # Keep protocol traffic private even while a live reader polls the log.
    event_buf = bytearray()
    buf_lock = threading.Lock()
    state = {"disk_bytes": 0, "dirty": False, "last_compact": 0.0, "log_closed": False}
    stop_reading = threading.Event()
    drain_deadline = [0.0]
    timed_out = False
    cancelled = False
    termination_error = None

    def _consume_chunk(chunk: bytes) -> None:
        with buf_lock:
            if agy:
                _append_bounded(event_buf, chunk, _MAX_LOG_BYTES)
                return
            _append_bounded(tail_buf, chunk, cap)
            if state["log_closed"] or log_fh is None:
                return
            disk_bytes = state["disk_bytes"]
            if disk_bytes + len(chunk) <= cap:
                try:
                    log_fh.write(chunk)
                    log_fh.flush()
                    state["disk_bytes"] = disk_bytes + len(chunk)
                except OSError:
                    pass
            else:
                if disk_bytes < cap:
                    head_slice = chunk[: cap - disk_bytes]
                    try:
                        log_fh.write(head_slice)
                        log_fh.flush()
                        state["disk_bytes"] = cap
                    except OSError:
                        pass
                state["dirty"] = True
                now_mono = time.monotonic()
                if now_mono - state["last_compact"] >= _COMPACT_INTERVAL_SECONDS:
                    try:
                        log_fh.seek(0)
                        log_fh.truncate(0)
                        log_fh.write(tail_buf)
                        log_fh.flush()
                        state["disk_bytes"] = len(tail_buf)
                        state["dirty"] = False
                        state["last_compact"] = now_mono
                    except OSError:
                        pass

    def _stream_stdout() -> None:
        if proc is None or proc.stdout is None:
            return
        stream = proc.stdout
        if os.name != "nt":
            sel: selectors.BaseSelector | None = None
            fd: int | None = None
            try:
                raw_fd = stream.fileno()
                if isinstance(raw_fd, int) and raw_fd >= 0:
                    sel = selectors.DefaultSelector()
                    sel.register(raw_fd, selectors.EVENT_READ)
                    fd = raw_fd
            except (AttributeError, OSError, ValueError):
                if sel is not None:
                    try:
                        sel.close()
                    except OSError:
                        pass
                sel = None
                fd = None
            if sel is not None and fd is not None:
                try:
                    while True:
                        events = sel.select(timeout=0.1)
                        if events:
                            chunk = os.read(fd, 4096)
                            if not chunk:
                                break
                            _consume_chunk(chunk)
                            if stop_reading.is_set() and time.monotonic() >= drain_deadline[0]:
                                break
                            continue
                        if stop_reading.is_set():
                            break
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        sel.close()
                    except OSError:
                        pass
                return

        if os.name == "nt":
            handle = None
            fd = None
            try:
                import _winapi
                import msvcrt

                fd = stream.fileno()
                handle = msvcrt.get_osfhandle(fd)
                _winapi.PeekNamedPipe(handle)
            except (AttributeError, OSError, ValueError):
                handle = None
            if handle is not None and fd is not None:
                try:
                    while True:
                        try:
                            available, _ = _winapi.PeekNamedPipe(handle)
                        except BrokenPipeError:
                            break
                        if available:
                            chunk = os.read(fd, min(4096, available))
                            if not chunk:
                                break
                            _consume_chunk(chunk)
                            if stop_reading.is_set() and time.monotonic() >= drain_deadline[0]:
                                break
                            continue
                        if stop_reading.is_set():
                            break
                        time.sleep(0.01)
                except (OSError, ValueError):
                    pass
                return

        read_fn = getattr(stream, "read1", stream.read)
        try:
            while True:
                chunk = read_fn(4096)
                if not chunk:
                    break
                _consume_chunk(chunk)
                if stop_reading.is_set() and time.monotonic() >= drain_deadline[0]:
                    break
        except (OSError, ValueError):
            pass

    try:
        prompt_path = write_prompt_file(
            repo_root, cfg, sheet, worktree, lang=lang, run_id=run_id
        )
        # Truncate/initialize the live log BEFORE spawning so pollers never read
        # the previous run's stale log while the new run is marked Running.
        _check_run_files(log_path)
        try:
            log_fh = open_local_record(log_path, "wb", mode_bits=0o600)
        except OSError as exc:
            raise AtbError("runner prompts and logs must use regular local files") from exc

        env = {**_runner_subprocess_env(), "ATB_RUN_ID": run_id, "ATB_TASK_ID": sheet.id}
        if agy:
            content = prompt_path.read_text(encoding="utf-8")
            event = json.dumps({"event": "user", "message": {"content": content}}) + "\n"

        if (cancel_event is not None and cancel_event.is_set()) or cancel_flag.is_file():
            cancelled = True
        else:
            popen_kwargs: dict[str, Any] = {
                "shell": os.name == "nt" and not agy,
                "cwd": str(worktree),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.DEVNULL if agy else subprocess.STDOUT,
                "env": env,
            }
            command: str | list[str] = agy or rendered
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
                # Keep sh as the group leader with a per-run $0 visible to ps.
                # A trailing comment or continuation cannot swallow the exit.
                marker = f"atb-run-{run_id}"
                if agy:
                    # Forward literal arguments without interpreting them as shell code.
                    command = ["/bin/sh", "-c", '"$@"\nexit $?', marker, *agy]
                else:
                    command = ["/bin/sh", "-c", f"{rendered}\n\nexit $?", marker]

            if agy:
                # An anonymous input file avoids blocking on a full stdin pipe
                # if the client stops reading before the deadline.
                with tempfile.TemporaryFile() as stdin:
                    stdin.write(event.encode("utf-8"))
                    stdin.seek(0)
                    popen_kwargs["stdin"] = stdin
                    try:
                        proc = subprocess.Popen(command, **popen_kwargs)
                    except FileNotFoundError as exc:
                        raise AtbError(_AGY_NOT_FOUND) from exc
            else:
                proc = subprocess.Popen(command, **popen_kwargs)
            # Both creation modes give the new group the leader's PID.
            pgid = proc.pid
            identity = _process_identity(proc.pid)
            identity.pop("proc_args", None)  # Only fresh ps output can prove the marker.
            active_record = {
                **initial_record,
                **identity,
                "pid": proc.pid,
                "pgid": pgid,
                "state": "running",
            }
            with storage._directory_lock(runs_dir):
                if _read_active_json(active_path) != (True, initial_record):
                    raise AtbError(f"lost runner claim for {sheet.id}")
                _write_json_atomic(active_path, active_record)

            reader = threading.Thread(
                target=_stream_stdout,
                name=f"atb-run-log-{sheet.id}",
                daemon=True,
            )
            reader.start()

            deadline = started + float(effective_timeout)
            while True:
                if (cancel_event is not None and cancel_event.is_set()) or cancel_flag.is_file():
                    cancelled = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    proc.wait(timeout=min(remaining, 0.1))
                    cancelled = (
                        (cancel_event is not None and cancel_event.is_set())
                        or cancel_flag.is_file()
                    )
                    break
                except subprocess.TimeoutExpired:
                    continue

            if timed_out or cancelled:
                if not _terminate_process_group(proc.pid, pgid, proc=proc):
                    termination_error = f"failed to terminate runner process group {pgid}"
                    cancelled = False
                drain_deadline[0] = time.monotonic() + 0.25
                stop_reading.set()
                reader.join(timeout=0.5)
            else:
                reader.join(timeout=0.25)
                if reader.is_alive():
                    drain_deadline[0] = time.monotonic() + 1.0
                    stop_reading.set()
                    reader.join(timeout=1.2)

        if timed_out:
            notice = f"\n[atb run: timed out after {effective_timeout}s]\n".encode("utf-8")
            with buf_lock:
                _append_bounded(tail_buf, notice, cap)
                state["dirty"] = True
            exit_code = 124
        elif termination_error:
            exit_code = 1
        elif cancelled:
            notice = b"\n[atb run: cancelled]\n"
            with buf_lock:
                _append_bounded(tail_buf, notice, cap)
                state["dirty"] = True
            raw_rc = proc.returncode if proc is not None else None
            exit_code = int(raw_rc) if (raw_rc is not None and raw_rc != 0) else 130
        else:
            assert proc is not None
            exit_code = int(proc.returncode)
            if agy:
                with buf_lock:
                    exit_code, output = _agy_result(event_buf.decode("utf-8", errors="replace"), exit_code)
                    _append_bounded(tail_buf, output.encode("utf-8", errors="replace"), cap)
                    state["dirty"] = True

        with buf_lock:
            if termination_error:
                _append_bounded(tail_buf, f"\n[atb run: {termination_error}]\n".encode(), cap)
                state["dirty"] = True
            final_bytes = bytes(tail_buf)
            needs_rewrite = bool(state["dirty"])
            if needs_rewrite and log_fh is not None and not state["log_closed"]:
                try:
                    log_fh.seek(0)
                    log_fh.truncate(0)
                    log_fh.write(final_bytes)
                    log_fh.flush()
                except OSError:
                    pass

        duration = round(time.monotonic() - started, 2)
        record = {
            "timestamp": _utc_now_iso(),
            "run_id": run_id,
            "id": sheet.id,
            "agent": spec.agent,
            "command": rendered,
            "exit_code": exit_code,
            "duration": duration,
            "timed_out": timed_out,
            "cancelled": cancelled,
            "log_file": str(log_path),
        }
        if termination_error:
            record["error"] = termination_error
        with storage._directory_lock(runs_dir):
            _check_run_files(meta_path, log_path)
            line_bytes = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                with open_local_record(meta_path, "ab", mode_bits=0o600) as handle:
                    handle.write(line_bytes)
                    handle.flush()
            except OSError as exc:
                raise AtbError("runner prompts and logs must use regular local files") from exc

        # POSIX sh reports a missing client via its exit status. Keep the
        # standalone API's exception while CLI/server callers get the receipt.
        if agy and _raise_on_missing_agy and exit_code == 127 and not cancelled:
            raise AtbError(_AGY_NOT_FOUND)

        tail_text = final_bytes.decode("utf-8", errors="replace")
        output_tail = tail_text[-4096:] if len(tail_text) > 4096 else tail_text
        return {
            **record,
            "dry_run": False,
            "worktree": str(worktree),
            "prompt_path": str(prompt_path),
            "prompt_file": str(prompt_path),
            "output_tail": output_tail,
        }
    except BaseException as exc:
        if proc is not None and not _terminate_process_group(proc.pid, pgid, proc=proc):
            termination_error = f"failed to terminate runner process group {pgid}"
            exc.add_note(termination_error)
        raise
    finally:
        if reader is not None and reader.is_alive():
            drain_deadline[0] = time.monotonic() + 0.1
            stop_reading.set()
            reader.join(timeout=0.3)
        if proc is not None and proc.stdout is not None and (reader is None or not reader.is_alive()):
            try:
                proc.stdout.close()
            except OSError:
                pass
        with buf_lock:
            state["log_closed"] = True
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass
        try:
            cancel_flag.unlink(missing_ok=True)
        except OSError:
            pass
        # Keep a failed termination discoverable for status and retry.
        if not termination_error:
            _remove_active_if_owned(active_path, run_id)


def run_agent(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    cmd_override: str | None = None,
    preset: str | None = None,
    lang: str = "en",
    timeout: int | float | None = None,
    dry_run: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Resolve and optionally execute the configured agent runner for ``sheet``."""
    if dry_run:
        plan = plan_run(
            repo_root, cfg, sheet, cmd_override=cmd_override, preset=preset,
            lang=lang, timeout=timeout,
        )
        # The original standalone agy bridge returns a readable prompt file.
        # CLI and web previews use plan_run directly and never materialize it.
        if "prompt_preview" in plan and plan["worktree_exists"]:
            path = write_prompt_file(
                repo_root, cfg, sheet, Path(plan["worktree"]), lang=lang, run_id=_new_run_id(),
            )
            plan["prompt_file"] = plan["prompt_path"] = str(path)
        return plan
    return execute_run(
        repo_root, cfg, sheet, cmd_override=cmd_override, preset=preset,
        lang=lang, timeout=timeout, cancel_event=cancel_event, _raise_on_missing_agy=True,
    )


def read_run_status(repo_root: Path, task_id: str) -> dict[str, Any]:
    """Read live cross-process runner status, automatically cleaning stale active files."""
    validate_task_id(task_id)
    runs_dir = agent_runs_dir(repo_root)
    active_path = _active_path(repo_root, task_id)
    default_log = str(runs_dir / f"{task_id}-agent.log")
    idle_payload: dict[str, Any] = {
        "id": task_id,
        "running": False,
        "run_id": None,
        "agent": None,
        "pid": None,
        "started_at": None,
        "elapsed": None,
        "log_file": default_log,
    }
    try:
        if not runs_dir.is_dir() or storage._is_linked(runs_dir) or storage._is_linked(runs_dir.parent):
            return idle_payload
    except OSError:
        return idle_payload
    with storage._directory_lock(runs_dir):
        data = _live_active_record(active_path)
    if data is None:
        return idle_payload
    pid = data.get("pid")
    started_at = data.get("started_at")
    started_dt = _parse_utc_iso(started_at)
    elapsed = (
        round(max(0.0, (datetime.now(timezone.utc) - started_dt).total_seconds()), 2)
        if started_dt is not None
        else 0.0
    )
    safe_log = _validated_log_path(repo_root, task_id, data.get("log_file"))
    return {
        "id": task_id,
        "running": True,
        "run_id": data.get("run_id"),
        "agent": data.get("agent"),
        "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
        "started_at": started_at if isinstance(started_at, str) else None,
        "elapsed": elapsed,
        "log_file": str(safe_log),
    }


def cancel_run(repo_root: Path, task_id: str) -> dict[str, Any]:
    """Cancel only a verified run, never a PID inferred from a stale record."""
    validate_task_id(task_id)
    active_path = _active_path(repo_root, task_id)
    idle = {"id": task_id, "cancelled": False, "was_running": False, "pid": None}
    if not local_record(active_path):
        return idle
    with storage._directory_lock(active_path.parent):
        data = _live_active_record(active_path)
    if data is None:
        return idle

    pid = data.get("pid")
    result = {**idle, "was_running": True, "pid": pid}
    reason = _verify_runner_process(pid, data, task_id)
    if reason:
        if pid is not None and not _pid_alive(pid):
            with storage._directory_lock(active_path.parent):
                if _read_active_json(active_path) == (True, data):
                    active_path.unlink(missing_ok=True)
            return idle
        return {**result, "error": f"refusing to cancel: {reason}"}

    # Probe outside the lock, then compare again before publishing the request.
    run_id = data["run_id"]
    cancel_flag = _cancel_flag_path(repo_root, task_id, run_id)
    with storage._directory_lock(active_path.parent):
        if _read_active_json(active_path) != (True, data):
            return {**result, "error": "active runner changed during cancellation"}
        try:
            if storage._is_linked(cancel_flag):
                raise OSError("refusing symlinked cancel marker")
            _write_text_atomic(cancel_flag, run_id)
        except OSError as exc:
            return {**result, "error": f"failed to write cancel marker: {exc}"}

    if pid is None:
        # A starting launcher owns the marker and checks it on both sides of
        # Popen. Never signal its PID or follow a replacement run.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with storage._directory_lock(active_path.parent):
                ok, current = _read_active_json(active_path)
            if not ok or not isinstance(current, dict) or current.get("run_id") != run_id:
                if not cancel_flag.exists():
                    return {**result, "cancelled": True}
                break
            result["pid"] = current.get("pid")
            time.sleep(0.02)
        return {**result, "error": "runner cancellation not confirmed"}

    if not _terminate_process_group(pid, pid):
        try:
            cancel_flag.unlink(missing_ok=True)
        except OSError:
            pass
        return {**result, "error": f"failed to terminate runner process {pid}"}
    return {**result, "cancelled": True}


def last_run_record(repo_root: Path, task_id: str) -> dict[str, Any] | None:
    """Read the most recent exit record without touching the output log."""
    meta_path = agent_runs_dir(repo_root) / f"{task_id}-agent.jsonl"
    return last_json_object(meta_path)


def read_last_run_log(repo_root: Path, task_id: str, *, max_chars: int = 8192) -> dict[str, Any]:
    """Read live status, last captured agent run metadata, and streaming log tail."""
    status = read_run_status(repo_root, task_id)
    log_path = _validated_log_path(repo_root, task_id, status.get("log_file"))
    last_record = last_run_record(repo_root, task_id)
    tail = log_tail(log_path, max_chars)
    is_running = bool(status["running"])
    run_id = (
        status["run_id"]
        if is_running
        else (last_record.get("run_id") if isinstance(last_record, dict) else None)
    )
    return {
        "id": task_id,
        "has_run": is_running or last_record is not None or bool(tail),
        "running": is_running,
        "run_id": run_id,
        "elapsed": status["elapsed"],
        "last_run": last_record,
        "log_tail": tail,
    }
