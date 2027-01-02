"""Command-line interface: ``atb init/new/list/show/start/prompt/check``.

This module only wires arguments to output; the parsing/scope/git logic lives
in ``config.py``, ``sheet.py``, ``scope.py``, ``gitops.py`` and ``prompts.py``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, gitops
from .gitops import _same_directory
from ._lazy import LazyModule
from .errors import AtbError, CheckError, ConfigError, SheetError
from .sheet import (
    STATUSES,
    Sheet,
    append_rework_note,
    dump,
    load_archived_statuses,
    acceptance_text,
    next_id,
    normalize_body,
    parse,
    render_new_sheet,
    slugify,
    to_dict,
    task_id_sort_key,
    validate_task_id,
)


# Keep the CLI-local constructor for existing callers and aliases.
class _LazyModule(LazyModule):
    __slots__ = ()

    def __init__(self, name: str, *, global_name: str | None = None) -> None:
        super().__init__(name, globals(), global_name=global_name)


adapters = _LazyModule("adapters")
adopt = _LazyModule("adopt")
archive = _LazyModule("archive")
budgets = _LazyModule("budgets")
checks = _LazyModule("checks")
clipboard = _LazyModule("clipboard")
ci = _LazyModule("ci")
ci_format = LazyModule("ci_format", globals())
completion = _LazyModule("completion")
demo = _LazyModule("demo")
diffview = _LazyModule("diffview")
doctor = _LazyModule("doctor")
export = _LazyModule("export")
gc = _LazyModule("gc")
history = _LazyModule("history")
hooks = _LazyModule("hooks")
issues = _LazyModule("issues")
lint = _LazyModule("lint")
mcp_install = LazyModule("mcp_install", globals())
mcp_server = _LazyModule("mcp_server")
next_cmd = _LazyModule("next_cmd")
notes = _LazyModule("notes")
peer_review = _LazyModule("peer_review")
pr = _LazyModule("pr")
prompts = _LazyModule("prompts")
render = _LazyModule("render")
report = _LazyModule("report")
review_verdict = _LazyModule("review_verdict")
runner = _LazyModule("runner")
scope = _LazyModule("scope")
serve = _LazyModule("serve")
stale = _LazyModule("stale")
standup = _LazyModule("standup")
stats = _LazyModule("stats")
storage = _LazyModule("storage")
top_tui = _LazyModule("top_tui")
usage = _LazyModule("usage")
watch = _LazyModule("watch")
workspace = _LazyModule("workspace")
_fingerprint = LazyModule("_fingerprint", globals())
_sessions = _LazyModule("sessions", global_name="_sessions")


def _collect_sessions(*args, **kwargs):
    return _sessions.collect_sessions(*args, **kwargs)


def _evidence_roots(*args, **kwargs):
    return _sessions.evidence_roots(*args, **kwargs)


def _map_session_to_task(*args, **kwargs):
    return _sessions.map_session_to_task(*args, **kwargs)


def _session_task_maps(cfg: config.Config, sheets: list[Sheet]):
    return _sessions.session_task_maps(cfg, sheets)


def _task_session_activity(*args, **kwargs):
    return _sessions.task_session_activity(*args, **kwargs)


def get_version() -> str:
    """Return the package version, preferring installed metadata.

    Falls back to the in-package ``__version__`` when the distribution is not
    installed (e.g. running straight from ``src`` via ``PYTHONPATH``).
    """
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("agent-taskboard")
    except PackageNotFoundError:
        from . import __version__

        return __version__


# --------------------------------------------------------------------------- #
# Rendering helpers
# --------------------------------------------------------------------------- #

def _display_width(text: str) -> int:
    """Display width of ``text`` counting East-Asian wide chars as 2 columns."""
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _render_table(rows: list[tuple[str, str, str, str]]) -> str:
    """Render ``(id, status, agent, title)`` rows as an aligned text table."""
    headers = ("ID", "STATUS", "AGENT", "TITLE")
    columns = list(zip(headers, *rows)) if rows else list(zip(headers))
    widths = [max(_display_width(cell) for cell in col) for col in columns]

    def fmt(cells: tuple[str, ...]) -> str:
        return "  ".join(_pad(cells[i], widths[i]) for i in range(len(cells)))

    lines = [fmt(headers)]
    lines.extend(fmt(tuple(row)) for row in rows)
    return "\n".join(lines)


def _format_field(key: str, value: object) -> str:
    if isinstance(value, list):
        if not value:
            return f"{key}: []"
        lines = [f"{key}:"]
        lines.extend(f"  - {item}" for item in value)
        return "\n".join(lines)
    return f"{key}: {value}"


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #

def _tasks_dir(repo_root: Path) -> Path:
    return repo_root / ".taskboard" / "tasks"


def _require_initialized(repo_root: Path) -> None:
    """Raise a friendly error when ``.taskboard/`` has not been initialised."""
    if config.read_board_config(repo_root) is None:
        raise ConfigError("no .taskboard/ found here; run 'atb init' first")


def _require_commits(repo_root: Path) -> None:
    """Raise a friendly error when the repository has no commits yet."""
    if not gitops.has_commits(repo_root):
        raise ConfigError(
            "this repository has no commits yet; make an initial commit first"
        )


_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _load_task(repo_root: Path, task_id: str) -> Sheet:
    return _load_task_with_revision(repo_root, task_id)[0]


class _InvalidTaskSheet(SheetError):
    """Location from the exact source that failed explicit-ID parsing."""

    def __init__(self, task_id: str, message: str, line: int | None):
        super().__init__(f"{task_id}.md: {message}")
        self.task_id = task_id
        self.line = line


def _load_task_with_revision(
    repo_root: Path, task_id: str, *, sources: dict[int, tuple[str, str]] | None = None,
) -> tuple[Sheet, str]:
    """Parse and fingerprint the same snapshot, including any BOM and CRLF."""
    import hashlib

    if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise AtbError("invalid task id")
    board_dir = repo_root / ".taskboard"
    tasks_dir = _tasks_dir(repo_root)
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
    text = ""
    try:
        raw = storage._read_regular_bytes(path)
        text = raw.decode("utf-8")
        sheet = parse(text)
    except SheetError as exc:
        line = lint.invalid_line(text, exc) if sources is not None else None
        raise _InvalidTaskSheet(task_id, str(exc), line) from exc
    except FileNotFoundError as exc:
        raise AtbError(f"task {task_id!r} not found") from exc
    except (UnicodeDecodeError, OSError) as exc:
        raise SheetError(f"{path.name}: cannot read task sheet") from exc
    if sheet.id != task_id:
        line = lint.header_line(text, "id") if sources is not None else None
        raise _InvalidTaskSheet(task_id, f"task id mismatch: expected {task_id!r}, found {sheet.id!r}", line)
    if sources is not None:
        sources[id(sheet)] = (path.name, text)
    return sheet, hashlib.sha256(raw).hexdigest()


def _check_task_revision(repo_root: Path, task_id: str, expected_revision: str) -> None:
    path = _tasks_dir(repo_root) / f"{task_id}.md"
    if storage.sheet_revision(path) != expected_revision:
        raise storage.RevisionConflictError(f"revision conflict for task {task_id}. Reload and retry.")


def _load_tasks(
    repo_root: Path, status: str | None = None, *, match_id: bool = False,
    invalid: list[str] | None = None,
    invalid_files: list[tuple[str, str, int | None]] | None = None,
    sheet_files: dict[int, str] | None = None,
    sources: dict[int, tuple[str, str]] | None = None,
) -> list[Sheet]:
    board_dir = repo_root / ".taskboard"
    tasks_dir = _tasks_dir(repo_root)
    sheets: list[Sheet] = []
    try:
        resolved_root = tasks_dir.resolve()
        if (storage._is_linked(board_dir) or storage._is_linked(tasks_dir)
                or not resolved_root.is_relative_to(repo_root.resolve())):
            raise OSError("unsafe tasks directory")
        paths = sorted((p for p in tasks_dir.iterdir() if _fingerprint.is_markdown_filename(p.name)),
                       key=lambda p: (task_id_sort_key(p.stem), p.name))
    except (OSError, RuntimeError) as exc:
        if invalid is not None or invalid_files is not None:
            if isinstance(exc, RuntimeError):
                raise CheckError("Cannot resolve the board tasks directory") from exc
            raise AtbError("Cannot enumerate task sheets. Check the board tasks directory") from exc
        return sheets
    for path in paths:
        text = ""
        try:
            if (storage._is_linked(path) or not path.is_file()
                    or not path.resolve().is_relative_to(resolved_root)):
                raise SheetError("expected a regular task sheet")
            if isinstance(path, os.PathLike):
                text = storage._read_regular_bytes(path).decode("utf-8")
            else:
                text = path.read_text(encoding="utf-8")
            sheet = parse(text)
            if sheet.id != path.stem:
                raise SheetError("task id does not match its filename")
        except (AtbError, ValueError, RuntimeError, OSError) as exc:
            if invalid is not None:
                invalid.append(path.stem)
            if invalid_files is not None:
                line = lint.invalid_line(text, exc) if sources is not None and text else None
                invalid_files.append((path.stem, path.name, line))
            continue
        if match_id and not _TASK_ID_RE.fullmatch(sheet.id):
            continue
        if status is not None and sheet.status != status:
            continue
        if sources is not None:
            sources[id(sheet)] = (path.name, text)
        if sheet_files is not None:
            sheet_files[id(sheet)] = path.name
        sheets.append(sheet)
    return sheets


def _render_branch(pattern: str, agent: str, slug: str) -> str:
    return pattern.replace("{agent}", slugify(agent, "agent")).replace("{slug}", slug)


def _dedup(paths: list[str]) -> list[str]:
    return list(dict.fromkeys(paths))


# --------------------------------------------------------------------------- #
# init / new / list / show
# --------------------------------------------------------------------------- #

_GITIGNORE_ENTRIES = (".taskboard/runs/", ".taskboard/notes/", ".taskboard/agent-runs/")


def _ensure_gitignore(repo_root: Path) -> Path:
    """Make sure local-only .taskboard state stays out of git."""
    path = repo_root / ".gitignore"
    try:
        with mcp_install._parent(path, create=False) as directory:
            original, expected = (
                mcp_install._read(directory, path.name) if directory else (None, None)
            )
    except (AtbError, OSError, ValueError) as exc:
        raise AtbError(f"expected a regular file of at most 256 KiB at {path}: {exc}") from exc
    if original is not None and len(original) > 256 * 1024:
        raise AtbError(f"expected a regular file of at most 256 KiB at {path}: file exceeds 256 KiB")
    try:
        text = (original or b"").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AtbError(f"invalid UTF-8 in {path}") from exc
    lines = {line.strip() for line in text.splitlines()}
    if ".taskboard/" in lines or ".taskboard/*" in lines:
        return path
    missing = [entry for entry in _GITIGNORE_ENTRIES if entry not in lines]
    if not missing:
        return path
    newline = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith("\n"):
        text += newline
    text += "".join(entry + newline for entry in missing)
    encoded = text.encode("utf-8")
    if len(encoded) > 256 * 1024:
        raise AtbError("updated .gitignore would exceed 256 KiB")
    try:
        mcp_install._write(
            path,
            original,
            expected,
            encoded,
            create_backup=False,
            new_mode=0o644,
            preserve_mode_mask=0o777,
        )
    except (OSError, ValueError) as exc:
        raise AtbError(f"cannot update {path}: {exc}") from exc
    return path


def _set_init_lang(path: Path, raw: bytes, lang: str) -> None:
    """Update the root language only, keeping comments, nested tables and file mode."""
    import tomllib

    source = raw.decode("utf-8")
    newline = "\r\n" if "\r\n" in source else "\n"
    expected = tomllib.loads(source)
    value = json.dumps(lang)
    if "lang" not in expected:
        updated = f"lang = {value}{newline}" + source
    else:
        chunks = []
        root = True
        for line, key, comments in mcp_install._statements(source):
            if key.startswith("["):
                root = False
            if root and key and not key.startswith("#") and mcp_install._header_path(f"[{key}]") == ("lang",):
                prefix, _, rest = line.partition("=")
                spaces = rest[:len(rest) - len(rest.lstrip(" \t"))]
                suffix = comments or line[len(line.rstrip(" \t\r\n")):]
                line = f"{prefix}={spaces}{value}{suffix}"
            chunks.append(line)
        updated = "".join(chunks)
    content = updated.encode("utf-8")
    expected["lang"] = lang
    if len(content) > 256 * 1024 or not mcp_install._toml_equal(tomllib.loads(updated), expected):
        raise AtbError("cannot safely update config.toml language")
    try:
        with mcp_install._parent(path, create=False) as directory:
            current, info = mcp_install._read(directory, path.name) if directory else (None, None)
        if current != raw:
            raise AtbError("config.toml changed during init, retry")
        mcp_install._write(path, raw, info, content, create_backup=False, preserve_mode_mask=0o777)
    except (OSError, ValueError) as exc:
        raise AtbError(f"cannot update {path}: {exc}") from exc


def _initial_settings(args: argparse.Namespace, repo_root: Path, detected_test: str) -> tuple[str, str]:
    lang = getattr(args, "lang", None)
    target_branch = getattr(args, "target", None) or config.detect_target_branch(repo_root)
    if not gitops.branch_exists(target_branch, repo_root) and gitops.has_commits(repo_root):
        remote = config.remote_default(repo_root)
        create = ""
        if remote and remote[1] == target_branch:
            source = f"{remote[0].removesuffix('/HEAD')}/{target_branch}"
            create = shlex.join(["git", "switch", "-c", target_branch, source])
        warning = (
            f"warning: target {target_branch!r} does not exist locally. "
            + (f"Run {create} or " if create else "")
            + "pass --target <branch> to select an existing local branch."
        )
        if config.resolve_lang(lang, default="") != "en":
            warning += (
                f"\n警告：本地不存在目标分支 {target_branch!r}。"
                + (f"可运行 {create} 创建，或" if create else "")
                + "用 --target <branch> 指定已有本地分支。"
            )
        print(warning, file=sys.stderr)
    elif not getattr(args, "target", None):
        remote = config.remote_default(repo_root)
        if remote and remote[1] != target_branch:
            ref, default = remote
            create_en = create_zh = ""
            if not gitops.branch_exists(default, repo_root):
                source = f"{ref.removesuffix('/HEAD')}/{default}"
                create_en = f"Create local {default!r} from {source!r} first. "
                create_zh = f"请先从 {source!r} 创建本地分支 {default!r}。"
            warning = (
                f"warning: detected target {target_branch!r}, {ref} points to {default!r}. "
                f"{create_en}Use --target {shlex.quote(default)} on first init or edit .taskboard/config.toml."
            )
            if config.resolve_lang(lang, default="") != "en":
                warning += (
                    f"\n警告：检测到目标分支 {target_branch!r}，{ref} 指向 {default!r}。"
                    f"{create_zh}首次初始化可用 --target {shlex.quote(default)}，或修改 .taskboard/config.toml。"
                )
            print(warning, file=sys.stderr)
    override_test = getattr(args, "test", None)
    test_cmd = override_test if override_test is not None else detected_test
    return target_branch, test_cmd


def cmd_init(args: argparse.Namespace) -> int:
    repo_root = config.find_repo_root()
    tb_dir = repo_root / ".taskboard"
    config_path = tb_dir / "config.toml"
    tasks_dir = tb_dir / "tasks"

    raw = config.read_board_config(repo_root)
    already_exists = raw is not None
    if getattr(args, "detect", False):
        if args.json or args.hooks or args.agent_rules is not None:
            raise AtbError("init --detect is a text preview. Omit --json, --hooks and --agent-rules")
        detected_test, stack = config.detect_test_command(repo_root)
        target, command = _initial_settings(args, repo_root, detected_test)
        if config.resolve_lang(args.lang) == "zh":
            print(f"目标分支={target} 技术栈={stack} 测试命令={command!r}")
            print(".taskboard/config.toml " + ("已存在" if already_exists else "不存在"))
        else:
            print(f"target={target} stack={stack} test={command!r}")
            print(".taskboard/config.toml " + ("exists" if already_exists else "does not exist"))
        return 0
    existing_cfg = config.parse_config(repo_root, raw) if raw is not None else None
    gitignore_path = _ensure_gitignore(repo_root)
    try:
        tasks_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AtbError(f"cannot initialize {tasks_dir}: {exc}") from exc

    lang = getattr(args, "lang", None)
    if existing_cfg is None or args.json:
        detected_test, detected_stack = config.detect_test_command(repo_root)
    if existing_cfg is not None:
        target_branch = existing_cfg.target
        test_cmd = existing_cfg.test
        if lang and lang != existing_cfg.lang:
            _set_init_lang(config_path, raw, lang)
            message = f"updated lang={lang} ({config_path})"
        else:
            message = f".taskboard already exists; nothing overwritten ({config_path})"
    else:
        target_branch, test_cmd = _initial_settings(args, repo_root, detected_test)
        try:
            with config_path.open("x", encoding="utf-8") as handle:
                handle.write(config.render_config_toml(target=target_branch, test=test_cmd, lang=lang))
        except OSError as exc:
            raise AtbError(f"cannot initialize {config_path}: {exc}") from exc
        message = (
            f"initialized {config_path} "
            f"(target={target_branch}, test={test_cmd!r}, stack={detected_stack})"
        )

    rules_result: dict[str, str] | None = None
    agent_rules_arg = getattr(args, "agent_rules", None)
    if agent_rules_arg is not None:
        rules_path, rules_action = config.write_agent_rules(repo_root, agent_rules_arg)
        rules_result = {"path": str(rules_path), "action": rules_action}

    hooks_result: dict[str, object] | None = None
    if getattr(args, "hooks", False):
        hooks_result = hooks.install_hooks(repo_root)

    version = config.git_version()
    if version is not None and version < (2, 38):
        print(
            f"warning: git {version[0]}.{version[1]} is older than 2.38; "
            "'atb conflicts' needs merge-tree --write-tree",
            file=sys.stderr,
        )

    if args.json:
        print(json.dumps({
            "initialized": not already_exists,
            "already_exists": already_exists,
            "config_path": str(config_path),
            "gitignore": str(gitignore_path),
            "target": target_branch,
            "test": test_cmd,
            "detected_stack": detected_stack,
            "agent_rules": rules_result,
            "hooks": hooks_result,
        }, ensure_ascii=False))
    else:
        print(message)
        if rules_result is not None:
            print(f"agent rules {rules_result['action']}: {rules_result['path']}")
        if hooks_result is not None:
            changed = list(hooks_result.get("installed", [])) + list(hooks_result.get("updated", []))
            if changed:
                print(f"git hooks installed: {', '.join(changed)} ({hooks_result['hooks_dir']})")
            else:
                print(f"git hooks already up to date ({hooks_result['hooks_dir']})")
    return 0


_MAX_BODY_BYTES = 4 * 1024 * 1024
_MAX_REWORK_NOTE_BYTES = 1024 * 1024


def _read_bounded_input_file(raw_path: str, *, label: str, max_bytes: int) -> str:
    """Read a user-supplied UTF-8 regular file with ``O_NONBLOCK`` and a byte cap."""
    import stat

    if not raw_path:
        raise AtbError(f"{label} path must not be empty")
    try:
        path = Path(raw_path).expanduser()
    except (OSError, ValueError, RuntimeError) as exc:
        raise AtbError(f"cannot read {label} {raw_path}: {exc}") from exc
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise AtbError(f"{label} {path} not found") from exc
    except IsADirectoryError as exc:
        raise AtbError(f"{label} {path} is not a regular file") from exc
    except PermissionError as exc:
        try:
            is_dir = path.is_dir()
        except OSError:
            is_dir = False
        if is_dir:
            raise AtbError(f"{label} {path} is not a regular file") from exc
        raise AtbError(f"cannot read {label} {path}: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise AtbError(f"cannot read {label} {path}: {exc}") from exc
    handle = None
    try:
        try:
            info = os.fstat(fd)
        except OSError as exc:
            raise AtbError(f"cannot read {label} {path}: {exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise AtbError(f"{label} {path} is not a regular file")
        if info.st_size > max_bytes:
            raise AtbError(f"{label} {path} is too large (limit {max_bytes} bytes)")
        handle = os.fdopen(fd, "rb")
    finally:
        if handle is None:
            os.close(fd)
    try:
        with handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise AtbError(f"cannot read {label} {path}: {exc}") from exc
    if len(raw) > max_bytes:
        raise AtbError(f"{label} {path} is too large (limit {max_bytes} bytes)")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AtbError(f"{label} {path} is not valid UTF-8: {exc}") from exc


def _read_body_argument(value: str) -> str:
    """Read a ``--body`` value: ``-`` is stdin, ``@FILE`` is UTF-8, else literal."""
    if value == "-":
        buffer = getattr(sys.stdin, "buffer", None)
        if buffer is not None:
            raw = buffer.read(_MAX_BODY_BYTES + 1)
            if len(raw) > _MAX_BODY_BYTES:
                raise AtbError(f"body stdin is too large (limit {_MAX_BODY_BYTES} bytes)")
            return raw.decode("utf-8", errors="replace")
        text = sys.stdin.read(_MAX_BODY_BYTES + 1)
        if len(text) > _MAX_BODY_BYTES or len(text.encode("utf-8", errors="replace")) > _MAX_BODY_BYTES:
            raise AtbError(f"body stdin is too large (limit {_MAX_BODY_BYTES} bytes)")
        return text
    if value.startswith("@"):
        return _read_bounded_input_file(
            value[1:], label="body file", max_bytes=_MAX_BODY_BYTES
        )
    return value


def _copy_directory(copy_to: str | None) -> Path | None:
    """Validate ``--copy-to`` and return it; never creates the directory."""
    if not copy_to:
        return None
    directory = Path(copy_to)
    if not directory.exists():
        raise AtbError(f"--copy-to directory {directory} does not exist")
    if not directory.is_dir():
        raise AtbError(f"--copy-to path {directory} is not a directory")
    return directory


def _dump_checked(sheet: Sheet) -> str:
    """Serialize ``sheet`` and refuse to return text that would not parse."""
    try:
        text = dump(sheet)
        parse(text)
    except SheetError as exc:
        raise AtbError(f"refusing to write an invalid task sheet: {exc}") from exc
    return text


def _copy_sheet(path: Path, copy_dir: Path | None, task_id: str) -> Path | None:
    """Copy a freshly written sheet to ``DIR/ATB_TASK_<ID>.md``."""
    if copy_dir is None:
        return None
    destination = copy_dir / f"ATB_TASK_{task_id}.md"
    try:
        safe_dest = storage.prepare_safe_output_path(destination)
        content = storage._read_regular_bytes(path).decode("utf-8")
        storage.atomic_write_text(safe_dest, content)
    except (OSError, ValueError, RuntimeError, UnicodeDecodeError) as exc:
        raise AtbError(
            f"wrote {path} but could not copy it to {destination}: {exc}"
        ) from exc
    return destination


def _preamble_before_first_heading(body: str) -> str:
    """Return the sheet body before its first level-2 ``## `` heading."""
    lines: list[str] = []
    for line in body.splitlines(keepends=True):
        if re.match(r"^##\s+", line):
            break
        lines.append(line)
    return "".join(lines)


def _unique_globs(existing: list[str], added: list[str], flag: str) -> list[str]:
    result = list(existing)
    for glob in added:
        if not glob:
            raise AtbError(f"{flag} values must not be empty")
        if glob not in result:
            result.append(glob)
    return result


def _like_body(template: Sheet, task_id: str, rest: str) -> str:
    """Build a new body from the template's preamble plus the requested body.

    Only the text before the template's first ``## `` heading is copied; the
    template id there is replaced with the new id using a whole-word match so
    ``T046`` never replaces part of ``T0460``.
    """
    preamble = _preamble_before_first_heading(template.body)
    preamble = re.sub(
        rf"\b{re.escape(template.id)}\b", task_id, preamble
    )
    preamble = preamble.rstrip()
    rest = rest.lstrip("\n")
    if preamble and rest:
        return normalize_body(preamble + "\n\n" + rest)
    return normalize_body(preamble or rest)


