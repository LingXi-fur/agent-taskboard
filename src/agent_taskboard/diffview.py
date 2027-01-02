"""Structured, bounded unified git diff collector and terminal renderer.

Read-only: runs ``git diff --no-color`` against the task's effective merge-base
(matching ``atb check``) without modifying any worktree or index.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import unicodedata
from pathlib import Path, PureWindowsPath
from typing import Any

from . import checks, config, gitops, scope
from .errors import AtbError
from .sheet import Sheet

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_MAX_TOTAL_BYTES = 300_000
_MAX_LINES_PER_FILE = 400

_SCOPE_SEVERITY: dict[str, int] = {"ok": 0, "outside": 1, "denied": 2}

_ANSI_RESET = "\x1b[0m"
_ANSI_BOLD = "\x1b[1m"
_ANSI_DIM = "\x1b[2m"
_ANSI_RED = "\x1b[31m"
_ANSI_BOLD_RED = "\x1b[1;31m"
_ANSI_GREEN = "\x1b[32m"
_ANSI_YELLOW = "\x1b[33m"
_ANSI_CYAN = "\x1b[36m"

_SCOPE_BADGES: dict[str, tuple[str, str]] = {
    "ok": ("[ok]", _ANSI_GREEN),
    "outside": ("[OUTSIDE]", _ANSI_YELLOW),
    "denied": ("[DENIED]", _ANSI_BOLD_RED),
}


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x9b[0-9;?]*[ -/]*[@-~]|\x1b[@-_]"
)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]+")


def _sanitize_terminal_text(text: str) -> str:
    """Neutralize untrusted terminal escapes and control characters (preserving tabs)."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    return _CTRL_CHARS_RE.sub(" ", cleaned)


def _validate_file_path(file_path: str | None) -> str | None:
    if file_path is None:
        return None
    if not isinstance(file_path, str):
        raise AtbError(f"invalid diff file path: {file_path!r}")
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in file_path):
        raise AtbError(f"invalid diff file path: {file_path!r}")
    cleaned = file_path.strip()
    if not cleaned:
        return None
    if (
        "\\" in cleaned
        or cleaned.startswith(("-", "/", ":"))
        or bool(PureWindowsPath(cleaned).drive or PureWindowsPath(cleaned).anchor)
        or any(part == ".." or part.lower() == ".git" for part in cleaned.split("/"))
    ):
        raise AtbError(f"invalid diff file path: {file_path!r}")
    return cleaned


_C_ESCAPES: dict[str, int] = {
    "a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34,
}


def _unquote_git_path(token: str) -> str:
    """Decode a Git C-quoted path token; pass unquoted tokens through unchanged."""
    if not (len(token) >= 2 and token[0] == '"' and token[-1] == '"'):
        return token
    inner = token[1:-1]
    out = bytearray()
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt in _C_ESCAPES:
                out.append(_C_ESCAPES[nxt])
                i += 2
                continue
            if i + 3 < n and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                out.append(int(inner[i + 1 : i + 4], 8) & 0xFF)
                i += 4
                continue
            out.extend(nxt.encode("utf-8"))
            i += 2
            continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _scan_quoted_end(text: str, start: int) -> int:
    """Return index of closing quote starting at ``start``, or -1."""
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            return i
        i += 1
    return -1


