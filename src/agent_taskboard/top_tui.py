"""Zero-dependency live interactive terminal dashboard (``atb top``).

Pure Python 3.11+ standard library (ANSI escape sequences + POSIX ``termios``
or Windows ``msvcrt``). Strictly read-only: never modifies any task sheet,
branch, or worktree.
"""

from __future__ import annotations

import os
import shutil
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gitops, notes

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
        "keys": "[↑/↓ j/k] select  [s] stale-only  [r] refresh  [l] zh/en  [?] help  [q] quit",
        "help_title": "Keyboard Shortcuts (press ? or Esc to close)",
        "help_lines": (
            "↑ / k       Move selection up\n"
            "↓ / j       Move selection down\n"
            "s           Toggle stale-only filter\n"
            "r           Force immediate refresh\n"
            "l           Toggle English / 中文\n"
            "?           Toggle this help panel\n"
            "q / Ctrl-C  Restore terminal and quit"
        ),
        "stale_mode": "STALE ONLY",
    },
    "zh": {
        "title": "atb top",
        "empty": "（当前筛选条件下没有任务）",
        "alerts_conflicts": "冲突告警",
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
        "keys": "[↑/↓ j/k] 选择  [s] 仅卡住  [r] 刷新  [l] 中/英  [?] 帮助  [q] 退出",
        "help_title": "快捷键说明（按 ? 或 Esc 关闭）",
        "help_lines": (
            "↑ / k       向上选择任务\n"
            "↓ / j       向下选择任务\n"
            "s           切换「仅显示卡住」过滤\n"
            "r           立即重新扫描\n"
            "l           切换中文 / English\n"
            "?           显示 / 隐藏此帮助\n"
            "q / Ctrl-C  恢复终端并退出"
        ),
        "stale_mode": "仅卡住",
    },
}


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


def _cli():
    from . import cli

    return cli


def collect_snapshot(
    repo_root: Path, cfg: config.Config, *, lang: str = "en"
) -> dict[str, Any]:
    """Collect a read-only board snapshot for ``atb top``."""
    cli = _cli()
    sheets = cli._load_tasks(repo_root)
    rows, conflicts = cli._build_board_rows(sheets, cfg, repo_root, lang=lang)
    summary = {status: 0 for status in _STATUS_RANK}
    for row in rows:
        st = row.get("status")
        if st in summary:
            summary[st] += 1

    notes_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("status") in checks.ACTIVE_STATUSES or row.get("status") == "todo":
            task_notes = notes.load_notes(repo_root, row["id"])
            if task_notes:
                notes_by_id[row["id"]] = task_notes[-1]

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
) -> str:
    """Render one complete terminal frame (pure function, easy to test)."""
    use_color = bool(color) and not os.environ.get("NO_COLOR")
    texts = _TEXTS["zh"] if str(lang).lower().startswith("zh") else _TEXTS["en"]
    w = max(56, int(width))
    h = max(14, int(height))

    def paint(text: str, code: str) -> str:
        return f"{code}{text}{_ANSI_RESET}" if use_color else text

    summary = snapshot.get("summary") or {}
    upstream = snapshot.get("upstream") or {}
    up_name = upstream.get("upstream")
    if up_name:
        ahead = upstream.get("ahead") or 0
        behind = upstream.get("behind") or 0
        up_str = f"{snapshot.get('target', 'main')} ({up_name} +{ahead}/-{behind})"
    else:
        up_str = f"{snapshot.get('target', 'main')} (local)"

    counts_str = (
        f"todo:{summary.get('todo', 0)} "
        f"doing:{summary.get('doing', 0)} "
        f"review:{summary.get('review', 0)} "
        f"rework:{summary.get('rework', 0)} "
        f"done:{summary.get('done', 0)}"
    )
    mode_tag = f" [{texts['stale_mode']}]" if stale_only else ""
    left_hdr = f" {texts['title']} · {snapshot.get('repo_name', 'repo')} · {up_str}{mode_tag}"
    right_hdr = f"{counts_str} · {snapshot.get('generated_at', '')} "
    gap = max(1, w - _display_width(left_hdr) - _display_width(right_hdr))
    if gap == 1 and _display_width(left_hdr) + _display_width(right_hdr) >= w:
        left_hdr = _truncate(left_hdr, max(16, w - _display_width(right_hdr) - 1))
        gap = max(1, w - _display_width(left_hdr) - _display_width(right_hdr))
    header_line = paint(_pad(left_hdr + (" " * gap) + right_hdr, w), _ANSI_BOLD + _ANSI_CYAN)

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
            f"{d['task']} drift: {','.join(d.get('files') or [])}"
            for d in drift[:2]
        )
        alert = _truncate(f"⚠ {texts['alerts_conflicts']}: " + " | ".join(parts), w)
        lines.append(paint(alert, _ANSI_BOLD + _ANSI_RED))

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
            lines.append("  " + _truncate(hl, w - 2))
        lines.append(rule)
        lines.append(paint(_truncate(texts["keys"], w), _ANSI_DIM))
        return "\n".join(lines)

    ordered = _sort_tasks(snapshot.get("tasks") or [], stale_only=stale_only)
    if ordered:
        sel = max(0, min(selected_idx, len(ordered) - 1))
    else:
        sel = 0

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
        lines.append(paint("  " + _truncate(texts["empty"], w - 2), _ANSI_DIM))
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
                + _pad(f"{icon} {st}", st_w) + " "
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
            codes = ", ".join(b.get("code", "?") for b in cur["blockers"])
            details.append(f"{texts['blockers']}: {codes}")
        if cur.get("stale") and cur.get("stale_reason"):
            details.append(f"{texts['stale']}: {cur['stale_reason']}")
        if cur.get("violations"):
            details.append(f"violations={cur['violations']}")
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
    size = shutil.get_terminal_size((100, 30))

    if once or not is_tty:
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
    show_help = False
    cur_lang = lang
    cur_stale = stale_only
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
        snap = collect_snapshot(repo_root, cfg, lang=cur_lang)
        last_refresh = time.monotonic()
        while True:
            size = shutil.get_terminal_size((100, 30))
            frame = render_frame(
                snap,
                width=size.columns,
                height=size.lines,
                selected_idx=selected,
                stale_only=cur_stale,
                lang=cur_lang,
                color=use_color,
                show_help=show_help,
            )
            sys.stdout.write("\033[H\033[2J" + frame)
            sys.stdout.flush()

            remaining = max(0.05, interval - (time.monotonic() - last_refresh))
            key = (
                _read_key_windows(remaining)
                if os.name == "nt"
                else _read_key_posix(remaining)
            )
            if key in ("q", "Q", "\x03"):
                return 0
            if key in ("j", "J", "DOWN"):
                visible_count = len(_sort_tasks(snap.get("tasks") or [], stale_only=cur_stale))
                if visible_count:
                    selected = min(visible_count - 1, selected + 1)
            elif key in ("k", "K", "UP"):
                selected = max(0, selected - 1)
            elif key in ("s", "S"):
                cur_stale = not cur_stale
                selected = 0
            elif key in ("l", "L"):
                cur_lang = "en" if cur_lang.startswith("zh") else "zh"
            elif key == "?":
                show_help = not show_help
            elif key == "ESC" and show_help:
                show_help = False
            elif key in ("r", "R") or (time.monotonic() - last_refresh) >= interval:
                snap = collect_snapshot(repo_root, cfg, lang=cur_lang)
                last_refresh = time.monotonic()
    except KeyboardInterrupt:
        return 0
    finally:
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()
        if old_termios is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_termios)
