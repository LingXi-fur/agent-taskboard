"""Zero-dependency live interactive terminal dashboard (``atb top``).

Pure Python 3.11+ standard library (ANSI escape sequences + POSIX ``termios``
or Windows ``msvcrt``). Strictly read-only: never modifies any task sheet,
branch, or worktree.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import sys
import time
import tomllib
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path, PureWindowsPath
from typing import Any

from . import checks, config, gitops, notes
from ._lazy import LazyModule
from .errors import AtbError, ConfigError, GitError

handoff = LazyModule("handoff", globals())
scan = LazyModule("scan", globals())
standup = LazyModule("standup", globals())

_STATUS_RANK: dict[str, int] = {
    "review": 0,
    "doing": 1,
    "rework": 2,
    "todo": 3,
    "done": 4,
    "dropped": 5,
}

_STATUS_ICON: dict[str, str] = {
    "todo": "○",
    "doing": "◐",
    "review": "◔",
    "rework": "↺",
    "done": "✓",
    "dropped": "✗",
}

_ANSI_RESET = "\033[0m"
_ANSI_BOLD = "\033[1m"
_ANSI_DIM = "\033[2m"
_ANSI_REV = "\033[7m"
_ANSI_RED = "\033[31m"
_ANSI_GREEN = "\033[32m"
_ANSI_YELLOW = "\033[33m"
_ANSI_BLUE = "\033[34m"
_ANSI_CYAN = "\033[36m"

_TEXTS: dict[str, dict[str, str]] = {
    "en": {
        "title": "atb top",
        "empty": "(no tasks match current filter)",
        "alerts_conflicts": "CONFLICTS",
        "alerts_pending": "PENDING",
        "alerts_stale": "STALE",
        "col_id": "ID",
        "col_status": "STATUS",
        "col_agent": "AGENT",
        "col_title": "TITLE",
        "col_ab": "+/-",
        "col_files": "FILES",
        "col_test": "TEST",
        "col_state": "STATE",
        "inspector_none": "No task selected.",
        "branch": "branch",
        "note": "note",
        "blockers": "blockers",
        "stale": "stale",
        "ready": "READY",
        "blocked": "BLOCKED",
        "dirty": "dirty",
        "keys": "[↑/↓] select [d/Enter] detail [u] standup [r] radar [p] pause [s] stale [R] refresh [l] zh/en [?] help [q] quit",
        "help_title": "Keyboard Shortcuts (press ? or Esc to close)",
        "help_lines": (
            "↑ / k         Move selection up\n"
            "↓ / j         Move selection down\n"
            "d / Enter     Toggle task detail inspector\n"
            "u             Toggle daily standup digest (24h)\n"
            "r             Toggle Worktree Radar & line overlaps\n"
            "s             Toggle stale-only filter\n"
            "p / P         Pause or resume automatic refresh\n"
            "R / Space     Refresh once, even while paused\n"
            "l             Toggle English / 中文\n"
            "?             Toggle this help panel\n"
            "Esc           Close active overlay\n"
            "q / Ctrl-C    Restore terminal and quit"
        ),
        "paused": "PAUSED",
        "stale_mode": "STALE ONLY",
        "detail_title": "Task Detail",
        "detail_hint": "Press d / Enter / Esc to close",
        "detail_footer": "Press d / Enter / Esc to close  ·  [↑/↓] switch  [u] standup  [r] radar  [p] pause  [l] zh/en",
        "detail_agent": "Agent",
        "detail_branch": "Branch",
        "detail_issue": "Issue",
        "detail_git": "Git",
        "detail_files": "files",
        "detail_violations": "violations",
        "detail_idle": "idle",
        "detail_allow": "Allow",
        "detail_deny": "Deny",
        "detail_depends": "Depends",
        "detail_test": "Test",
        "detail_test_pass": "PASS",
        "detail_test_fail": "FAIL",
        "detail_test_none": "not run",
        "detail_blockers": "Blockers",
        "detail_warnings": "Warnings",
        "detail_stale": "Stale",
        "detail_notes": "Notes",
        "detail_notes_none": "(no progress notes)",
        "standup_title": "Daily Standup (24h)",
        "standup_hint": "Press u / Esc to close",
        "standup_footer": "Press u / Esc to close  ·  [r] radar  [p] pause  [R] refresh  [l] zh/en  [q] quit",
        "standup_empty": "(no standup digest available — press R to refresh)",
        "radar_title": "Worktree Radar",
        "radar_summary": "Worktrees {worktrees} · Adoptable {adoptable} · Conflicts {conflicts} · Pending {pending}",
        "radar_findings": "Line overlaps",
        "radar_trees": "Worktrees",
        "radar_adoptable": "adoptable",
        "radar_empty": "No conflicts or overlaps detected.",
        "radar_error": "Scan failed. Check worktrees and target, then press R to retry.",
        "radar_incomplete": "Incomplete scan · Errors {n}",
        "radar_unreviewed": "{n} files beyond the line review limit",
        "radar_unmerged": "unmerged",
        "radar_footer": "r / Esc close · [p] pause · R / Space refresh · l zh/en · q quit",
        "more_lines": "… (+{n} more lines)",
    },
    "zh": {
        "title": "atb top",
        "empty": "（当前筛选条件下没有任务）",
        "alerts_conflicts": "冲突告警",
        "alerts_pending": "未提交重叠",
        "alerts_stale": "卡住告警",
        "col_id": "编号",
        "col_status": "状态",
        "col_agent": "Agent",
        "col_title": "标题",
        "col_ab": "+/-",
        "col_files": "文件",
        "col_test": "测试",
        "col_state": "状态标志",
        "inspector_none": "当前没有选中的任务。",
        "branch": "分支",
        "note": "备注",
        "blockers": "阻塞",
        "stale": "卡住",
        "ready": "可合并",
        "blocked": "被阻塞",
        "dirty": "未提交",
        "keys": "[↑/↓] 选择 [d/Enter] 详情 [u] 站会 [r] 雷达 [p] 暂停 [s] 卡住 [R] 刷新 [l] 中/英 [?] 帮助 [q] 退出",
        "help_title": "快捷键说明（按 ? 或 Esc 关闭）",
        "help_lines": (
            "↑ / k         向上选择任务\n"
            "↓ / j         向下选择任务\n"
            "d / Enter     显示 / 关闭任务详情面板\n"
            "u             显示 / 关闭每日站会摘要 (24h)\n"
            "r             切换工作树雷达与行级重叠\n"
            "s             切换「仅显示卡住」过滤\n"
            "p / P         暂停或恢复自动刷新\n"
            "R / Space     立即刷新一次，暂停时也可用\n"
            "l             切换中文 / English\n"
            "?             显示 / 隐藏此帮助\n"
            "Esc           关闭当前浮层\n"
            "q / Ctrl-C    恢复终端并退出"
        ),
        "paused": "已暂停",
        "stale_mode": "仅卡住",
        "detail_title": "任务详情",
        "detail_hint": "按 d / Enter / Esc 返回列表",
        "detail_footer": "按 d / Enter / Esc 返回列表  ·  [↑/↓] 切换  [u] 站会  [r] 雷达  [p] 暂停  [l] 中/英",
        "detail_agent": "Agent",
        "detail_branch": "分支",
        "detail_issue": "关联 Issue",
        "detail_git": "Git",
        "detail_files": "变更文件",
        "detail_violations": "越界",
        "detail_idle": "空闲",
        "detail_allow": "允许范围",
        "detail_deny": "禁止范围",
        "detail_depends": "前置依赖",
        "detail_test": "测试",
        "detail_test_pass": "通过",
        "detail_test_fail": "失败",
        "detail_test_none": "未运行",
        "detail_blockers": "阻塞项",
        "detail_warnings": "提醒",
        "detail_stale": "卡住原因",
        "detail_notes": "最近备注",
        "detail_notes_none": "（暂无进度备注）",
        "standup_title": "每日站会摘要 (24h)",
        "standup_hint": "按 u / Esc 返回列表",
        "standup_footer": "按 u / Esc 返回列表  ·  [r] 雷达  [p] 暂停  [R] 刷新  [l] 中/英  [q] 退出",
        "standup_empty": "（暂无站会摘要 — 按 R 刷新）",
        "radar_title": "工作树雷达",
        "radar_summary": "工作树 {worktrees} · 可接管 {adoptable} · 冲突 {conflicts} · 未提交重叠 {pending}",
        "radar_findings": "行级重叠",
        "radar_trees": "工作树",
        "radar_adoptable": "可接管",
        "radar_empty": "未发现冲突或重叠。",
        "radar_error": "扫描失败。请检查工作树和目标分支，按 R 重试。",
        "radar_incomplete": "扫描未完成 · {n} 个错误",
        "radar_unreviewed": "{n} 个文件超出行号分析上限",
        "radar_unmerged": "未解决冲突",
        "radar_footer": "r / Esc 关闭 · [p] 暂停 · R / 空格 刷新 · l 中/英 · q 退出",
        "more_lines": "…（另有 {n} 行）",
    },
}


_TERMINAL_ESCAPE = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"  # OSC
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]",  # CSI
    re.DOTALL,
)


def _sanitize_terminal_text(text: str) -> str:
    """Remove terminal sequences and nonprintable characters before layout."""
    if text.isprintable():
        return text
    text = _TERMINAL_ESCAPE.sub("", text)
    return "".join(ch for ch in text if ch.isprintable())


_ZH_STATUS = {
    "todo": "待办", "doing": "进行中", "review": "待审查", "rework": "返工",
    "done": "已完成", "dropped": "已废弃",
}


def _stale_reason(reason: str, zh: bool) -> str:
    if not zh or not reason:
        return reason
    from . import stale

    if reason == stale.REASON_NO_CHECK:
        return "已有提交，但没有 check --test 记录"
    if reason == stale.REASON_QUESTION:
        return "会话以代理提问结束"
    if reason.startswith(stale.REASON_CONFLICT + ": "):
        return "工作树中存在冲突标记：" + reason[len(stale.REASON_CONFLICT) + 2:]
    return reason


def _render_standup(payload: dict[str, Any], lang: str) -> str:
    if lang.startswith("zh"):
        progress = [
            {
                **row,
                "status": _ZH_STATUS.get(row["status"], row["status"]),
                "stale_reason": _stale_reason(row.get("stale_reason") or "", True),
            }
            for row in payload.get("in_progress") or []
        ]
        payload = {**payload, "in_progress": progress}
    return standup.render_standup(payload, lang=lang, fmt="text")


def _display_width(text: str) -> int:
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _truncate(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    text = _sanitize_terminal_text(text)
    if _display_width(text) <= max_width:
        return text
    out: list[str] = []
    width = 0
    limit = max(0, max_width - 1)
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if width + w > limit:
            break
        out.append(ch)
        width += w
    return "".join(out) + ("…" if max_width >= 1 else "")


def _pad(text: str, target_width: int, *, right: bool = False) -> str:
    clipped = _truncate(text, target_width)
    gap = max(0, target_width - _display_width(clipped))
    return (" " * gap + clipped) if right else (clipped + " " * gap)


def _fmt_idle(seconds: Any) -> str:
    if seconds is None:
        return "—"
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h"
    return f"{sec // 86400}d"


def _fmt_duration(seconds: Any) -> str:
    if seconds is None:
        return ""
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        return str(seconds)
    if val < 0:
        val = 0.0
    if val < 60:
        return f"{val:.2f}s"
    mins, rem = divmod(val, 60)
    return f"{int(mins)}m{rem:04.1f}s"


def _fmt_note_line(note: Any) -> str:
    if not isinstance(note, dict):
        text = " ".join(str(note or "").splitlines()).strip()
        return f"• {text}"
    by = str(note.get("by") or "-").strip() or "-"
    ts = str(note.get("timestamp") or "").strip()
    ts_short = ""
    if len(ts) >= 16 and ts[4:5] == "-" and ts[10:11] in ("T", " "):
        ts_short = f"{ts[5:10]} {ts[11:16]} "
    text = " ".join(str(note.get("text") or "").splitlines()).strip().replace("\t", "  ")
    return f"• {ts_short}[{by}] {text}"


def _cli():
    from . import cli

    return cli


def _collect_standup_payload(repo_root: Path, cfg: config.Config) -> dict[str, Any]:
    """Lazily collect the 24h daily standup payload (strictly read-only)."""
    cli = _cli()
    sheets = cli._load_tasks(repo_root)
    return standup.collect_standup(repo_root, cfg, sheets, since="24h")


def _collect_radar_payload(repo_root: Path, cfg: config.Config) -> dict[str, Any]:
    """Scan on demand. Resolved checkout paths stay local to the ownership check."""
    try:
        target = (cfg.target or "").removeprefix("refs/heads/")
        if not target or not gitops.branch_exists(target, cwd=repo_root):
            target = None
        worktree_paths: dict[str, str] = {}
        data = scan.collect_scan(
            repo_root, target=target, lines=True, with_tasks=True, worktree_paths=worktree_paths
        )

        by_branch: dict[str, str] = {}
        by_path: dict[Path, str] = {}
        for sheet in _cli()._load_tasks(repo_root):
            if sheet.status not in ("todo", "doing", "review", "rework"):
                continue
            if sheet.branch:
                by_branch[sheet.branch.removeprefix("refs/heads/")] = sheet.id
            try:
                by_path[checks.resolve_worktree(cfg, sheet).resolve()] = sheet.id
            except (OSError, ValueError):
                pass

        # A partial scan withholds the path map. Branch matches are still useful.
        paths = {key: Path(raw).resolve() for key, raw in worktree_paths.items() if raw}
        main_path = paths.get("W1", repo_root.resolve())
        target_branch = data["target"]["ref"].removeprefix("refs/heads/")
        for row in data["worktrees"]:
            branch = row.get("branch")
            path = paths.get(row["id"])
            task_id = by_branch.get(branch) if branch else None
            if not task_id and path is not None:
                task_id = by_path.get(path)
            row["task_id"] = task_id
            row["adoptable"] = (
                row["id"] != "W1" and path is not None and path != main_path
                and not data["errors"] and not row.get("error") and not task_id
                and bool(branch) and branch != target_branch
            )
    except (AtbError, GitError, OSError, ValueError) as exc:
        # Exception messages from Git and the OS can contain absolute paths.
        return {"error": type(exc).__name__}

    counts = {
        key: len(data[key]) for key in ("worktrees", "conflicts", "pending", "mergeable", "errors")
    }
    counts["adoptable"] = sum(row["adoptable"] for row in data["worktrees"])
    return {
        "counts": counts,
        "worktrees": data["worktrees"],
        "reviews": data.get("reviews", []),
        "unreviewed": data.get("unreviewed", 0),
        "errors": data["errors"],
        "target": data["target"],
    }


_USE_DIR_FD = (
    os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    and os.scandir in os.supports_fd and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def _plain(info: os.stat_result) -> bool:
    return not (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_reparse_tag", 0)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class _Directory:
    """Keep all lookups relative to a checked, open directory where supported."""

    def __init__(self, path: Path, fd: int | None):
        self.path = path
        self.fd = fd

    def info(self, name: str) -> os.stat_result | None:
        try:
            if self.fd is None:
                info = (self.path / name).lstat()
            else:
                info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not _plain(info):
            raise ValueError("unsafe entry")
        return info

    def names(self, cap: int) -> list[str]:
        with os.scandir(self.fd if self.fd is not None else self.path) as scan:
            entries = list(islice(scan, cap + 1))
        if len(entries) > cap:
            raise ValueError("incomplete fingerprint")
        return sorted(entry.name for entry in entries)


@contextmanager
def _directory(path: Path, parent: _Directory | None = None) -> Iterator[_Directory]:
    """Walk every component, never following a directory link or junction."""
    path = path.absolute()
    if parent is None:
        path = _pointer_path(Path.cwd(), str(path))
    base = parent.path if parent else Path(path.anchor)
    fd = parent.fd if parent else None
    with ExitStack() as stack:
        if _USE_DIR_FD:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            if fd is None:
                fd = os.open(base, flags)
                stack.callback(os.close, fd)
        for name in path.relative_to(base).parts:
            if name == "..":
                raise ValueError("unsafe directory component")
            base /= name
            if fd is not None:
                fd = os.open(name, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            else:
                info = base.lstat()
                if not _plain(info) or not stat.S_ISDIR(info.st_mode):
                    raise ValueError("unsafe directory")
        yield _Directory(path, fd)


def _is_directory(path: Path, parent: _Directory | None = None) -> bool:
    try:
        with _directory(path, parent):
            return True
    except (OSError, ValueError):
        return False


def _git_line(path: Path, parent: _Directory | None = None) -> str:
    """Read only small, regular Git pointer files. Never block on a FIFO."""
    try:
        if parent is None:
            with _directory(path.absolute().parent) as directory:
                return _git_line(path, directory)
        info = parent.info(path.name)
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            return ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path.name if parent.fd is not None else path, flags, dir_fd=parent.fd)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                return ""
            raw = os.read(fd, 4097)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return ""
    line = raw.rstrip(b"\r\n")
    if len(raw) > 4096 or b"\0" in line or b"\n" in line or b"\r" in line:
        return ""
    return os.fsdecode(line)


def _pointer_path(base: Path, value: str) -> Path:
    """Normalize Git's relative paths without resolving arbitrary host paths."""
    raw = value.replace("\\", "/")
    if not raw or raw.startswith("//") or ("\\" in value and os.name != "nt"):
        raise ValueError("invalid Git pointer")
    path = Path(raw)
    if path.anchor and not path.is_absolute():
        raise ValueError("drive-relative Git pointer")
    if path.anchor:
        base = Path(path.anchor)
        parts = path.parts[1:]
    else:
        parts = path.parts
        # Never collapse an unchecked component followed by "..".
        while parts and parts[0] == "..":
            base = base.parent
            parts = parts[1:]
    for name in parts:
        if name == ".." or ":" in name or (os.name == "nt" and (
            name.endswith((" ", ".")) or PureWindowsPath(name).is_reserved()
        )):
            raise ValueError("invalid Git component")
    root = base.joinpath(*parts)
    # macOS exposes its temporary directories through these system aliases.
    if sys.platform == "darwin" and root.parts[1:2] in (("var",), ("tmp",)):
        root = Path("/private").joinpath(*root.parts[1:])
    return root


