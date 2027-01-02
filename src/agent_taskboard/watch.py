"""Watch event helpers and cross-platform desktop notifications."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from . import gitops
from .errors import AtbError

NOTIFY_EVENTS: tuple[str, ...] = ("ready", "review", "stall", "test_fail", "activity")
DEFAULT_NOTIFY_ON = "ready"
WATCH_ACTIVE_STATUSES: tuple[str, ...] = ("doing", "rework")

# Static AppleScript body: untrusted title/body text is NEVER interpolated
# into the script string; it is passed after ``--`` as ``argv`` items.
_OSASCRIPT_NOTIFY = (
    "on run argv\n"
    "  display notification (item 2 of argv) with title (item 1 of argv)\n"
    "end run"
)


def parse_notify_on(spec: str | None) -> set[str]:
    """Parse a comma-separated ``--notify-on`` event list (or ``all``)."""
    raw = DEFAULT_NOTIFY_ON if spec is None else spec
    tokens = [part.strip().lower() for part in raw.split(",") if part.strip()]
    if not tokens:
        allowed = ", ".join((*NOTIFY_EVENTS, "all"))
        raise AtbError(f"--notify-on requires at least one event ({allowed})")
    invalid = [tok for tok in tokens if tok != "all" and tok not in NOTIFY_EVENTS]
    if invalid:
        allowed = ", ".join((*NOTIFY_EVENTS, "all"))
        bad = ", ".join(invalid)
        raise AtbError(f"invalid --notify-on event: {bad} (allowed: {allowed})")
    if "all" in tokens:
        return set(NOTIFY_EVENTS)
    return set(tokens)


def commit_subject(rev: str, cwd: Path) -> str:
    """Return the first line of ``rev``'s commit message, or ``""`` on error."""
    if not rev:
        return ""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "log", "-1", "--format=%s", "--end-of-options", rev, "--"],
            cwd=str(cwd),
            env=gitops.git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    lines = proc.stdout.splitlines()
    return sanitize_notification_text(lines[0], single_line=True) if lines else ""


_TERMINAL_ESCAPE_RE = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|\Z)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]",
    re.DOTALL,
)
_UNSAFE_NOTIFY_CTRL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)
_LINE_SEP_RE = re.compile(r"[\u2028\u2029]")


def sanitize_notification_text(text: str, *, single_line: bool = False) -> str:
    """Strip terminal escapes, control/BiDi chars, and normalize line breaks.

    Quotes and backslashes are intentionally kept intact because notification
    strings are passed as literal ``argv`` entries, never interpolated into
    AppleScript or a shell command.
    """
    cleaned = _TERMINAL_ESCAPE_RE.sub("", text)
    cleaned = cleaned.replace("\t", " ")
    cleaned = _UNSAFE_NOTIFY_CTRL_RE.sub("", cleaned)
    cleaned = _LINE_SEP_RE.sub("\n", cleaned)
    if single_line:
        return " ".join(cleaned.splitlines()).strip()
    return cleaned.replace("\r\n", "\n").replace("\r", "\n").strip()