def _parse_diff_git_header(rest: str) -> tuple[str, str]:
    """Extract ``(old_path, new_path)`` from the remainder of a ``diff --git `` line."""
    # Exact unquoted non-rename fast path (safe even when path contains " b/").
    if not rest.startswith('"') and not rest.endswith('"'):
        mid = len(rest) // 2
        if (
            len(rest) >= 5
            and len(rest) % 2 == 1
            and rest[mid] == " "
            and rest.startswith("a/")
            and rest[mid + 1 :].startswith("b/")
            and rest[2:mid] == rest[mid + 3 :]
        ):
            path = rest[2:mid]
            return path, path

    if rest.startswith('"'):
        end = _scan_quoted_end(rest, 0)
        if end != -1 and end + 2 < len(rest) and rest[end + 1] == " ":
            old_tok = _unquote_git_path(rest[: end + 1])
            new_tok = _unquote_git_path(rest[end + 2 :])
            old_p = old_tok[2:] if old_tok.startswith("a/") else old_tok
            new_p = new_tok[2:] if new_tok.startswith("b/") else new_tok
            return old_p, new_p

    if rest.endswith('"'):
        idx = rest.find(' "b/')
        while idx != -1:
            if _scan_quoted_end(rest, idx + 1) == len(rest) - 1:
                old_tok = rest[:idx]
                new_tok = _unquote_git_path(rest[idx + 1 :])
                old_p = old_tok[2:] if old_tok.startswith("a/") else old_tok
                new_p = new_tok[2:] if new_tok.startswith("b/") else new_tok
                return old_p, new_p
            idx = rest.find(' "b/', idx + 1)

    parts = rest.split(" b/", 1)
    old_p = parts[0][2:] if parts[0].startswith("a/") else parts[0]
    new_p = parts[1] if len(parts) == 2 else old_p
    return old_p, new_p


def parse_unified_diff(
    raw: str, *, max_lines_per_file: int = _MAX_LINES_PER_FILE
) -> list[dict[str, Any]]:
    """Parse ``git diff --no-color --unified=3`` output into structured files."""
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    hunk: dict[str, Any] | None = None
    old_no = 0
    new_no = 0
    old_rem = 0
    new_rem = 0
    file_line_count = 0

    if not raw:
        return files
    raw_lines = raw[:-1].split("\n") if raw.endswith("\n") else raw.split("\n")

    for raw_line in raw_lines:
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line

        if current is not None and hunk is not None and (old_rem > 0 or new_rem > 0):
            if line == r"\ No newline at end of file":
                continue
            if line.startswith("+") and new_rem > 0:
                current["additions"] += 1
                if file_line_count < max_lines_per_file:
                    hunk["lines"].append({
                        "kind": "add",
                        "old_no": None,
                        "new_no": new_no,
                        "text": line[1:],
                    })
                    file_line_count += 1
                else:
                    current["truncated"] = True
                new_no += 1
                new_rem -= 1
                continue
            if line.startswith("-") and old_rem > 0:
                current["deletions"] += 1
                if file_line_count < max_lines_per_file:
                    hunk["lines"].append({
                        "kind": "del",
                        "old_no": old_no,
                        "new_no": None,
                        "text": line[1:],
                    })
                    file_line_count += 1
                else:
                    current["truncated"] = True
                old_no += 1
                old_rem -= 1
                continue
            if (line.startswith(" ") or not line) and old_rem > 0 and new_rem > 0:
                if file_line_count < max_lines_per_file:
                    hunk["lines"].append({
                        "kind": "ctx",
                        "old_no": old_no,
                        "new_no": new_no,
                        "text": line[1:] if line else "",
                    })
                    file_line_count += 1
                else:
                    current["truncated"] = True
                old_no += 1
                new_no += 1
                old_rem -= 1
                new_rem -= 1
                continue
            # Unexpected non-hunk line (e.g. truncated or synthetic diff): leave hunk mode.
            old_rem = 0
            new_rem = 0
            hunk = None

        if line.startswith("diff --git "):
            # diff --git a/foo b/bar
            rest = line[len("diff --git "):]
            old_p, new_p = _parse_diff_git_header(rest)
            current = {
                "path": new_p,
                "old_path": old_p,
                "status": "M",
                "binary": False,
                "additions": 0,
                "deletions": 0,
                "truncated": False,
                "hunks": [],
            }
            files.append(current)
            hunk = None
            old_rem = 0
            new_rem = 0
            file_line_count = 0
            continue

        if current is None:
            continue

        if line == r"\ No newline at end of file":
            continue
        if line.startswith("new file mode "):
            current["status"] = "A"
            continue
        if line.startswith("deleted file mode "):
            current["status"] = "D"
            continue
        if line.startswith("rename from "):
            current["status"] = "R"
            current["old_path"] = _unquote_git_path(line[len("rename from "):])
            continue
        if line.startswith("rename to "):
            current["status"] = "R"
            current["path"] = _unquote_git_path(line[len("rename to "):])
            continue
        if line.startswith("copy from "):
            current["status"] = "C"
            current["old_path"] = _unquote_git_path(line[len("copy from "):])
            continue
        if line.startswith("copy to "):
            current["status"] = "C"
            current["path"] = _unquote_git_path(line[len("copy to "):])
            continue
        if line.startswith("Binary files ") or line == "GIT binary patch":
            current["binary"] = True
            continue
        if line.startswith("--- ") or line.startswith("+++ ") or line.startswith("index "):
            continue

        match = _HUNK_RE.match(line)
        if match:
            old_no = int(match.group(1))
            old_rem = int(match.group(2)) if match.group(2) is not None else 1
            new_no = int(match.group(3))
            new_rem = int(match.group(4)) if match.group(4) is not None else 1
            hunk = {"header": line, "lines": []}
            if file_line_count < max_lines_per_file:
                current["hunks"].append(hunk)
            continue

    return files