_GIT_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_MAX_CONFIG_BYTES = 256 * 1024
_MAX_SYMREF_DEPTH = 8


def _is_valid_ref(ref: str) -> bool:
    names = ref.split("/", 32)
    return not (
        not ref.startswith("refs/")
        or len(names) > 32
        or "\\" in ref
        or ":" in ref
        or any(
            name in ("", ".", "..")
            or name.endswith((" ", "."))
            or PureWindowsPath(name).is_reserved()
            for name in names
        )
    )


def _is_valid_head(text: str) -> bool:
    if not text:
        return False
    if text.startswith("ref: "):
        return _is_valid_ref(text[5:])
    return bool(_GIT_OID_RE.fullmatch(text))


def _resolve_trusted_git(repo_root: Path) -> tuple[Path, Path] | None:
    """Resolve linked worktree git roots once via Git at startup (0 idle forks)."""
    try:
        marker = repo_root / ".git"
        info = marker.lstat()
        if not _plain(info) or not stat.S_ISREG(info.st_mode):
            return None
        proc = gitops._run(
            ["rev-parse", "--git-dir", "--git-common-dir"],
            cwd=repo_root,
            check=False,
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if proc.returncode != 0 or len(lines) != 2:
            return None
        base = _pointer_path(Path.cwd(), str(repo_root.absolute()))
        gd = _pointer_path(base, lines[0])
        cd = _pointer_path(base, lines[1])
        if gd.parent.name == "worktrees" and gd.parent.parent == cd:
            return (gd, cd)
    except (OSError, GitError, ValueError):
        return None
    return None


def _safe_load_config(repo_root: Path, fallback: config.Config) -> config.Config:
    """Reload ``.taskboard/config.toml`` safely without following symlinks or blocking on FIFOs."""
    cfg_path = repo_root / ".taskboard" / "config.toml"
    try:
        with _directory(repo_root) as repo:
            if repo.info(".taskboard") is None:
                return fallback
            with _directory(repo.path / ".taskboard", repo) as board:
                info = board.info("config.toml")
                if info is None:
                    return config.Config(repo_root=repo_root, config_path=cfg_path)
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG_BYTES:
                    return fallback
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                fd = os.open(
                    "config.toml" if board.fd is not None else board.path / "config.toml",
                    flags,
                    dir_fd=board.fd,
                )
                try:
                    opened = os.fstat(fd)
                    if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                        return fallback
                    chunks: list[bytes] = []
                    total = 0
                    while total <= _MAX_CONFIG_BYTES:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        chunks.append(chunk)
                finally:
                    os.close(fd)
        if total > _MAX_CONFIG_BYTES:
            return fallback
        data = tomllib.loads(b"".join(chunks).decode("utf-8"))
        merged: dict[str, Any] = dict(config.DEFAULTS)
        extra: dict[str, Any] = {}
        for key, value in data.items():
            if key in config.TYPES:
                expected = config.TYPES[key]
                if not isinstance(value, expected):
                    return fallback
                merged[key] = value
            else:
                extra[key] = value
        return config.Config(
            target=merged["target"],
            worktree_root=merged["worktree_root"],
            branch_pattern=merged["branch_pattern"],
            test=merged["test"],
            id_prefix=merged["id_prefix"],
            test_timeout=merged["test_timeout"],
            merge_message=merged["merge_message"],
            isolate_home=merged["isolate_home"],
            require_ready_for_done=merged["require_ready_for_done"],
            stale_hours=merged["stale_hours"],
            extra=extra,
            repo_root=repo_root,
            config_path=cfg_path,
        )
    except (OSError, ValueError, ConfigError, UnicodeError, tomllib.TOMLDecodeError):
        return fallback


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def _top_fingerprint(
    repo_root: Path,
    cfg: config.Config,
    *,
    trusted_git: tuple[Path, Path] | None = None,
) -> tuple[Any, ...] | None:
    """Sample a complete bounded set of board and Git metadata without Git.

    Any unsafe or incomplete scan is a cache miss. Periodic full refreshes
    cover unstaged edits and time-based alerts.
    """
    parts: list[Any] = []
    refs = {"refs/heads/" + (cfg.target or "").removeprefix("refs/heads/")}

    def stamp(directory: _Directory, name: str) -> None:
        info = directory.info(name)
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("unexpected metadata type")
            parts.append((directory.path / name, *_signature(info)))

    def board(root: _Directory) -> None:
        if root.info(".taskboard") is None:
            return
        with _directory(root.path / ".taskboard", root) as directory:
            parts.append(directory.path)
            stamp(directory, "config.toml")
            stamp(directory, "events.jsonl")
            for name in ("tasks", "notes", "runs", "agent-runs"):
                if directory.info(name) is None:
                    continue
                with _directory(directory.path / name, directory) as folder:
                    rows = []
                    for filename in folder.names(512):
                        if name == "tasks" and not filename.endswith(".md"):
                            continue
                        # DirEntry.stat() can report zero device/inode on Windows.
                        info = folder.info(filename)
                        if info is None:
                            raise ValueError("record disappeared during scan")
                        rows.append((filename, *_signature(info)))
                    parts.append((name, tuple(rows)))

    def ref_stamp(common: _Directory, ref: str) -> None:
        seen: set[str] = set()
        cur = ref
        for _ in range(_MAX_SYMREF_DEPTH):
            if cur in seen or not _is_valid_ref(cur):
                raise ValueError("unsafe or cyclic ref")
            seen.add(cur)
            names = cur.split("/")
            try:
                with _directory(common.path.joinpath(*names[:-1]), common) as directory:
                    info = directory.info(names[-1])
                    if info is None:
                        return  # The loose ref may be absent or packed.
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError("unexpected metadata type")
                    parts.append((directory.path / names[-1], *_signature(info)))
                    target = _git_line(directory.path / names[-1], directory)
                    if not target:
                        raise ValueError("unreadable ref")
                    if target.startswith("ref: "):
                        cur = target[5:]
                        continue
                    if not _GIT_OID_RE.fullmatch(target):
                        raise ValueError("invalid ref target")
                    return
            except FileNotFoundError:
                return  # The loose ref may be absent or packed.
        raise ValueError("symbolic ref chain too deep")

    def checkout(directory: _Directory) -> None:
        stamp(directory, "index")
        stamp(directory, "HEAD")
        head = _git_line(directory.path / "HEAD", directory)
        if not _is_valid_head(head):
            raise ValueError("invalid or unreadable HEAD")
        if head.startswith("ref: "):
            refs.add(head[5:])

    try:
        with ExitStack() as stack:
            repo = stack.enter_context(_directory(repo_root))
            board(repo)
            marker = repo.path / ".git"
            info = repo.info(".git")
            if info is None:
                return tuple(parts) or None
            if stat.S_ISDIR(info.st_mode):
                common = stack.enter_context(_directory(marker, repo))
                # A normal repository cannot nominate another metadata root.
                if common.info("commondir") is not None:
                    return None
            elif stat.S_ISREG(info.st_mode):
                stamp(repo, ".git")
                pointer = _git_line(marker, repo)
                if not pointer.startswith("gitdir: "):
                    return None
                gitdir = _pointer_path(repo.path, pointer.removeprefix("gitdir: "))
                if gitdir.parent.name != "worktrees" or not gitdir.name:
                    return None
                # Derive the only possible common directory from the layout.
                # Never follow a linked-worktree .git pointer file unless Git
                # verified the (gitdir, common) pair once at startup.
                shared = gitdir.parent.parent
                if trusted_git is None or (gitdir, shared) != trusted_git:
                    return None
                main = stack.enter_context(_directory(shared.parent))
                common = stack.enter_context(_directory(shared, main))
                with _directory(gitdir, common) as linked:
                    if _pointer_path(gitdir, _git_line(gitdir / "commondir", linked)) != shared:
                        return None
                    if _pointer_path(gitdir, _git_line(gitdir / "gitdir", linked)) != marker:
                        return None
                    stamp(linked, "commondir")
                if not (
                    _is_valid_head(_git_line(shared / "HEAD", common))
                    and _is_directory(shared / "objects", common)
                    and _is_directory(shared / "refs", common)
                ):
                    return None
                if shared.name == ".git":
                    board(main)
                board(common)
            else:
                return None

            parts.append((common.path, info.st_dev, info.st_ino))
            stamp(common, "packed-refs")
            checkout(common)
            if common.info("worktrees") is not None:
                with _directory(common.path / "worktrees", common) as worktrees:
                    for name in worktrees.names(128):
                        with _directory(worktrees.path / name, worktrees) as directory:
                            parts.append(name)
                            stamp(directory, "gitdir")
                            checkout(directory)
            for ref in sorted(refs):
                ref_stamp(common, ref)
            return tuple(parts)
    except (OSError, ValueError):
        return None


def collect_snapshot(
    repo_root: Path, cfg: config.Config, *, lang: str = "en"
) -> dict[str, Any]:
    """Collect a read-only board snapshot for ``atb top``."""
    cli = _cli()
    sheets = cli._load_tasks(repo_root)
    rows, conflicts = cli._build_board_rows(sheets, cfg, repo_root, lang=lang, live=True)
    sheet_by_id = {s.id: s for s in sheets}

    summary = {status: 0 for status in _STATUS_RANK}
    for row in rows:
        st = row.get("status")
        if st in summary:
            summary[st] += 1

    notes_dir = notes.storage_root(repo_root) / ".taskboard" / "notes"
    has_notes_dir = notes_dir.is_dir()
    notes_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        tid = row["id"]
        sheet = sheet_by_id.get(tid)
        row["allow"] = list(sheet.allow) if sheet else []
        row["deny"] = list(sheet.deny) if sheet else []
        row["depends"] = list(sheet.depends) if sheet else []

        raw_issue = (
            sheet.extra.get("issue")
            if (sheet is not None and isinstance(sheet.extra, dict))
            else None
        )
        if raw_issue is None or isinstance(raw_issue, bool):
            row["issue"] = None
        else:
            row["issue"] = str(raw_issue).strip() or None

        test_rec = checks.last_test_record(repo_root, tid)
        if test_rec is not None:
            raw_cmd = test_rec.get("command")
            row["test_cmd"] = (
                str(raw_cmd).strip()
                if isinstance(raw_cmd, str) and raw_cmd.strip()
                else ((sheet.test if sheet and sheet.test else None) or (cfg.test or None))
            )
            row["test_duration"] = test_rec.get("duration")
            row["test_exit_code"] = test_rec.get("exit_code")
        else:
            row["test_cmd"] = (sheet.test if sheet and sheet.test else None) or (cfg.test or None)
            row["test_duration"] = None
            row["test_exit_code"] = None

        task_notes = (
            notes.load_notes(repo_root, tid)
            if has_notes_dir and (notes_dir / f"{tid}.jsonl").is_file()
            else []
        )
        recent = list(task_notes[-3:])
        row["recent_notes"] = recent
        if recent:
            notes_by_id[tid] = recent[-1]

    return {
        "repo_name": repo_root.name,
        "target": cfg.target,
        "upstream": gitops.upstream_status(cfg.target, cwd=repo_root),
        "summary": summary,
        "tasks": rows,
        "conflicts": conflicts,
        "notes_by_id": notes_by_id,
        "generated_at": datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S"),
    }


def _sort_tasks(tasks: list[dict[str, Any]], *, stale_only: bool = False) -> list[dict[str, Any]]:
    filtered = [r for r in tasks if r.get("stale")] if stale_only else list(tasks)
    filtered.sort(
        key=lambda r: (
            _STATUS_RANK.get(r.get("status", ""), 9),
            str(r.get("id", "")),
        )
    )
    return filtered


def _resolve_selection(
    ordered: list[dict[str, Any]],
    selected_id: str | None,
    fallback_idx: int = 0,
) -> tuple[int, str | None]:
    """Resolve pinned ``selected_id`` into ``(index, task_id)`` for ``ordered``.

    When the pinned task is still present, selection follows that task across
    status changes and re-sorts; otherwise it falls back to a clamped index.
    """
    if not ordered:
        return 0, None
    if selected_id is not None:
        for idx, row in enumerate(ordered):
            if row.get("id") == selected_id:
                return idx, selected_id
    idx = max(0, min(fallback_idx, len(ordered) - 1))
    row_id = ordered[idx].get("id")
    return idx, (str(row_id) if row_id is not None else None)


def _render_radar(
    payload: dict[str, Any],
    width: int,
    height: int,
    lang: str,
    paint: Callable[[str, str], str],
    badge: str = "",
) -> str:
    """Fit both review findings and checkout identities in a single terminal box."""
    if width <= 0 or height <= 0:
        return ""
    texts = _TEXTS[lang]
    inner = max(0, width - 4)

    def border(left: str, label: str, right: str) -> str:
        title = _truncate(f"─ {label} ", width - 2)
        return _truncate(left + title + "─" * (width - 2 - _display_width(title)) + right, width)

    lines = [paint(border("╭", badge + texts["radar_title"], "╮"), _ANSI_BOLD + _ANSI_CYAN)]
    if height == 1:
        return lines[0]

    def add(text: str, style: str = "") -> None:
        if len(lines) >= height - 1:
            return
        line = _truncate("│ " + _pad(text, inner) + " │", width)
        lines.append(paint(line, style) if style else line)

    def section(rows: list[tuple[str, str]], budget: int) -> None:
        if len(rows) > budget > 1:
            hidden = len(rows) - budget + 1
            rows = rows[:budget - 1] + [(texts["more_lines"].format(n=hidden), _ANSI_DIM)]
        for text, style in rows[:max(0, budget)]:
            add(text, style)

    if payload.get("error"):
        add(texts["radar_error"], _ANSI_RED)
    else:
        trees = payload.get("worktrees") or []
        counts = payload.get("counts") or {}
        adoptable = counts.get("adoptable", 0)
        add(texts["radar_summary"].format(
            worktrees=counts.get("worktrees", len(trees)), adoptable=adoptable,
            conflicts=counts.get("conflicts", 0), pending=counts.get("pending", 0),
        ), _ANSI_BOLD)
        errors = counts.get("errors") or len(payload.get("errors") or [])
        if errors:
            add(texts["radar_incomplete"].format(n=errors), _ANSI_RED)
        if payload.get("unreviewed"):
            add(texts["radar_unreviewed"].format(n=payload["unreviewed"]), _ANSI_YELLOW)

        findings: list[tuple[str, str]] = []
        reviews = payload.get("reviews") or []
        for kind, tag, style in (
            ("conflicts", "CONFLICT", _ANSI_RED),
            ("pending", "PENDING", _ANSI_YELLOW),
            ("mergeable", "MERGEABLE", _ANSI_GREEN),
        ):
            for item in reviews:
                if item["kind"] != kind:
                    continue
                path = item["file"]
                if PureWindowsPath(path).anchor:
                    path = PureWindowsPath(path).name
                label = _sanitize_terminal_text(f"[{tag}] {item['a']} ↔ {item['b']}  {path}")
                where = _sanitize_terminal_text(handoff.location(item, lang))
                if _display_width(label + " · " + where) <= inner:
                    findings.append((label + " · " + where, style))
                else:
                    findings.extend([(label, style), ("  " + where, "")])
                if item.get("id") and not errors and path.isprintable():
                    file_arg = f"  --file {shlex.quote(path)}"
                    handoff_arg = _sanitize_terminal_text(f"--handoff {item['id']}")
                    hint = f"{file_arg} {handoff_arg}"
                    if _display_width(hint) > inner:
                        findings.append((file_arg, _ANSI_DIM))
                        hint = "  " + handoff_arg
                    findings.append((hint, _ANSI_DIM))

        checkouts: list[tuple[str, str]] = []
        for row in trees:
            if row.get("unmerged"):
                findings.append((f"[{texts['radar_unmerged']}] {row['id']}", _ANSI_RED))
            tag = ""
            if row.get("task_id"):
                tag = f" [{row['task_id']}]"
            elif row.get("adoptable"):
                tag = f" [{texts['radar_adoptable']}]"
            if row.get("error"):
                tag += " [!]"
            name = PureWindowsPath(row.get("name") or "—").name
            branch = row.get("branch") or "HEAD"
            style = _ANSI_RED if row.get("error") else ""
            checkouts.append((f"{row['id']}{tag}  {branch}  ({name})", style))

        if findings:
            add(texts["radar_findings"] + "  ·  atb scan --with-tasks", _ANSI_BLUE + _ANSI_BOLD)
            # Reserve room for checkouts even when the review limit is reached.
            available = max(0, height - len(lines) - 1 - bool(trees))
            section(findings, available - min(len(trees), available // 2))
        elif not errors and not payload.get("unreviewed"):
            add(texts["radar_empty"], _ANSI_GREEN)
        if trees:
            hint = "  ·  atb adopt WORKTREE --agent NAME --dry-run" if adoptable else ""
            add(texts["radar_trees"] + hint, _ANSI_BLUE + _ANSI_BOLD)
            section(checkouts, height - len(lines) - 1)

    lines.append(paint(border("╰", texts["radar_footer"], "╯"), _ANSI_DIM))
    return "\n".join(lines)


def render_frame(
    snapshot: dict[str, Any],
    *,
    width: int = 100,
    height: int = 30,
    selected_idx: int = 0,
    stale_only: bool = False,
    lang: str = "en",
    color: bool = True,
    show_help: bool = False,
    show_detail: bool = False,
    show_standup: bool = False,
    standup_text: str | None = None,
    show_radar: bool = False,
    radar_payload: dict[str, Any] | None = None,
    paused: bool = False,
) -> str:
    """Render one complete terminal frame (pure function, easy to test)."""
    use_color = bool(color) and not os.environ.get("NO_COLOR")
    is_zh = str(lang).lower().startswith("zh")
    texts = _TEXTS["zh"] if is_zh else _TEXTS["en"]
    badge = f"[{texts['paused']}] " if paused else ""
    if stale_only:
        badge += f"[{texts['stale_mode']}] "
    statuses = _ZH_STATUS if is_zh else {}
    w = max(1, int(width))
    h = max(14, int(height))

    def paint(text: str, code: str) -> str:
        return f"{code}{text}{_ANSI_RESET}" if use_color else text

    if show_radar:
        return _render_radar(
            radar_payload or {}, int(width), int(height), "zh" if is_zh else "en", paint, badge
        )

    summary = snapshot.get("summary") or {}
    upstream = snapshot.get("upstream") or {}
    up_name = upstream.get("upstream")
    if up_name:
        ahead = upstream.get("ahead") or 0
        behind = upstream.get("behind") or 0
        up_str = f"{snapshot.get('target', 'main')} ({up_name} +{ahead}/-{behind})"
    else:
        local = "本地" if is_zh else "local"
        up_str = f"{snapshot.get('target', 'main')} ({local})"

    # Never trade an active mode for counts, a timestamp or a long repo name.
    prefix = f" {badge}{texts['title']}"
    left = _sanitize_terminal_text(f"{prefix} · {snapshot.get('repo_name', 'repo')} · {up_str}")
    counts = " ".join(
        f"{statuses.get(key, key)}:{summary.get(key, 0)}"
        for key in ("todo", "doing", "review", "rework", "done")
    )
    right = _sanitize_terminal_text(f"{counts} · {snapshot.get('generated_at', '')} ")
    if _display_width(prefix) + 4 + _display_width(right) > w:
        right = ""
    header_line = paint(_pad(left, w - _display_width(right)) + right, _ANSI_BOLD + _ANSI_CYAN)

    rule = paint("─" * w, _ANSI_DIM)
    lines: list[str] = [header_line, rule]

    # Alerts strip
    conf_obj = snapshot.get("conflicts") or {}
    real_conflicts = conf_obj.get("conflicts") or []
    drift = conf_obj.get("drift") or []
    if real_conflicts or drift:
        parts = [
            f"{c['a']}↔{c['b']}: {','.join(c.get('files') or [])}"
            for c in real_conflicts[:3]
        ]
        parts.extend(
            f"{d['task']} {'基线漂移' if is_zh else 'drift'}: {','.join(d.get('files') or [])}"
            for d in drift[:2]
        )
        alert = _truncate(f"⚠ {texts['alerts_conflicts']}: " + " | ".join(parts), w)
        lines.append(paint(alert, _ANSI_BOLD + _ANSI_RED))

    pending = conf_obj.get("pending") or []
    if pending:
        parts = [
            f"{p['a']}↔{p['b']}: {','.join(p['files'])}" for p in pending[:3]
        ]
        alert = _truncate(f"△ {texts['alerts_pending']}: " + " | ".join(parts), w)
        lines.append(paint(alert, _ANSI_BOLD + _ANSI_YELLOW))

    stale_rows = [r for r in (snapshot.get("tasks") or []) if r.get("stale")]
    if stale_rows:
        stale_parts = [
            f"{r['id']}({_fmt_idle(r.get('idle_seconds'))})" for r in stale_rows[:4]
        ]
        alert = _truncate(f"△ {texts['alerts_stale']}: " + ", ".join(stale_parts), w)
        lines.append(paint(alert, _ANSI_BOLD + _ANSI_YELLOW))

    if show_help:
        lines.append(paint(_truncate(texts["help_title"], w), _ANSI_BOLD + _ANSI_BLUE))
        for hl in texts["help_lines"].splitlines():
            lines.append(_truncate("  " + hl.replace("\t", "  "), w))
        lines.append(rule)
        lines.append(paint(_truncate(texts["keys"], w), _ANSI_DIM))
        return "\n".join(lines)

    if show_standup:
        standup_hdr = (
            f"{texts['standup_title']}（{texts['standup_hint']}）"
            if is_zh
            else f"{texts['standup_title']}  ({texts['standup_hint']})"
        )
        lines.append(paint(_truncate(standup_hdr, w), _ANSI_BOLD + _ANSI_BLUE))
        body_budget = max(3, h - len(lines) - 2)
        raw_standup = (standup_text or "").replace("\r\n", "\n").replace("\r", "\n")
        if not raw_standup.strip():
            lines.append(paint(_truncate("  " + texts["standup_empty"], w), _ANSI_DIM))
        else:
            # Split strictly on '\n' so C1/Unicode line breaks (e.g. U+0085 NEL)
            # cannot inject forged status rows before sanitization.
            raw_lines = raw_standup.split("\n")
            if len(raw_lines) > body_budget:
                shown = raw_lines[: max(1, body_budget - 1)]
                hidden = len(raw_lines) - len(shown)
            else:
                shown = raw_lines
                hidden = 0
            for raw_ln in shown:
                clean = _sanitize_terminal_text(raw_ln.replace("\t", "  "))
                if not clean.strip():
                    lines.append("")
                    continue
                clipped = _truncate("  " + clean, w)
                stripped = clean.lstrip()
                if stripped.startswith(("[ready]", "[就绪]")):
                    lines.append(paint(clipped, _ANSI_GREEN))
                elif stripped.startswith(("[block]", "[conf]", "[drift]", "[阻塞]", "[冲突]", "[漂移]")):
                    lines.append(paint(clipped, _ANSI_RED))
                elif "STALE:" in clean or "卡住:" in clean:
                    lines.append(paint(clipped, _ANSI_YELLOW))
                elif stripped.endswith((":", "：")) and not stripped.startswith("["):
                    lines.append(paint(clipped, _ANSI_BOLD + _ANSI_CYAN))
                else:
                    lines.append(clipped)
            if hidden > 0:
                lines.append(
                    paint(_truncate("  " + texts["more_lines"].format(n=hidden), w), _ANSI_DIM)
                )
        lines.append(rule)
        lines.append(paint(_truncate(texts["standup_footer"], w), _ANSI_DIM))
        return "\n".join(lines)

    ordered = _sort_tasks(snapshot.get("tasks") or [], stale_only=stale_only)
    if ordered:
        sel = max(0, min(selected_idx, len(ordered) - 1))
    else:
        sel = 0

    if show_detail:
        if not ordered:
            empty_hdr = (
                f"{texts['detail_title']}（{texts['detail_hint']}）"
                if is_zh
                else f"{texts['detail_title']}  ({texts['detail_hint']})"
            )
            lines.append(paint(_truncate(empty_hdr, w), _ANSI_BOLD + _ANSI_BLUE))
            lines.append(paint(_truncate("  " + texts["inspector_none"], w), _ANSI_DIM))
            lines.append(rule)
            lines.append(paint(_truncate(texts["detail_footer"], w), _ANSI_DIM))
            return "\n".join(lines)

        cur = ordered[sel]
        pos_tag = f"[{sel + 1}/{len(ordered)}]"
        detail_hdr = (
            f"{texts['detail_title']} {pos_tag} · {cur.get('id', '')}（{texts['detail_hint']}）"
            if is_zh
            else f"{texts['detail_title']} {pos_tag} · {cur.get('id', '')} ({texts['detail_hint']})"
        )
        lines.append(paint(_truncate(detail_hdr, w), _ANSI_BOLD + _ANSI_BLUE))
        body_budget = max(4, h - len(lines) - 2)
        body_lines: list[str] = []

        st = str(cur.get("status") or "todo")
        icon = _STATUS_ICON.get(st, "○")
        title_txt = " ".join(str(cur.get("title") or "").splitlines()).strip().replace("\t", "  ")
        body_lines.append(
            paint(_truncate(f"  {icon} [{statuses.get(st, st)}] {cur.get('id', '')} · {title_txt}", w), _ANSI_BOLD)
        )

        # Agent / Issue / Readiness / Idle
        meta_parts = [f"{texts['detail_agent']}: {cur.get('agent') or '-'}"]
        issue_val = cur.get("issue")
        if issue_val:
            meta_parts.append(f"{texts['detail_issue']}: {str(issue_val).strip()}")
        if cur.get("ready") is True:
            meta_parts.append(f"✓ {texts['ready']}")
        elif cur.get("ready") is False:
            meta_parts.append(f"✗ {texts['blocked']}")
        if cur.get("idle_seconds") is not None:
            meta_parts.append(f"{texts['detail_idle']}: {_fmt_idle(cur.get('idle_seconds'))}")
        body_lines.append(_truncate("  " + " · ".join(meta_parts), w))

        # Branch & Git stats
        branch_txt = str(cur.get("branch") or "").strip() or "—"
        body_lines.append(_truncate(f"  {texts['detail_branch']}: {branch_txt}", w))

        ahead_val = cur.get("ahead")
        behind_val = cur.get("behind")
        ab_str = f"+{ahead_val}/-{behind_val}" if ahead_val is not None else "—"
        files_val = cur.get("changed_files")
        if files_val is not None:
            files_str = str(files_val)
        else:
            files_str = "0" if cur.get("branch") else "—"
        dirty_val = cur.get("dirty")
        dirty_str = str(dirty_val) if dirty_val is not None else "—"
        git_parts = [
            f"{texts['detail_git']}: {ab_str}",
            f"{texts['detail_files']}: {files_str}",
            f"{texts['dirty']}: {dirty_str}",
        ]
        viol_val = cur.get("violations")
        if viol_val:
            git_parts.append(f"{texts['detail_violations']}: {viol_val}")
        git_line = _truncate("  " + " · ".join(git_parts), w)
        if viol_val:
            body_lines.append(paint(git_line, _ANSI_RED))
        elif dirty_val:
            body_lines.append(paint(git_line, _ANSI_CYAN))
        else:
            body_lines.append(git_line)

        # Scope (allow / deny) & depends
        allow_list = [str(p) for p in (cur.get("allow") or []) if str(p).strip()]
        deny_list = [str(p) for p in (cur.get("deny") or []) if str(p).strip()]
        deps_list = [str(d) for d in (cur.get("depends") or []) if str(d).strip()]
        body_lines.append(
            _truncate(
                f"  {texts['detail_allow']}: {', '.join(allow_list) if allow_list else '—'}",
                w,
            )
        )
        body_lines.append(
            _truncate(
                f"  {texts['detail_deny']}: {', '.join(deny_list) if deny_list else '—'}",
                w,
            )
        )
        body_lines.append(
            _truncate(
                f"  {texts['detail_depends']}: {', '.join(deps_list) if deps_list else '—'}",
                w,
            )
        )

        # Test status, duration, exit code & command
        t_res = cur.get("last_test") or (
            cur.get("test") if isinstance(cur.get("test"), str) else None
        )
        t_exit = cur.get("test_exit_code")
        if t_res is None and t_exit is not None:
            t_res = "ok" if t_exit == 0 else "fail"
        t_dur = _fmt_duration(cur.get("test_duration"))
        t_cmd = " ".join(str(cur.get("test_cmd") or "").splitlines()).strip().replace("\t", "  ")
        if t_res == "ok":
            t_label = f"✓ {texts['detail_test_pass']}"
            t_color = _ANSI_GREEN
        elif t_res == "fail":
            t_label = f"✗ {texts['detail_test_fail']}"
            t_color = _ANSI_RED
        else:
            t_label = f"— {texts['detail_test_none']}"
            t_color = _ANSI_DIM
        t_meta: list[str] = []
        if t_dur:
            t_meta.append(t_dur)
        if t_exit is not None:
            t_meta.append(f"exit={t_exit}")
        t_line = f"  {texts['detail_test']}: {t_label}"
        if t_meta:
            t_line += f" ({', '.join(t_meta)})"
        if t_cmd:
            t_line += f" · {t_cmd}"
        body_lines.append(paint(_truncate(t_line, w), t_color))

        # Blockers, warnings & stale reason
        raw_blockers = cur.get("blockers") or []
        if raw_blockers:
            b_codes: list[str] = []
            b_msgs: list[str] = []
            for item in raw_blockers:
                if isinstance(item, dict):
                    code = str(item.get("code") or "?").strip()
                    msg = " ".join(str(item.get("message") or "").splitlines()).strip()
                    b_codes.append(code)
                    if msg:
                        b_msgs.append(msg)
                else:
                    b_codes.append(str(item).strip())
            b_txt = ", ".join(b_codes)
            if b_msgs:
                b_txt += " — " + "; ".join(b_msgs)
            body_lines.append(
                paint(_truncate(f"  {texts['detail_blockers']}: {b_txt}", w), _ANSI_RED)
            )

        raw_warnings = cur.get("warnings") or []
        if raw_warnings:
            w_parts: list[str] = []
            for item in raw_warnings:
                if isinstance(item, dict):
                    val = item.get("message") or item.get("code") or "?"
                else:
                    val = item
                cleaned = " ".join(str(val).splitlines()).strip()
                if cleaned:
                    w_parts.append(cleaned)
            if w_parts:
                body_lines.append(
                    paint(
                        _truncate(f"  {texts['detail_warnings']}: {'; '.join(w_parts)}", w),
                        _ANSI_YELLOW,
                    )
                )

        if cur.get("stale") or cur.get("stale_reason"):
            reason = _stale_reason(str(cur.get("stale_reason") or texts["stale"]), is_zh)
            body_lines.append(
                paint(_truncate(f"  {texts['detail_stale']}: {reason}", w), _ANSI_YELLOW)
            )

        # Latest up to 3 progress notes (with fallback to notes_by_id for legacy snapshots)
        recent_notes = list(cur.get("recent_notes") or [])[-3:]
        if not recent_notes:
            fallback_note = (snapshot.get("notes_by_id") or {}).get(cur.get("id"))
            if fallback_note:
                recent_notes = [fallback_note]

        remaining_slots = body_budget - len(body_lines)
        if not recent_notes:
            body_lines.append(
                paint(
                    _truncate(f"  {texts['detail_notes']}: {texts['detail_notes_none']}", w),
                    _ANSI_DIM,
                )
            )
        elif remaining_slots >= len(recent_notes) + 1:
            body_lines.append(
                paint(_truncate(f"  {texts['detail_notes']}:", w), _ANSI_BOLD + _ANSI_DIM)
            )
            for note_item in recent_notes:
                body_lines.append(
                    paint(_truncate("    " + _fmt_note_line(note_item), w), _ANSI_DIM)
                )
        else:
            # Compact inline presentation when terminal height is tight
            latest_first = list(reversed(recent_notes))
            body_lines.append(
                paint(
                    _truncate(
                        f"  {texts['detail_notes']}: {_fmt_note_line(latest_first[0])}",
                        w,
                    ),
                    _ANSI_DIM,
                )
            )
            for note_item in latest_first[1:]:
                body_lines.append(
                    paint(_truncate("    " + _fmt_note_line(note_item), w), _ANSI_DIM)
                )

        if len(body_lines) > body_budget:
            keep = max(1, body_budget - 1)
            hidden = len(body_lines) - keep
            body_lines = body_lines[:keep]
            body_lines.append(
                paint(_truncate("  " + texts["more_lines"].format(n=hidden), w), _ANSI_DIM)
            )

        lines.extend(body_lines)
        lines.append(rule)
        lines.append(paint(_truncate(texts["detail_footer"], w), _ANSI_DIM))
        return "\n".join(lines)

    # Column widths responsive to terminal width
    id_w = 6
    st_w = 9
    ag_w = 11
    ab_w = 7
    fl_w = 5
    tst_w = 4
    state_w = 12
    fixed = 2 + id_w + st_w + ag_w + ab_w + fl_w + tst_w + state_w + 7
    title_w = max(12, w - fixed)

    col_hdr = (
        "  "
        + _pad(texts["col_id"], id_w) + " "
        + _pad(texts["col_status"], st_w) + " "
        + _pad(texts["col_agent"], ag_w) + " "
        + _pad(texts["col_title"], title_w) + " "
        + _pad(texts["col_ab"], ab_w, right=True) + " "
        + _pad(texts["col_files"], fl_w, right=True) + " "
        + _pad(texts["col_test"], tst_w, right=True) + " "
        + _pad(texts["col_state"], state_w)
    )
    lines.append(paint(_truncate(col_hdr, w), _ANSI_BOLD + _ANSI_DIM))

    # Reserve bottom 5 lines for rule + inspector (3) + rule + keys
    max_rows = max(3, h - len(lines) - 6)
    if not ordered:
        lines.append(paint(_truncate("  " + texts["empty"], w), _ANSI_DIM))
    else:
        start = 0
        if sel >= max_rows:
            start = sel - max_rows + 1
        visible = ordered[start : start + max_rows]
        for idx_offset, row in enumerate(visible):
            abs_idx = start + idx_offset
            is_sel = abs_idx == sel
            marker = "▸ " if is_sel else "  "
            st = str(row.get("status") or "todo")
            icon = _STATUS_ICON.get(st, "○")
            ahead = row.get("ahead")
            behind = row.get("behind")
            ab_str = f"+{ahead}/-{behind}" if ahead is not None else "—"
            files_str = str(row.get("changed_files") or 0) if row.get("branch") else "—"
            t_res = row.get("last_test") or (row.get("test") if isinstance(row.get("test"), str) else None)
            if t_res == "ok":
                test_str = "✓"
            elif t_res == "fail":
                test_str = "✗"
            else:
                test_str = "—"

            if row.get("stale"):
                flag_str = f"⚠ {texts['stale']}"
                flag_color = _ANSI_YELLOW
            elif row.get("ready") is True:
                flag_str = f"✓ {texts['ready']}"
                flag_color = _ANSI_GREEN
            elif row.get("ready") is False:
                flag_str = f"✗ {texts['blocked']}"
                flag_color = _ANSI_RED
            elif row.get("dirty"):
                flag_str = f"• {texts['dirty']}:{row['dirty']}"
                flag_color = _ANSI_CYAN
            else:
                flag_str = _fmt_idle(row.get("idle_seconds")) if row.get("idle_seconds") is not None else ""
                flag_color = _ANSI_DIM

            raw_line = (
                marker
                + _pad(str(row.get("id", "")), id_w) + " "
                + _pad(f"{icon} {statuses.get(st, st)}", st_w) + " "
                + _pad(str(row.get("agent") or "-"), ag_w) + " "
                + _pad(str(row.get("title") or ""), title_w) + " "
                + _pad(ab_str, ab_w, right=True) + " "
                + _pad(files_str, fl_w, right=True) + " "
                + _pad(test_str, tst_w, right=True) + " "
                + _pad(flag_str, state_w)
            )
            clipped = _pad(raw_line, w)
            if is_sel:
                lines.append(paint(clipped, _ANSI_REV + _ANSI_BOLD))
            elif st in ("done", "dropped"):
                lines.append(paint(clipped, _ANSI_DIM))
            else:
                lines.append(paint(clipped, flag_color) if flag_color in (_ANSI_RED, _ANSI_YELLOW) else clipped)

    lines.append(rule)

    # Selected task inspector footer
    if ordered:
        cur = ordered[sel]
        branch_txt = cur.get("branch") or "—"
        insp1 = f" {cur['id']} · {cur.get('title', '')}  [{texts['branch']}: {branch_txt}]"
        lines.append(paint(_truncate(insp1, w), _ANSI_BOLD))

        details: list[str] = []
        if cur.get("blockers"):
            codes = ", ".join(
                str(b.get("code", "?") if isinstance(b, dict) else b) for b in cur["blockers"]
            )
            details.append(f"{texts['blockers']}: {codes}")
        if cur.get("stale") and cur.get("stale_reason"):
            details.append(f"{texts['stale']}: {_stale_reason(cur['stale_reason'], is_zh)}")
        if cur.get("violations"):
            details.append(f"{texts['detail_violations']}={cur['violations']}")
        if cur.get("dirty"):
            details.append(f"{texts['dirty']}={cur['dirty']}")
        if details:
            lines.append(paint(" " + _truncate(" · ".join(details), w - 1), _ANSI_YELLOW))

        last_note = (snapshot.get("notes_by_id") or {}).get(cur["id"])
        if last_note:
            note_line = f" {texts['note']} ({last_note.get('by', '-')}): {last_note.get('text', '')}"
            lines.append(paint(_truncate(note_line, w), _ANSI_DIM))
    else:
        lines.append(paint(" " + _truncate(texts["inspector_none"], w - 1), _ANSI_DIM))

    lines.append(rule)
    lines.append(paint(_truncate(texts["keys"], w), _ANSI_DIM))
    return "\n".join(lines)


def _read_key_posix(timeout: float) -> str | None:
    import select

    fd = sys.stdin.fileno()
    ready, _, _ = select.select([fd], [], [], max(0.05, timeout))
    if not ready:
        return None
    ch = os.read(fd, 1).decode("utf-8", errors="ignore")
    if ch == "\x1b":
        # Check for ANSI arrow escape sequence (\x1b[A / \x1b[B)
        r2, _, _ = select.select([fd], [], [], 0.02)
        if r2:
            seq = os.read(fd, 2).decode("utf-8", errors="ignore")
            if seq == "[A":
                return "UP"
            if seq == "[B":
                return "DOWN"
        return "ESC"
    return ch


def _read_key_windows(timeout: float) -> str | None:
    import msvcrt

    deadline = time.monotonic() + max(0.05, timeout)
    while time.monotonic() < deadline:
        if msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                code = msvcrt.getwch()
                if code == "H":
                    return "UP"
                if code == "P":
                    return "DOWN"
                return None
            if ch == "\x1b":
                return "ESC"
            return ch
        time.sleep(0.05)
    return None


def run_top(
    repo_root: Path,
    cfg: config.Config,
    *,
    interval: float = 2.0,
    lang: str = "en",
    once: bool = False,
    stale_only: bool = False,
    color: bool | None = None,
) -> int:
    """Run the live terminal dashboard (or single snapshot with ``once=True``)."""
    is_tty = sys.stdout.isatty() and sys.stdin.isatty()
    use_color = (not os.environ.get("NO_COLOR")) if color is None else bool(color)

    if once or not is_tty:
        size = shutil.get_terminal_size((100, 30))
        snap = collect_snapshot(repo_root, cfg, lang=lang)
        print(
            render_frame(
                snap,
                width=size.columns,
                height=size.lines,
                selected_idx=0,
                stale_only=stale_only,
                lang=lang,
                color=use_color and sys.stdout.isatty() if color is None else use_color,
            )
        )
        return 0

    selected = 0
    selected_id: str | None = None
    overlay: str | None = None
    radar_payload: dict[str, Any] | None = None
    standup_payload: dict[str, Any] | None = None
    standup_text: str | None = None
    cur_cfg = cfg
    cur_lang = lang
    cur_stale = stale_only
    paused = False
    last_frame: str | None = None
    last_size: tuple[int, int] | None = None
    full_interval = max(interval * 15.0, 30.0)
    last_fp = None
    last_refresh = last_full_refresh = 0.0
    snap: dict[str, Any] = {}
    trusted_git = _resolve_trusted_git(repo_root)

    def _sample_fp(target_cfg: config.Config) -> tuple[Any, ...] | None:
        if trusted_git is None:
            return _top_fingerprint(repo_root, target_cfg)
        return _top_fingerprint(repo_root, target_cfg, trusted_git=trusted_git)

    def refresh(*, initial: bool = False, automatic: bool = False, language: bool = False) -> bool:
        nonlocal cur_cfg, last_fp, last_refresh, last_full_refresh, snap
        nonlocal radar_payload, standup_payload, standup_text

        # Retain the pre-collection sample so a concurrent write is visible
        # on the next tick. Manual refreshes must advance this baseline too.
        fp_before = _sample_fp(cur_cfg)
        if automatic and fp_before is not None and fp_before == last_fp:
            now = time.monotonic()
            if now - last_full_refresh < full_interval:
                last_refresh = now
                return False

        reuse_overlay = language and fp_before == last_fp
        if not initial:
            updated = _safe_load_config(repo_root, cur_cfg)
            if updated.target != cur_cfg.target:
                reuse_overlay = False
                # Re-sample fingerprint for the new target, then reload config
                # strictly AFTER fp_before so a concurrent second edit can never
                # advance last_fp past the collected config/snapshot.
                fp_before = _sample_fp(updated)
                updated_after = _safe_load_config(repo_root, updated)
                if updated_after.target != updated.target:
                    fp_before = None
                cur_cfg = updated_after
            else:
                cur_cfg = updated

        snap = collect_snapshot(repo_root, cur_cfg, lang=cur_lang)
        if overlay == "radar" and not reuse_overlay:
            radar_payload = _collect_radar_payload(repo_root, cur_cfg)
        if overlay == "standup":
            if not reuse_overlay or standup_payload is None:
                standup_payload = _collect_standup_payload(repo_root, cur_cfg)
            standup_text = _render_standup(standup_payload, cur_lang)
        else:
            standup_payload = standup_text = None
        last_fp = fp_before
        last_refresh = last_full_refresh = time.monotonic()
        return True

    old_termios = None

    if os.name != "nt":
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_termios = termios.tcgetattr(fd)
        tty.setcbreak(fd)

    try:
        sys.stdout.write("\033[?1049h\033[?25l")
        sys.stdout.flush()
        refresh(initial=True)
        redraw = True
        while True:
            size = shutil.get_terminal_size((100, 30))
            dimensions = (size.columns, size.lines)
            if redraw or dimensions != last_size:
                ordered = _sort_tasks(snap.get("tasks") or [], stale_only=cur_stale)
                selected, selected_id = _resolve_selection(ordered, selected_id, selected)
                frame = render_frame(
                    snap,
                    width=size.columns,
                    height=size.lines,
                    selected_idx=selected,
                    stale_only=cur_stale,
                    lang=cur_lang,
                    color=use_color,
                    show_help=overlay == "help",
                    show_detail=overlay == "detail",
                    show_standup=overlay == "standup",
                    standup_text=standup_text,
                    show_radar=overlay == "radar",
                    radar_payload=radar_payload,
                    paused=paused,
                )
                if frame != last_frame or dimensions != last_size:
                    sys.stdout.write("\033[H\033[2J" + frame)
                    sys.stdout.flush()
                    last_frame, last_size = frame, dimensions

            # While paused, wake only for input and occasional resize checks.
            remaining = 2.0 if paused else max(0.05, interval - (time.monotonic() - last_refresh))
            key = (
                _read_key_windows(remaining)
                if os.name == "nt"
                else _read_key_posix(remaining)
            )
            if key in ("q", "Q", "\x03"):
                return 0
            redraw = key is not None
            if key in ("p", "P"):
                paused = not paused
            elif key in ("j", "J", "DOWN"):
                if ordered:
                    selected = min(len(ordered) - 1, selected + 1)
                    row_id = ordered[selected].get("id")
                    selected_id = str(row_id) if row_id is not None else None
            elif key in ("k", "K", "UP"):
                if ordered:
                    selected = max(0, min(len(ordered) - 1, selected) - 1)
                    row_id = ordered[selected].get("id")
                    selected_id = str(row_id) if row_id is not None else None
                else:
                    selected = 0
                    selected_id = None
            elif key in ("\r", "\n", "d", "D"):
                overlay = None if overlay == "detail" else "detail"
            elif key in ("u", "U"):
                overlay = None if overlay == "standup" else "standup"
                if overlay == "standup":
                    if standup_payload is None:
                        standup_payload = _collect_standup_payload(repo_root, cur_cfg)
                    standup_text = _render_standup(standup_payload, cur_lang)
            elif key == "r":
                overlay = None if overlay == "radar" else "radar"
                if overlay == "radar":
                    radar_payload = _collect_radar_payload(repo_root, cur_cfg)
            elif key in ("s", "S"):
                cur_stale = not cur_stale
                next_ordered = _sort_tasks(snap.get("tasks") or [], stale_only=cur_stale)
                selected, selected_id = _resolve_selection(next_ordered, selected_id, 0)
            elif key in ("l", "L"):
                cur_lang = "en" if cur_lang.startswith("zh") else "zh"
                # Readiness messages are localized during collection. This
                # explicit refresh leaves automatic polling paused.
                refresh(language=True)
            elif key == "?":
                overlay = None if overlay == "help" else "help"
            elif key == "ESC":
                overlay = None
            else:
                automatic = key not in ("R", " ")
                if automatic and (paused or time.monotonic() - last_refresh < interval):
                    continue
                redraw = refresh(automatic=automatic)
            if overlay != "radar":
                radar_payload = None
    except KeyboardInterrupt:
        return 0
    finally:
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()
        if old_termios is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_termios)