def format_notification(
    change: dict,
    *,
    task_title: str = "",
    commit_first_line: str = "",
    lang: str = "zh",
) -> tuple[str, str]:
    """Build ``(title, body)`` for a watch change notification."""
    task_id = str(change.get("id", ""))
    kind = change.get("kind", "")
    is_en = str(lang or "zh").strip().lower().startswith("en")
    prefix = f"atb · {task_id}" if task_id else "atb"
    clean_title = sanitize_notification_text(task_title, single_line=True)
    clean_subject = sanitize_notification_text(commit_first_line, single_line=True)
    clean_detail = sanitize_notification_text(
        str(change.get("text", "")), single_line=True
    )

    if is_en:
        if kind == "ready":
            title = f"{prefix} ready for review"
            body_lines = [line for line in (clean_title, clean_subject) if line]
            body = (
                "\n".join(body_lines)
                if body_lines
                else (clean_detail or "New clean commit ready for review")
            )
        elif kind == "review":
            title = f"{prefix} in review"
            body_lines = [
                line for line in (clean_title, clean_subject or clean_detail) if line
            ]
            body = "\n".join(body_lines) if body_lines else "Moved to review"
        elif kind == "stall":
            title = f"{prefix} stalled"
            body_lines = [line for line in (clean_title, clean_detail) if line]
            body = "\n".join(body_lines) if body_lines else "No recent activity"
        elif kind == "test_fail":
            title = f"{prefix} test failed"
            body_lines = [line for line in (clean_title, clean_detail) if line]
            body = "\n".join(body_lines) if body_lines else "Latest test run failed"
        elif kind == "activity":
            title = f"{prefix} activity"
            body_lines = [line for line in (clean_title, clean_detail) if line]
            body = "\n".join(body_lines) if body_lines else "Working tree changed"
        else:
            title = f"{prefix} update" if task_id else "atb"
            body_lines = [line for line in (clean_title, clean_detail) if line]
            body = "\n".join(body_lines)
    else:
        if kind == "ready":
            title = f"{prefix} 可审"
            body_lines = [line for line in (clean_title, clean_subject) if line]
            body = "\n".join(body_lines) if body_lines else clean_detail
        elif kind == "review":
            title = f"{prefix} 待审"
            body_lines = [
                line for line in (clean_title, clean_subject or clean_detail) if line
            ]
            body = "\n".join(body_lines) if body_lines else "状态变更为 review"
        elif kind == "stall":
            title = f"{prefix} 停滞"
            body = f"{clean_title}\n{clean_detail}" if clean_title else clean_detail
        elif kind == "test_fail":
            title = f"{prefix} 测试失败"
            body_lines = [line for line in (clean_title, clean_detail) if line]
            body = "\n".join(body_lines) if body_lines else "最近一次测试未通过"
        elif kind == "activity":
            title = f"{prefix} 改动"
            body = f"{clean_title}\n{clean_detail}" if clean_title else clean_detail
        else:
            title = prefix
            body = clean_detail

    return (
        sanitize_notification_text(title, single_line=True),
        sanitize_notification_text(body),
    )


def build_notify_command(
    title: str,
    body: str,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[str] | None:
    """Build the platform-specific notification argv, or ``None`` if unsupported.

    - macOS (``darwin``): ``osascript -e <static script> -- <title> <body>``
    - Linux (``linux*``): ``notify-send -- <title> <body>`` when available
    - Windows (``win*`` / ``cygwin`` / ``msys``): print only (returns ``None``)
    """
    plat = (sys.platform if platform is None else platform).lower()
    clean_title = sanitize_notification_text(title, single_line=True)
    clean_body = sanitize_notification_text(body)

    if plat == "darwin":
        return ["osascript", "-e", _OSASCRIPT_NOTIFY, "--", clean_title, clean_body]
    if plat.startswith("linux"):
        finder = shutil.which if which is None else which
        if not finder("notify-send"):
            return None
        return ["notify-send", "--", clean_title, clean_body]
    if plat.startswith("win") or plat in ("cygwin", "msys"):
        return None
    return None


def run_notify_command(cmd: list[str]) -> bool:
    """Run a notification command without invoking a shell.

    Kept as a single choke point so tests can replace it and never trigger
    real desktop notifications.
    """
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def send_notification(
    title: str,
    body: str,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[[list[str]], bool] | None = None,
) -> bool:
    """Send a single desktop notification if the current platform supports it."""
    cmd = build_notify_command(title, body, platform=platform, which=which)
    if cmd is None:
        return False
    exec_fn = run_notify_command if runner is None else runner
    return bool(exec_fn(cmd))


def notify_changes(
    changes: list[dict],
    *,
    snapshot: dict[str, dict] | None = None,
    repo_root: Path | None = None,
    notify_on: set[str] | None = None,
    lang: str = "zh",
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[[list[str]], bool] | None = None,
    subjects: dict[str, str] | None = None,
) -> int:
    """Send notifications for all ``changes`` matching ``notify_on``."""
    allowed = {DEFAULT_NOTIFY_ON} if notify_on is None else notify_on
    sent = 0
    for change in changes:
        kind = change.get("kind")
        if kind not in allowed:
            continue
        task_id = str(change.get("id", ""))
        task_title = ""
        if snapshot and task_id in snapshot:
            task_title = str(snapshot[task_id].get("title", "") or "")
        subject = ""
        if kind == "ready" and repo_root is not None and change.get("to"):
            rev = str(change["to"])
            if subjects is not None and rev in subjects:
                subject = subjects[rev]
            else:
                subject = commit_subject(rev, repo_root)
                if subjects is not None:
                    subjects[rev] = subject
        title, body = format_notification(
            change, task_title=task_title, commit_first_line=subject, lang=lang
        )
        if send_notification(
            title, body, platform=platform, which=which, runner=runner
        ):
            sent += 1
    return sent