def cmd_new(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    tasks_dir = _tasks_dir(repo_root)

    if getattr(args, "list_templates", False):
        templates_map, tpl_errors = config.configured_templates(cfg)
        if args.json:
            print(
                json.dumps(
                    {
                        "templates": [
                            templates_map[name].to_dict()
                            for name in sorted(templates_map)
                        ],
                        "errors": tpl_errors,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if not templates_map:
            print("No [templates.<name>] entries configured in .taskboard/config.toml.")
        else:
            for name in sorted(templates_map):
                tpl = templates_map[name]
                parts = [f"agent={tpl.agent or '-'}"]
                if tpl.allow:
                    parts.append("allow=" + ",".join(tpl.allow))
                if tpl.deny:
                    parts.append("deny=" + ",".join(tpl.deny))
                print(f"{name}: " + "  ".join(parts))
        for err in tpl_errors:
            print(f"warning: {err}", file=sys.stderr)
        return 0

    issue_data: dict[str, object] | None = None
    from_issue = getattr(args, "from_issue", None)
    if from_issue:
        issue_data = issues.fetch_issue(
            from_issue,
            repo=getattr(args, "issue_repo", None),
            cwd=repo_root,
        )

    title = args.title
    if not title and issue_data is not None:
        title = f"#{issue_data['number']} {issue_data['title']}"
    if not title:
        raise AtbError(
            "atb new requires a task title (or pass --from-issue / --list-templates)"
        )

    if args.like and getattr(args, "template", None):
        raise AtbError("--like and --template cannot be used together")

    named_tpl: config.TaskTemplate | None = None
    tpl_name = getattr(args, "template", None)
    if tpl_name:
        templates_map, _tpl_errors = config.configured_templates(cfg)
        named_tpl = templates_map.get(tpl_name)
        if named_tpl is None:
            available = ", ".join(sorted(templates_map)) or "(none)"
            raise AtbError(
                f"unknown template {tpl_name!r} (configured: {available})"
            )

    template = _load_task(repo_root, args.like) if args.like else None
    agent = (
        args.agent
        or (template.agent if template else "")
        or (named_tpl.agent if named_tpl else "")
    )
    if not agent:
        raise AtbError(
            "atb new requires --agent unless --like or --template supplies one"
        )

    if args.allow:
        allow = list(args.allow)
    elif template is not None:
        allow = list(template.allow)
    elif named_tpl is not None:
        allow = list(named_tpl.allow)
    else:
        allow = []

    if args.deny:
        deny = list(args.deny)
    elif template is not None:
        deny = list(template.deny)
    elif named_tpl is not None:
        deny = list(named_tpl.deny)
    else:
        deny = []
    allow = _unique_globs(allow, args.add_allow, "--add-allow")
    deny = _unique_globs(deny, args.add_deny, "--add-deny")

    copy_dir = None if args.dry_run else _copy_directory(args.copy_to)

    archived_statuses = load_archived_statuses(repo_root) if args.depends else {}
    for dep in args.depends:
        if not _TASK_ID_RE.fullmatch(dep):
            raise AtbError(f"invalid dependency task id {dep!r}")
        dep_path = tasks_dir / f"{dep}.md"
        if os.path.lexists(dep_path):
            if dep_path.is_symlink() or not dep_path.is_file():
                raise AtbError(f"dependency {dep!r} does not exist under {tasks_dir}")
        elif dep not in archived_statuses:
            raise AtbError(f"dependency {dep!r} does not exist under {tasks_dir}")

    # Read stdin/files once, before taking the board lock. Only the copied
    # preamble needs the allocated ID and must be rebuilt on a retry.
    if args.body is not None:
        body = _read_body_argument(args.body)
    elif template is not None:
        body = render_new_sheet(lang=lang)
    elif issue_data is not None:
        body = issues.render_issue_body(
            issue_data, lang=config.resolve_lang(args.lang, cfg, default="en")
        )
    elif named_tpl is not None and named_tpl.body.strip():
        body = named_tpl.body
    else:
        body = render_new_sheet(lang=lang)

    sheet_test = (
        template.test
        if template is not None
        else (named_tpl.test if named_tpl is not None else "")
    )
    extra_meta: dict[str, object] = {}
    if issue_data is not None:
        if issue_data.get("ref"):
            extra_meta["issue"] = str(issue_data["ref"])
        if issue_data.get("url"):
            extra_meta["issue_url"] = str(issue_data["url"])

    def factory(task_id: str) -> Sheet:
        sheet = Sheet(
            id=task_id,
            title=title,
            agent=agent,
            status="todo",
            allow=allow,
            deny=deny,
            test=sheet_test,
            depends=list(args.depends),
            created=datetime.now(timezone.utc).replace(microsecond=0),
            extra=extra_meta,
            body=_like_body(template, task_id, body) if template else normalize_body(body),
        )
        _dump_checked(sheet)
        return sheet

    if args.dry_run:
        task_id = next_id(tasks_dir, cfg.id_prefix)
        path = tasks_dir / f"{task_id}.md"
        text = dump(factory(task_id))
        if args.json:
            payload = {
                "id": task_id,
                "path": str(path),
                "title": title,
                "dry_run": True,
                "sheet": text,
            }
            if template is not None:
                payload["like"] = template.id
            if named_tpl is not None:
                payload["template"] = named_tpl.name
            if issue_data is not None:
                payload["issue"] = str(issue_data["ref"])
                if issue_data.get("url"):
                    payload["issue_url"] = str(issue_data["url"])
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(text, end="" if text.endswith("\n") else "\n")
        return 0

    sheet, path = storage.create_task_sheet(repo_root, factory, prefix=cfg.id_prefix)
    task_id = sheet.id
    copy_path = _copy_sheet(path, copy_dir, task_id)

    if args.json:
        payload = {
            "id": task_id,
            "path": str(path),
            "title": title,
        }
        if template is not None:
            payload["like"] = template.id
        if named_tpl is not None:
            payload["template"] = named_tpl.name
        if issue_data is not None:
            payload["issue"] = str(issue_data["ref"])
            if issue_data.get("url"):
                payload["issue_url"] = str(issue_data["url"])
        if copy_path is not None:
            payload["copy_path"] = str(copy_path)
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(str(path))
        if copy_path is not None:
            print(f"copied to {copy_path}")

    if not getattr(args, "no_lint", False):
        findings = lint.lint_sheet(
            sheet,
            repo_root,
            known_ids={s.id for s in _load_tasks(repo_root)} | set(load_archived_statuses(repo_root)),
            id_prefix=cfg.id_prefix, lang=lang,
        )
        if findings:
            print(lint.render_findings(findings), file=sys.stderr)
    return 0


@gitops.per_worktree()
def cmd_adopt(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg, default="en")
    payload = adopt.adopt_worktree(
        repo_root, cfg, Path(args.worktree),
        agent=args.agent, title=args.title, allow=args.allow, deny=args.deny,
        depends=args.depends, dry_run=args.dry_run, lang=lang,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(adopt.render_adopt(payload, lang=lang))
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    sheet, expected_revision = _load_task_with_revision(repo_root, args.id)

    if sheet.status in ("done", "dropped"):
        raise AtbError(
            f"task {args.id} has status {sheet.status!r}; "
            "done/dropped tasks cannot be edited"
        )

    copy_dir = _copy_directory(args.copy_to)

    changed = False
    if args.body is not None:
        sheet.body = normalize_body(_read_body_argument(args.body))
        changed = True
    if args.title is not None:
        sheet.title = args.title
        changed = True
    if args.agent is not None:
        sheet.agent = args.agent
        changed = True

    if args.remove_allow:
        removed = set(args.remove_allow)
        sheet.allow = [glob for glob in sheet.allow if glob not in removed]
        changed = True
    if args.remove_deny:
        removed = set(args.remove_deny)
        sheet.deny = [glob for glob in sheet.deny if glob not in removed]
        changed = True
    for glob in args.add_allow:
        if not glob:
            raise AtbError("--add-allow values must not be empty")
        if glob not in sheet.allow:
            sheet.allow.append(glob)
        changed = True
    for glob in args.add_deny:
        if not glob:
            raise AtbError("--add-deny values must not be empty")
        if glob not in sheet.deny:
            sheet.deny.append(glob)
        changed = True

    path = _tasks_dir(repo_root) / f"{sheet.id}.md"
    if changed:
        sheet.body = normalize_body(sheet.body)
        _dump_checked(sheet)
        storage.update_task_sheet(path, sheet, expected_revision=expected_revision)
    copy_path = _copy_sheet(path, copy_dir, sheet.id)

    print(str(path))
    if copy_path is not None:
        print(f"copied to {copy_path}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    sheets = _load_tasks(repo_root, status=args.status)

    if args.json:
        payload = [
            {"id": s.id, "status": s.status, "agent": s.agent, "title": s.title}
            for s in sheets
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not sheets:
        print("(no tasks)")
    else:
        print(_render_table([(s.id, s.status, s.agent, s.title) for s in sheets]))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    sheet = _load_task(repo_root, args.id)

    if args.json:
        print(json.dumps(to_dict(sheet), ensure_ascii=False, indent=2))
    else:
        data = to_dict(sheet)
        body = data.pop("body", "")
        for key, value in data.items():
            print(_format_field(key, value))
        if body.strip():
            print()
            print(body.strip("\n"))
    return 0


# --------------------------------------------------------------------------- #
# start
# --------------------------------------------------------------------------- #

def _preflight_lint(
    repo_root: Path, cfg: config.Config, sheets: list[Sheet], args
) -> tuple[dict | None, bool]:
    """Run lint before start/dispatch; return (payload, blocked_by_strict)."""
    if getattr(args, "no_lint", False):
        return None, False
    known = {sheet.id for sheet in _load_tasks(repo_root)} | set(load_archived_statuses(repo_root))
    result, _code = lint.run_lint(
        repo_root, sheets, all_known_ids=known, id_prefix=cfg.id_prefix,
        lang=config.resolve_lang(getattr(args, "lang", None), cfg),
    )
    findings = result.get("findings", [])
    if findings:
        print(lint.render_findings(findings), file=sys.stderr)
    blocked = bool(getattr(args, "strict", False) and findings)
    return result, blocked


def _start_task(
    repo_root: Path, cfg: config.Config, sheet: Sheet, *,
    base_ref: str | None = None, force: bool = False,
    expected_revision: str | None = None,
) -> Path:
    tasks_dir = _tasks_dir(repo_root)
    # dependency check: all depends must be done (--force skips with a warning)
    archived_statuses = load_archived_statuses(repo_root) if sheet.depends else {}
    unmet: list[str] = []
    for dep in sheet.depends:
        if not _TASK_ID_RE.fullmatch(dep):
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
    if unmet:
        message = f"task {sheet.id} depends on unfinished task(s): {', '.join(unmet)}"
        if not force:
            raise CheckError(message)
        print(f"warning: {message} (continuing because of --force)", file=sys.stderr)

    # baseline: --base > existing base > config.target HEAD
    if base_ref:
        base = gitops.rev_parse(base_ref, cwd=repo_root)
    elif sheet.base:
        base = sheet.base
    else:
        base = gitops.rev_parse(cfg.target, cwd=repo_root)

    # branch: reuse the sheet's, otherwise generate from branch_pattern
    if sheet.branch:
        branch = sheet.branch
    else:
        slug = slugify(sheet.title, sheet.id)
        branch = _render_branch(cfg.branch_pattern, sheet.agent, slug)

    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)

    created_worktree = False
    if sheet.status == "todo":
        if gitops.branch_exists(branch, cwd=repo_root):
            raise AtbError(f"branch {branch!r} already exists")
        if worktree.exists():
            raise AtbError(f"worktree path {worktree} already exists")
        if expected_revision is not None:
            _check_task_revision(repo_root, sheet.id, expected_revision)
        gitops.worktree_add(worktree, branch, base, cwd=repo_root)
        created_worktree = True
    else:  # rework: reuse the existing worktree and branch
        if not worktree.exists():
            raise AtbError(f"worktree path {worktree} does not exist (cannot rework)")

    # write base/branch/status back, keep the body untouched; never auto-commit
    sheet.base = base
    sheet.branch = branch
    sheet.status = "doing"
    sheet_path = tasks_dir / f"{sheet.id}.md"
    try:
        storage.update_task_sheet(sheet_path, sheet, expected_revision=expected_revision)
    except BaseException:
        if created_worktree:
            try:
                gitops.worktree_remove(worktree, cwd=repo_root)
            except gitops.GitError:
                pass
            try:
                gitops.branch_delete(branch, cwd=repo_root)
            except gitops.GitError:
                pass
        raise

    return worktree


def cmd_start(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    _require_commits(repo_root)
    cfg = config.load_config(repo_root)
    sheet, expected_revision = _load_task_with_revision(repo_root, args.id)

    if sheet.status not in ("todo", "rework"):
        raise AtbError(
            f"task {args.id} has status {sheet.status!r}; only 'todo' or 'rework' can start"
        )

    lint_result, lint_blocked = _preflight_lint(repo_root, cfg, [sheet], args)
    if lint_blocked:
        return 1

    worktree = _start_task(
        repo_root, cfg, sheet, base_ref=args.base, force=args.force,
        expected_revision=expected_revision,
    )
    sheet_path = _tasks_dir(repo_root) / f"{sheet.id}.md"
    if args.json:
        print(json.dumps({
            "id": sheet.id,
            "status": sheet.status,
            "base": sheet.base,
            "branch": sheet.branch,
            "worktree": str(worktree),
            "lint": lint_result,
        }, ensure_ascii=False))
    else:
        print(f"started {sheet.id}: branch={sheet.branch}")
        print(f"worktree: {worktree}")
        print(f"base: {sheet.base}")
        print(f"status -> doing")
        print(f"task sheet updated ({sheet_path}); commit it yourself (not auto-committed)")
    return 0


# --------------------------------------------------------------------------- #
# prompt
# --------------------------------------------------------------------------- #

def _copy_or_print(
    text: str,
    *,
    confirm_msg: str,
    lang: str,
    on_copied=None,
) -> None:
    """Copy ``text`` to clipboard, or fall back to printing with a hint."""
    result = clipboard.copy_text(text)
    if result.ok:
        if on_copied is not None:
            on_copied()
        print(confirm_msg)
    else:
        print(text)
        hint = (
            "No clipboard tool found; printed instead."
            if lang == "en"
            else "没有找到剪贴板工具，已打印"
        )
        print(hint, file=sys.stderr)


def cmd_prompt(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    sheet = _load_task(repo_root, args.id)
    if not sheet.branch:
        raise AtbError(f"task {args.id} has no branch; run 'atb start {args.id}' first")

    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    test_cmd = checks.effective_test_command(sheet, cfg)
    sync_hint = ""
    try:
        _ahead, behind = gitops.rev_list_count(
            cfg.target, f"refs/heads/{sheet.branch}", cwd=repo_root
        )
    except gitops.GitError:
        behind = 0
    if behind > 0:
        if lang == "en":
            sync_hint = (
                f"Your branch is {behind} commit(s) behind {cfg.target}: run "
                f"`atb sync {sheet.id}` before starting."
            )
        else:
            sync_hint = (
                f"分支落后目标分支 {behind} 个提交：开工前先运行 `atb sync {sheet.id}`。"
            )
    text = prompts.render_prompt(
        sheet, str(worktree), sheet.branch, test_cmd, lang=lang,
        sync_hint=sync_hint,
    )

    if args.json:
        output = json.dumps({
            "text": text,
            "worktree": str(worktree),
            "branch": sheet.branch,
        }, ensure_ascii=False)
    else:
        output = text

    if getattr(args, "copy", False):
        confirm = (
            f"Copied prompt for {sheet.id} ({len(output):,} chars)"
            if lang == "en"
            else f"已复制 {sheet.id} 的提示词（{len(output):,} 字）"
        )

        def _record_copy_note() -> None:
            when = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
            note_text = (
                f"Prompt copied ({when})"
                if lang == "en"
                else f"提示词已复制（{when}）"
            )
            try:
                notes.append_note(repo_root, sheet.id, note_text, by="atb")
            except (AtbError, OSError):
                pass

        _copy_or_print(
            output,
            confirm_msg=confirm,
            lang=lang,
            on_copied=_record_copy_note,
        )
    else:
        print(output)
    return 0


# --------------------------------------------------------------------------- #
# sync
# --------------------------------------------------------------------------- #

@gitops.per_worktree()
def _sync_task(
    repo_root: Path, cfg: config.Config, sheet: Sheet, *, mode: str, dry_run: bool, lang: str = "zh",
    counts: tuple[int, int] | None = None,
) -> dict:
    if not sheet.branch:
        raise AtbError(f"task {sheet.id} has no branch; run 'atb start {sheet.id}' first")
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not worktree.is_dir():
        raise AtbError(
            f"worktree {worktree} does not exist; run 'atb start {sheet.id}' first"
        )

    if not dry_run:
        registry = checks.RegisteredWorktrees(repo_root)
        if (
            not registry.contains(worktree.resolve())
            or registry.unversioned
            or _same_directory(repo_root, worktree)
        ):
            raise AtbError(
                f"worktree {worktree} is not a registered Git worktree of this repository"
            )
        gitops.require_sync_branch(worktree, sheet.branch)

    if counts is not None:
        ahead, behind = counts
    else:
        try:
            ahead, behind = gitops.rev_list_count(
                cfg.target, f"refs/heads/{sheet.branch}", cwd=repo_root
            )
        except gitops.GitError as exc:
            raise AtbError(
                f"cannot compare {sheet.branch!r} with {cfg.target!r}: {exc}"
            ) from exc
    payload = {
        "id": sheet.id, "branch": sheet.branch, "target": cfg.target, "mode": mode,
        "dry_run": dry_run, "ahead": ahead, "behind": behind, "up_to_date": behind == 0,
        "synced": False, "clean": True, "conflicts": [],
    }
    if behind == 0:
        return payload
    if dry_run:
        try:
            conflicts = gitops.merge_tree_conflicts(f"refs/heads/{sheet.branch}", cfg.target, cwd=repo_root)
        except (gitops.GitError, OSError) as exc:
            raise AtbError(f"cannot predict the sync: {exc}") from exc
        return {**payload, "clean": not conflicts, "conflicts": conflicts}

    uncommitted = gitops.uncommitted_files(worktree)
    if uncommitted:
        if lang == "en":
            raise AtbError(
                f"uncommitted changes in worktree ({', '.join(uncommitted)}). "
                "Commit or git stash before running atb sync."
            )
        raise AtbError(
            f"worktree 有未提交改动（{', '.join(uncommitted)}）；"
            "先提交或 git stash，再运行 atb sync"
        )

    before = gitops.rev_parse("HEAD", cwd=worktree)
    if mode == "rebase":
        proc = gitops.rebase(cfg.target, cwd=worktree)
    else:
        proc = gitops.merge_branch(cfg.target, cwd=worktree)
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
        return {
            **payload, "clean": False, "conflicts": conflicts, "restored": restored,
            "error": f"{mode} of {cfg.target!r} into {sheet.branch!r} conflicted; aborted",
            "detail": proc.stderr.strip(),
        }

    after = gitops.rev_parse("HEAD", cwd=worktree)
    return {**payload, "synced": True, "before": before[:12], "after": after[:12]}


@gitops.per_worktree()
def cmd_sync(args: argparse.Namespace) -> int:
    """Bring the task branch up to date with the target (in its worktree)."""
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    en = lang == "en"
    mode = "merge" if args.merge else "rebase"

    if getattr(args, "all", False):
        if args.id:
            raise AtbError("atb sync: cannot pass both a task ID and --all")
        active = [
            s for s in _load_tasks(repo_root)
            if s.status in checks.ACTIVE_STATUSES and s.branch
        ]
        results: list[dict] = []
        any_failed = False
        if args.dry_run:
            for item in checks.batch_sync_preview(
                repo_root, cfg, active, require_worktree=True
            ):
                if item["error"]:
                    any_failed = True
                    results.append({"id": item["id"], "ok": False, "error": item["error"]})
                else:
                    ok = bool(item["clean"])
                    if not ok:
                        any_failed = True
                    results.append({
                        "ok": ok,
                        "id": item["id"],
                        "branch": item["branch"],
                        "target": cfg.target,
                        "mode": mode,
                        "dry_run": True,
                        "ahead": item["ahead"],
                        "behind": item["behind"],
                        "up_to_date": item["behind"] == 0,
                        "synced": False,
                        "clean": ok,
                        "conflicts": list(item["conflicts"]),
                    })
        else:
            branches: dict[str, dict] = {}
            if active:
                try:
                    branches = _branch_snapshot(
                        cfg, repo_root, ahead_behind=True, count_local_target=True
                    )
                except gitops.GitError:
                    branches = {}
            for sheet in active:
                entry = branches.get(sheet.branch) if sheet.branch else None
                counts = (
                    (entry["ahead"], entry["behind"])
                    if entry is not None and "ahead" in entry and "behind" in entry
                    else None
                )
                try:
                    payload = _sync_task(
                        repo_root, cfg, sheet, mode=mode, dry_run=False, lang=lang, counts=counts
                    )
                    ok = payload["clean"]
                    if not ok:
                        any_failed = True
                    results.append({"ok": ok, **payload})
                except AtbError as exc:
                    any_failed = True
                    results.append({"id": sheet.id, "ok": False, "error": str(exc)})
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {"tasks": results, "ok": not any_failed, "mode": mode, "dry_run": bool(args.dry_run)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif not results:
            print("No active branches to sync" if en else "没有需要同步的活跃任务分支")
        else:
            for item in results:
                tid = item.get("id", "?")
                if item.get("error"):
                    print(f"✗ {tid}: {item['error']}")
                elif item.get("up_to_date"):
                    print(f"✓ {tid}: up to date" if en else f"✓ {tid}: 已同步")
                elif item.get("dry_run"):
                    if item.get("clean"):
                        print(f"✓ {tid}: clean {mode} expected ({item['behind']} behind)" if en else
                              f"✓ {tid}: 预测可干净 {mode}（落后 {item.get('behind', 0)} 个提交）")
                    else:
                        print(f"✗ {tid}: " + ("conflicts expected" if en else "预测冲突")
                              + " — " + ", ".join(item.get("conflicts") or []))
                else:
                    print(f"✓ {tid}: {mode} synced {item['behind']} commits ({item['before']} → {item['after']})"
                          if en else f"✓ {tid}: 已 {mode} {item.get('behind', 0)} 个提交（{item.get('before')} → {item.get('after')}）")
        return 1 if any_failed else 0

    if not args.id:
        raise AtbError("atb sync requires a task id (or pass --all)")

    sheet = _load_task(repo_root, args.id)
    payload = _sync_task(repo_root, cfg, sheet, mode=mode, dry_run=args.dry_run, lang=lang)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload["clean"] else 1

    behind = payload["behind"]
    if payload["up_to_date"]:
        print(f"{sheet.id}: {sheet.branch} is up to date with {cfg.target}" if en else
              f"{sheet.id}: 分支 {sheet.branch} 已与 {cfg.target} 同步，无需 sync")
        return 0

    conflicts = payload["conflicts"]
    if args.dry_run:
        if conflicts:
            print(f"Dry run: {mode} with {cfg.target} would conflict in these files:" if en else
                  f"预测：{mode} 会与 {cfg.target} 冲突（未做任何改动），冲突文件：")
            for path in conflicts:
                print(f"  - {path}")
            return 1
        print(f"Dry run: clean {mode} expected ({behind} commits behind), no changes made" if en else
              f"预测：{mode} 可以干净完成（落后 {behind} 个提交），未做任何改动")
        return 0

    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not payload["clean"]:
        lines = [payload["error"] if en else f"sync 失败：{mode} {cfg.target} 进 {sheet.branch!r} 时冲突"]
        if payload["restored"]:
            lines[0] += ", original HEAD restored" if en else "，已恢复原状"
        else:
            lines.append(("warning: HEAD is now " if en else "warning: HEAD 现为 ")
                         + gitops.rev_parse("HEAD", cwd=worktree)[:12])
        if conflicts:
            lines.append("Conflicting files:" if en else "冲突文件：")
            lines.extend(f"  - {path}" for path in conflicts)
        if payload["detail"]:
            lines.append(("Git output: " if en else "git 输出：") + payload["detail"])
        raise CheckError("\n".join(lines))

    print(
        f"Synced {behind} commits from {cfg.target} into {sheet.branch!r} via {mode} "
        f"({payload['before']} → {payload['after']})" if en else
        f"已把 {cfg.target} 的 {behind} 个提交 {mode} 进 {sheet.branch!r}"
        f"（{payload['before']} → {payload['after']}）"
    )
    if mode == "rebase":
        upstream = gitops.upstream_name(sheet.branch, cwd=worktree)
        remote_ref = upstream or gitops.remote_tracking_name(
            sheet.branch, cwd=worktree
        )
        if remote_ref:
            print(
                f"Remote branch {remote_ref} exists. After rebasing, the agent must use "
                "git push --force-with-lease" if en else
                f"分支已在远端（{remote_ref}），rebase 后需要由 agent 执行 "
                "force-with-lease：git push --force-with-lease"
            )
    return 0


# --------------------------------------------------------------------------- #
# check
# --------------------------------------------------------------------------- #

def _utf8_tail_start(data: bytes | bytearray, limit: int) -> int:
    """Skip continuation bytes left by a cut through a UTF-8 character."""
    start = max(0, len(data) - limit)
    while start < len(data) and 0x80 <= data[start] <= 0xBF:
        start += 1
    return start


def _last_4kb(text: str) -> str:
    data = text[-4096:].encode("utf-8")
    return data[_utf8_tail_start(data, 4096):].decode("utf-8")


def _split_windows_command(command: str) -> list[str]:
    """Tokenize a test command string on Windows without stripping path backslashes.

    Follows Windows ``CommandLineToArgvW`` backslash rules (backslashes are
    literal unless immediately followed by ``"``) while also supporting
    single-quoted arguments (e.g. ``python -c 'pass'``) commonly written in
    cross-platform ``.taskboard/config.toml`` files.
    """
    tokens: list[str] = []
    buf: list[str] = []
    in_token = False
    quote: str | None = None
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue

        if ch == "\\":
            start = i
            while i < n and command[i] == "\\":
                i += 1
            count = i - start
            in_token = True
            if i < n and command[i] == '"':
                buf.append("\\" * (count // 2))
                if count % 2 == 1:
                    buf.append('"')
                    i += 1
            else:
                buf.append("\\" * count)
            continue

        if quote == '"':
            if ch == '"':
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue

        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf.clear()
                in_token = False
            i += 1
        elif ch in ('"', "'"):
            quote = ch
            in_token = True
            i += 1
        else:
            buf.append(ch)
            in_token = True
            i += 1

    if quote is not None:
        raise ValueError("No closing quotation")
    if in_token:
        tokens.append("".join(buf))
    return tokens


_WINDOWS_WRAPPERS = {"mvnw.cmd", "gradlew.bat"}


def _split_test_command(
    command: str, *, is_windows: bool | None = None
) -> list[str]:
    if is_windows is None:
        is_windows = os.name == "nt"
    if not is_windows:
        return shlex.split(command, posix=True)
    return _split_windows_command(command)


@gitops.per_worktree()
def _run_test(
    command: str, worktree: Path, timeout: int, env: dict | None = None, *, lang: str | None = None,
    repo_root: Path | None = None, expected_branch: str | None = None, expected_head: str | None = None,
) -> dict:
    # Capture the checkout before spawning. A test may itself commit or clean
    # files; it must never certify the resulting HEAD retroactively.
    head = None
    dirty = False
    if expected_head is not None:
        if repo_root is None or not checks.RegisteredWorktrees(repo_root).contains(worktree.resolve()):
            raise CheckError("Worktree registration changed before test execution")
        head = gitops.rev_parse("HEAD", cwd=worktree)
        entries, branch, oid = gitops.uncommitted_entries_and_branch(worktree, strict_paths=True)
        if branch != expected_branch:
            raise CheckError("Worktree branch changed before test execution")
        if head != expected_head or oid != expected_head:
            raise CheckError("Worktree HEAD changed before test execution")
        dirty = bool(entries)
    elif (worktree / ".git").exists():
        head = gitops.rev_parse("HEAD", cwd=worktree)
        dirty = bool(gitops.uncommitted_files(worktree))
    result = _execute_test(command, worktree, timeout, gitops.worktree_env(env), lang=lang)
    result.update(head_sha=head, dirty=dirty)
    return result


def _stop_test_group(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        # Terminate the tree while the parent PID still identifies its children.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if proc.poll() is None:
            proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        # Keep the leader unreaped until the final group signal. A worker can
        # ignore TERM or close its output before exiting.
        time.sleep(0.2)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS can return EPERM for a group whose only member has already
        # exited after SIGTERM. Propagate genuine failures to stop a live test.
        if proc.poll() is None:
            raise


def _decode_test_output(raw: bytes | bytearray | str) -> str:
    if isinstance(raw, str):
        text = raw
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            import locale

            text = raw.decode(locale.getpreferredencoding(False), errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


_TEST_OUTPUT_LIMIT = 1024 * 1024


def _test_hint(command: str, lang: str) -> str:
    # Ignore punctuation inside quoted arguments such as Python -c programs.
    bare = re.sub(r"\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"", " ", command)
    if re.search(r"&&|\||;|^\s*[A-Za-z_][A-Za-z_0-9]*=", bare):
        if lang == "en":
            return "\nTests run without a shell. Use a wrapper script or sh -c '...'."
        return "\n测试命令直接执行。请使用包装脚本或 sh -c '...'。"
    return ""


def _has_fileno(stream) -> bool:
    try:
        fd = stream.fileno()
    except (AttributeError, ValueError, OSError):
        return False
    return type(fd) is int and fd >= 0


def _test_output(proc: subprocess.Popen, timeout: int) -> tuple[int, str]:
    """Drain the pipe until EOF and wait for the leader under one deadline."""
    from contextlib import ExitStack

    deadline = time.monotonic() + timeout
    head = bytearray()
    tail = bytearray()
    half = _TEST_OUTPUT_LIMIT // 2
    timed_out = truncated = False

    def append(chunk: bytes | str) -> None:
        nonlocal truncated
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        take = min(half - len(head), len(chunk))
        head.extend(chunk[:take])
        if len(tail) + len(chunk) - take > half:
            truncated = True
        tail.extend(chunk[max(take, len(chunk) - half):])
        if len(tail) > half:
            del tail[:-half]

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        return left

    # Keep the leader unreaped until EOF. A child can inherit stdout, exit
    # after the leader and still need group termination on timeout.
    pipe = proc.stdout
    stderr = getattr(proc, "stderr", None)
    with ExitStack() as stack:
        for stream in (pipe, stderr):
            if stream is not None:
                stack.callback(stream.close)
        try:
            if not _has_fileno(pipe) or (stderr is not None and not _has_fileno(stderr)):
                outputs = proc.communicate(timeout=timeout)
                if not (isinstance(outputs, tuple) and len(outputs) == 2
                        and all(data is None or isinstance(data, (bytes, str)) for data in outputs)):
                    outputs = tuple(stream.read() for stream in (pipe, stderr) if stream is not None)
                for data in outputs:
                    if data:
                        append(data)
                code = proc.returncode
            elif os.name == "nt":
                # Windows selectors cannot wait on anonymous pipes. Peek before
                # each raw read so even an escaped writer cannot block shutdown.
                while proc.returncode is None:
                    import _winapi
                    import msvcrt

                    left = remaining()
                    try:
                        available, _ = _winapi.PeekNamedPipe(msvcrt.get_osfhandle(pipe.fileno()))
                    except BrokenPipeError:
                        break
                    if not available:
                        time.sleep(min(0.01, left))
                        continue
                    chunk = pipe.read(min(65536, available))
                    if not chunk:
                        break
                    append(chunk)
                code = proc.wait(timeout=remaining())
            else:
                import selectors

                with selectors.DefaultSelector() as selector:
                    selector.register(pipe, selectors.EVENT_READ)
                    while selector.select(remaining()):
                        chunk = pipe.read(65536)
                        if not chunk:
                            break
                        append(chunk)
                code = proc.wait(timeout=remaining())
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop_test_group(proc)
            proc.wait()
            code = -1
        finally:
            if proc.returncode is None:
                proc.kill()
                proc.wait()
    if truncated:
        # A non-final UTF-8 decoder leaves an incomplete final sequence unconsumed.
        import codecs

        end = head[-3:]
        _, complete = codecs.utf_8_decode(end, "replace", False)
        del head[len(head) - len(end) + complete:]
        del tail[:_utf8_tail_start(tail, half)]
        head.extend(b"\n[output truncated to 1 MiB]\n")
    head.extend(tail)
    output = _decode_test_output(head)
    if timed_out:
        output += f"\n[timeout after {timeout}s]"
    return code, output


def _execute_test(
    command: str, worktree: Path, timeout: int, env: dict | None, *, lang: str | None = None
) -> dict:
    lang = lang or config.resolve_lang()
    try:
        argv = _split_test_command(command)
    except ValueError as exc:
        return {
            "exit_code": 2,
            "duration": 0.0,
            "output": f"invalid test command: {exc}",
        }
    start = time.monotonic()
    if not argv:
        return {"exit_code": 2, "duration": 0.0, "output": "(empty test command)"}
    # CreateProcess does not use cwd for executable lookup. Only qualify
    # explicit local paths and known wrappers, never shadow PATH tools.
    if os.name == "nt" and (argv[0].lower() in _WINDOWS_WRAPPERS
                            or argv[0].startswith(("./", ".\\"))):
        local = worktree / argv[0]
        if local.is_symlink() or not local.is_file():
            message = (
                f"工作树中找不到测试可执行文件：{argv[0]}"
                if lang == "zh"
                else f"test executable not found in worktree: {argv[0]}"
            )
            return {
                "exit_code": 127,
                "duration": 0.0,
                "output": message + _test_hint(command, lang),
            }
        argv[0] = str(local.absolute())
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(worktree),
            env=env,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            bufsize=0,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except FileNotFoundError:
        message = f"找不到命令：{argv[0]}" if lang == "zh" else f"command not found: {argv[0]}"
        return {
            "exit_code": 127,
            "duration": round(time.monotonic() - start, 3),
            "output": message + _test_hint(command, lang),
        }
    code, output = _test_output(proc, timeout)
    if code == 127:
        output += _test_hint(command, lang)
    return {
        "exit_code": code,
        "duration": round(time.monotonic() - start, 3),
        "output": output,
    }


def _iter_home_files(root: Path) -> set[str]:
    if not root.exists():
        return set()
    # Always report repo-style separators without following symlinks/junctions into host paths;
    # include links (even dangling ones) created inside the isolated HOME.
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in dirnames:
            candidate = current / dname
            try:
                is_link = storage._is_linked(candidate)
            except OSError:
                continue
            if is_link:
                found.add(candidate.relative_to(root).as_posix())
            else:
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in filenames:
            candidate = current / fname
            try:
                if storage._is_linked(candidate) or candidate.is_file():
                    found.add(candidate.relative_to(root).as_posix())
            except OSError:
                continue
    return found


def _run_test_isolated(
    command: str, worktree: Path, timeout: int, *, lang: str | None = None,
    repo_root: Path | None = None, expected_branch: str | None = None, expected_head: str | None = None,
) -> tuple[dict, list[str]]:
    """Run tests with a throwaway HOME and return files they created under it."""
    import shutil
    import tempfile

    home = Path(tempfile.mkdtemp(prefix="atb-home-"))
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    # Windows tools (and Python's ``Path.home``) look at these instead of HOME.
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(home / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    # The throwaway HOME has no ~/.gitconfig, so give tests a usable identity.
    env.setdefault("GIT_AUTHOR_NAME", "atb")
    env.setdefault("GIT_AUTHOR_EMAIL", "atb@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "atb")
    env.setdefault("GIT_COMMITTER_EMAIL", "atb@example.invalid")
    before = _iter_home_files(home)
    try:
        result = _run_test(command, worktree, timeout, env=env, lang=lang, repo_root=repo_root,
                           expected_branch=expected_branch, expected_head=expected_head)
        result["isolated"] = True
    finally:
        after = _iter_home_files(home)
        shutil.rmtree(home, ignore_errors=True)
    return result, sorted(after - before)


def _append_run(repo_root: Path, task_id: str, command: str, result: dict) -> None:
    validate_task_id(task_id)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "head_sha": result.get("head_sha"),
        "dirty": bool(result.get("dirty")),
        "isolated": bool(result.get("isolated", False)),
        "home_writes": bool(result.get("home_writes")),
        "passed": result["exit_code"] == 0 and not result.get("home_writes"),
        "exit_code": result["exit_code"],
        "duration": result["duration"],
        "command": command,
        "output": _last_4kb(result["output"]),
    }
    if "home_writes" in result:
        record["home_files"] = result.get("home_files", [])
        if result.get("home_files_more"):
            record["home_files_more"] = result["home_files_more"]
    data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with _fingerprint.board_directory(repo_root / ".taskboard") as board:
            if board.info("runs") is None:
                try:
                    os.mkdir("runs" if board.fd is not None else board.path / "runs", dir_fd=board.fd)
                except FileExistsError:
                    pass  # A concurrent writer may have just initialized it.
            with _fingerprint.board_directory(board.path / "runs", board) as runs:
                runs.append_regular(f"{task_id}.jsonl", data)
    except (OSError, ValueError) as exc:
        raise AtbError(f"cannot record test history: {exc}") from exc


def cmd_report(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    sheet = _load_task(repo_root, args.id)
    data = report.build_report(repo_root, cfg, sheet, lang=lang)
    if args.json:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        text = report.render_report(data, lang=lang)
    if args.output:
        path = Path(args.output).expanduser()
        try:
            report.write_output(path, text + ("" if text.endswith("\n") else "\n"))
        except OSError as exc:
            raise AtbError(f"cannot write report to {path}: {exc}") from exc
        print(f"report written to {path}")
    else:
        print(text)
    return 0


@gitops.per_worktree()
def _check_task(
    repo_root: Path, cfg: config.Config, sheet: Sheet, *, run_tests: bool, strict: bool = False,
    ci_report: bool = False, lang: str | None = None,
    snapshot: checks.CheckSnapshot | None = None, source: str | None = None,
) -> dict:
    if run_tests:
        snapshot = None
    missing = [key for key in ("base", "branch") if not getattr(sheet, key).strip()]
    if missing:
        raise AtbError(f"task {sheet.id} not started (missing {', '.join(missing)}); run 'atb start {sheet.id}' first")
    if "worktree" in sheet.extra and not isinstance(sheet.extra["worktree"], str):
        raise AtbError("Invalid worktree path. Repair the task sheet")
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    present = worktree.is_dir()
    issues = []
    recorded = None
    if strict:
        recorded = (snapshot.verify_base(sheet.base) if snapshot else
                    gitops.resolve_target_commit(sheet.base, cwd=repo_root))
        if not recorded:
            issues.append("Recorded base does not resolve to a commit")
    if not present:
        exists = (gitops.branch_in_snapshot(sheet.branch, snapshot.branches, repo_root)[0]
                  if snapshot else gitops.branch_exists(sheet.branch, cwd=repo_root))
        if not exists:
            issues.append("Task branch does not exist")
        if issues:
            issues.append("missing_worktree: restore the task worktree")
        elif run_tests:
            raise AtbError("missing_worktree: restore the task worktree before running tests")
    if issues:
        failure = {"id": sheet.id, "ok": False, "error": ". ".join(issues)}
        if ci_report and source:
            line = lint.header_line(source, "base" if strict and not recorded else "branch")
            if line:
                failure["line"] = line
        if not present:
            failure["missing_worktree"] = True
        return failure
    verified_entries = None
    if present and snapshot and strict:
        verified_entries = snapshot.checkout_entries(worktree, sheet.branch)
        uncommitted = _dedup([path for _, paths in verified_entries for path in paths])
    else:
        if present and (strict or run_tests):
            checks.require_task_worktree(repo_root, worktree, sheet.branch)
        uncommitted = gitops.uncommitted_files(worktree) if present else []

    entry = snapshot.branches.get(sheet.branch) if snapshot else None
    if snapshot and entry:
        base = snapshot.target or sheet.base
        tip = entry["tip"]
    else:
        # Keep Git's exact ref semantics for a case-only alias or missing branch.
        base = checks.base_ref(cfg, repo_root) or sheet.base
        tip = f"refs/heads/{sheet.branch}"
        if strict or run_tests:
            tip = gitops.rev_parse(tip, cwd=repo_root)
    if recorded:
        ancestor = (snapshot.is_ancestor(recorded, tip) if snapshot else
                    gitops.is_ancestor(recorded, tip, repo_root))
        if not ancestor:
            failure = {"id": sheet.id, "ok": False, "error": (
                f"Recorded base {recorded} is not an ancestor of task branch {sheet.branch} ({tip})"
            )}
            if ci_report and source:
                failure["line"] = lint.header_line(source, "base")
            return failure
    renamed: set[str] = set()
    committed = gitops.changed_files(base, tip, cwd=repo_root, renamed=renamed if ci_report else None)
    if snapshot and entry:
        ahead, behind = checks.snapshot_counts(
            entry, snapshot.target, sheet.base, repo_root, gitops.rev_list_count,
        )
    else:
        ahead, behind = gitops.rev_list_count(base, tip, cwd=repo_root)
    all_paths = _dedup(committed + uncommitted)

    classification = scope.classify(all_paths, sheet.allow, sheet.deny)
    denied = [p for p in all_paths if classification[p] == "denied"]
    outside = [p for p in all_paths if classification[p] == "outside"]

    exit_code = 1 if (denied or outside) else 0
    lines = {}
    # A rename rendered as a delete and add has no reliable first changed line.
    violations = [p for p in denied + outside if p not in renamed] if ci_report else []
    if violations:
        lines = checks.scope_lines(
            repo_root, base, tip, sheet, worktree, violations, uncommitted,
            snapshot=snapshot, verified_entries=verified_entries,
        )

    test_result: dict | None = None
    test_error = None
    command = checks.effective_test_command(sheet, cfg)
    if run_tests and command:
        lang = lang or config.resolve_lang(cfg=cfg)
        identity = dict(repo_root=repo_root, expected_branch=sheet.branch, expected_head=tip)
        try:
            if cfg.isolate_home:
                test_result, home_files = _run_test_isolated(
                    command, worktree, cfg.test_timeout, lang=lang, **identity
                )
                test_result["home_writes"] = bool(home_files)
                test_result["home_files"] = home_files[:20]
                test_result["home_files_more"] = max(0, len(home_files) - 20)
            else:
                test_result = _run_test(command, worktree, cfg.test_timeout, lang=lang, **identity)
            _append_run(repo_root, sheet.id, command, test_result)
        except CheckError as exc:
            test_error = str(exc)
            exit_code = 1
        except (AtbError, OSError) as exc:
            if not ci_report:
                raise
            # Keep scope findings and any completed test, without exposing
            # command arguments, captured output or host paths from the error.
            action = "record test history" if test_result is not None else "run tests"
            test_error = f"Could not {action} ({type(exc).__name__})"
            exit_code = 1
        if test_result is not None and (test_result["exit_code"] != 0 or test_result.get("home_writes")):
            exit_code = 1

    if uncommitted and strict:
        exit_code = 1

    payload: dict = {
        "id": sheet.id,
        "ahead": ahead,
        "behind": behind,
        "changed_files": len(all_paths),
        "denied": denied,
        "outside": outside,
        "uncommitted": uncommitted,
        "ok": exit_code == 0,
    }
    if lines:
        for key in ("denied", "outside"):
            payload[key] = [{"path": p, "line": lines[p]} if p in lines else p for p in payload[key]]
    if not present:
        payload["missing_worktree"] = True
        payload["error" if strict else "warning"] = (
            "missing_worktree: restore the task worktree to check uncommitted files"
        )
        if strict:
            payload["ok"] = False
    if run_tests and not command:
        payload["test_skipped"] = "no test command configured"
    if test_error:
        payload["error"] = test_error
    if test_result is not None:
        payload["test"] = test_result
        if "home_writes" in test_result:
            payload["home_writes"] = test_result["home_writes"]
    return payload


def _report_format(args: argparse.Namespace) -> str:
    fmt = getattr(args, "format", None)
    if args.json and fmt not in (None, "json"):
        raise AtbError(f"cannot combine --json with --format {fmt}")
    # Keep main's existing JSON error envelope for either spelling.
    args.json = args.json or fmt == "json"
    return "json" if args.json else fmt or "text"


def _print_report(command: str, fmt: str, payload: dict, *, strict: bool = False) -> None:
    if fmt == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    render_report = getattr(ci_format, f"render_{command}_{fmt}")
    output = render_report(payload, strict=strict) if command == "check" else render_report(payload)
    if output:
        print(output)


def _run_report_command(
    args: argparse.Namespace, command: str, run: Callable[[argparse.Namespace, str], int],
) -> int:
    fmt = _report_format(args)
    if fmt not in ("github", "sarif"):
        return run(args, fmt)
    try:
        return run(args, fmt)
    except _InvalidTaskSheet as exc:
        print(ci_format.render_error(command, fmt, str(exc), task_id=exc.task_id, line=exc.line))
        return exc.exit_code
    except (AtbError, OSError, ValueError, UnicodeError) as exc:
        print(ci_format.render_error(command, fmt, str(exc)))
        return exc.exit_code if isinstance(exc, AtbError) else 2


def cmd_check(args: argparse.Namespace) -> int:
    return _run_report_command(args, "check", _check)


@gitops.per_worktree()
def _check(args: argparse.Namespace, fmt: str) -> int:
    ci_report = fmt in ("github", "sarif")
    batch = getattr(args, "all", False) and not args.test
    if batch:
        repo_root, entries = config.find_board_and_worktrees()
    else:
        repo_root = config.find_board_root()
    _require_initialized(repo_root)
    _require_commits(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    if args.isolate_home is not None:
        cfg.isolate_home = bool(args.isolate_home)

    if getattr(args, "all", False):
        if args.id:
            raise AtbError("atb check: cannot pass both a task ID and --all")
        invalid_files: list[tuple[str, str, int | None]] = []
        results: list[dict] = []
        skipped: list[dict] = []
        sheet_files: dict[int, str] = {}

        def _attach_sheet_file(entry: dict, task_id: str, sheet_file: str | None) -> dict:
            if sheet_file and sheet_file != f"{task_id}.md":
                entry["sheet_file"] = sheet_file
            return entry

        def incomplete(task_id: str, reason: str, *, sheet_file: str | None = None,
                       line: int | None = None) -> None:
            item = ({"id": task_id, "ok": False, "error": reason} if args.strict else
                    {"id": task_id, "warning": reason})
            if line is not None:
                item["line"] = line
            (results if args.strict else skipped).append(_attach_sheet_file(item, task_id, sheet_file))

        sources = {} if ci_report else None
        try:
            sheets = _load_tasks(repo_root, invalid_files=invalid_files, sheet_files=sheet_files, sources=sources)
        except CheckError as exc:
            incomplete("tasks", str(exc))
            sheets = []
        # A broken header cannot reliably establish even the task status.
        for task_id, filename, line in invalid_files:
            incomplete(task_id, "Malformed or unreadable task sheet. Check its header and filename",
                       sheet_file=filename, line=line)
        snapshot = None
        if batch and any(s.status in checks.ACTIVE_STATUSES for s in sheets):
            try:
                branches = _branch_snapshot(cfg, repo_root, ahead_behind=True)
                snapshot = checks.CheckSnapshot(repo_root, cfg, entries, branches)
                if args.strict:
                    snapshot.prefetch_bases(
                        s.base.strip()
                        for s in sheets
                        if s.status in checks.ACTIVE_STATUSES and s.base.strip()
                    )
            except (gitops.GitError, OSError, RuntimeError, ValueError):
                # If enumeration fails, preserve independent per-task results.
                pass
        for sheet in sheets:
            if sheet.status not in checks.ACTIVE_STATUSES:
                continue
            sfile = sheet_files.get(id(sheet))
            missing = [key for key in ("base", "branch") if not getattr(sheet, key).strip()]
            if missing:
                incomplete(
                    sheet.id,
                    f"Missing {', '.join(missing)}. Repair the sheet or run atb start {sheet.id}",
                    sheet_file=sfile,
                    line=lint.header_line(sources[id(sheet)][1], missing[0]) if sources else None,
                )
                continue
            try:
                payload = _check_task(
                    repo_root, cfg, sheet, run_tests=args.test, strict=args.strict, ci_report=ci_report,
                    lang=lang, snapshot=snapshot,
                    source=sources[id(sheet)][1] if sources else None,
                )
                results.append(_attach_sheet_file(payload, sheet.id, sfile))
            except (AtbError, OSError, ValueError, RuntimeError) as exc:
                results.append(_attach_sheet_file({"id": sheet.id, "ok": False, "error": str(exc)}, sheet.id, sfile))
        any_failed = any(not item["ok"] for item in results)
        if fmt != "text":
            report = {"tasks": results, "ok": not any_failed}
            if skipped:
                report["skipped"] = skipped
            _print_report("check", fmt, report, strict=args.strict)
        elif not results and not skipped:
            print("No active tasks to check" if lang == "en" else "没有活跃任务可检查")
        else:
            for item in skipped:
                print(f"warning: skipped {item['id']}: {item['warning']}")
            for item in results:
                mark = "✓" if item.get("ok") else "✗"
                if item.get("error"):
                    print(f"{mark} {item['id']}: {item['error']}")
                    continue
                extra = []
                if item.get("warning"):
                    extra.append(f"warning: {item['warning']}")
                if item.get("test_skipped"):
                    extra.append(f"test skipped: {item['test_skipped']}")
                if item.get("denied"):
                    extra.append(f"denied={len(item['denied'])}")
                if item.get("outside"):
                    extra.append(f"outside={len(item['outside'])}")
                if item.get("uncommitted"):
                    extra.append(f"uncommitted={len(item['uncommitted'])}")
                if item.get("test") is not None:
                    extra.append(f"test=exit {item['test']['exit_code']}")
                    if item["test"].get("home_writes"):
                        extra.append("tests wrote to isolated HOME")
                detail = ", ".join(extra) if extra else "clean"
                print(
                    f"{mark} {item['id']}: +{item['ahead']}/-{item['behind']} "
                    f"files={item['changed_files']} ({detail})"
                )
        return 1 if any_failed else 0

    if not args.id:
        raise AtbError("atb check requires a task id (or pass --all)")

    sources = {} if ci_report else None
    sheet = _load_task_with_revision(repo_root, args.id, sources=sources)[0]
    source = sources[id(sheet)][1] if sources else None
    try:
        payload = _check_task(
            repo_root, cfg, sheet, run_tests=args.test, strict=args.strict, ci_report=ci_report,
            lang=lang, source=source,
        )
    except (AtbError, OSError) as exc:
        if not ci_report:
            raise
        error = {"id": args.id, "ok": False, "error": str(exc)}
        missing = next((key for key in ("base", "branch") if not getattr(sheet, key).strip()), None)
        if missing and source:
            error["line"] = lint.header_line(source, missing)
        _print_report("check", fmt, error)
        return exc.exit_code if isinstance(exc, AtbError) else 2
    uncommitted = payload.get("uncommitted", [])
    if fmt != "text":
        _print_report("check", fmt, payload, strict=args.strict)
    elif payload.get("error") and "changed_files" not in payload:
        print(f"✗ {sheet.id}: {payload['error']}")
    else:
        denied = payload["denied"]
        outside = payload["outside"]
        test_result = payload.get("test")
        print(f"ahead: {payload['ahead']}")
        print(f"behind: {payload['behind']}")
        print(f"changed files: {payload['changed_files']}")
        if payload.get("error") and not payload.get("missing_worktree"):
            print(f"✗ {sheet.id}: {payload['error']}")
        print("denied:")
        if denied:
            for path in denied:
                print(f"  - {path}")
        else:
            print("  (none)")
        print("outside:")
        if outside:
            for path in outside:
                print(f"  - {path}")
        else:
            print("  (none)")
        print("uncommitted:")
        if payload.get("missing_worktree"):
            print("  " + (payload.get("error") or payload["warning"]))
        elif uncommitted:
            for path in uncommitted:
                print(f"  - {path}")
        else:
            print("  (none)")
        if payload.get("test_skipped"):
            print(f"test skipped: {payload['test_skipped']}")
        if test_result is not None:
            print(f"test: exit {test_result['exit_code']} in {test_result['duration']}s")
            if test_result.get("home_writes"):
                print("home: tests wrote to HOME" if lang == "en" else "home: 测试写入了 HOME")
                for name in test_result.get("home_files", []):
                    print(f"  - {name}")
                more = test_result.get("home_files_more", 0)
                if more:
                    print(f"  ({more} more)" if lang == "en" else f"  (另有 {more} 个)")

    if uncommitted and not args.strict and fmt in ("text", "json"):
        print("warning: uncommitted changes present (use --strict to fail)", file=sys.stderr)

    return 0 if payload["ok"] else 1


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #

MAX_TITLE_WIDTH = 24


def _truncate_width(text: str, max_width: int) -> str:
    """Truncate ``text`` to ``max_width`` display columns, appending an ellipsis."""
    if _display_width(text) <= max_width:
        return text
    ellipsis = "…"
    limit = max_width - _display_width(ellipsis)
    result = ""
    width = 0
    for char in text:
        w = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if width + w > limit:
            break
        result += char
        width += w
    return result + ellipsis


def format_idle(seconds: int) -> str:
    """Format an idle duration as ``45s`` / ``3m`` / ``2h`` / ``1d``."""
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _last_activity(
    worktree: Path, branch: str, repo_root: Path, uncommitted_paths: list[str],
    *, commit_ts: float | None = None,
) -> float:
    """Latest of: branch tip commit, uncommitted file mtimes, worktree creation.

    The worktree's ``.git`` file is written by ``git worktree add``, so a task
    that was just started does not inherit the age of its base commit.
    """
    if commit_ts is None:
        commit_ts = gitops.commit_time(f"refs/heads/{branch}", cwd=repo_root)
    activity = commit_ts
    latest = gitops.latest_mtime(worktree, uncommitted_paths)
    if latest is not None:
        activity = max(activity, latest)
    try:
        activity = max(activity, (worktree / ".git").stat().st_mtime)
    except OSError:
        pass
    return activity


def _branch_snapshot(
    cfg: config.Config, repo_root: Path, *, ahead_behind: bool, count_local_target: bool = False,
):
    """One ``for-each-ref`` for every local branch (falls back on old git)."""
    if ahead_behind:
        try:
            return gitops.branch_snapshot(
                cfg.target, cwd=repo_root, ahead_behind=True, count_local_target=count_local_target,
            )
        except gitops.GitError as exc:
            if count_local_target and not gitops.is_unsupported_ahead_behind(exc):
                try:
                    return gitops.branch_snapshot(
                        cfg.target, cwd=repo_root, ahead_behind=True, count_local_target=False,
                    )
                except gitops.GitError:
                    pass
    return gitops.branch_snapshot(cfg.target, cwd=repo_root, ahead_behind=False)


_BLOCKER_ORDER = {
    "missing_branch": 0,
    "scope_violation": 1,
    "uncommitted": 2,
    "test_not_passed": 3,
    "merge_conflict": 4,
    "doctor_fail": 5,
}


def _mark_missing_row(
    row: dict, sheet: Sheet, *, reason: str, lang: str = "zh"
) -> dict:
    row["missing"] = True
    if sheet.status == "review":
        ready, blockers, warnings = render.evaluate_readiness(
            task_id=sheet.id,
            test_result=row["test"],
            missing_reason=reason,
            lang=lang,
        )
        row["ready"] = ready
        row["blockers"] = blockers
        row["warnings"] = warnings
    return row


def _session_activity_by_task(cfg: config.Config, repo_root: Path, sheets: list[Sheet]) -> dict:
    """Latest session segment per task, bounded to the last 30 days."""
    if not config.sessions_enabled(cfg):
        return {}
    if not any(sheet.status in checks.ACTIVE_STATUSES for sheet in sheets):
        return {}
    from . import cache

    parse_cache = None
    try:
        parse_cache = cache.open_cache(enabled=True)
        since = datetime.now(timezone.utc) - timedelta(days=30)
        if adapters._accepts_cache_kwarg(_collect_sessions, allow_kwargs=True):
            collected, _entries = _collect_sessions(since, None, cache=parse_cache)
        else:
            collected, _entries = _collect_sessions(since, None)
        if not collected:
            return {}
        worktrees, branches = _session_task_maps(cfg, sheets)
        transitions, _ = export._transitions(repo_root)
        windows = export._windows(transitions, sheets)
        known = {sheet.id for sheet in sheets}
        roots = _evidence_roots([repo_root, *[path for path, _id in worktrees]])
        return _task_session_activity(
            collected, worktrees, branches, windows, known,
            repo_root=repo_root, allowed_roots=roots,
        )
    except (gitops.GitError, OSError, ValueError):
        return {}
    finally:
        if parse_cache is not None:
            parse_cache.flush()  # A 30-day scan cannot prune older exports.


def _task_board_row(
    sheet: Sheet,
    cfg: config.Config,
    repo_root: Path,
    branches: dict | None = None,
    *,
    lang: str = "zh",
    session_info: dict | None = None,
    now: float | None = None,
    changes: dict[str, tuple[list[str], list[str]]] | None = None,
    evidence: dict | None = None,
    target_merge_verdict: list[str] | gitops.GitError | None = None,
    target_tip: str | None = None,
    reviewed: checks.ReviewedCheckouts | None = None,
    test_records: dict[str, dict | None] | None = None,
    has_runs_dir: bool | None = None,
) -> dict:
    row: dict = {
        "id": sheet.id,
        "status": sheet.status,
        "agent": sheet.agent,
        "title": sheet.title,
        "branch": sheet.branch or "",
        "missing": False,
        "ahead": None,
        "behind": None,
        "changed_files": None,
        "violations": None,
        "test": None,
        "dirty": None,
        "idle_seconds": None,
        "file_activity_at": None,
        "session_activity_at": None,
        "stale": False,
        "stale_reason": None,
        "ready": None,
        "blockers": [],
        "warnings": [],
    }
    if sheet.status not in checks.ACTIVE_STATUSES:
        if test_records is not None:
            rec = None if has_runs_dir is False else checks.last_test_record(repo_root, sheet.id)
            test_records[sheet.id] = rec
            row["test"] = None if rec is None else ("fail" if checks._failure_reason(rec) else "ok")
        else:
            row["test"] = checks.last_test_result(repo_root, sheet.id)
        return row
    if not sheet.branch:
        return _mark_missing_row(
            row,
            sheet,
            reason="未设置分支" if lang != "en" else "no branch set",
            lang=lang,
        )
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if branches is None and sheet.status == "review":
        branches = _branch_snapshot(cfg, repo_root, ahead_behind=False)
    entry = branches.get(sheet.branch) if (branches is not None and sheet.branch) else None
    if branches is not None:
        if entry is None or not worktree.exists():
            return _mark_missing_row(
                row,
                sheet,
                reason="分支或 worktree 缺失" if lang != "en" else "branch or worktree missing",
                lang=lang,
            )
        commit_ts = entry["committer_time"]
    else:
        if not gitops.branch_exists(sheet.branch, cwd=repo_root) or not worktree.exists():
            return _mark_missing_row(
                row,
                sheet,
                reason="分支或 worktree 缺失" if lang != "en" else "branch or worktree missing",
                lang=lang,
            )
        commit_ts = None
    try:
        # A batch verifies the shared target after all rows. A standalone
        # live probe must bracket its own merge check.
        verify_target = sheet.status == "review" and target_merge_verdict is None and target_tip is None
        if target_tip is None and branches is not None:
            target_ref = checks.resolve_snapshot_local_branch(cfg.target, branches, repo_root)
            target_tip = target_ref[1] if target_ref else ""
        if entry:
            ahead, behind = checks.snapshot_counts(entry, target_tip, sheet.base, repo_root, gitops.rev_list_count)
        else:
            ahead, behind = checks.task_ahead_behind(sheet, cfg, repo_root)
        entries, actual_branch, initial = checks.board_checkout(worktree, sheet, entry, repo_root)
        uncommitted_paths = [path for _status, paths in entries for path in paths]
        if evidence is None:
            evidence = checks.evaluate_test_evidence(
                repo_root, cfg, sheet, current_head=entry["tip"] if entry else None,
                uncommitted=uncommitted_paths, head_resolved=branches is not None,
            )
        if test_records is not None:
            test_records[sheet.id] = evidence.get("record")
        row["test"] = checks.test_status(evidence)
        if entry:
            committed = checks.snapshot_committed(entry, target_tip, sheet.base, ahead, repo_root)
        else:
            committed = checks.task_committed(sheet, cfg, repo_root)
        if changes is not None:
            changes[sheet.id] = (committed, uncommitted_paths)
        all_paths = list(dict.fromkeys(committed + uncommitted_paths))
        denied, outside = checks.classify_violations(all_paths, sheet.allow, sheet.deny)
        row["ahead"] = ahead
        row["behind"] = behind
        row["changed_files"] = len(all_paths)
        row["violations"] = len(denied) + len(outside)
        row["dirty"] = len(entries)
        activity = _last_activity(
            worktree, sheet.branch, repo_root, uncommitted_paths, commit_ts=commit_ts
        )
        current = time.time() if now is None else now
        session_ts = None
        if session_info and session_info.get("end") is not None:
            end_dt = session_info["end"]
            session_ts = (
                end_dt.replace(tzinfo=timezone.utc).timestamp()
                if end_dt.tzinfo is None
                else end_dt.timestamp()
            )
        latest = max([ts for ts in (activity, session_ts) if ts is not None])
        row["idle_seconds"] = max(0, int(current - latest))
        row.update(stale.stale_fields(
            sheet, cfg, repo_root,
            file_ts=activity, session_info=session_info,
            ahead=ahead, test_result=row["test"], all_paths=all_paths,
            uncommitted_paths=uncommitted_paths,
            now=current,
        ))
        if sheet.status == "review":
            target_conflicts, target_merge_error, doctor_fails = checks.review_checks(
                sheet, cfg, repo_root, actual_branch, target_merge_verdict,
                target_tip=target_tip, task_tip=entry["tip"],
            )
            if verify_target and (not target_tip or gitops.resolve_local_branch(cfg.target, cwd=repo_root) != target_tip):
                target_conflicts = []
                target_merge_error = "target moved or unavailable while checking review"
                doctor_fails.append(target_merge_error)
                row["target_merge_error"] = target_merge_error
            if reviewed is not None:
                reviewed[sheet.id] = (sheet.branch, worktree if actual_branch == sheet.branch else None, initial)
            elif actual_branch == sheet.branch and not checks.checkout_still_matches(
                worktree, repo_root, entry.get("canonical_branch", sheet.branch), initial,
            ):
                doctor_fails.append(f"[active] {sheet.id} worktree changed during readiness check")
            ready, blockers, warnings = render.evaluate_readiness(
                task_id=sheet.id,
                denied=denied,
                outside=outside,
                uncommitted=uncommitted_paths,
                test_result=row["test"],
                test_command=checks.effective_test_command(sheet, cfg),
                test_evidence=evidence,
                target=cfg.target,
                target_conflicts=target_conflicts,
                target_merge_error=target_merge_error,
                doctor_fails=doctor_fails,
                lang=lang,
            )
            row["ready"] = ready
            row["blockers"] = blockers
            row["warnings"] = warnings
    except (gitops.GitError, OSError):
        return _mark_missing_row(
            row,
            sheet,
            reason="分支或 worktree 异常" if lang != "en" else "branch or worktree error",
            lang=lang,
        )
    return row


def _build_board_rows(
    sheets: list[Sheet],
    cfg: config.Config,
    repo_root: Path,
    *,
    lang: str = "zh",
    conflicts: dict | None = None,
    live: bool = False,
    session_activity: dict | None = None,
    need_conflicts: bool = False,
    for_peer_review: bool = False,
    test_records: dict[str, dict | None] | None = None,
) -> tuple[list[dict], dict | None]:
    """Collect status/board rows and merge active-task conflicts into review readiness."""
    activity = session_activity
    if activity is None:
        activity = _session_activity_by_task(cfg, repo_root, sheets)
    current = time.time()
    for attempt in range(2):
        if test_records is not None:
            test_records.clear()
        has_runs_dir = (repo_root / ".taskboard" / "runs").is_dir() if test_records is not None else None
        branches = _branch_snapshot(cfg, repo_root, ahead_behind=True)
        snapshot = checks.snapshot_target_merges(
            cfg, branches, repo_root, sheets, live_reviews_only=True,
        )
        branches, target_tip = snapshot.branches, snapshot.target_tip
        # Reuse each worktree's status and diff when comparing active pairs.
        changes = {}
        reviewed = {}
        rows = [
            _task_board_row(
                sheet, cfg, repo_root, branches=branches, lang=lang,
                session_info=activity.get(sheet.id), now=current, changes=changes,
                target_tip=target_tip, reviewed=reviewed,
                target_merge_verdict=snapshot.merges.get(sheet.branch) if sheet.status == "review" else None,
                test_records=test_records, has_runs_dir=has_runs_dir,
            )
            for sheet in sheets
        ]
        has_review = any(s.status == "review" for s in sheets)
        if conflicts is None and (live or has_review or need_conflicts):
            active = [s for s in sheets if s.status in checks.ACTIVE_STATUSES]
            if need_conflicts and not active:
                conflicts = {"conflicts": [], "mergeable": [], "pending": [], "drift": [], "errors": []}
            elif active and (need_conflicts or has_review or len(active) > 1):
                conflicts = checks.compute_conflicts(
                    active, cfg, repo_root, changes=changes, branches=branches, target_tip=target_tip,
                )
        reviews = [row for row in rows if row["status"] == "review" and not row["missing"]]
        if for_peer_review:
            # Only the internal --peer handoff needs provenance for legacy Git counts.
            for row in rows:
                if row["ahead"] is not None:
                    row["_count_tips"] = (target_tip, branches[row["branch"]]["tip"])
        if not reviews:
            break
        target_changed, moved = snapshot.changed_refs(cfg.target, repo_root, reviewed=reviewed)
        if target_tip and not target_changed and not moved:
            break
        if not attempt and (target_changed or moved):
            conflicts = None  # Even caller-supplied evidence belongs to the old tips.
            continue
        invalid_target = target_changed or not target_tip
        message = ("target" if invalid_target else "task") + " branch moved or unavailable while checking review"
        moved_ids = {s.id for s in sheets if s.branch in moved}
        if conflicts is not None:
            # Only pairs independent of the moving task tips remain valid.
            conflicts = {**conflicts, "errors": list(conflicts.get("errors", []))}
            conflicts["drift"] = [
                d for d in conflicts.get("drift", []) if not invalid_target and d["task"] not in moved_ids
            ]
            for key in ("conflicts", "mergeable", "pending"):
                conflicts[key] = [p for p in conflicts.get(key, [])
                                  if p["a"] not in moved_ids and p["b"] not in moved_ids]
        for row in reviews:
            if not invalid_target and row["id"] not in moved_ids:
                continue
            _, blockers, _ = render.evaluate_readiness(
                task_id=row["id"], test_result="ok", lang=lang,
                target=cfg.target, target_merge_error=message, doctor_fails=[message],
            )
            row["ready"] = False
            row["target_merge_error"] = message
            row["blockers"] = [b for b in row["blockers"] if b["code"] != "merge_conflict"]
            row["blockers"].extend(blockers)
            if conflicts is not None:
                conflicts["errors"].append({"tasks": [row["id"]], "message": message})
        break
    if conflicts and (conflicts.get("conflicts") or conflicts.get("pending")) and has_review:
        for row in rows:
            if row["status"] != "review" or row["ready"] is None:
                continue
            task_conflicts, _, _ = _conflicts_for(row["id"], conflicts)
            pending = _pending_for(row["id"], conflicts)
            if not task_conflicts and not pending:
                continue
            _, _extra_blockers, extra_warnings = render.evaluate_readiness(
                task_id=row["id"],
                test_result="ok",
                conflicts=task_conflicts,
                pending=pending,
                lang=lang,
            )
            row["warnings"].extend(extra_warnings)
    return rows, conflicts


def _render_columns(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    columns = list(zip(headers, *rows)) if rows else list(zip(headers))
    widths = [max(_display_width(cell) for cell in col) for col in columns]

    def fmt(cells: tuple[str, ...]) -> str:
        return "  ".join(_pad(cells[i], widths[i]) for i in range(len(cells)))

    lines = [fmt(headers)]
    lines.extend(fmt(tuple(row)) for row in rows)
    return "\n".join(lines)


def _status_cells(row: dict, lang: str = "en") -> tuple[str, ...]:
    branch = ("缺失" if lang == "zh" else "missing") if row["missing"] else (row["branch"] or "—")
    if row["ahead"] is None:
        ahead_behind = "—"
    else:
        ahead_behind = f"+{row['ahead']}/-{row['behind']}"
    files = str(row["changed_files"]) if row["changed_files"] is not None else "—"
    dirty = str(row["dirty"]) if row["dirty"] is not None else "—"
    violations = str(row["violations"]) if row["violations"] is not None else "—"
    idle = format_idle(row["idle_seconds"]) if row["idle_seconds"] is not None else "—"
    if row.get("stale"):
        reason = row.get("stale_reason")
        idle = f"⚠ {idle} ({reason})" if reason else f"⚠ {idle}"
    test = {"ok": "✓", "fail": "✗", "stale": "已过期" if lang == "zh" else "stale"}.get(row["test"], "—")
    ready_val = row.get("ready")
    if ready_val is True:
        ready = "✓"
    elif ready_val is False:
        blockers = row.get("blockers") or []
        first_code = blockers[0]["code"] if blockers else "blocked"
        ready = f"✗ {first_code}"
        if lang == "zh" and blockers:
            ready += " " + blockers[0]["message"]
    else:
        ready = "—"
    return (
        row["id"],
        row["status"],
        row["agent"],
        _truncate_width(row["title"], MAX_TITLE_WIDTH),
        branch,
        ahead_behind,
        files,
        dirty,
        violations,
        idle,
        test,
        ready,
    )


def _format_upstream(info: dict, lang: str = "en") -> str:
    """One-line summary of the target branch vs its upstream (local refs only)."""
    target = info["target"]
    ahead, behind = info["ahead"], info["behind"]
    if lang == "zh":
        if info["upstream"] is None:
            return "上游：无上游"
        parts: list[str] = []
        if ahead:
            parts.append(f"{ahead} 个提交未推送")
        if behind:
            parts.append(f"落后 {behind} 个")
        if not parts:
            parts.append("已同步")
        return "上游：" + "，".join(parts)
    if info["upstream"] is None:
        return f"{target}: no upstream"
    parts = []
    if ahead:
        parts.append(f"{ahead} commits not pushed")
    if behind:
        parts.append(f"{behind} behind")
    if not parts:
        parts.append("up to date")
    return f"{target}: " + ", ".join(parts)


def _compact_status(
    headers: tuple[str, ...], rows: list[tuple[str, ...]], width: int, *, stale: bool = False
) -> str:
    # Reserve room for identity and state. Split the remaining columns between
    # the title and branch, dropping lower-priority fields on very small screens.
    fields = [0, 1, 2, 3, 4, 11] if width >= 48 else [0, 1, 3]
    if stale:
        fields = [0, 1, 2, 3] if width >= 48 else [0, 1, 3]
    sizes = {0: min(10, max([5] + [_display_width(row[0]) for row in rows])),
             1: 7, 2: min(12, width // 6), 11: 5}
    free = width - len(fields) + 1 - sum(sizes.get(i, 0) for i in fields)
    sizes[4] = free // 2 if 4 in fields else 0
    sizes[3] = max(1, free - sizes[4])

    def line(row: tuple[str, ...]) -> str:
        cells = (_pad(_truncate_width(row[i], sizes[i]), sizes[i]) for i in fields)
        return _truncate_width(" ".join(cells).rstrip(), width)

    lines = [line(headers)]
    for row in rows:
        lines.append(line(row))
        if stale:
            # Give the reason its own line so it needn't compete with the title.
            lines.append(_truncate_width(f"  {headers[9]} {row[9]}", width))
    return "\n".join(lines)


def cmd_status(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    # Historically the table defaults to English and the sync hint to Chinese.
    lang = config.resolve_lang(args.lang, cfg, default="")
    sheets = _load_tasks(repo_root)
    rows, _ = _build_board_rows(sheets, cfg, repo_root, lang="en" if args.json else lang or "en")
    if getattr(args, "stale", False):
        rows = [row for row in rows if row.get("stale")]
    upstream = gitops.upstream_status(cfg.target, cwd=repo_root)

    summary = {status: 0 for status in STATUSES}
    for row in rows:
        if row["status"] in summary:
            summary[row["status"]] += 1

    if args.json:
        print(json.dumps(
            # keep the top-level keys stable; upstream rides under summary
            {"tasks": rows, "summary": {**summary, "upstream": upstream}},
            ensure_ascii=False, indent=2,
        ))
    else:
        import shutil

        width = shutil.get_terminal_size(fallback=(100, 24)).columns
        upstream_text = _format_upstream(upstream, lang=lang or "en")
        print(_truncate_width(upstream_text, width) if width < 85 else upstream_text)
        headers = ("ID", "STATUS", "AGENT", "TITLE", "BRANCH", "AHEAD/BEHIND", "FILES", "DIRTY", "VIOL", "IDLE", "TEST", "READY")
        if lang == "zh":
            headers = ("ID", "状态", "代理", "标题", "分支", "领先/落后", "文件", "未提交", "违规", "空闲", "测试", "就绪")
        cells = [_status_cells(row, lang) for row in rows]
        totals = "  ".join(f"{status}: {summary[status]}" for status in STATUSES)
        if width < 85:
            import textwrap

            print(_compact_status(headers, cells, width, stale=getattr(args, "stale", False)))
            compact_totals = " ".join(f"{status}:{summary[status]}" for status in STATUSES)
            print(textwrap.fill(compact_totals, width=width))
        else:
            print(_render_columns(headers, cells))
            print(totals)
        _print_sync_hint(rows, lang=lang, width=width)
    return 0


def _print_sync_hint(rows: list[dict], lang: str = "zh", *, width: int = 100) -> None:
    """Suggest `atb sync` for the first three tasks behind the target."""
    behind = [row for row in rows if (row.get("behind") or 0) > 0]
    if not behind:
        return
    if width < 85:
        hint = "落后目标" if lang != "en" else "Behind target"
        print(_truncate_width(f"{hint}: atb sync {behind[0]['id']}", width))
        return
    shown = behind[:3]
    if lang == "en":
        ids = ", ".join(row["id"] for row in shown)
        note = f" ({len(behind)} total)" if len(behind) > len(shown) else ""
        print(f"Behind target{note}: {ids}. Run atb sync <ID> to update.")
        return
    ids = "、".join(row["id"] for row in shown)
    note = f"（共 {len(behind)} 个）" if len(behind) > len(shown) else ""
    print(f"sync 建议{note}：{ids}（分支落后目标，运行 atb sync <ID> 更新）")


# --------------------------------------------------------------------------- #
# conflicts
# --------------------------------------------------------------------------- #

def _print_conflicts(result: dict, lang: str = "zh") -> None:
    en = lang == "en"
    sections = (
        ("Conflicts:" if en else "真实冲突:", result["conflicts"], lambda e: f"{e['a']} <-> {e['b']}: {', '.join(e['files'])}"),
        ("Uncommitted overlaps (recheck after commit):" if en else "未提交重叠（提交后复查）:", result["pending"], lambda e: f"{e['a']} <-> {e['b']}: {', '.join(e['files'])}"),
        ("Automatically mergeable overlaps:" if en else "同文件但能自动合并:", result["mergeable"], lambda e: f"{e['a']} <-> {e['b']}: {', '.join(e['files'])}"),
        ("Base drift:" if en else "基线漂移:", result["drift"], lambda e: f"{e['task']}: {', '.join(e['files'])}"),
        ("Unknown:" if en else "无法判断:", result["errors"], lambda e: f"{' <-> '.join(e['tasks'])}: {e['message']}"),
    )
    for title, entries, fmt in sections:
        print(title)
        if not entries:
            print("  (none)")
            continue
        for entry in entries:
            print("  " + fmt(entry))


def _optional_board_lang(explicit: str | None, *, default: str) -> str:
    """Commands that also work outside a board must not require one."""
    if config.normalize_lang(explicit or "") or config.normalize_lang(os.getenv("ATB_LANG", "")):
        return config.resolve_lang(explicit, default=default)
    try:
        root = config.find_board_root()
        return config.resolve_lang(cfg=config.load_config(root), default=default)
    except AtbError:
        return config.resolve_lang(explicit, default=default)


@gitops.per_worktree()
def cmd_scan(args: argparse.Namespace) -> int:
    args.lang = _optional_board_lang(args.lang, default="en")
    from .scan import run_scan

    if args.demo:
        if args.with_tasks or args.watch is not None or args.target or args.current:
            raise AtbError("--demo has a fixed sample. Omit --with-tasks, --target, --current and --watch.")
        with demo.scan_repository() as repo:
            return run_scan(args, sample_root=repo)
    return run_scan(args)


def cmd_conflicts(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    _require_commits(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    sheets = _load_tasks(repo_root)
    active = [s for s in sheets if s.status in checks.ACTIVE_STATUSES]
    result = checks.compute_conflicts(active, cfg, repo_root)

    if result["errors"]:
        exit_code = 2
    elif result["conflicts"]:
        exit_code = 1
    else:
        exit_code = 0

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_conflicts(result, lang=lang)
    return exit_code


# --------------------------------------------------------------------------- #
# review
# --------------------------------------------------------------------------- #

def _pending_for(sheet_id: str, result: dict) -> list[dict]:
    return [e for e in result.get("pending", []) if sheet_id in (e["a"], e["b"])]


def _conflicts_for(sheet_id: str, result: dict) -> tuple[list, list, list]:
    conflicts = [e for e in result["conflicts"] if e["a"] == sheet_id or e["b"] == sheet_id]
    mergeable = [e for e in result["mergeable"] if e["a"] == sheet_id or e["b"] == sheet_id]
    drift = [e for e in result["drift"] if e["task"] == sheet_id]
    return conflicts, mergeable, drift


def _acceptance_text(body: str) -> str:
    return acceptance_text(body)


def _task_doctor_fails(
    repo_root: Path, task_id: str, observed_branches: dict[Path, str] | None = None,
) -> list[str]:
    """Return doctor FAIL messages specifically mentioning ``task_id``."""
    doc_payload, _ = doctor.run_doctor(
        repo_root, failures_only=True, task_id=task_id, observed_branches=observed_branches,
    )
    pattern = re.compile(rf"\b{re.escape(task_id)}\b")
    fails: list[str] = []
    for item in doc_payload["checks"]:
        if item["status"] != "FAIL":
            continue
        for part in str(item["message"]).split("; "):
            if pattern.search(part):
                fails.append(f"[{item['name']}] {part}")
    return fails


def _review_record(
    sheet: Sheet, cfg: config.Config, repo_root: Path, all_sheets: list[Sheet],
    usage_data: dict | None, *, evidence: dict | None = None,
) -> dict:
    """Evidence that survives branch cleanup and also exists for non-code tasks."""
    if not config.sessions_enabled(cfg):
        usage_data = usage.summarize_usage(())
    hist = history.collect_task_history(repo_root, cfg, sheet)
    status_events = [e for e in hist["events"] if e["kind"] == "status"][-10:]
    test_events = [e for e in hist["events"] if e["kind"] == "test"]
    last_test_detail = test_events[-1] if test_events else None
    return {
        "id": sheet.id,
        "title": sheet.title,
        "agent": sheet.agent,
        "status": sheet.status,
        "branch": sheet.branch,
        "base": sheet.base,
        "test": checks.test_status(evidence) if evidence is not None else checks.last_test_result(repo_root, sheet.id),
        "test_command": checks.effective_test_command(sheet, cfg),
        "rework_count": hist["rework_count"],
        "events": hist["events"],
        "last_test_detail": last_test_detail,
        "status_history": status_events,
        "acceptance": _acceptance_text(sheet.body),
        "notes": notes.recent_notes(repo_root, sheet.id, limit=3),
        "usage": usage_data if usage_data is not None else usage.task_usage(
            repo_root, cfg, all_sheets,
            since=usage.scan_since(sheet), task_id=sheet.id,
        ),
    }


def _review_info(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, usage_data: dict | None = None,
    all_sheets: list[Sheet] | None = None, text_diff: bool = True,
    base: str | None = None, branch_ref: tuple[str, str] | None = None,
    readiness_only: bool = False,
) -> dict:
    """Gather everything the review template needs into one plain dict."""
    pinned = base is not None
    if base is None:  # Markdown review does not compute readiness.
        base = checks.task_base_rev(sheet, cfg, repo_root)
        branch_ref = sheet.branch, f"refs/heads/{sheet.branch}"
    branch_tip = branch_ref[1] if branch_ref else None
    committed = gitops.changed_files(base, branch_tip, cwd=repo_root) if branch_tip else []
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    present = worktree.exists()
    observed = {}
    entries = []
    live_tip = None
    if present:
        entries, actual, live_tip = gitops.uncommitted_entries_and_branch(worktree, strict_paths=True)
        if isinstance(actual, str):
            observed[worktree] = actual
    uncommitted = list(dict.fromkeys(path for _, paths in entries for path in paths))
    all_paths = list(dict.fromkeys(committed + uncommitted))
    denied, outside = checks.classify_violations(all_paths, sheet.allow, sheet.deny)
    if all_sheets is None:
        all_sheets = _load_tasks(repo_root)
    other_active = [
        s for s in all_sheets
        if s.status in checks.ACTIVE_STATUSES and s.id != sheet.id
    ]
    if readiness_only and not other_active:
        conflicts: list = []
        mergeable: list = []
        drift: list = []
        pending: list = []
    else:
        result = checks.compute_conflicts(
            [sheet] + other_active, cfg, repo_root, changes={sheet.id: (committed, uncommitted)},
            focus=sheet.id, focus_tip=branch_tip if pinned else None,
            target_tip=base if pinned else None,
        )
        conflicts, mergeable, drift = _conflicts_for(sheet.id, result)
        pending = _pending_for(sheet.id, result)
    evidence = checks.evaluate_test_evidence(
        repo_root, cfg, sheet, uncommitted=uncommitted,
        current_head=branch_tip if pinned else None, head_resolved=pinned,
    )
    fails = _task_doctor_fails(repo_root, sheet.id, observed)
    if pinned and present and (observed.get(worktree), live_tip) != branch_ref:
        fails.append(f"[active] {sheet.id} worktree HEAD differs from the task branch tip")
    if readiness_only:
        return {
            "id": sheet.id,
            "test": checks.test_status(evidence),
            "test_command": checks.effective_test_command(sheet, cfg),
            "test_evidence": evidence,
            "denied": denied,
            "outside": outside,
            "uncommitted": uncommitted,
            "doctor_fails": fails,
            "conflicts": conflicts,
            "mergeable": mergeable,
            "pending": pending,
            "drift": drift,
        }
    # Only two values from the board row matter here. Reuse this checkout's
    # status and skip a second diff, ahead/behind and target merge simulation.
    dirty = idle_seconds = None
    if present and sheet.status in checks.ACTIVE_STATUSES and sheet.branch:
        try:
            activity = _last_activity(
                worktree, sheet.branch, repo_root, uncommitted,
                commit_ts=gitops.commit_time(branch_tip, cwd=repo_root) if pinned and branch_tip else None,
            )
            idle_seconds = max(0, int(time.time() - activity))
            dirty = len(entries)
        except (gitops.GitError, OSError):
            pass
    idle_text = format_idle(idle_seconds) if idle_seconds is not None else "—"
    return {
        **_review_record(sheet, cfg, repo_root, all_sheets, usage_data, evidence=evidence),
        "denied": denied,
        "outside": outside,
        "uncommitted": uncommitted,
        "dirty": dirty,
        "test_evidence": evidence,
        "idle": idle_text,
        "idle_seconds": idle_seconds,
        "doctor_fails": fails,
        "diffstat": gitops.diff_stat(base, branch_tip, cwd=repo_root) if text_diff and branch_tip else "",
        "conflicts": conflicts,
        "mergeable": mergeable,
        "pending": pending,
        "drift": drift,
    }


def _structured_diffstat(base: str, branch: str, repo_root: Path) -> dict:
    return gitops.structured_diffstat(base, branch, cwd=repo_root)


def _review_info_with_target(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, usage_data: dict | None = None,
    all_sheets: list[Sheet] | None = None, text_diff: bool = True,
    readiness_only: bool = False,
) -> dict:
    """Compute readiness from one pair of commits, retrying a moving snapshot once."""
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    targets = gitops.local_branch_candidates(cfg.target, allow_full_ref=True)
    names = [*targets, *gitops.local_branch_candidates(sheet.branch)]
    for attempt in range(2):
        present = worktree.exists()
        initial = checks.checkout_identity(worktree, repo_root) if present else None
        refs = gitops.local_branch_refs(names, cwd=repo_root)
        target = gitops.unique_branch_ref(targets, refs)
        branch = refs.get(sheet.branch)
        base = target[1] if target else sheet.base
        tip = branch[1] if branch else None
        info = _review_info(
            sheet, cfg, repo_root, usage_data=usage_data, all_sheets=all_sheets,
            text_diff=text_diff, base=base, branch_ref=branch,
            readiness_only=readiness_only,
        )
        info["target"] = cfg.target
        info["target_conflicts"] = []
        info["target_merge_error"] = None
        if not readiness_only and not text_diff and tip:
            info["structured_diffstat"] = _structured_diffstat(base, tip, repo_root)
        if attempt and (not branch or not target):
            break
        if not branch:
            info["doctor_fails"].append(f"[active] {sheet.id} missing or ambiguous task branch")
            info["target_merge_error"] = "cannot resolve local task branch"
            return info
        if not target:
            reason = "ambiguous target" if any(refs.get(t) for t in targets) else "missing local target"
            info["target_merge_error"] = f"{reason} branch {cfg.target!r}"
            return info
        try:
            info["target_conflicts"] = gitops.merge_tree_conflicts(base, tip, cwd=repo_root)
        except (gitops.GitError, OSError) as exc:
            info["target_merge_error"] = str(exc) or "merge-tree failed"

        owners = None
        stable = None
        if (initial and initial.head_branch and sheet.branch == branch[0]
                and targets == (target[0],)):
            stable = checks.local_tips_match(initial.common, branch, target)
        if stable is None:
            # Re-resolve aliases and full-ref alternatives together with ownership.
            owners = {} if present else None
            fresh = gitops.local_branch_refs(names, cwd=repo_root, worktrees=owners)
            stable = fresh.get(sheet.branch) == branch and gitops.unique_branch_ref(targets, fresh) == target
        if worktree.exists() != present:
            continue
        if stable and (not present or checks.checkout_still_matches(
            worktree, repo_root, branch[0], initial, worktrees=owners, allow_git=False,
        )):
            return info
    info["doctor_fails"].append(f"[active] {sheet.id} branch, target or worktree changed during readiness check")
    info["target_conflicts"] = []
    info["target_merge_error"] = "branch or target moved during readiness check"
    return info


def _review_payload(
    sheet: Sheet, cfg: config.Config, repo_root: Path, lang: str,
    *, usage_data: dict | None = None, with_events: bool = False,
    all_sheets: list[Sheet] | None = None,
) -> dict:
    info = _review_info_with_target(
        sheet, cfg, repo_root, usage_data=usage_data, all_sheets=all_sheets, text_diff=False,
    )
    payload = render.build_review_json(info, lang=lang)
    if with_events:
        payload["events"] = info["events"]
    return payload


def _build_review_json(
    sheet: Sheet, cfg: config.Config, repo_root: Path, lang: str = "zh"
) -> str:
    payload = _review_payload(sheet, cfg, repo_root, lang)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)


def _build_review_markdown(
    sheet: Sheet, cfg: config.Config, repo_root: Path, lang: str = "zh"
) -> str:
    return render.render_review(_review_info(sheet, cfg, repo_root), lang=lang)


def cmd_review(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    _require_commits(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)

    if args.peer:
        if args.json:
            raise AtbError("--json is not supported with --peer")
        if args.all_review and args.ids:
            raise AtbError("cannot combine task ids with --all-review")
        if not args.all_review and not args.ids:
            raise AtbError("--peer requires at least one task id or --all-review")

        rows_by_id: dict[str, dict] | None = None
        if args.all_review:
            all_sheets = _load_tasks(repo_root)
            rows, _ = _build_board_rows(all_sheets, cfg, repo_root, lang=lang, for_peer_review=True)
            rows_by_id = {row["id"]: row for row in rows}
            wanted = set(peer_review.select_reviewable_ids(rows))
            sheets = [s for s in all_sheets if s.id in wanted]
        else:
            unique_ids = list(dict.fromkeys(args.ids))
            sheets = [_load_task(repo_root, task_id) for task_id in unique_ids]

        output_text = peer_review.build_peer_review(
            sheets,
            cfg,
            repo_root,
            spec=args.spec,
            result=args.result,
            lang=lang,
            rows_by_id=rows_by_id,
        )
        if args.out:
            try:
                out_path = Path(args.out).expanduser()
                safe_out = storage.prepare_safe_output_path(out_path)
                storage.atomic_write_text(
                    safe_out, output_text + "\n", create_parents=False
                )
            except (OSError, ValueError, RuntimeError) as exc:
                raise AtbError(f"cannot write {args.out}: {exc}") from exc
            print(f"review written to {args.out}")
        else:
            print(output_text)
        return 0

    if args.all_review or args.spec or args.result:
        raise AtbError("--all-review, --spec and --result require --peer")
    if not args.ids:
        raise AtbError("review requires a task id (or use --peer)")
    if len(args.ids) > 1:
        raise AtbError("multiple task ids require --peer")

    task_id = args.ids[0]
    sheet, expected_revision = _load_task_with_revision(repo_root, task_id)
    if sheet.status not in ("doing", "review", "rework"):
        raise AtbError(
            f"task {task_id} has status {sheet.status!r}; "
            "only 'doing', 'review' or 'rework' can be reviewed"
        )
    if not sheet.base or not sheet.branch:
        raise AtbError(f"task {task_id} not started (no base/branch); run 'atb start' first")

    # Build the review first so a failure leaves the status untouched; flip the
    # in-memory status so the sheet header shows the post-review state.
    changed = sheet.status in ("doing", "rework")
    if changed:
        sheet.status = "review"

    safe_out: Path | None = None
    out_path: Path | None = None
    if args.out:
        try:
            out_path = Path(args.out).expanduser()
            safe_out = storage.prepare_safe_output_path(out_path)
            storage._require_plain_dir(safe_out.parent)
        except (OSError, ValueError, RuntimeError) as exc:
            raise AtbError(f"cannot write review output to {args.out}: {exc}") from exc

    if args.json:
        output_text = _build_review_json(sheet, cfg, repo_root, lang=lang)
    else:
        output_text = _build_review_markdown(sheet, cfg, repo_root, lang=lang)

    staged_tmp: Path | None = None
    if safe_out is not None and out_path is not None:
        try:
            staged_tmp = storage.stage_atomic_write_text(
                safe_out, output_text + "\n", create_parents=False
            )
        except (OSError, ValueError) as exc:
            raise AtbError(f"cannot write review output to {out_path}: {exc}") from exc

    try:
        if changed:
            path = _tasks_dir(repo_root) / f"{sheet.id}.md"
            storage.update_task_sheet(path, sheet, expected_revision=expected_revision)

        if staged_tmp is not None and out_path is not None:
            try:
                safe_out = storage.prepare_safe_output_path(out_path)
                storage.replace_atomic(staged_tmp, safe_out)
                staged_tmp = None
            except (OSError, ValueError) as exc:
                raise AtbError(f"cannot write review output to {out_path}: {exc}") from exc
            print(f"review written to {args.out}")
        else:
            print(output_text)
    finally:
        if staged_tmp is not None:
            staged_tmp.unlink(missing_ok=True)
    return 0


# --------------------------------------------------------------------------- #
# rework
# --------------------------------------------------------------------------- #

def cmd_rework(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    sheet, expected_revision = _load_task_with_revision(repo_root, args.id)
    if sheet.status not in ("doing", "review", "rework"):
        raise AtbError(
            f"task {args.id} has status {sheet.status!r}; "
            "only doing/review/rework can be sent to rework"
        )

    note = args.note
    if note.startswith("@"):
        note = _read_bounded_input_file(
            note[1:], label="note file", max_bytes=_MAX_REWORK_NOTE_BYTES
        ).rstrip("\n")
    if not note.strip():
        raise AtbError("rework note must not be empty")

    timestamp = datetime.now(timezone.utc).isoformat()
    sheet.status = "rework"
    sheet.body = append_rework_note(sheet.body, note, timestamp, lang=lang)
    path = _tasks_dir(repo_root) / f"{sheet.id}.md"
    storage.update_task_sheet(path, sheet, expected_revision=expected_revision)
    print(f"rework {sheet.id}: note appended")
    return 0


# --------------------------------------------------------------------------- #
# done
# --------------------------------------------------------------------------- #

def _write_status(repo_root: Path, sheet: Sheet, status: str, *, expected_revision: str) -> None:
    sheet.status = status
    if status == "done":
        sheet.extra["done_at"] = datetime.now(timezone.utc).replace(microsecond=0)
    path = _tasks_dir(repo_root) / f"{sheet.id}.md"
    storage.update_task_sheet(path, sheet, expected_revision=expected_revision)


@gitops.per_worktree()
def _done_blockers(sheet: Sheet, cfg: config.Config, repo_root: Path) -> list[str]:
    """Return the reasons ``done`` must refuse, mirroring ``check`` plus tests."""
    try:
        committed = checks.task_committed(sheet, cfg, repo_root)
    except gitops.GitError as exc:
        return [f"cannot read branch changes ({exc})"]
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    uncommitted: list[str] = []
    blockers: list[str] = []
    if worktree.exists():
        if not (worktree / ".git").exists():
            blockers.append(f"worktree invalid: no Git worktree at {worktree}")
        else:
            try:
                registry = checks.RegisteredWorktrees(repo_root)
                if not registry.contains(worktree.resolve()) or registry.unversioned:
                    blockers.append(f"worktree {worktree} is not a registered Git worktree")
                else:
                    entries, actual_branch, _head = gitops.uncommitted_entries_and_branch(
                        worktree, strict_paths=True
                    )
                    if isinstance(actual_branch, gitops.GitError):
                        blockers.append(f"cannot inspect worktree branch ({actual_branch})")
                    elif actual_branch != sheet.branch:
                        blockers.append(
                            f"worktree is on branch {actual_branch!r}, expected {sheet.branch!r}"
                        )
                    else:
                        uncommitted = [p for _xy, names in entries for p in names]
            except (gitops.GitError, OSError, RuntimeError) as exc:
                blockers.append(f"cannot inspect worktree ({exc})")
    all_paths = list(dict.fromkeys(committed + uncommitted))
    denied, outside = checks.classify_violations(all_paths, sheet.allow, sheet.deny)
    if denied or outside:
        blockers.append("scope violations: " + ", ".join(denied + outside))
    if uncommitted:
        blockers.append("uncommitted changes: " + ", ".join(uncommitted))
    evidence = checks.evaluate_test_evidence(repo_root, cfg, sheet, uncommitted=uncommitted)
    if not evidence["passed"]:
        blockers.append(f"{evidence['reason']}. Run {evidence['next_step']}")
    return blockers


def _done_readiness(
    sheet: Sheet, cfg: config.Config, repo_root: Path, *, lang: str = "zh"
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Readiness ``(blockers, warnings)`` for ``done --merge``.

    Uses the exact same inputs as ``review --json`` (``_review_info`` plus the
    target-conflict probe), so the READY column, review and merge can never
    disagree about what "ready" means. Only target-branch conflicts block;
    overlaps with other active tasks are warnings.
    """
    _, blockers, warnings = render.readiness_from_info(
        _review_info_with_target(sheet, cfg, repo_root, readiness_only=True), lang=lang
    )
    return blockers, warnings


def _format_blockers(blockers: list[dict[str, str]]) -> list[str]:
    return [f"[{item['code']}] {item['message']}" for item in blockers]


def _test_config_hint(
    repo_root: Path, sheet: Sheet, blockers: list[dict[str, str]], *, lang: str = "zh"
) -> str | None:
    """Explain ``test_not_passed`` when the repo may have no test command."""
    if not any(item["code"] == "test_not_passed" for item in blockers):
        return None
    if (sheet.test or "").strip():
        return None
    if checks.last_test_record(repo_root, sheet.id) is not None:
        return None
    if lang == "en":
        return (
            f"{sheet.id} has no test override or recorded test run. "
            f"Run 'atb check {sheet.id} --test' or set test in the task sheet."
        )
    return (
        f"{sheet.id} 的 test 字段为空且从未跑过测试：先运行 "
        f"'atb check {sheet.id} --test'，或在任务单的 test 字段里填写测试命令"
    )


def _report_merge_blockers(
    repo_root: Path,
    sheet: Sheet,
    blockers: list[dict[str, str]],
    *,
    header: str,
    lang: str = "zh",
) -> None:
    """Print a blocker list (warnings only; the merge itself is not stopped)."""
    print(header, file=sys.stderr)
    for line in _format_blockers(blockers):
        print(f"  - {line}", file=sys.stderr)
    hint = _test_config_hint(repo_root, sheet, blockers, lang=lang)
    if hint:
        print(f"  Hint: {hint}" if lang == "en" else f"  提示：{hint}", file=sys.stderr)


@gitops.per_worktree()
def cmd_done(args: argparse.Namespace) -> int:
    if args.reviewed is not None and args.force:
        raise AtbError(
            "--reviewed and --force cannot be used together "
            "(conflicting semantics: --reviewed enforces all checks while --force skips them)"
        )
    if args.reviewed is not None and not args.reviewed.strip():
        raise AtbError("--reviewed requires a verdict file path")
    if args.clean and not args.merge:
        raise AtbError("--clean can only be used together with --merge")
    if args.push and not args.merge:
        raise AtbError("--push can only be used together with --merge")

    board_root = config.find_board_root()
    _require_initialized(board_root)
    _require_commits(board_root)
    cfg = config.load_config(board_root)
    lang = config.resolve_lang(args.lang, cfg)
    if "push_after_done" in cfg.extra:
        print(
            "warning: push_after_done in .taskboard/config.toml is deprecated and ignored; "
            "pass --push explicitly",
            file=sys.stderr,
        )
    sheet, expected_revision = _load_task_with_revision(board_root, args.id)

    reviewed_ref: str | None = None
    if args.reviewed is not None:
        if sheet.status not in ("doing", "review"):
            raise AtbError(
                f"task {args.id} has status {sheet.status!r}; "
                "only 'doing' or 'review' can be finished with --reviewed"
            )
        verdict = review_verdict.parse_verdict_file(args.reviewed, sheet.id)
        if not verdict.found:
            raise CheckError(
                f"task {sheet.id} not found in verdict file {args.reviewed}"
            )
        if not verdict.verdict_line:
            raise CheckError(
                f"no verdict line found for {sheet.id} in {args.reviewed}\n"
                f"  found heading: {verdict.heading_line}"
            )
        if not verdict.mergeable:
            raise CheckError(
                f"verdict for {sheet.id} in {args.reviewed} is not mergeable:\n"
                f"  {verdict.verdict_line}"
            )
        reviewed_ref = review_verdict.format_reviewed_ref(
            args.reviewed, verdict.post_commit
        )
    elif sheet.status == "review":
        pass
    elif sheet.status == "doing" and args.force:
        print(
            f"warning: task {args.id} is still 'doing'; continuing because of --force",
            file=sys.stderr,
        )
    else:
        hint = ""
        if sheet.status in ("doing", "rework"):
            hint = f"; run 'atb review {args.id}' first"
        raise AtbError(
            f"task {args.id} has status {sheet.status!r}; "
            f"only 'review' can be done (--force allows 'doing'){hint}"
        )

    if not sheet.base or not sheet.branch:
        raise AtbError(f"task {args.id} not started (no base/branch)")

    if not args.merge:
        blockers = _done_blockers(sheet, cfg, board_root)
        if blockers:
            raise CheckError("cannot mark done: " + "; ".join(blockers))
        if reviewed_ref is not None:
            sheet.reviewed = reviewed_ref
        _write_status(board_root, sheet, "done", expected_revision=expected_revision)
        print(f"marked {sheet.id} done; merge branch {sheet.branch!r} yourself (never pushed)")
        print(f"task sheet updated; commit it yourself (not auto-committed)")
        return 0

    checkout_root = config.find_repo_root()
    try:
        same_as_board = os.path.samefile(checkout_root, board_root)
    except OSError:
        same_as_board = False
    if not gitops.is_main_worktree(checkout_root) or not same_as_board:
        raise AtbError("--merge must be run from the main worktree")
    if args.clean:
        worktree = checks.resolve_worktree(cfg, sheet, repo_root=board_root)
        if not worktree.exists():
            raise AtbError(f"cannot clean {sheet.id}: worktree does not exist ({worktree})")
        if _same_directory(checkout_root, worktree):
            raise AtbError("refusing to remove the invoking checkout")

    # --merge readiness: same evaluate_readiness as `review --json`.
    # Nothing is written or merged when the task is blocked; --force overrides
    # (and lists what it ignored), and require_ready_for_done = false downgrades
    # the refusal to a warning.
    task_head = gitops.rev_parse(f"refs/heads/{sheet.branch}", cwd=checkout_root)
    merge_blockers, merge_warnings = _done_readiness(sheet, cfg, board_root, lang=lang)
    for warning in merge_warnings:
        print(("Warning: " if lang == "en" else "提示：") + warning["message"], file=sys.stderr)
    if merge_blockers:
        if args.force:
            _report_merge_blockers(
                board_root, sheet, merge_blockers, lang=lang,
                header="Ignored blockers (--force):" if lang == "en" else "已忽略的 blocker（--force）：",
            )
        elif cfg.require_ready_for_done or reviewed_ref is not None:
            lines = "\n".join(
                f"  - {line}" for line in _format_blockers(merge_blockers)
            )
            message = (
                f"task {args.id} is not ready; refusing to merge "
                f"(--force ignores this):\n{lines}"
            )
            hint = _test_config_hint(board_root, sheet, merge_blockers, lang=lang)
            if hint:
                message += f"\n  Hint: {hint}" if lang == "en" else f"\n  提示：{hint}"
            raise CheckError(message)
        else:
            _report_merge_blockers(
                board_root, sheet, merge_blockers, lang=lang,
                header="warning: task is not ready "
                       "(require_ready_for_done = false); merging anyway:",
            )

    # --merge preconditions
    target_branch = cfg.target.removeprefix("refs/heads/")
    current = gitops.current_branch(cwd=checkout_root)
    if current != target_branch:
        raise AtbError(
            f"--merge requires the current branch to be {target_branch!r} "
            f"(currently on {current!r})"
        )

    push_target = None
    push_url = None
    push_rewrites = None
    if args.push and not args.no_push:
        push_target = gitops.push_target(cfg.target, cwd=checkout_root)
        push_url = gitops._single_push_url_bytes(push_target[0], cwd=checkout_root)
        push_rewrites = gitops._url_rewrite_snapshot(checkout_root)
    target_head = gitops.rev_parse(f"refs/heads/{target_branch}", cwd=checkout_root)
    merge_files = gitops.changed_files(target_head, task_head, cwd=checkout_root)
    dirty = gitops.uncommitted_files(checkout_root)
    overlap = sorted(set(merge_files) & set(dirty))
    if overlap:
        raise AtbError(
            "merge would overwrite uncommitted files: " + ", ".join(overlap)
        )

    message = config.format_merge_message(
        cfg.merge_message, branch=sheet.branch, task_id=sheet.id, title=sheet.title
    )
    # Only previously reported blockers can have been explicitly overridden.
    # Merge the checked object, so a racing branch update cannot slip through.
    evidence = checks.evaluate_test_evidence(board_root, cfg, sheet)
    if evidence["current_head"] != task_head:
        raise CheckError(f"task HEAD changed during readiness checks. Run atb check {sheet.id} --test")
    if not evidence["passed"] and not any(b["code"] == "test_not_passed" for b in merge_blockers):
        raise CheckError(f"cannot merge: {evidence['reason']}. Run {evidence['next_step']}")
    _check_task_revision(board_root, sheet.id, expected_revision)
    proc = gitops.merge_no_ff(task_head, message, cwd=checkout_root)
    if proc.returncode != 0:
        gitops.merge_abort(cwd=checkout_root)
        raise CheckError(
            f"merge of {sheet.branch!r} into {cfg.target!r} failed (conflict?); aborted"
        )

    pushed = False
    if push_target:
        remote, destination = push_target
        merge_oid = gitops.verified_merge_oid(target_head, task_head, cwd=checkout_root)
        refspec = f"{merge_oid}:refs/heads/{destination}"
        _check_task_revision(board_root, sheet.id, expected_revision)
        if not gitops.head_matches(target_branch, merge_oid, cwd=checkout_root):
            raise CheckError("target changed after merge; refusing to push")
        push_proc = gitops.push(
            remote,
            refspec,
            cwd=checkout_root,
            expected_url=push_url,
            expected_rewrites=push_rewrites,
            verify_target=(target_branch, remote, destination),
        )
        if push_proc.returncode != 0:
            detail = push_proc.stderr.strip() or "push rejected"
            raise CheckError(
                f"push of {cfg.target!r} to {remote!r} failed; merge kept — "
                f"run 'git pull --rebase' then push again, or handle manually "
                f"({detail})"
            )
        pushed = True
        if not gitops.head_matches(target_branch, merge_oid, cwd=checkout_root):
            raise CheckError(
                f"pushed {merge_oid} to {remote}/{destination} but local target changed; "
                f"leaving {sheet.id} unchanged"
            )

    if args.clean:
        _check_task_revision(board_root, sheet.id, expected_revision)
        if not worktree.exists():
            raise AtbError(f"cannot clean {sheet.id}: worktree does not exist ({worktree})")
        if _same_directory(checkout_root, worktree):
            raise AtbError("refusing to remove the invoking checkout")
        gitops.worktree_remove(worktree, cwd=checkout_root)  # refuses when dirty
        gitops.branch_delete(sheet.branch, cwd=checkout_root)  # -d only

    if reviewed_ref is not None:
        sheet.reviewed = reviewed_ref
    _write_status(board_root, sheet, "done", expected_revision=expected_revision)
    print(f"merged {sheet.branch!r} into {cfg.target} with --no-ff")
    if pushed:
        print(f"pushed {cfg.target!r}; marked {sheet.id} done")
    else:
        print(f"marked {sheet.id} done; task sheet updated — commit it yourself (not pushed)")
    return 0


# --------------------------------------------------------------------------- #
# board
# --------------------------------------------------------------------------- #

def cmd_board(args: argparse.Namespace) -> int:
    if args.stall < 1:
        raise AtbError("--stall must be at least 1 minute")
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    sheets = _load_tasks(repo_root)
    rows, conflicts = _build_board_rows(
        sheets, cfg, repo_root, lang=lang, need_conflicts=True,
    )
    for row in rows:
        row["idle_text"] = (
            format_idle(row["idle_seconds"])
            if row["idle_seconds"] is not None
            else "—"
        )

    summary = {status: 0 for status in STATUSES}
    for row in rows:
        if row["status"] in summary:
            summary[row["status"]] += 1

    upstream_text = _format_upstream(
        gitops.upstream_status(cfg.target, cwd=repo_root), lang=lang
    )

    html_text = render.render_board_html(
        rows, summary, conflicts, stall_minutes=args.stall, lang=lang,
        upstream_text=upstream_text,
    )
    try:
        out_path = Path(args.html).expanduser()
        safe_out = storage.prepare_safe_output_path(out_path)
        storage.atomic_write_text(safe_out, html_text, create_parents=False)
    except (OSError, ValueError, RuntimeError) as exc:
        raise AtbError(f"cannot write board to {args.html}: {exc}") from exc
    print(f"board written to {args.html}")
    return 0


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #

DISPATCH_STATUSES = ("todo", "doing", "rework")


def _dispatch_message(repo_root: Path, sheet: Sheet, lang: str, *, pin_zh: bool = False) -> str:
    repo = prompts.inline_code(prompts.location(str(repo_root)))
    if lang == "en":
        if sheet.status == "rework":
            return (
                f"{sheet.id} was sent back. Run {repo}, then "
                f"`atb prompt {sheet.id} --lang en`; "
                f'the "Rework" section at the top is what to change. '
                f"Reply in English; do not push or merge when done."
            )
        if sheet.status == "todo":
            return (
                f"Run {repo}, then `atb start {sheet.id}`, "
                f"then run `atb prompt {sheet.id} --lang en` and follow the handoff. "
                f"Reply in English; do not push or merge when done."
            )
        return (
            f"Run {repo}, then `atb prompt {sheet.id} --lang en` and follow the handoff. "
            "Reply in English; do not push or merge when done."
        )
    prompt = f"atb prompt {sheet.id}" + (" --lang zh" if pin_zh else "")
    if sheet.status == "rework":
        return (
            f'{sheet.id} 被打回了，请执行 {repo}，再运行 '
            f'{prompt}，'
            f'最前面的"返工"小节就是要改的内容。全程中文，完成后不要 push、不要合并。'
        )
    start = f"，再运行 atb start {sheet.id}" if sheet.status == "todo" else ""
    return f"请执行 {repo}{start}，再运行 {prompt}，按交接文本执行。全程中文，完成后不要 push、不要合并。"


def cmd_dispatch(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    sheets = _load_tasks(repo_root)
    active = [s for s in sheets if s.status in DISPATCH_STATUSES]
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    lint_result, lint_blocked = _preflight_lint(repo_root, cfg, active, args)
    if lint_blocked:
        return 1

    grouped: dict[str, list[dict]] = {}
    for sheet in active:
        group_name = sheet.window or sheet.agent or "(unknown)"
        grouped.setdefault(group_name, []).append({
            "id": sheet.id,
            "title": sheet.title,
            "agent": sheet.agent,
            "status": sheet.status,
            "window": sheet.window,
            "message": _dispatch_message(repo_root, sheet, lang, pin_zh=args.lang == "zh" or cfg.lang != "zh"),
        })

    groups = [{"name": name, "tasks": grouped[name]} for name in sorted(grouped)]
    project = repo_root.name

    if args.json:
        output = json.dumps(
            {"project": project, "groups": groups, "lint": lint_result},
            ensure_ascii=False, indent=2,
        )
    else:
        output = render.render_dispatch(project, groups, lang=lang)

    if getattr(args, "copy", False):
        confirm = (
            f"Copied dispatch checklist ({len(output):,} chars)"
            if lang == "en"
            else f"已复制派活清单（{len(output):,} 字）"
        )
        _copy_or_print(output, confirm_msg=confirm, lang=lang)
    else:
        print(output)
    return 0


# --------------------------------------------------------------------------- #
# gc
# --------------------------------------------------------------------------- #

@gitops.per_worktree()
def cmd_gc(args: argparse.Namespace) -> int:
    if args.foreign:
        if args.ids:
            print("error: gc --foreign does not accept task ids", file=sys.stderr)
            return 2
        if args.include_unmerged:
            print(
                "error: --include-unmerged is for task gc; foreign gc never "
                "deletes unmerged branches",
                file=sys.stderr,
            )
            return 2
        repo_root = (
            Path(args.repo).expanduser().resolve()
            if args.repo
            else config.find_repo_root()
        )
        try:
            entries = gitops.worktree_list(cwd=repo_root)
        except (gitops.GitError, OSError) as exc:
            print(f"error: not a git repository: {exc}", file=sys.stderr)
            return 2
        if not entries:
            print("error: repository has no worktrees", file=sys.stderr)
            return 2
        target = args.target or gc.detect_default_branch(repo_root)
        if not target:
            print(
                "error: cannot determine the default branch; pass --target",
                file=sys.stderr,
            )
            return 2
        try:
            gitops.rev_parse(target, cwd=repo_root)
        except gitops.GitError as exc:
            print(f"error: unknown target branch {target!r}: {exc}", file=sys.stderr)
            return 2
        result, exit_code = gc.run_foreign_gc(
            repo_root,
            target,
            ignore_untracked=args.ignore_untracked,
            apply=args.apply,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(gc.render_foreign_gc(result))
        return exit_code

    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    _require_commits(repo_root)
    cfg = config.load_config(repo_root)
    for task_id in args.ids:
        _load_task(repo_root, task_id)
    sheets = _load_tasks(repo_root)
    checkout_root = config.find_repo_root()
    result, exit_code = gc.run_gc(
        repo_root,
        cfg,
        sheets,
        invoking_root=checkout_root,
        task_ids=args.ids or None,
        apply=args.apply,
        include_unmerged=args.include_unmerged,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(gc.render_gc(result))
    return exit_code


# --------------------------------------------------------------------------- #
# watch
# --------------------------------------------------------------------------- #

WATCH_STALL_STATUSES = ("doing", "rework")


def _watch_activity(cfg, sheet, repo_root, tip, commit_ts=None):
    """Retain the exact wall-clock activity time alongside integer idle seconds."""
    if tip is None:
        return None, None, None
    worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
    if not (worktree / ".git").exists():
        return None, None, None
    try:
        entries = gitops.uncommitted_entries(worktree)
        paths = [path for _status, ps in entries for path in ps]
        activity = _last_activity(
            worktree, sheet.branch, repo_root, paths, commit_ts=commit_ts
        )
        return len(entries), max(0, int(time.time() - activity)), float(activity)
    except (gitops.GitError, OSError):
        return None, None, None


def _watch_sheets(repo_root: Path):
    """Keep enumeration and sheet reads relative to the same checked directory."""
    try:
        with _fingerprint.board_directory(_tasks_dir(repo_root)) as tasks:
            for name in tasks.names():
                if not _fingerprint.is_markdown_filename(name):
                    continue
                try:
                    raw = _fingerprint.read_regular_file(tasks, name)
                    sheet = parse(raw.decode("utf-8"))
                except (AtbError, ValueError, OSError, RecursionError):
                    sheet = None
                yield Path(name).stem, sheet
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read .taskboard/tasks: {exc}") from exc


def _watch_scan(
    repo_root: Path, cfg, *, use_snapshot: bool = True
) -> tuple[dict[str, dict], set[str]]:
    """Snapshot each task plus the ids whose sheets failed to parse.

    Reading only refs and task sheets; never fetches or writes anything.
    """
    snapshot: dict[str, dict] = {}
    failed: set[str] = set()
    branches = (
        _branch_snapshot(cfg, repo_root, ahead_behind=False) if use_snapshot else None
    )
    has_runs_dir = (repo_root / ".taskboard" / "runs").is_dir()
    for task_id, sheet in _watch_sheets(repo_root):
        if sheet is None:
            failed.add(task_id)
            continue
        if branches is not None:
            entry = branches.get(sheet.branch)
            tip = entry["tip"] if entry else None
            commit_ts = entry["committer_time"] if entry else None
        else:
            tip = None
            commit_ts = None
            if sheet.branch and gitops.branch_exists(sheet.branch, cwd=repo_root):
                try:
                    tip = gitops.rev_parse(f"refs/heads/{sheet.branch}", cwd=repo_root)
                except gitops.GitError:
                    tip = None
        if sheet.status in checks.ACTIVE_STATUSES:
            dirty, idle, activity_ts = _watch_activity(
                cfg, sheet, repo_root, tip, commit_ts=commit_ts
            )
        else:
            dirty = idle = activity_ts = None
        last_run = checks.last_test_record(repo_root, task_id) if has_runs_dir else None
        last_test = (
            (
                str(last_run.get("timestamp") or ""),
                last_run.get("exit_code"),
                checks._failure_reason(last_run),
            )
            if last_run is not None
            else None
        )
        snapshot[task_id] = {
            "branch": sheet.branch,
            "status": sheet.status,
            "title": sheet.title,
            "tip": tip,
            "dirty": dirty,
            "idle": idle,
            "activity_ts": activity_ts,
            "last_test": last_test,
        }
    return snapshot, failed


_DEFAULT_WATCH_SCAN = _watch_scan


def _change(task_id, kind, text, *, source=None, target=None):
    return {"id": task_id, "kind": kind, "from": source, "to": target, "text": text}


def _stall_due(state: dict, threshold: float, *, elapsed: float | None = None) -> bool:
    activity_ts = state.get("activity_ts")
    if (
        isinstance(activity_ts, (int, float))
        and not isinstance(activity_ts, bool)
        and math.isfinite(activity_ts)
    ):
        return time.time() - activity_ts >= threshold
    # A legacy row may have lost up to a second to integer truncation.
    # Use that margin only to request a scan, never to report a stall.
    margin = 0 if elapsed is None else max(0.0, elapsed) + 1.0
    return state["idle"] is not None and state["idle"] + margin >= threshold


def _stall_changes(
    snapshot: dict,
    stall_seconds,
    reported: set[str],
    *,
    skip_ids: set[str] | None = None,
    lang: str = "zh",
) -> list[dict]:
    if stall_seconds is None:
        return []
    changes: list[dict] = []
    for task_id in sorted(snapshot):
        if skip_ids and task_id in skip_ids:
            continue
        state = snapshot[task_id]
        if task_id in reported:
            continue
        if state["status"] not in WATCH_STALL_STATUSES:
            continue
        if not _stall_due(state, stall_seconds):
            continue
        idle = state.get("idle")
        if idle is None:
            activity_ts = state.get("activity_ts")
            if (
                isinstance(activity_ts, (int, float))
                and not isinstance(activity_ts, bool)
                and math.isfinite(activity_ts)
            ):
                idle = max(0, int(time.time() - activity_ts))
        dirty = state["dirty"] if state["dirty"] is not None else 0
        minutes = stall_seconds / 60
        changes.append(_change(
            task_id, "stall",
            f"{task_id} idle for {format_idle(idle)} "
            f"(threshold {minutes:g} min, {dirty} uncommitted files)" if lang == "en" else
            f"{task_id} 已 {format_idle(idle)} 无活动"
            f"（阈值 {minutes:g} 分钟，未提交 {dirty} 个文件）",
            target=idle,
        ))
        reported.add(task_id)
    return changes


def _ready_eligible(state: dict | None, tip: str) -> bool:
    return bool(
        state
        and tip
        and state["tip"] == tip
        and state["status"] in watch.WATCH_ACTIVE_STATUSES
    )


def _ready_poll_needed(state: dict | None, tip: str) -> bool:
    # Only tasks with a live checked-out worktree (dirty is not None) need
    # active polling to notice unstaged cleanups; a missing worktree appearing
    # later already modifies .git/worktrees/ and wakes the fingerprint.
    return _ready_eligible(state, tip) and state is not None and state.get("dirty") is not None


def _watch_changes(
    old: dict, new: dict, repo_root: Path, *,
    stall_seconds, activity: bool, reported_stall: set[str],
    known_ids: set[str] | None = None,
    reported_ready: set[tuple[str, str]] | None = None,
    pending_ready: dict[str, str] | None = None,
    reported_test_fail: set[tuple[str, str]] | None = None,
    failed_ids: set[str] | None = None,
    lang: str = "zh",
    subjects: dict[str, str] | None = None,
) -> list[dict]:
    en = lang == "en"
    changes: list[dict] = []
    if pending_ready is not None:
        for task_id, tip in list(pending_ready.items()):
            if not _ready_eligible(new.get(task_id), tip):
                del pending_ready[task_id]
    for task_id in sorted(set(new) - set(old) - (known_ids or set())):
        changes.append(_change(
            task_id, "new_task", f"{task_id} new task" if en else f"{task_id} 新增任务",
            target=new[task_id]["status"],
        ))
    for task_id in sorted(set(old) & set(new)):
        before, after = old[task_id], new[task_id]
        if before["status"] != after["status"]:
            changes.append(_change(
                task_id, "status",
                f"{task_id} {before['status']} → {after['status']}",
                source=before["status"], target=after["status"],
            ))
        has_new_commit = False
        if before["tip"] and after["tip"] and before["tip"] != after["tip"]:
            try:
                ahead, behind = gitops.rev_list_count(
                    before["tip"], after["tip"], cwd=repo_root
                )
            except gitops.GitError:
                ahead, behind = 0, 1
            if behind == 0:
                if ahead > 0:
                    has_new_commit = True
                    changes.append(_change(
                        task_id, "commits",
                        f"{task_id} {ahead} new commits ({after['tip'][:7]})" if en else
                        f"{task_id} 新提交 {ahead} 个（{after['tip'][:7]}）",
                        source=before["tip"], target=after["tip"],
                    ))
            else:
                changes.append(_change(
                    task_id, "branch_rewritten",
                    f"{task_id} branch rewritten ({before['tip'][:7]} → {after['tip'][:7]})" if en else
                    f"{task_id} 分支被改写（{before['tip'][:7]} → {after['tip'][:7]}）",
                    source=before["tip"], target=after["tip"],
                ))
        elif before["tip"] and not after["tip"]:
            changes.append(_change(
                task_id, "branch_deleted", f"{task_id} branch deleted" if en else f"{task_id} 分支已删除",
                source=before["tip"],
            ))
        has_pending_commit = (
            pending_ready is not None and pending_ready.get(task_id) == after["tip"]
        )
        awaiting_ready = (
            (has_new_commit or has_pending_commit)
            and _ready_eligible(after, after["tip"])
            and (reported_ready is None or (task_id, after["tip"]) not in reported_ready)
        )
        if awaiting_ready and after["dirty"] == 0:
            rev = after["tip"]
            if subjects is not None and rev in subjects:
                subject = subjects[rev]
            else:
                subject = watch.commit_subject(rev, repo_root)
                if subjects is not None:
                    subjects[rev] = subject
            ready_detail = (
                rev[:7] + (": " if en else "：") + subject if subject else rev[:7]
            )
            changes.append(_change(
                task_id, "ready",
                f"{task_id} ready for review ({ready_detail})" if en else f"{task_id} 可审（{ready_detail}）",
                source=before["tip"], target=after["tip"],
            ))
            if reported_ready is not None:
                reported_ready.add((task_id, after["tip"]))
            if pending_ready is not None:
                pending_ready.pop(task_id, None)
        elif awaiting_ready and pending_ready is not None:
            pending_ready[task_id] = after["tip"]
        if (
            activity
            and before["dirty"] is not None
            and after["dirty"] is not None
            and before["dirty"] != after["dirty"]
        ):
            changes.append(_change(
                task_id, "activity",
                f"{task_id} uncommitted changes {before['dirty']} → {after['dirty']}" if en else
                f"{task_id} 未提交改动 {before['dirty']} → {after['dirty']}",
                source=before["dirty"], target=after["dirty"],
            ))
        after_test = after.get("last_test")
        before_test = before.get("last_test")
        if after_test is not None and after_test != before_test:
            after_ts = after_test[0]
            after_code = after_test[1] if len(after_test) > 1 else None
            if len(after_test) > 2:
                after_reason = after_test[2]
            elif after_code is not None and (
                isinstance(after_code, bool) or not isinstance(after_code, int) or after_code != 0
            ):
                after_reason = "last test run did not pass"
            else:
                after_reason = None
            if (
                after_reason is not None
                and (reported_test_fail is None or (task_id, after_ts) not in reported_test_fail)
            ):
                detail = (
                    f"exit {after_code}"
                    if isinstance(after_code, int)
                    and not isinstance(after_code, bool)
                    and after_code != 0
                    else after_reason
                )
                changes.append(_change(
                    task_id, "test_fail",
                    f"{task_id} tests failed ({detail})" if en else f"{task_id} 测试失败（{detail}）",
                    source=before_test[1] if before_test and len(before_test) > 1 else None,
                    target=after_code,
                ))
                if reported_test_fail is not None:
                    reported_test_fail.add((task_id, after_ts))
    changes.extend(
        _stall_changes(new, stall_seconds, reported_stall, skip_ids=failed_ids, lang=lang)
    )
    return changes


def _watch_report(
    args: argparse.Namespace,
    changes: list[dict],
    *,
    snapshot: dict[str, dict] | None = None,
    repo_root: Path | None = None,
    notify_on: set[str] | None = None,
    streaming: bool = False,
    subjects: dict[str, str] | None = None,
) -> int:
    if args.json:
        payload = {"changed": True, "changes": changes, "timeout": False}
        if streaming:
            print(json.dumps(payload, ensure_ascii=False), flush=True)
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    else:
        for change in changes:
            print(change["text"], flush=True)
    if getattr(args, "notify", False):
        notify_items = list(changes)
        if notify_on and "review" in notify_on:
            for change in changes:
                if change.get("kind") == "status" and change.get("to") == "review":
                    notify_items.append({**change, "kind": "review"})
        watch.notify_changes(
            notify_items,
            snapshot=snapshot,
            repo_root=repo_root,
            notify_on=notify_on,
            lang=getattr(args, "lang", "zh"),
            subjects=subjects,
        )
    return 0


def _watch_timeout(args: argparse.Namespace, *, streaming: bool = False) -> int:
    if args.json:
        print(json.dumps(
            {"changed": False, "changes": [], "timeout": True},
            ensure_ascii=False, indent=None if streaming else 2,
        ), flush=True)
    else:
        print("No changes" if getattr(args, "lang", None) == "en" else "无变化")
    return 3


@gitops.per_worktree()
def cmd_watch(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = _fingerprint.safe_load_config(repo_root)
    explicit_lang = args.lang
    notify_on = watch.parse_notify_on(getattr(args, "notify_on", watch.DEFAULT_NOTIFY_ON))
    interval = args.interval
    loop_mode = bool(getattr(args, "loop", False))
    stall_seconds = args.stall * 60 if args.stall is not None else None
    deadline = time.monotonic() + args.timeout if args.timeout is not None else None

    trusted_git = _fingerprint.resolve_trusted_git(repo_root)
    full_interval = max(interval * 10.0, 30.0)

    # Discover branches before the first Git snapshot. Sampling after it could
    # hide a concurrent update to a loose ref until the periodic full scan.
    monitored_branches = {s.branch for _, s in _watch_sheets(repo_root) if s and s.branch}

    def sample(target_cfg):
        return _fingerprint.repo_fingerprint(
            repo_root, target_cfg, trusted_git=trusted_git, extra_refs=monitored_branches,
        )

    cfg, last_fp, _ = _fingerprint.reload_after_sample(
        repo_root, cfg, sample(cfg), sample, _fingerprint.safe_load_config,
    )
    args.lang = config.resolve_lang(explicit_lang, cfg)
    baseline, failed = _watch_scan(repo_root, cfg)
    last_full_scan = time.monotonic()
    failure_counts = {task_id: 1 for task_id in failed}
    reported_stall: set[str] = set()
    reported_ready: set[tuple[str, str]] = set()
    reported_test_fail: set[tuple[str, str]] = set()
    pending_ready: dict[str, str] = {}
    reported_error: set[str] = set()
    # Sheets that exist at start (even if unparsable then) are not "new" later.
    known_ids: set[str] = set(baseline) | set(failed)
    any_reported = False

    # Report tasks that are already stalled when the watch starts (immediately).
    immediate = _stall_changes(baseline, stall_seconds, reported_stall, lang=args.lang)
    if immediate:
        _watch_report(
            args, immediate,
            snapshot=baseline, repo_root=repo_root, notify_on=notify_on,
            streaming=loop_mode,
        )
        any_reported = True
        if not loop_mode:
            return 0

    previous = baseline

    def timed_out() -> int:
        if loop_mode and any_reported:
            return 0
        return _watch_timeout(args, streaming=loop_mode)

    try:
        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return timed_out()
                wait = min(interval, remaining)
            else:
                wait = interval
            time.sleep(wait)

            monitored_branches = {s["branch"] for s in previous.values() if s.get("branch")}
            # Keep the pre-scan sample so writes during collection wake the next tick.
            fp_before = sample(cfg)
            # Recompute elapsed and stall eligibility AFTER sampling so a stall
            # threshold crossed during fingerprint collection is never missed.
            elapsed = time.monotonic() - last_full_scan
            can_skip = (
                _watch_scan is _DEFAULT_WATCH_SCAN
                and not failed and not args.activity
                and not any(
                    _ready_poll_needed(previous.get(task_id), tip)
                    for task_id, tip in pending_ready.items()
                )
                and elapsed < full_interval
                and (stall_seconds is None or not any(
                    task_id not in reported_stall
                    and state["status"] in WATCH_STALL_STATUSES
                    and _stall_due(state, stall_seconds, elapsed=elapsed)
                    for task_id, state in previous.items()
                ))
            )
            if can_skip and fp_before is not None and fp_before == last_fp:
                continue  # The loop checks the deadline before sleeping again.

            cfg, fp_before, _ = _fingerprint.reload_after_sample(
                repo_root, cfg, fp_before, sample, _fingerprint.safe_load_config,
            )
            args.lang = config.resolve_lang(explicit_lang, cfg)
            current, failed = _watch_scan(repo_root, cfg)
            last_fp = fp_before
            last_full_scan = time.monotonic()
            # A sheet that fails to parse this round keeps its last known state,
            # so it is neither dropped nor later re-reported as a new task.
            for task_id in failed:
                if task_id in previous:
                    current[task_id] = previous[task_id]
            for task_id in list(failure_counts):
                if task_id not in failed:
                    failure_counts.pop(task_id, None)
            for task_id in failed:
                failure_counts[task_id] = failure_counts.get(task_id, 0) + 1

            subjects: dict[str, str] = {}
            changes = _watch_changes(
                previous, current, repo_root,
                stall_seconds=stall_seconds,
                activity=args.activity,
                reported_stall=reported_stall,
                known_ids=known_ids,
                reported_ready=reported_ready,
                pending_ready=pending_ready,
                reported_test_fail=reported_test_fail,
                failed_ids=failed, lang=args.lang,
                subjects=subjects,
            )
            known_ids.update(current)
            for task_id in sorted(failed):
                if failure_counts.get(task_id, 0) >= 3 and task_id not in reported_error:
                    changes.append(_change(
                        task_id, "sheet_error",
                        f"{task_id} cannot parse task sheet" if args.lang == "en" else f"{task_id} 任务单无法解析",
                    ))
                    reported_error.add(task_id)

            if changes:
                _watch_report(
                    args, changes,
                    snapshot=current, repo_root=repo_root, notify_on=notify_on,
                    streaming=loop_mode, subjects=subjects,
                )
                any_reported = True
                if not loop_mode:
                    return 0
            previous = current
            if deadline is not None and time.monotonic() >= deadline:
                return timed_out()
    except KeyboardInterrupt:
        return 0


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #

def cmd_doctor(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    result, exit_code = doctor.run_doctor(repo_root, include_perf=getattr(args, "perf", False))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(doctor.render_doctor(result))
    return exit_code


# --------------------------------------------------------------------------- #
# lint
# --------------------------------------------------------------------------- #

def cmd_lint(args: argparse.Namespace) -> int:
    return _run_report_command(args, "lint", _lint)


def _lint(args: argparse.Namespace, fmt: str) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    sources = {} if fmt in ("github", "sarif") else None
    invalid_files = []
    if args.ids:
        sheets = [_load_task_with_revision(repo_root, task_id, sources=sources)[0] for task_id in args.ids]
        all_sheets = _load_tasks(repo_root)
    else:
        all_sheets = _load_tasks(repo_root, invalid_files=invalid_files, sources=sources)
        sheets = [s for s in all_sheets if s.status == "todo"]
    all_known_ids = {s.id for s in all_sheets} | set(load_archived_statuses(repo_root))
    result, exit_code = lint.run_lint(
        repo_root,
        sheets,
        all_known_ids=all_known_ids, sources=sources, invalid_files=invalid_files,
        id_prefix=cfg.id_prefix, lang=config.resolve_lang(args.lang, cfg),
    )
    if fmt != "text":
        _print_report("lint", fmt, result)
    else:
        print(lint.render_lint(result))
    return exit_code


# --------------------------------------------------------------------------- #
# log
# --------------------------------------------------------------------------- #

def cmd_log(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    _require_commits(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    sheet = _load_task(repo_root, args.id)
    payload = history.collect_task_history(
        repo_root, cfg, sheet, verbose=args.verbose, lang=lang
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(history.render_task_history(payload, verbose=args.verbose, lang=lang))
    return 0


# --------------------------------------------------------------------------- #
# note
# --------------------------------------------------------------------------- #

def _render_note_line(note: dict[str, str], lang: str) -> str:
    stamp = note.get("timestamp", "")
    parsed = None
    raw = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
    try:
        parsed = datetime.fromisoformat(raw).astimezone()
    except (ValueError, OverflowError, OSError):
        parsed = None
    when = parsed.strftime("%Y-%m-%d %H:%M") if parsed is not None else stamp
    by = note.get("by") or "—"
    lines = note.get("text", "").splitlines() or [""]
    label = "备注" if lang != "en" else "note"
    out = [f"{when}  {label}（{by}）：{lines[0]}" if lang != "en"
           else f"{when}  {label} ({by}): {lines[0]}"]
    out.extend(f"    {line}" for line in lines[1:])
    return "\n".join(out)


def cmd_note(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    sheet = _load_task(repo_root, args.id)  # missing task -> AtbError

    if args.text is None:
        stored = notes.load_notes(repo_root, sheet.id)
        if args.json:
            print(json.dumps(
                {"id": sheet.id, "notes": stored},
                ensure_ascii=False, indent=2,
            ))
            return 0
        if not stored:
            print("（无备注）" if lang != "en" else "(no notes)")
            return 0
        print("\n".join(_render_note_line(note, lang) for note in stored))
        return 0

    text = args.text
    if text.startswith("@"):
        text = _read_body_argument(text)
    by = args.by or sheet.agent or "unknown"
    record = notes.append_note(repo_root, sheet.id, text, by)
    if args.json:
        print(json.dumps(
            {"id": sheet.id, **record}, ensure_ascii=False, indent=2
        ))
    elif lang == "en":
        print(f"noted {sheet.id} ({record['by']})")
    else:
        print(f"已记录 {sheet.id} 的备注（{record['by']}）")
    return 0


# --------------------------------------------------------------------------- #
# stats
# --------------------------------------------------------------------------- #

def _parse_since(value: str) -> float:
    """Turn ``YYYY-MM-DD`` into a unix timestamp at local midnight."""
    try:
        naive = datetime.strptime(value, "%Y-%m-%d")
        return naive.astimezone().timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        raise AtbError(
            f"invalid --since {value!r}: expected YYYY-MM-DD"
        ) from exc


def cmd_stats(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    sheets = _load_tasks(repo_root)
    since = _parse_since(args.since) if args.since else None
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    summary, budget_entries = stats.summarize_with_budgets(
        repo_root,
        cfg,
        sheets,
        since=since,
        agent=args.agent,
        include_tokens=config.sessions_enabled(cfg),
    )
    if args.json:
        summary["budgets"] = budget_entries
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(stats.render_stats(summary, lang=lang))
        section = stats.render_budgets(budget_entries, lang=lang)
        if section:
            print()
            print(section)
    return 0


# --------------------------------------------------------------------------- #
# export (stable read-only JSON for other tools)
# --------------------------------------------------------------------------- #

def cmd_export(args: argparse.Namespace) -> int:
    if not args.json:
        raise AtbError(
            "usage: atb export --json [--since YYYY-MM-DD] [--max-days N] "
            "[--no-cache] (the export only prints JSON)"
        )
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    sheets = _load_tasks(repo_root)
    since_ts = _parse_since(args.since) if args.since else None
    payload = export.build_export(
        repo_root, cfg, sheets,
        since_ts=since_ts, max_days=args.max_days,
        use_cache=not args.no_cache,
    )
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


# --------------------------------------------------------------------------- #
# sessions (agent adapters, read-only)
# --------------------------------------------------------------------------- #

#: Sort fallback for sessions without any timestamp.
_EPOCH = datetime.fromtimestamp(0, tz=timezone.utc)

def _parse_sessions_since(spec: str | None) -> tuple[object, str]:
    """Turn a --since value into ``(datetime, spec)``; default 24 hours.

    Accepts a relative window (``6h``/``3d``), a date (``YYYY-MM-DD``, local
    midnight) or a full ISO datetime.
    """
    if not spec:
        spec = "24h"
    text = spec.strip()
    relative = re.fullmatch(r"(\d+)\s*([hd])", text.lower())
    if relative:
        try:
            amount = int(relative.group(1))
            delta = timedelta(hours=amount) if relative.group(2) == "h" else timedelta(days=amount)
            return datetime.now().astimezone() - delta, spec
        except (OverflowError, ValueError, OSError) as exc:
            raise AtbError(
                f"invalid --since {spec!r}: relative window out of range"
            ) from exc
    raw = text[:-1] + "+00:00" if text.endswith("Z") else text
    for parser in (
        lambda: datetime.strptime(text, "%Y-%m-%d").astimezone(),
        lambda: datetime.fromisoformat(raw).astimezone(),
    ):
        try:
            return parser(), spec
        except (ValueError, OverflowError, OSError):
            continue
    raise AtbError(
        f"invalid --since {spec!r}: use Nh/Nd, YYYY-MM-DD or an ISO datetime"
    )


def _fmt_session_age(moment: object | None) -> str:
    if moment is None or not isinstance(moment, datetime):
        return "—"
    try:
        aware = moment.astimezone() if moment.tzinfo is None else moment
        seconds = max(0.0, (datetime.now().astimezone() - aware).total_seconds())
    except (TypeError, ValueError, OverflowError, OSError):
        return "—"
    if seconds < 3600:
        return f"{seconds // 60:.0f}m"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _finite_number(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return int(value)


def _fmt_session_tokens(usage: dict | None) -> str:
    if not usage or not isinstance(usage, dict):
        return "—"
    total = _finite_number(usage.get("total"))
    if total is None:
        parts = [
            num
            for key in ("input", "output", "cache_read", "cache_write")
            if (num := _finite_number(usage.get(key))) is not None
        ]
        if not parts:
            return "—"
        total = sum(parts)
    if total < 0:
        return "—"
    if total >= 1_000_000:
        return f"{total / 1_000_000:.1f}M"
    if total >= 1_000:
        return f"{total / 1_000:.0f}k"
    return str(total)


_SESSION_TEXTS = {
    "zh": {
        "disabled": "已关闭会话扫描（纯人工模式）。",
        "no_stores": "未检测到会话存储。纯人工模式可设置 sessions = false。",
        "title": "Agent 会话（最近 {spec}，共 {count} 个）",
        "empty": "Agent 会话（最近 {spec}）：没有会话",
        "headers": ("adapter", "状态", "任务", "活动", "模型", "tokens"),
        "summary": "摘要",
        "free": "自由会话",
        "unmapped": "未对应任务：{count} 个（自由会话）",
        "offrepo": "因证据指向其他项目，时间窗口归属已排除：{count} 个会话",
        "adapter_error": "adapter {name} 报错：{error}",
        "adapter_missing": "adapter {name} 未检测到存储（跳过）",
        "states": {
            "working": "工作中",
            "waiting": "等待输入",
            "idle": "空闲",
            "unknown": "未知",
        },
    },
    "en": {
        "disabled": "Session scanning disabled (human-only mode).",
        "no_stores": "No session stores found. Set sessions = false for human-only mode.",
        "title": "Agent sessions (last {spec}, {count} total)",
        "empty": "Agent sessions (last {spec}): none",
        "headers": ("adapter", "state", "task", "active", "model", "tokens"),
        "summary": "summary",
        "free": "free session",
        "unmapped": "unmapped: {count} free session(s)",
        "offrepo": "time-window attribution excluded (evidence points elsewhere): {count} session(s)",
        "adapter_error": "adapter {name} error: {error}",
        "adapter_missing": "adapter {name} store not found (skipped)",
        "states": {
            "working": "working",
            "waiting": "waiting",
            "idle": "idle",
            "unknown": "unknown",
        },
    },
}


def _session_to_row(session, task_id: str | None, redact: bool) -> dict:
    return {
        "adapter": session.adapter,
        "id": session.id,
        "cwd": session.cwd,
        "branch": session.branch,
        "started_at": session.started_at.isoformat() if session.started_at else None,
        "last_active_at": (
            session.last_active_at.isoformat()
            if session.last_active_at
            else None
        ),
        "state": session.state,
        "model": session.model,
        "last_message": None if redact else session.last_message,
        "usage": (
            session.resolved_usage()
            if hasattr(session, "resolved_usage")
            else session.usage
        ),
        "task": task_id,
        "mapped": task_id is not None,
    }


def _render_sessions(
    rows: list[dict], adapter_entries: list[dict], *, lang: str,
    spec: str, redact: bool,
) -> str:
    texts = _SESSION_TEXTS.get(lang, _SESSION_TEXTS["zh"])
    lines: list[str] = []
    if not rows:
        lines.append(texts["empty"].format(spec=spec))
    else:
        lines.append(texts["title"].format(spec=spec, count=len(rows)))
        headers = list(texts["headers"])
        if not redact:
            headers.append(texts["summary"])
        cells: list[list[str]] = []
        for row in rows:
            task = row["task"] if row["task"] else texts["free"]
            line = [
                row["adapter"],
                texts["states"].get(row["state"], row["state"]),
                task,
                _fmt_session_age(
                    datetime.fromisoformat(row["last_active_at"])
                    if row["last_active_at"]
                    else None
                ),
                row["model"] or "—",
                _fmt_session_tokens(row["usage"]),
            ]
            if not redact:
                raw_msg = row["last_message"]
                cleaned_msg = (
                    re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(raw_msg)).strip()
                    if raw_msg
                    else ""
                )
                line.append(cleaned_msg or "—")
            cells.append(line)
        widths = [
            max(_display_width(header), *(_display_width(line[index]) for line in cells))
            for index, header in enumerate(headers)
        ]
        lines.append(
            "  ".join(
                _pad(header, widths[index])
                for index, header in enumerate(headers)
            )
        )
        for line in cells:
            lines.append(
                "  ".join(
                    _pad(cell, widths[index])
                    for index, cell in enumerate(line)
                )
            )
        unmapped = sum(1 for row in rows if not row["mapped"])
        if unmapped:
            lines.append(texts["unmapped"].format(count=unmapped))
        offrepo = sum(1 for row in rows if row.get("off_repo_evidence") or row.get("foreign_cwd"))
        if offrepo:
            lines.append(texts["offrepo"].format(count=offrepo))
    for entry in adapter_entries:
        if entry["error"]:
            lines.append(
                texts["adapter_error"].format(
                    name=entry["name"], error=entry["error"]
                )
            )
        elif not entry["available"]:
            lines.append(texts["adapter_missing"].format(name=entry["name"]))
    return "\n".join(lines)


def cmd_sessions(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg)
    since, spec = _parse_sessions_since(args.since)

    enabled = config.sessions_enabled(cfg)
    sessions, adapter_entries = _collect_sessions(since, args.adapter) if enabled else ([], [])
    if not args.json and not sessions:
        if not enabled:
            print(_SESSION_TEXTS[lang]["disabled"])
            return 0
        if not args.adapter and not any(e["available"] or e["error"] for e in adapter_entries):
            print(_SESSION_TEXTS[lang]["no_stores"])
            return 0
    if sessions:
        worktrees, branches = _session_task_maps(cfg, _load_tasks(repo_root))
        allowed_roots = _evidence_roots([repo_root, *(path for path, _ in worktrees)])
    path_cache: dict[str, bool | None] = {}
    rows = []
    for session in sorted(
        sessions,
        key=lambda item: item.last_active_at or item.started_at or _EPOCH,
        reverse=True,
    ):
        task_id, foreign, off_repo = _sessions.session_evidence(
            session, worktrees, branches, repo_root, allowed_roots=allowed_roots, path_cache=path_cache,
        )
        row = _session_to_row(session, task_id, args.redact)
        row["foreign_cwd"] = foreign
        row["off_repo_evidence"] = off_repo
        rows.append(row)

    if args.json:
        payload = {
            "since": since.isoformat(),
            "since_spec": spec,
            **({} if enabled else {"disabled": True}),
            "redacted": bool(args.redact),
            "adapters": adapter_entries,
            "sessions": rows,
            "unmapped": sum(1 for row in rows if not row["mapped"]),
            "foreign_cwd": sum(row["foreign_cwd"] for row in rows),
            "off_repo_evidence": sum(
                1 for row in rows if row["off_repo_evidence"]),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            _render_sessions(
                rows, adapter_entries, lang=lang, spec=spec,
                redact=args.redact,
            )
        )
    return 0


# --------------------------------------------------------------------------- #
# serve (local read-only console)
# --------------------------------------------------------------------------- #

def cmd_serve(args: argparse.Namespace) -> int:
    from contextlib import nullcontext

    observe = bool(args.observe)
    read_only = bool(args.read_only)
    checkout_root = None
    use_demo = bool(getattr(args, "demo", False))
    ws_arg = getattr(args, "workspace", None)
    open_browser = bool(getattr(args, "open", False))

    if use_demo and observe:
        raise AtbError("--demo and --observe cannot be used together")
    if use_demo and ws_arg:
        raise AtbError("--demo and --workspace cannot be used together")

    ws_repos = None
    repo_root = None
    demo_env = None
    saved_env: dict[str, str | None] = {}

    try:
        if use_demo:
            demo_env = demo.create_demo_env()
            repo_root = demo_env.repo_root
            for key, value in demo_env.sessions_env.items():
                saved_env[key] = os.environ.get(key)
                os.environ[key] = value
        elif ws_arg:
            try:
                checkout_root = config.find_repo_root()
            except ConfigError:
                pass  # Explicit workspaces can be opened from outside Git.
            ws_repos = workspace.load_workspace(ws_arg)
            picked = workspace.resolve_repo(ws_repos, None)
            repo_root = picked.path if (picked and picked.available) else None
            if repo_root is None:
                raise AtbError("no available repositories in workspace file")
        elif not observe:
            try:
                checkout_root = config.find_repo_root()
            except ConfigError as exc:
                print(
                    f"hint: {exc}; starting in observe mode (local agent sessions "
                    "only). Pass --observe to silence this notice.",
                    file=sys.stderr,
                )
                observe = True
            else:
                candidate = config.find_board_root(checkout_root)
                if config.read_board_config(candidate) is not None:
                    repo_root = candidate
                else:
                    print(
                        "hint: no .taskboard/ found here; starting in observe "
                        "mode (local agent sessions only). Run 'atb init' for the "
                        "full console, or pass --observe to silence this notice.",
                        file=sys.stderr,
                    )
                    observe = True

        if repo_root is not None and checkout_root is not None and not read_only:
            with gitops.per_worktree():
                linked = (not gitops.is_main_worktree(checkout_root)
                          or (not ws_arg and not _same_directory(checkout_root, repo_root)))
            if linked:
                read_only = True
                lang = _optional_board_lang(args.lang, default="en")
                print("从关联工作树启动的控制台默认只读。请在主工作树启动以执行写操作。"
                      if lang == "zh" else
                      "Console started from a linked worktree defaults to read-only. "
                      "Start it in the main worktree for write access.", file=sys.stderr)

        # Keep repository overrides out of the running demo as well as setup.
        with demo.isolated_git_environment() if use_demo else nullcontext():
            options = {}
            if args.low_resource:
                if observe:
                    raise AtbError("--low-resource requires a task board, not observe mode")
                options["low_resource"] = True
            if args.enable_antigravity:
                if use_demo or observe or ws_repos or read_only:
                    raise AtbError("--enable-antigravity requires one writable local repository")
                options["enable_antigravity"] = True
            return serve.run(
                repo_root,
                host=args.host,
                port=args.port,
                poll=args.poll,
                read_only=read_only,
                observe=observe,
                redact=args.redact,
                open_browser=open_browser,
                demo=use_demo,
                workspace=ws_repos,
                **options,
            )
    except OSError as exc:
        raise AtbError(f"cannot start server on {args.host}:{args.port}: {exc}") from exc
    finally:
        for key, prev in saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        if demo_env is not None:
            demo_env.cleanup()


def cmd_completion(args: argparse.Namespace) -> int:
    sys.stdout.write(completion.generate_completion(args.shell, build_parser()))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    client = getattr(args, "print_config", None)
    install_client = None
    if args.command == "mcp-config":
        client = "opencode-v1" if args.format == "v1" else "opencode"
    else:
        if args.mcp_action:
            if not args.client or client or args.install or args.uninstall:
                raise AtbError(f"mcp {args.mcp_action} requires --client CLIENT and no other action")
        elif args.client:
            raise AtbError("--client requires mcp install, uninstall or status")
        if args.mcp_command is not None:
            if not args.install and args.mcp_action != "install":
                raise AtbError("--command requires mcp install or --install")
            mcp_install.validate_command(args.mcp_command)
        install_client = args.client or args.install or args.uninstall
        if isinstance(args.target, list):
            if len({Path(value).absolute() for value in args.target}) > 1:
                raise AtbError("--config and --target must name the same file")
            args.target = args.target[0]
        if not install_client and (args.apply or args.dry_run or args.scope or args.target is not None or args.json):
            raise AtbError("--apply, --dry-run, --scope, --target/--config and --json require --install or --uninstall")
    start = None
    if getattr(args, "repo", None) is not None:
        try:
            raw_repo = args.repo
            if not raw_repo:
                raise AtbError("--repo must point to an existing Git checkout or a directory inside it.")
            expanded = Path(raw_repo).expanduser()
            if client:
                # --print-config / mcp-config historically accept placeholder paths.
                start = expanded.resolve()
            else:
                start = expanded.absolute()
                if not start.is_dir():
                    raise AtbError("--repo must point to an existing Git checkout or a directory inside it.")
        except (RuntimeError, OSError, ValueError) as exc:
            raise AtbError(f"cannot use --repo {args.repo!r}: {exc}") from exc
    if client or install_client:
        repo_root = start
        if repo_root is None and (not args.demo or (install_client and args.target is None)):
            try:
                with gitops.per_worktree():
                    repo_root = config.find_repo_root() if args.scan_only else config.find_board_root()
            except AtbError:
                repo_root = None
        if install_client:
            return mcp_install.run(args, repo_root)
        sys.stdout.write(
            mcp_server.format_client_config(
                client,
                repo_root,
                read_only=bool(args.read_only),
                scan_only=bool(args.scan_only),
                sample=args.demo,
            )
        )
        return 0
    if args.demo:
        with demo.scan_repository() as repo:
            return mcp_server.serve_stdio(repo, sample=True)
    with gitops.per_worktree():
        checkout_root = config.find_repo_root(start)
        board_root = checkout_root if start is not None or args.scan_only else config.find_board_root(checkout_root)
        return mcp_server.serve_stdio(
            board_root, read_only=bool(args.read_only), scan_only=bool(args.scan_only),
            checkout_root=checkout_root,
        )


def _run_control(repo_root: Path, task_id: str, args: argparse.Namespace) -> int:
    if args.start or args.check or args.cmd is not None or args.preset or args.timeout is not None:
        raise AtbError("run controls cannot be combined with --start, --check, --cmd, --preset or --timeout")
    if args.status:
        payload = runner.read_run_status(repo_root, task_id)
    elif args.tail:
        payload = runner.read_last_run_log(repo_root, task_id)
    else:
        payload = runner.cancel_run(repo_root, task_id)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif args.status:
        if payload["running"]:
            print(f"{task_id}: running (pid {payload['pid']}, {payload['elapsed']}s)")
        else:
            print(f"{task_id}: idle")
    elif args.tail:
        if payload["has_run"]:
            sys.stdout.write(payload["log_tail"])
        else:
            print(f"{task_id}: no run log")
    elif payload.get("error"):
        print(f"{task_id}: {payload['error']}", file=sys.stderr)
    elif payload["cancelled"]:
        print(f"{task_id}: cancelled (pid {payload['pid']})")
    else:
        print(f"{task_id}: no active run")
    return 1 if payload.get("error") else 0


@gitops.per_worktree()
def cmd_run(args: argparse.Namespace) -> int:
    if getattr(args, "list_presets", False):
        if args.json:
            print(json.dumps({"presets": runner.PRESETS}, ensure_ascii=False, indent=2))
            return 0
        print("# Opt-in agent runner presets for .taskboard/config.toml")
        print("# Placeholders: {prompt_file}, {worktree}, {branch}, {id}, {title}\n")
        for agent_name, entry in runner.PRESETS.items():
            print(f"# {entry['note']}")
            print(f"[runners.{agent_name}]")
            print(f"command = {json.dumps(entry['command'])}")
            if "protocol" in entry:
                print(f"protocol = {json.dumps(entry['protocol'])}")
            print()
        return 0

    if not args.id:
        raise AtbError("task id is required (or pass --list-presets)")

    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    sheet, expected_revision = _load_task_with_revision(repo_root, args.id)
    if args.status or args.tail or args.cancel:
        return _run_control(repo_root, sheet.id, args)

    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg, default="en")
    options = dict(cmd_override=args.cmd, preset=args.preset, lang=lang, timeout=args.timeout)
    started_now = False
    if args.dry_run:
        result = runner.plan_run(repo_root, cfg, sheet, **options)
    else:
        if args.start and sheet.status in ("todo", "rework"):
            _require_commits(repo_root)
            base = runner.validate_start(repo_root, cfg, sheet, **options)
            _start_task(repo_root, cfg, sheet, base_ref=base, expected_revision=expected_revision)
            started_now = True
        result = runner.execute_run(repo_root, cfg, sheet, **options)
    result["started"] = started_now

    check_payload = None
    if args.check and not args.dry_run:
        check_payload = _check_task(repo_root, cfg, _load_task(repo_root, sheet.id), run_tests=True, lang=lang)
        result["check"] = check_payload

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("dry_run"):
        print(f"[dry-run] {sheet.id} ({result['agent']})")
        print(f"worktree:    {result['worktree']}")
        print(f"prompt_file: {result['prompt_file']}")
        print(f"command:     {result['command']}")
        print(f"timeout:     {result['timeout']}s")
    else:
        status_word = "OK" if result["exit_code"] == 0 else f"EXIT {result['exit_code']}"
        print(
            f"atb run {sheet.id} ({result['agent']}): {status_word} "
            f"in {result['duration']}s (log: {result['log_file']})"
        )
        if result.get("output_tail"):
            print(result["output_tail"].rstrip("\n"))
        if check_payload is not None:
            check_word = "OK" if check_payload.get("ok") else "FAIL"
            if check_payload.get("error"):
                print(f"check: {check_word} ({check_payload['error']})")
                return 1
            print(
                f"check: {check_word} (changed={check_payload['changed_files']}, "
                f"denied={len(check_payload['denied'])}, "
                f"outside={len(check_payload['outside'])})"
            )

    if result.get("dry_run"):
        return 0
    if result.get("exit_code", 0) != 0:
        return 1
    if check_payload is not None and not check_payload.get("ok"):
        return 1
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    sheet = _load_task(repo_root, args.id)
    if not sheet.base or not sheet.branch:
        raise AtbError(f"task {args.id} is not started yet; run 'atb start {args.id}' first")

    include_committed = True if args.json else not args.uncommitted
    include_uncommitted = True if args.json else not args.committed
    payload = diffview.task_diff(
        repo_root,
        cfg,
        sheet,
        file_path=args.file,
        max_lines_per_file=args.max_lines,
        include_committed=include_committed,
        include_uncommitted=include_uncommitted,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    use_color = (not args.no_color) and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    print(
        diffview.render_terminal_diff(
            payload,
            stat_only=bool(args.stat),
            color=use_color,
            include_committed=include_committed,
            include_uncommitted=include_uncommitted,
        )
    )
    return 0


def cmd_pr(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg, default="en")
    sheet = _load_task(repo_root, args.id)
    payload = pr.build_pr(
        repo_root,
        cfg,
        sheet,
        include_notes=not bool(args.no_notes),
        lang=lang,
    )
    markdown = payload["markdown"]

    if args.out:
        try:
            out_path = Path(args.out).expanduser()
            safe_out = storage.prepare_safe_output_path(out_path)
            storage.atomic_write_text(
                safe_out, markdown + "\n", create_parents=False
            )
        except (OSError, ValueError, RuntimeError) as exc:
            raise AtbError(f"cannot write PR output to {args.out}: {exc}") from exc

    if args.copy:
        clip = clipboard.copy_text(markdown, stream=sys.stderr if args.json else None)
        if not clip.ok:
            msg = (
                "warning: 未找到可用剪贴板后端，未能复制到剪贴板"
                if lang == "zh"
                else "warning: clipboard copy failed (no supported clipboard backend available)"
            )
            print(msg, file=sys.stderr)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(markdown)
        hint = pr.creation_hint(repo_root, payload, lang=lang)
        label = "手动创建合并请求（atb 不会推送）" if lang == "zh" else "Create PR manually (atb never pushes)"
        print(f"\n# {label}\n# {hint}", file=sys.stderr)
    return 0


def cmd_hooks(args: argparse.Namespace) -> int:
    action = args.action
    if action == "run":
        if not args.hook:
            raise AtbError("atb hooks run requires a hook name (pre-commit or pre-push)")
        rc, msg = hooks.run_hook(args.hook)
        if msg:
            print(msg, file=sys.stderr if rc != 0 else sys.stdout)
        return rc

    with gitops.per_worktree():
        repo_root = config.find_repo_root()
        _require_initialized(config.find_board_root(repo_root))
        if action == "status":
            status = hooks.hooks_status(repo_root)
            if args.json:
                print(json.dumps(status, ensure_ascii=False, indent=2))
            else:
                print(f"hooks dir: {status['hooks_dir']}")
                for name, info in status["hooks"].items():
                    state = "installed" if info["installed"] else "not installed"
                    extra = " (custom hook present)" if info["custom_present"] else ""
                    print(f"  {name}: {state}{extra}")
            return 0

        selected = list(hooks.MANAGED_HOOKS)
        if args.pre_commit_only or args.no_push_guard:
            selected = ["pre-commit"]

        if action == "install":
            res = hooks.install_hooks(
                repo_root,
                hooks=tuple(selected),
                force=bool(args.force),
                append=bool(args.append),
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"hooks dir: {res['hooks_dir']}")
                for key in ("installed", "updated", "unchanged"):
                    if res[key]:
                        print(f"  {key}: {', '.join(res[key])}")
            return 0

        if action == "uninstall":
            res = hooks.uninstall_hooks(repo_root, hooks=tuple(selected))
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"hooks dir: {res['hooks_dir']}")
                for key in ("removed", "stripped", "not_installed"):
                    if res[key]:
                        print(f"  {key}: {', '.join(res[key])}")
            return 0

    raise AtbError(f"unknown hooks action: {action!r}")


def cmd_top(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg, default="en")
    return top_tui.run_top(
        repo_root,
        cfg,
        interval=args.interval,
        lang=lang,
        once=bool(args.once),
        stale_only=bool(args.stale_only),
        color=(False if args.no_color else None),
    )


def cmd_archive(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg, default="en")

    if args.list and args.restore:
        raise AtbError("cannot combine --list and --restore")

    if args.list:
        items = archive.list_archived(repo_root)
        if args.json:
            print(json.dumps({"archived": items, "count": len(items)}, ensure_ascii=False, indent=2))
        else:
            print(archive.render_archived_list(items, lang=lang))
        return 0

    if args.restore:
        res = archive.restore_archived(repo_root, args.restore)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif lang == "zh":
            print(f"已恢复 {res['id']} -> .taskboard/tasks/{res['id']}.md")
        else:
            print(f"Restored {res['id']} -> .taskboard/tasks/{res['id']}.md")
        return 0

    before_dt = archive.parse_before_date(args.before) if args.before else None
    sheets = _load_tasks(repo_root)
    res = archive.apply_archive(
        repo_root,
        cfg,
        sheets,
        before=before_dt,
        older_than_days=args.older_than,
        keep_recent=args.keep_recent,
        ids=args.ids or None,
        apply=bool(args.apply),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(archive.render_archive(res, lang=lang))
    return 1 if res.get("errors") else 0


def cmd_workspace(args: argparse.Namespace) -> int:
    args.lang = _optional_board_lang(args.lang, default="en")
    action = args.action
    zh = args.lang == "zh"

    if action == "init":
        roots = [Path(d) for d in args.dirs] if args.dirs else [Path.cwd()]
        entries = workspace.discover_repos(roots, max_depth=args.max_depth)
        if not entries:
            raise AtbError(
                "no initialized taskboard repositories found (.taskboard/config.toml)"
            )
        toml_text = workspace.render_workspace_toml(entries)
        repos_payload = [{"name": name, "path": str(path)} for name, path in entries]
        if args.out == "-":
            if args.json:
                print(
                    json.dumps(
                        {"out": "-", "repos": repos_payload, "toml": toml_text},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(toml_text, end="")
            return 0

        target = workspace.expand_path(args.out) if args.out else workspace.default_workspace_path()
        try:
            safe_target = storage.prepare_safe_output_path(target)
        except (OSError, ValueError, RuntimeError) as exc:
            raise AtbError(f"refusing to write unsafe workspace path {target}: {exc}") from exc
        if os.path.lexists(safe_target) and not args.force:
            raise AtbError(
                f"workspace file already exists: {target} (re-run with --force to overwrite)"
            )
        try:
            storage.atomic_write_text(safe_target, toml_text)
        except OSError as exc:
            raise AtbError(f"cannot write workspace file {target}: {exc}") from exc
        if args.json:
            print(
                json.dumps(
                    {"out": str(target), "repos": repos_payload},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif zh:
            print(f"已写入工作区配置（{len(entries)} 个仓库）：{target}")
            print(f"下一步：atb serve --workspace {target}")
        else:
            print(f"Wrote workspace config ({len(entries)} repo(s)): {target}")
            print(f"Next: atb serve --workspace {target}")
        return 0

    if action == "status":
        ws_path = Path(args.file) if args.file else workspace.default_workspace_path()
        repos = workspace.load_workspace(ws_path)
        summary = workspace.collect_workspace_summary(repos)
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(workspace.render_workspace_status(summary, lang=args.lang))
        return 0

    raise AtbError(f"unknown workspace action: {action!r}")


def cmd_standup(args: argparse.Namespace) -> int:
    repo_root = config.find_board_root()
    _require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    lang = config.resolve_lang(args.lang, cfg, default="en")
    sheets = _load_tasks(repo_root)
    payload = standup.collect_standup(
        repo_root,
        cfg,
        sheets,
        since=args.since,
        agent=args.agent,
    )
    rendered_md = standup.render_standup(payload, lang=lang, fmt="markdown")
    rendered_txt = standup.render_standup(payload, lang=lang, fmt="text")
    chosen_output = rendered_md if args.format == "markdown" else rendered_txt

    if args.copy:
        clip = clipboard.copy_text(chosen_output, stream=sys.stderr if args.json else None)
        if not clip.ok:
            msg = (
                "warning: 未找到可用剪贴板后端，未能复制到剪贴板"
                if lang == "zh"
                else "warning: clipboard copy failed (no supported clipboard backend available)"
            )
            print(msg, file=sys.stderr)

    if args.json:
        full_payload = {
            **payload,
            "markdown": rendered_md,
            "text": rendered_txt,
        }
        print(json.dumps(full_payload, ensure_ascii=False, indent=2))
    else:
        print(chosen_output)
    return 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def cmd_ci(args: argparse.Namespace) -> int:
    args.lang = _optional_board_lang(args.lang, default="zh")
    return ci.cmd_ci(args)


def _nonempty_arg(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise argparse.ArgumentTypeError("must not be empty")
    return cleaned


def _positive_float_arg(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not (math.isfinite(number) and number > 0):
        raise argparse.ArgumentTypeError("must be a finite number greater than 0")
    return number


def _port_arg(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not (0 <= number <= 65535):
        raise argparse.ArgumentTypeError("must be between 0 and 65535")
    return number


# Checked against sorted(runner.PRESETS) without loading the runner for help.
_RUNNER_PRESET_NAMES = ("aider", "antigravity", "claude", "codex", "gemini", "opencode")


def _add_report_options(parser: argparse.ArgumentParser) -> None:
    # Mirrored by ci_format.FORMATS so help and completion stay cold.
    parser.add_argument("--json", action="store_true", help="alias for --format json")
    parser.add_argument(
        "--format", choices=("text", "json", "github", "sarif"), default=None,
        help="output text (default), JSON, GitHub Actions annotations or SARIF 2.1.0",
    )


def _add_lang(parser: argparse.ArgumentParser, help_text: str = "output language") -> None:
    parser.add_argument(
        "--lang", type=config.normalize_lang, choices=("zh", "en"), default=None,
        help=f"{help_text}. Overrides ATB_LANG and config.toml lang",
    )


class _LazyVersionAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        print(f"atb {get_version()}")
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atb",
        description="agent-taskboard: hand off and review parallel AI coding tasks.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Quick start:\n"
            "  atb scan --demo --fail-on never   Try conflict radar without setup\n"
            "  atb serve --demo --open           Preview the local Liquid Glass console\n"
            "  atb scan --lines                  Scan your own repo's worktrees (read-only)\n"
            "  atb init --detect                 Detect your project stack and test command"
        ),
    )
    parser.add_argument(
        "--version", "-V", action=_LazyVersionAction, nargs=0, default=argparse.SUPPRESS,
        help="show program's version number and exit",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="check existing Git worktrees for collisions without atb init")
    p_scan.add_argument("--demo", action="store_true", help="try line hints on five disposable sample worktrees")
    p_scan.add_argument("--target", type=_nonempty_arg, help="local comparison ref (default: detected primary checkout branch)")
    _add_lang(p_scan)
    p_scan.add_argument("--json", action="store_true", help="emit machine-readable results")
    p_scan.add_argument("--summary", "--share", action="store_true", help="only show counts, without names, paths or commit IDs")
    p_scan.add_argument("--lines", action="store_true", help="compare changed line ranges on a common base")
    p_scan.add_argument("--file", metavar="PATH", help="check one exact repository-relative path, including line hints")
    p_scan.add_argument("--current", action="store_true", help="only check pairs involving this checkout")
    p_scan.add_argument("--with-tasks", action="store_true", help="include active task and scope matches in line hints")
    p_scan.add_argument("--handoff", metavar="ID", help="recheck a finding from --lines and draft a handoff for --file")
    p_scan.add_argument("--owner", metavar="Wn", help="propose an eligible checkout to lead the handoff")
    p_scan.add_argument("--watch", type=int, metavar="SECONDS", nargs="?", const=8,
                        help="repeat in the foreground and only report changes (2-300 seconds, default 8)")
    p_scan.add_argument("--cycles", type=int, metavar="N", help="stop watching after N scans")
    p_scan.add_argument("--html", metavar="FILE", type=_nonempty_arg, help="also write a new standalone HTML report")
    p_scan.add_argument("--fail-on", choices=("conflict", "overlap", "never"), default="conflict",
                        help="exit 1 on conflicts (default), any overlap, or neither. Incomplete checks always exit 2")
    p_scan.set_defaults(func=cmd_scan)

    p_init = sub.add_parser("init", help="create .taskboard/ and auto-detected config")
    _add_lang(p_init, "save the board language")
    p_init.add_argument("--detect", action="store_true", help="preview first-run settings without writing files")
    p_init.add_argument("--target", type=_nonempty_arg, help="merge target branch (default: auto-detected)")
    p_init.add_argument("--test", type=str.strip, help="default test command (auto-detected, use an empty string to disable)")
    p_init.add_argument(
        "--agent-rules",
        nargs="?",
        const="AGENTS.md",
        default=None,
        metavar="FILE",
        help="write or update an idempotent atb workflow snippet in FILE (default: AGENTS.md)",
    )
    p_init.add_argument(
        "--hooks",
        action="store_true",
        help="also install opt-in worktree-aware pre-commit scope guard and pre-push protection hooks",
    )
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_new = sub.add_parser("new", help="create a task sheet")
    p_new.add_argument("title", nargs="?", help="task title (omit with --from-issue or --list-templates)")
    p_new.add_argument("--agent", type=_nonempty_arg, help="agent name (opencode/claude/...); required unless --like or --template supplies one")
    p_new.add_argument("--from-issue", metavar="REF", help="pre-fill title, body, and acceptance checklist from a GitHub Issue (#42, 42, owner/repo#42, or URL via gh)")
    p_new.add_argument("--issue-repo", metavar="OWNER/REPO", help="explicit GitHub repository for --from-issue")
    p_new.add_argument("--allow", action="append", default=[], help="allowed glob (repeatable; replaces --like/--template values)")
    p_new.add_argument("--deny", action="append", default=[], help="denied glob (repeatable; replaces --like/--template values)")
    p_new.add_argument("--add-allow", action="append", default=[], metavar="GLOB", help="add an allowed glob on top of --like/--template (repeatable)")
    p_new.add_argument("--add-deny", action="append", default=[], metavar="GLOB", help="add a denied glob on top of --like/--template (repeatable)")
    p_new.add_argument("--depends", action="append", default=[], help="dependency task id (repeatable)")
    p_new.add_argument("--like", metavar="ID", help="copy agent/allow/deny/test and the preamble from an existing sheet")
    p_new.add_argument("--template", metavar="NAME", help="apply a named [templates.<name>] preset from .taskboard/config.toml")
    p_new.add_argument("--list-templates", action="store_true", help="list configured [templates.<name>] presets and exit")
    p_new.add_argument("--dry-run", action="store_true", help="print the complete sheet without writing it")
    p_new.add_argument(
        "--body",
        metavar="@FILE|-",
        help="body text; @FILE reads a UTF-8 file, - reads stdin (default: template)",
    )
    p_new.add_argument(
        "--copy-to",
        metavar="DIR",
        help="copy the finished sheet to DIR/ATB_TASK_<ID>.md (DIR must exist)",
    )
    p_new.add_argument(
        "--no-lint",
        action="store_true",
        help="skip automatic lint check after creating the task sheet",
    )
    p_new.add_argument("--json", action="store_true")
    _add_lang(p_new)
    p_new.set_defaults(func=cmd_new)

    p_adopt = sub.add_parser("adopt", help="attach an existing linked worktree to a new task")
    p_adopt.add_argument("worktree", metavar="WORKTREE", help="linked worktree directory (relative to repo root or absolute)")
    p_adopt.add_argument("--agent", type=_nonempty_arg, required=True, help="agent name")
    p_adopt.add_argument("--title", type=_nonempty_arg, help="task title (default: derive from branch)")
    p_adopt.add_argument(
        "--allow", action="extend", nargs="+", metavar="GLOB",
        help="allowed globs (repeatable, defaults to inferred scope)",
    )
    p_adopt.add_argument(
        "--deny", action="extend", nargs="+", metavar="GLOB", help="denied globs (repeatable)",
    )
    p_adopt.add_argument(
        "--depends", action="extend", nargs="+", metavar="ID", help="dependency task ids (repeatable)",
    )
    p_adopt.add_argument("--dry-run", action="store_true", help="preview adoption without writing a task")
    _add_lang(p_adopt)
    p_adopt.add_argument("--json", action="store_true")
    p_adopt.set_defaults(func=cmd_adopt)

    p_edit = sub.add_parser("edit", help="edit a task sheet without hand-editing TOML")
    p_edit.add_argument("id", help="task id, e.g. T001")
    p_edit.add_argument(
        "--body",
        metavar="@FILE|-",
        help="replace the body; @FILE reads a UTF-8 file, - reads stdin",
    )
    p_edit.add_argument("--title", type=_nonempty_arg, help="replace the title")
    p_edit.add_argument("--agent", type=_nonempty_arg, help="replace the agent name")
    p_edit.add_argument(
        "--add-allow", action="append", default=[], metavar="GLOB",
        help="add an allowed glob (repeatable)",
    )
    p_edit.add_argument(
        "--remove-allow", action="append", default=[], metavar="GLOB",
        help="remove an allowed glob (repeatable)",
    )
    p_edit.add_argument(
        "--add-deny", action="append", default=[], metavar="GLOB",
        help="add a denied glob (repeatable)",
    )
    p_edit.add_argument(
        "--remove-deny", action="append", default=[], metavar="GLOB",
        help="remove a denied glob (repeatable)",
    )
    p_edit.add_argument(
        "--copy-to",
        metavar="DIR",
        help="copy the finished sheet to DIR/ATB_TASK_<ID>.md (DIR must exist)",
    )
    p_edit.set_defaults(func=cmd_edit)

    p_list = sub.add_parser("list", help="list task sheets")
    p_list.add_argument("--status", choices=STATUSES, help="only show tasks with this status")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="show one task sheet")
    p_show.add_argument("id", help="task id, e.g. T001")
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=cmd_show)

    p_start = sub.add_parser("start", help="validate deps and open a worktree for a task")
    p_start.add_argument("id", help="task id, e.g. T001")
    p_start.add_argument("--base", help="baseline commit for the worktree")
    p_start.add_argument("--force", action="store_true", help="skip the dependency check")
    p_start_lint = p_start.add_mutually_exclusive_group()
    p_start_lint.add_argument("--strict", action="store_true", help="refuse to start if lint reports any issue")
    p_start_lint.add_argument("--no-lint", action="store_true", help="skip the pre-start lint check")
    p_start.add_argument("--json", action="store_true")
    _add_lang(p_start)
    p_start.set_defaults(func=cmd_start)

    p_prompt = sub.add_parser("prompt", help="print the agent handoff prompt")
    p_prompt.add_argument("id", help="task id, e.g. T001")
    _add_lang(p_prompt, "prompt language")
    p_prompt.add_argument(
        "--copy", action="store_true",
        help="copy the prompt to the clipboard instead of printing",
    )
    p_prompt.add_argument("--json", action="store_true")
    p_prompt.set_defaults(func=cmd_prompt)

    p_sync = sub.add_parser(
        "sync", help="bring a task branch up to date with the target"
    )
    p_sync.add_argument("id", nargs="?", help="task id, e.g. T001 (omit with --all)")
    p_sync.add_argument("--all", action="store_true", help="sync or dry-run every active task branch")
    sync_mode = p_sync.add_mutually_exclusive_group()
    sync_mode.add_argument(
        "--rebase", action="store_true",
        help="rebase the task branch onto the target (the default)",
    )
    sync_mode.add_argument(
        "--merge", action="store_true",
        help="merge the target into the task branch instead of rebasing",
    )
    p_sync.add_argument(
        "--dry-run", action="store_true",
        help="predict conflicts with git merge-tree; change nothing",
    )
    p_sync.add_argument("--json", action="store_true")
    _add_lang(p_sync)
    p_sync.set_defaults(func=cmd_sync)

    p_check = sub.add_parser("check", help="scope-check a task's changes")
    p_check.add_argument("id", nargs="?", help="task id, e.g. T001 (omit with --all)")
    p_check.add_argument("--all", action="store_true", help="check all active tasks (doing/review/rework)")
    p_check.add_argument("--test", action="store_true", help="run the test command in the worktree")
    p_check.add_argument("--strict", action="store_true", help="fail on uncommitted changes or incomplete task coverage")
    p_check.add_argument(
        "--isolate-home",
        action="store_true",
        default=None,
        help="run tests with a throwaway HOME and flag files they write there",
    )
    _add_report_options(p_check)
    _add_lang(p_check)
    p_check.set_defaults(func=cmd_check)

    p_status = sub.add_parser("status", help="show the task board")
    p_status.add_argument("--json", action="store_true")
    p_status.add_argument("--stale", action="store_true", help="only list doing tasks that look stuck")
    _add_lang(p_status)
    p_status.set_defaults(func=cmd_status)

    p_next = sub.add_parser(
        "next",
        help="show what awaits review, what is in progress, and what can be dispatched",
    )
    p_next.add_argument("--agent", type=_nonempty_arg, help="only show tasks for this agent")
    p_next.add_argument("--json", action="store_true")
    _add_lang(p_next)
    p_next.set_defaults(func=lambda args: next_cmd.cmd_next(args))

    p_conflicts = sub.add_parser("conflicts", help="detect cross-task conflicts and drift")
    p_conflicts.add_argument("--json", action="store_true")
    _add_lang(p_conflicts)
    p_conflicts.set_defaults(func=cmd_conflicts)

    p_review = sub.add_parser("review", help="generate a review sheet for a task (or --peer for several)")
    p_review.add_argument("ids", nargs="*", metavar="ID", help="task id(s), e.g. T001 (multiple with --peer)")
    p_review.add_argument(
        "--peer",
        action="store_true",
        help="bundle several tasks into one self-contained cross-review sheet (read-only)",
    )
    p_review.add_argument(
        "--all-review",
        action="store_true",
        help="with --peer, select all committed tasks awaiting review",
    )
    p_review.add_argument(
        "--spec",
        metavar="FILE",
        help="with --peer, review rules file the reviewer should read first",
    )
    p_review.add_argument(
        "--result",
        metavar="FILE",
        help="with --peer, file path where the reviewer should write conclusions",
    )
    p_review.add_argument("--out", help="write the review to FILE instead of stdout")
    _add_lang(p_review, "review language")
    p_review.add_argument("--json", action="store_true", help="print a structured JSON review with ready/blockers")
    p_review.set_defaults(func=cmd_review)

    p_rework = sub.add_parser("rework", help="send a task back for rework")
    p_rework.add_argument("id", help="task id, e.g. T001")
    p_rework.add_argument("--note", required=True, help="rework note, or @file to read from a file")
    _add_lang(p_rework)
    p_rework.set_defaults(func=cmd_rework)

    p_done = sub.add_parser("done", allow_abbrev=False, help="verify and finish a task")
    p_done.add_argument("id", help="task id, e.g. T001")
    p_done.add_argument("--merge", action="store_true", help="merge the branch into target with --no-ff")
    p_done.add_argument("--clean", action="store_true", help="remove worktree and branch after merging (needs --merge)")
    p_done.add_argument(
        "--force", action="store_true",
        help="allow finishing a 'doing' task; with --merge also ignore not-ready "
             "blockers (they are listed; plain 'done' still never skips scope checks)",
    )
    p_done.add_argument(
        "--reviewed",
        metavar="FILE",
        default=None,
        help="peer-review verdict Markdown file; allows 'doing' or 'review' when "
             "verdict is mergeable while keeping all other blockers enforced "
             "(conflicts with --force)",
    )
    push_group = p_done.add_mutually_exclusive_group()
    push_group.add_argument("--push", action="store_true", help="push the target branch after merging (needs --merge)")
    push_group.add_argument("--no-push", action="store_true", help="keep the merge local (default)")
    _add_lang(p_done)
    p_done.set_defaults(func=cmd_done)

    p_board = sub.add_parser("board", help="write a standalone static HTML board")
    p_board.add_argument("--html", "--out", required=True, metavar="FILE", help="output HTML file")
    p_board.add_argument(
        "--stall",
        type=int,
        default=120,
        metavar="MINUTES",
        help="highlight doing/rework tasks idle >= MINUTES (default: 120)",
    )
    _add_lang(p_board, "board language")
    p_board.set_defaults(func=cmd_board)

    p_dispatch = sub.add_parser("dispatch", help="print a per-window dispatch checklist")
    p_dispatch.add_argument("--json", action="store_true")
    _add_lang(p_dispatch, "checklist language")
    p_dispatch.add_argument(
        "--copy", action="store_true",
        help="copy the checklist to the clipboard instead of printing",
    )
    p_dispatch_lint = p_dispatch.add_mutually_exclusive_group()
    p_dispatch_lint.add_argument("--strict", action="store_true", help="refuse to dispatch if lint reports any issue")
    p_dispatch_lint.add_argument("--no-lint", action="store_true", help="skip the pre-dispatch lint check")
    p_dispatch.set_defaults(func=cmd_dispatch)

    p_report = sub.add_parser("report", help="generate a fill-in Markdown report skeleton")
    p_report.add_argument("id", help="task id, e.g. T001")
    p_report.add_argument("--json", action="store_true")
    p_report.add_argument("--output", metavar="FILE", help="write the skeleton to FILE")
    _add_lang(p_report)
    p_report.set_defaults(func=cmd_report)

    p_gc = sub.add_parser("gc", help="clean up leftover worktrees and branches for done/dropped tasks")
    p_gc.add_argument("ids", nargs="*", help="optional task ids to inspect/clean (e.g. T001 T003)")
    p_gc.add_argument("--apply", action="store_true", help="actually remove eligible worktrees/branches")
    p_gc.add_argument("--include-unmerged", action="store_true", help="remove clean worktrees for unmerged branches (branches are still kept)")
    p_gc.add_argument("--foreign", action="store_true", help="inspect worktrees atb did not create (task ids are not accepted)")
    p_gc.add_argument("--repo", help="repository path for --foreign (default: current repository)")
    p_gc.add_argument("--target", help="target branch for merge checks (default: repository default branch)")
    p_gc.add_argument("--ignore-untracked", action="append", default=[], metavar="PATTERN", help="glob/prefix of untracked paths allowed in a clean foreign worktree (repeatable)")
    p_gc.add_argument("--json", action="store_true")
    p_gc.set_defaults(func=cmd_gc)

    p_watch = sub.add_parser("watch", help="wait until a task changes, then exit (or keep watching with --loop)")
    p_watch.add_argument("--interval", type=_positive_float_arg, default=30.0, help="poll interval in seconds")
    p_watch.add_argument("--timeout", type=_positive_float_arg, default=None, help="give up after SECONDS (exit 3)")
    p_watch.add_argument("--stall", type=_positive_float_arg, default=None, help="alert when a doing/rework task has been idle for MINUTES")
    p_watch.add_argument("--activity", action="store_true", help="alert when a task's uncommitted file count changes")
    p_watch.add_argument("--loop", action="store_true", help="keep watching and streaming updates until interrupted or --timeout")
    p_watch.add_argument("--notify", action="store_true", help="send a system notification in addition to printing")
    p_watch.add_argument(
        "--notify-on", default="ready",
        help="comma-separated events to notify on: ready, review, stall, test_fail, activity, or all (default: ready)",
    )
    _add_lang(p_watch, "event and notification language (default: zh)")
    p_watch.add_argument("--json", action="store_true")
    p_watch.set_defaults(func=cmd_watch)

    p_doctor = sub.add_parser("doctor", help="run a one-shot read-only health check")
    p_doctor.add_argument("--perf", action="store_true", help="audit runtime dependencies, web assets, startup and memory")
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.set_defaults(func=cmd_doctor)

    p_lint = sub.add_parser("lint", help="check task sheets for common mistakes before dispatch")
    p_lint.add_argument(
        "ids", nargs="*", help="optional task ids to check (default: all todo tasks)"
    )
    _add_report_options(p_lint)
    _add_lang(p_lint)
    p_lint.set_defaults(func=cmd_lint)
    p_log = sub.add_parser("log", help="show chronological history for a task")
    p_log.add_argument("id", help="task id, e.g. T001")
    p_log.add_argument("--json", action="store_true")
    p_log.add_argument("--verbose", action="store_true", help="include the last 5 lines of each test run output")
    _add_lang(p_log)
    p_log.set_defaults(func=cmd_log)

    p_note = sub.add_parser(
        "note", help="append or list per-task notes (the short status stream)"
    )
    p_note.add_argument("id", help="task id, e.g. T001")
    p_note.add_argument(
        "text", nargs="?",
        help="note text, or @FILE to read a UTF-8 file (omit to list notes)",
    )
    p_note.add_argument(
        "--by", help="author name (default: the task sheet's agent)"
    )
    p_note.add_argument("--json", action="store_true")
    _add_lang(p_note, "output language")
    p_note.set_defaults(func=cmd_note)

    p_stats = sub.add_parser(
        "stats", help="per-agent throughput, rework and cycle time"
    )
    p_stats.add_argument(
        "--since", metavar="YYYY-MM-DD",
        help="only count tasks with recorded activity on or after this date",
    )
    p_stats.add_argument("--agent", type=_nonempty_arg, help="only show this agent")
    p_stats.add_argument("--json", action="store_true")
    _add_lang(p_stats, "output language")
    p_stats.set_defaults(func=cmd_stats)
    p_export = sub.add_parser(
        "export", help="stable read-only JSON export for other tools"
    )
    p_export.add_argument(
        "--json", action="store_true",
        help="required: print the schema-versioned export as JSON",
    )
    p_export.add_argument(
        "--since", metavar="YYYY-MM-DD",
        help="only tasks whose last activity is on or after this local date",
    )
    p_export.add_argument(
        "--max-days", type=int, default=None, metavar="N",
        help="only scan sessions active in the last N days "
             "(default: all history)",
    )
    p_export.add_argument(
        "--no-cache", action="store_true",
        help="bypass the per-file parse cache (read nothing, write nothing)",
    )
    p_export.set_defaults(func=cmd_export)

    p_sessions = sub.add_parser(
        "sessions", help="list local agent sessions (read-only, all stores)"
    )
    p_sessions.add_argument(
        "--since", metavar="SPEC",
        help="how far back to look: 6h / 3d / YYYY-MM-DD / ISO datetime "
             "(default: 24h)",
    )
    p_sessions.add_argument(
        "--adapter", metavar="NAME",
        help="only one adapter (antigravity, claude-code, cline, codex, cursor, gemini-cli, opencode, windsurf)",
    )
    p_sessions.add_argument(
        "--redact", action="store_true",
        help="hide message summaries entirely",
    )
    p_sessions.add_argument("--json", action="store_true")
    _add_lang(p_sessions, "output language")
    p_sessions.set_defaults(func=cmd_sessions)

    p_serve = sub.add_parser(
        "serve", help="serve the local live console and JSON API (stdlib only)"
    )
    p_serve.add_argument(
        "--port", type=_port_arg, default=8766, help="port to listen on (default 8766)"
    )
    p_serve.add_argument(
        "--host", default="127.0.0.1",
        help="address to bind (default 127.0.0.1; anything else prints a "
             "warning and forces --read-only)",
    )
    p_serve.add_argument(
        "--poll", type=_positive_float_arg, default=5.0, metavar="SECONDS",
        help="how often to re-check .taskboard/ for live updates "
             "(default 5 seconds)",
    )
    p_serve.add_argument(
        "--read-only", action="store_true",
        help="disable interactive write endpoints (GET-only console)",
    )
    p_serve.add_argument(
        "--low-resource", action="store_true",
        help="start task boards with automatic local session and analytics scans paused",
    )
    p_serve.add_argument(
        "--enable-antigravity", action="store_true",
        help="offer the opt-in Gemini runner for antigravity tasks in this local server only",
    )
    p_serve.add_argument(
        "--observe", action="store_true",
        help="serve local agent sessions only; works in any directory "
             "(no git repository or .taskboard/ needed)",
    )
    p_serve.add_argument(
        "--redact", action="store_true",
        help="hide message summaries entirely",
    )
    p_serve.add_argument(
        "--open", action="store_true",
        help="open the console URL in your default browser after startup",
    )
    p_serve.add_argument(
        "--demo", action="store_true",
        help="start a temporary showcase repository with sample tasks, conflicts, and sessions (auto-cleaned on exit)",
    )
    p_serve.add_argument(
        "--workspace", metavar="FILE",
        help="TOML workspace file listing multiple repositories to serve on one console",
    )
    _add_lang(p_serve, "startup message language")
    p_serve.set_defaults(func=cmd_serve)

    p_ci = sub.add_parser(
        "ci",
        help="show recent CI runs and distinguish real failures from runner-capacity cancellations (read-only)",
    )
    p_ci.add_argument(
        "--repo",
        metavar="OWNER/NAME",
        help="GitHub repository to query (default: current git repository)",
    )
    p_ci.add_argument(
        "--branch",
        metavar="NAME",
        help="branch to inspect (default: repository default branch)",
    )
    p_ci.add_argument(
        "--limit",
        type=int,
        default=10,
        metavar="N",
        help="number of recent runs to inspect (default: 10)",
    )
    p_ci.add_argument("--json", action="store_true")
    _add_lang(p_ci, "output language")
    p_ci.set_defaults(func=cmd_ci)

    p_mcp = sub.add_parser(
        "mcp",
        allow_abbrev=False,  # Writes require the full --apply flag.
        help="run the zero-dependency stdio MCP server for AI coding hosts",
    )
    p_mcp.add_argument("mcp_action", choices=("install", "uninstall", "status"), nargs="?",
                       help="manage a registration with --client CLIENT")
    p_mcp.add_argument("--client", type=config.canonical_mcp_client, choices=config.INSTALLABLE_CLIENTS,
                       help="MCP client (claude-code is an alias for claude)")
    p_mcp.add_argument("--command", dest="mcp_command", metavar="PATH",
                       help="MCP executable path for installation (default: atb)")
    mcp_source = p_mcp.add_mutually_exclusive_group()
    mcp_source.add_argument("--demo", action="store_true", help="try scan-only tools on five disposable worktrees")
    mcp_source.add_argument(
        "--repo",
        metavar="PATH",
        help="repository path (default: enclosing git repository)",
    )
    p_mcp.add_argument(
        "--read-only",
        action="store_true",
        help="expose read-only MCP tools only (disable mutating tools)",
    )
    p_mcp.add_argument(
        "--scan-only",
        action="store_true",
        help="expose only the read-only worktree tools and counts, also in initialized projects",
    )
    mcp_action = p_mcp.add_mutually_exclusive_group()
    mcp_action.add_argument(
        "--print-config",
        nargs="?",
        const="all",
        choices=config.MCP_CONFIG_CHOICES,
        metavar="CLIENT",
        help="print MCP host settings (" + ", ".join(config.MCP_CONFIG_CHOICES) + ") and exit",
    )
    mcp_action.add_argument("--install", type=config.canonical_mcp_client, choices=config.INSTALLABLE_CLIENTS,
                            help="preview adding or updating the agent-taskboard server")
    mcp_action.add_argument("--uninstall", type=config.canonical_mcp_client, choices=config.INSTALLABLE_CLIENTS,
                            help="preview removing the agent-taskboard server")
    write_mode = p_mcp.add_mutually_exclusive_group()
    write_mode.add_argument("--dry-run", action="store_true", help="preview changes without writing (default)")
    write_mode.add_argument("--apply", action="store_true", help="write changes atomically with a backup")
    p_mcp.add_argument("--scope", choices=("project", "user"), help="choose the client config location")
    p_mcp.add_argument("--target", "--config", action="append", metavar="FILE", help="override the client config file path")
    p_mcp.add_argument("--json", action="store_true", help="report the install or uninstall plan as JSON")
    p_mcp.set_defaults(func=cmd_mcp)

    p_mcp_config = sub.add_parser("mcp-config", help="print OpenCode MCP settings")
    p_mcp_config.add_argument("--format", choices=("v1", "v2"), default="v2")
    source = p_mcp_config.add_mutually_exclusive_group()
    source.add_argument("--repo", metavar="PATH")
    source.add_argument("--demo", action="store_true")
    p_mcp_config.add_argument("--read-only", action="store_true")
    p_mcp_config.add_argument("--scan-only", action="store_true")
    p_mcp_config.set_defaults(func=cmd_mcp)

    p_run = sub.add_parser(
        "run",
        help="opt-in headless agent runner inside a task's isolated worktree",
    )
    p_run.add_argument(
        "id",
        nargs="?",
        help="task id, e.g. T001 (omit with --list-presets)",
    )
    run_source = p_run.add_mutually_exclusive_group()
    run_source.add_argument(
        "--cmd",
        metavar="TEMPLATE",
        help="override [runners.<agent>].command template for this run",
    )
    run_source.add_argument(
        "--preset", choices=_RUNNER_PRESET_NAMES,
        help="use one built-in runner just for this invocation, without editing config",
    )
    p_run.add_argument(
        "--start",
        action="store_true",
        help="automatically run 'atb start <id>' first if the task is todo or rework",
    )
    p_run.add_argument(
        "--check",
        action="store_true",
        help="run 'atb check --test' automatically after the agent exits",
    )
    _add_lang(p_run, "handoff prompt language written to {prompt_file} (default: en)")
    p_run.add_argument(
        "--timeout",
        type=int,
        metavar="SECONDS",
        help="override runner timeout in seconds",
    )
    run_mode = p_run.add_mutually_exclusive_group()
    run_mode.add_argument("--status", action="store_true", help="show the active agent run or idle state")
    run_mode.add_argument("--tail", action="store_true", help="print the live or most recent agent log tail")
    run_mode.add_argument("--cancel", action="store_true", help="cancel the active agent process group")
    run_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the command without starting a worktree or writing files",
    )
    run_mode.add_argument(
        "--list-presets",
        action="store_true",
        help="print opt-in [runners.<agent>] presets for .taskboard/config.toml and exit",
    )
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_diff = sub.add_parser(
        "diff",
        help="show colorized unified diff (or --stat) with scope badges for a task",
    )
    p_diff.add_argument("id", help="task id, e.g. T001")
    p_diff.add_argument("file", nargs="?", help="optional repository-relative file path to narrow diff")
    p_diff.add_argument("--stat", action="store_true", help="show compact file diffstat table with scope badges")
    diff_scope = p_diff.add_mutually_exclusive_group()
    diff_scope.add_argument("--committed", action="store_true", help="show committed branch diff only")
    diff_scope.add_argument("--uncommitted", action="store_true", help="show uncommitted worktree diff only")
    p_diff.add_argument("--no-color", action="store_true", help="disable ANSI color output")
    p_diff.add_argument("--max-lines", type=int, default=400, metavar="N", help="maximum diff lines rendered per file (default: 400)")
    p_diff.add_argument("--json", action="store_true")
    p_diff.set_defaults(func=cmd_diff)

    p_pr = sub.add_parser(
        "pr",
        help="generate an evidence-backed PR Markdown description (read-only)",
    )
    p_pr.add_argument("id", help="task id, e.g. T001")
    _add_lang(p_pr, "PR description language (default: en)")
    p_pr.add_argument("--copy", action="store_true", help="copy generated PR Markdown to clipboard")
    p_pr.add_argument("--out", metavar="FILE", help="write generated PR Markdown to FILE")
    p_pr.add_argument("--no-notes", action="store_true", help="omit the collapsible progress notes section")
    p_pr.add_argument("--json", action="store_true")
    p_pr.set_defaults(func=cmd_pr)

    p_hooks = sub.add_parser(
        "hooks",
        help="manage opt-in worktree-aware git pre-commit scope guard and pre-push protection",
    )
    p_hooks.add_argument("action", choices=["install", "uninstall", "status", "run"], help="hook management action")
    p_hooks.add_argument("hook", nargs="?", choices=["pre-commit", "pre-push"], help="hook name (required for 'run')")
    p_hooks.add_argument("--pre-commit-only", action="store_true", help="manage pre-commit scope guard only")
    p_hooks.add_argument("--no-push-guard", action="store_true", help="skip installing/uninstalling pre-push guard")
    p_hooks.add_argument("--append", action="store_true", help="append atb hook block after an existing custom hook")
    p_hooks.add_argument("--force", action="store_true", help="overwrite an existing non-atb hook file")
    p_hooks.add_argument("--json", action="store_true")
    p_hooks.set_defaults(func=cmd_hooks)

    p_top = sub.add_parser(
        "top",
        help="run the live interactive terminal dashboard (read-only)",
    )
    p_top.add_argument(
        "--interval",
        type=_positive_float_arg,
        default=2.0,
        metavar="SECONDS",
        help="refresh interval in seconds (default: 2.0)",
    )
    _add_lang(p_top, "dashboard language (default: en)")
    p_top.add_argument(
        "--once",
        action="store_true",
        help="render a single snapshot frame and exit",
    )
    p_top.add_argument(
        "--stale-only",
        action="store_true",
        help="filter to stale doing/rework tasks only",
    )
    p_top.add_argument(
        "--no-color",
        action="store_true",
        help="disable ANSI colors",
    )
    p_top.set_defaults(func=cmd_top)

    p_archive = sub.add_parser(
        "archive",
        help="safely archive finished (done/dropped) task sheets into .taskboard/archive/",
    )
    p_archive.add_argument(
        "ids",
        nargs="*",
        metavar="ID",
        help="optional task ids to inspect/archive (e.g. T001 T002)",
    )
    p_archive.add_argument(
        "--before",
        metavar="DATE",
        help="archive finished tasks created before YYYY-MM-DD or ISO-8601 timestamp",
    )
    p_archive.add_argument(
        "--older-than",
        type=int,
        default=None,
        metavar="DAYS",
        help="archive finished tasks older than DAYS days",
    )
    p_archive.add_argument(
        "--keep-recent",
        type=int,
        default=0,
        metavar="N",
        help="always keep the N most recent eligible finished tasks in .taskboard/tasks/",
    )
    p_archive.add_argument(
        "--apply",
        action="store_true",
        help="move eligible task sheets into .taskboard/archive/ (dry-run by default)",
    )
    p_archive.add_argument(
        "--list",
        action="store_true",
        help="list archived task sheets in .taskboard/archive/",
    )
    p_archive.add_argument(
        "--restore",
        metavar="ID",
        help="restore an archived task sheet back to .taskboard/tasks/",
    )
    _add_lang(p_archive, "output language (default: en)")
    p_archive.add_argument("--json", action="store_true")
    p_archive.set_defaults(func=cmd_archive)

    p_workspace = sub.add_parser(
        "workspace",
        help="discover repositories into workspace.toml or inspect cross-repo status",
    )
    p_workspace.add_argument(
        "action",
        choices=["init", "status"],
        help="workspace action (init or status)",
    )
    p_workspace.add_argument(
        "dirs",
        nargs="*",
        metavar="DIR",
        help="directories to scan for initialized repositories (used with 'init'; default: current directory)",
    )
    p_workspace.add_argument(
        "--out",
        metavar="FILE",
        help="output workspace TOML path for 'init' (default: ~/.config/atb/workspace.toml; '-' for stdout)",
    )
    p_workspace.add_argument(
        "--file",
        metavar="FILE",
        help="workspace TOML path for 'status' (default: ~/.config/atb/workspace.toml)",
    )
    p_workspace.add_argument(
        "--max-depth",
        type=int,
        default=2,
        metavar="N",
        help="maximum directory scan depth for 'init' (default: 2)",
    )
    p_workspace.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing workspace file on 'init'",
    )
    _add_lang(p_workspace, "output language (default: en)")
    p_workspace.add_argument("--json", action="store_true")
    p_workspace.set_defaults(func=cmd_workspace)

    p_standup = sub.add_parser(
        "standup",
        help="generate a daily multi-agent standup digest (text, Markdown, or JSON; read-only)",
    )
    p_standup.add_argument(
        "--since",
        metavar="SPEC",
        default="24h",
        help="activity window for shipped tasks: 12h / 24h / 3d / YYYY-MM-DD / ISO (default: 24h)",
    )
    p_standup.add_argument(
        "--agent",
        type=_nonempty_arg,
        help="only include tasks assigned to this agent",
    )
    _add_lang(p_standup, "digest language (default: en)")
    p_standup.add_argument(
        "--format",
        choices=["text", "markdown"],
        default="text",
        help="output format: text or markdown (default: text)",
    )
    p_standup.add_argument(
        "--copy",
        action="store_true",
        help="copy the rendered standup digest to the clipboard",
    )
    p_standup.add_argument("--json", action="store_true")
    p_standup.set_defaults(func=cmd_standup)

    p_completion = sub.add_parser(
        "completion",
        help="print shell completion script (zsh, bash, fish, powershell)",
    )
    p_completion.add_argument(
        "shell",
        choices=["zsh", "bash", "fish", "powershell"],
        help="target shell",
    )
    p_completion.set_defaults(func=cmd_completion)

    return parser


def _force_utf8_stdio() -> None:
    """Make stdout/stderr UTF-8 so non-ASCII output works everywhere.

    On Windows the default encoding for redirected streams is the ANSI code
    page (cp1252 on many hosts); printing Chinese task titles or arrows then
    raises ``UnicodeEncodeError``.  atb intentionally emits UTF-8 everywhere.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _sniff_ci_report(raw_argv: list[str]) -> tuple[str, str] | None:
    """Detect ``atb lint|check ... --format github|sarif`` before argparse exits."""
    if not raw_argv or raw_argv[0] not in ("lint", "check"):
        return None
    command = raw_argv[0]
    found: str | None = None
    tokens = raw_argv[1:]
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        if tok == "--format" and idx + 1 < len(tokens):
            found = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("--format="):
            found = tok.split("=", 1)[1]
        idx += 1
    if found in ("github", "sarif"):
        return command, found
    return None


def main(argv: list[str] | None = None) -> int:
    from ._stdout import deliver

    return deliver(_main, argv)


def _main(argv: list[str] | None) -> int:
    _force_utf8_stdio()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv and raw_argv[0] == "__complete-ids":
        return completion.main_complete_ids(raw_argv[1:])
    parser = build_parser()
    ci_target = _sniff_ci_report(raw_argv)
    if ci_target is not None:
        import contextlib
        import io

        err_buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(err_buf):
                args = parser.parse_args(raw_argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
            if code == 0:
                return 0
            msg = err_buf.getvalue().strip() or "invalid arguments"
            print(ci_format.render_error(ci_target[0], ci_target[1], msg))
            return code
    else:
        args = parser.parse_args(raw_argv)
    try:
        return args.func(args)
    except AtbError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"atb: error: {exc}", file=sys.stderr)
        return exc.exit_code