def _run_diff(
    argv: list[str], cwd: Path, max_bytes: int
) -> tuple[str, bool]:
    cap = max(0, int(max_bytes))
    read_cap = cap + 4096
    env = gitops.git_env()
    for key in (
        "GIT_DIFF_OPTS",
        "GIT_EXTERNAL_DIFF",
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
    ):
        env.pop(key, None)
    try:
        proc = subprocess.Popen(
            ["git", "--literal-pathspecs", "-c", "core.quotePath=false", *argv],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise AtbError("git executable not found") from exc
    except OSError as exc:
        raise AtbError(f"failed to run git diff: {exc}") from exc
    chunks: list[bytes] = []
    total = 0
    truncated = False
    try:
        assert proc.stdout is not None
        while total < read_cap:
            to_read = min(65536, read_cap - total)
            chunk = proc.stdout.read(to_read)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > cap:
                truncated = True
                break
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if truncated:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait()
        else:
            proc.wait()

    if not truncated and proc.returncode not in (0, 1):
        return "", False
    raw = b"".join(chunks)
    if len(raw) > cap:
        truncated = True
        raw = raw[:cap]
    return raw.decode("utf-8", errors="replace"), truncated


def _classify_file_scope(
    entry: dict[str, Any], allow: list[str], deny: list[str]
) -> str:
    """Classify a parsed diff file entry against ``allow``/``deny``.

    When a file was renamed (``old_path != path``), both paths are checked and
    the worst severity wins: ``"denied"`` > ``"outside"`` > ``"ok"``.
    """
    path = str(entry.get("path") or "")
    old_path = str(entry.get("old_path") or path)
    paths = [path] if path else []
    if old_path and old_path != path:
        paths.append(old_path)
    if not paths:
        return "ok"
    classified = scope.classify(paths, allow, deny)
    return max(
        classified.values(),
        key=lambda verdict: _SCOPE_SEVERITY.get(verdict, 0),
    )


def _annotate_scope(files: list[dict[str, Any]], sheet: Sheet) -> list[dict[str, Any]]:
    allow = list(sheet.allow or ())
    deny = list(sheet.deny or ())
    for entry in files:
        entry["scope"] = _classify_file_scope(entry, allow, deny)
    return files


def _is_valid_worktree_dir(path: Path) -> bool:
    """True only when ``path`` and its ``.git`` marker are plain non-linked entries."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_reparse_tag", 0)
        or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
        or not stat.S_ISDIR(info.st_mode)
    ):
        return False
    try:
        git_info = (path / ".git").lstat()
    except OSError:
        return False
    if (
        stat.S_ISLNK(git_info.st_mode)
        or getattr(git_info, "st_reparse_tag", 0)
        or (
            getattr(git_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    ):
        return False
    return stat.S_ISREG(git_info.st_mode) or stat.S_ISDIR(git_info.st_mode)


def task_diff(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    file_path: str | None = None,
    max_bytes: int = _MAX_TOTAL_BYTES,
    max_lines_per_file: int = _MAX_LINES_PER_FILE,
    include_committed: bool = True,
    include_uncommitted: bool = True,
) -> dict[str, Any]:
    """Return structured committed (and optional uncommitted) diff for ``sheet``."""
    safe_file = _validate_file_path(file_path)
    if max_lines_per_file < 0:
        raise AtbError(f"max_lines_per_file must be >= 0, got {max_lines_per_file}")
    if not sheet.base or not sheet.branch:
        return {
            "id": sheet.id,
            "base": sheet.base or "",
            "branch": sheet.branch or "",
            "truncated": False,
            "files": [],
            "uncommitted_files": [],
        }

    target_ref = checks.base_ref(cfg, repo_root)
    committed_files: list[dict[str, Any]] = []
    trunc_committed = False
    if include_committed:
        base_ref = target_ref or gitops.local_branch_ref(sheet.base, repo_root)
        if base_ref and not base_ref.startswith("-") and not sheet.branch.startswith("-"):
            argv = [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-relative",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--unified=3",
                "-M",
                f"{base_ref}...refs/heads/{sheet.branch}",
                "--",
            ]
            if safe_file:
                argv.append(safe_file)
            with gitops.per_worktree():
                raw_committed, trunc_committed = _run_diff(argv, repo_root, max_bytes)
            committed_files = _annotate_scope(
                parse_unified_diff(raw_committed, max_lines_per_file=max_lines_per_file),
                sheet,
            )

    uncommitted_files: list[dict[str, Any]] = []
    trunc_uncommitted = False
    if include_uncommitted:
        worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
        if (
            _is_valid_worktree_dir(worktree)
            and not gitops._same_directory(repo_root, worktree)
            and checks.RegisteredWorktrees(repo_root).contains(worktree.resolve())
        ):
            wt_argv = [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-relative",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--unified=3",
                "-M",
                "HEAD",
                "--",
            ]
            if safe_file:
                wt_argv.append(safe_file)
            with gitops.per_worktree():
                raw_wt, trunc_uncommitted = _run_diff(wt_argv, worktree, max_bytes // 2)
            if raw_wt.strip():
                uncommitted_files = _annotate_scope(
                    parse_unified_diff(raw_wt, max_lines_per_file=max_lines_per_file),
                    sheet,
                )

    return {
        "id": sheet.id,
        "base": cfg.target if target_ref else sheet.base,
        "branch": sheet.branch,
        "truncated": bool(trunc_committed or trunc_uncommitted),
        "files": committed_files,
        "uncommitted_files": uncommitted_files,
    }


def _display_width(text: str) -> int:
    """Display width of ``text`` counting East-Asian wide chars as 2 columns."""
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _style(text: str, code: str, enabled: bool) -> str:
    if not enabled or not code:
        return text
    return f"{code}{text}{_ANSI_RESET}"


def _scope_badge(scope_value: str | None, use_color: bool) -> tuple[str, str]:
    """Return ``(plain_badge, rendered_badge)`` for a file's scope classification."""
    key = scope_value or "ok"
    if key in _SCOPE_BADGES:
        plain, code = _SCOPE_BADGES[key]
        return plain, _style(plain, code, use_color)
    plain = _sanitize_terminal_text(f"[{key}]")
    return plain, plain


def _display_path(entry: dict[str, Any]) -> str:
    path = _sanitize_terminal_text(str(entry.get("path") or ""))
    old_path = _sanitize_terminal_text(str(entry.get("old_path") or path))
    if old_path and old_path != path:
        return f"{old_path} -> {path}"
    return path


def _render_stat_block(files: list[dict[str, Any]], use_color: bool) -> list[str]:
    rows: list[tuple[str, str, str, str, str, str, bool]] = []
    for entry in files:
        status = _sanitize_terminal_text(str(entry.get("status") or "M"))
        path_text = _display_path(entry)
        ins_text = f"+{int(entry.get('additions') or 0)}"
        del_text = f"-{int(entry.get('deletions') or 0)}"
        badge_plain, badge_styled = _scope_badge(entry.get("scope"), use_color)
        is_binary = bool(entry.get("binary"))
        rows.append(
            (status, path_text, ins_text, del_text, badge_plain, badge_styled, is_binary)
        )

    status_w = max(_display_width(r[0]) for r in rows)
    path_w = max(_display_width(r[1]) for r in rows)
    ins_w = max(len(r[2]) for r in rows)
    del_w = max(len(r[3]) for r in rows)
    badge_w = max(len(r[4]) for r in rows)

    lines: list[str] = []
    for (
        status,
        path_text,
        ins_text,
        del_text,
        badge_plain,
        badge_styled,
        is_binary,
    ) in rows:
        status_cell = _style(_pad(status, status_w), _ANSI_BOLD, use_color)
        path_cell = _pad(path_text, path_w)
        ins_cell = _style(ins_text.rjust(ins_w), _ANSI_GREEN, use_color)
        del_cell = _style(del_text.rjust(del_w), _ANSI_RED, use_color)
        if is_binary:
            badge_pad = " " * max(0, badge_w - len(badge_plain))
            bin_marker = _style("(binary)", _ANSI_DIM, use_color)
            line = (
                f"{status_cell}  {path_cell}  {ins_cell}  {del_cell}  "
                f"{badge_styled}{badge_pad}  {bin_marker}"
            )
        else:
            line = f"{status_cell}  {path_cell}  {ins_cell}  {del_cell}  {badge_styled}"
        lines.append(line)

    total_files = len(files)
    total_ins = sum(int(entry.get("additions") or 0) for entry in files)
    total_del = sum(int(entry.get("deletions") or 0) for entry in files)
    outside_count = sum(1 for entry in files if entry.get("scope") == "outside")
    denied_count = sum(1 for entry in files if entry.get("scope") == "denied")

    noun = "file" if total_files == 1 else "files"
    ins_total = _style(f"+{total_ins}", _ANSI_GREEN, use_color)
    del_total = _style(f"-{total_del}", _ANSI_RED, use_color)
    summary = f"{total_files} {noun} changed, {ins_total}/{del_total}"
    scope_notes: list[str] = []
    if outside_count:
        scope_notes.append(_style(f"{outside_count} outside", _ANSI_YELLOW, use_color))
    if denied_count:
        scope_notes.append(_style(f"{denied_count} denied", _ANSI_BOLD_RED, use_color))
    if scope_notes:
        summary += " (" + ", ".join(scope_notes) + ")"
    lines.append(summary)
    return lines


def _render_file_diff(entry: dict[str, Any], use_color: bool) -> list[str]:
    path = _sanitize_terminal_text(str(entry.get("path") or ""))
    old_path = _sanitize_terminal_text(str(entry.get("old_path") or path))
    status = _sanitize_terminal_text(str(entry.get("status") or "M"))
    additions = int(entry.get("additions") or 0)
    deletions = int(entry.get("deletions") or 0)
    is_binary = bool(entry.get("binary"))
    hunks = list(entry.get("hunks") or ())
    _, badge_styled = _scope_badge(entry.get("scope"), use_color)

    if is_binary:
        header_text = (
            f"diff --git a/{old_path} b/{path}  {status}  +{additions}/-{deletions}  (binary)"
        )
    else:
        header_text = (
            f"diff --git a/{old_path} b/{path}  {status}  +{additions}/-{deletions}"
        )
    lines = [f"{_style(header_text, _ANSI_BOLD, use_color)}  {badge_styled}"]

    if status == "R" and old_path != path:
        lines.append(_style(f"rename from {old_path}", _ANSI_BOLD, use_color))
        lines.append(_style(f"rename to {path}", _ANSI_BOLD, use_color))

    if is_binary:
        lines.append(_style("Binary files differ", _ANSI_DIM, use_color))
        return lines

    if hunks:
        old_hdr = "/dev/null" if status == "A" else f"a/{old_path}"
        new_hdr = "/dev/null" if status == "D" else f"b/{path}"
        lines.append(_style(f"--- {old_hdr}", _ANSI_BOLD, use_color))
        lines.append(_style(f"+++ {new_hdr}", _ANSI_BOLD, use_color))
        for hunk in hunks:
            header = _sanitize_terminal_text(str(hunk.get("header") or ""))
            if header:
                lines.append(_style(header, _ANSI_CYAN, use_color))
            for item in hunk.get("lines") or ():
                kind = item.get("kind")
                text = _sanitize_terminal_text(str(item.get("text") or ""))
                if kind == "add":
                    lines.append(_style(f"+{text}", _ANSI_GREEN, use_color))
                elif kind == "del":
                    lines.append(_style(f"-{text}", _ANSI_RED, use_color))
                else:
                    lines.append(_style(f" {text}", _ANSI_DIM, use_color))
    elif status == "A":
        lines.append(_style("new file (empty)", _ANSI_DIM, use_color))
    elif status == "D":
        lines.append(_style("deleted file (empty)", _ANSI_DIM, use_color))

    if entry.get("truncated"):
        lines.append(_style(f"... (truncated: {path})", _ANSI_YELLOW, use_color))

    return lines


def render_terminal_diff(
    payload: dict[str, Any],
    *,
    stat_only: bool = False,
    color: bool = True,
    include_committed: bool = True,
    include_uncommitted: bool = True,
) -> str:
    """Render a :func:`task_diff` payload for terminal output."""
    use_color = bool(color) and not os.environ.get("NO_COLOR")

    committed = list(payload.get("files") or ()) if include_committed else []
    uncommitted = (
        list(payload.get("uncommitted_files") or ()) if include_uncommitted else []
    )

    if not committed and not uncommitted:
        return "(no diff)"

    lines: list[str] = []

    if stat_only:
        if committed:
            lines.extend(_render_stat_block(committed, use_color))
        if uncommitted:
            if lines:
                lines.append("")
            lines.append(_style("Uncommitted worktree changes:", _ANSI_BOLD, use_color))
            lines.extend(_render_stat_block(uncommitted, use_color))
        if payload.get("truncated"):
            lines.append("")
            lines.append(
                _style(
                    "Note: diff output was truncated (filter by file path to view more).",
                    _ANSI_YELLOW,
                    use_color,
                )
            )
        return "\n".join(lines)

    if committed:
        for index, entry in enumerate(committed):
            if index > 0:
                lines.append("")
            lines.extend(_render_file_diff(entry, use_color))

    if uncommitted:
        if lines:
            lines.append("")
        lines.append(_style("Uncommitted worktree changes:", _ANSI_BOLD, use_color))
        for index, entry in enumerate(uncommitted):
            if index > 0:
                lines.append("")
            lines.extend(_render_file_diff(entry, use_color))

    any_file_truncated = any(bool(f.get("truncated")) for f in committed) or any(
        bool(f.get("truncated")) for f in uncommitted
    )
    if payload.get("truncated") or any_file_truncated:
        lines.append("")
        lines.append(
            _style(
                "Note: diff output was truncated (pass --max-lines N or filter by file path to view more).",
                _ANSI_YELLOW,
                use_color,
            )
        )

    return "\n".join(lines)
