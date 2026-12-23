"""Structured, bounded unified git diff collector for the console and MCP.

Read-only: runs ``git diff --no-color`` against the task's effective merge-base
(matching ``atb check``) without modifying any worktree or index.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from . import checks, config, gitops
from .errors import AtbError
from .sheet import Sheet

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_MAX_TOTAL_BYTES = 300_000
_MAX_LINES_PER_FILE = 400


def _validate_file_path(file_path: str | None) -> str | None:
    if file_path is None:
        return None
    cleaned = file_path.strip()
    if not cleaned:
        return None
    if "\x00" in cleaned or cleaned.startswith("-") or cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise AtbError(f"invalid diff file path: {file_path!r}")
    return cleaned


def parse_unified_diff(
    raw: str, *, max_lines_per_file: int = _MAX_LINES_PER_FILE
) -> list[dict[str, Any]]:
    """Parse ``git diff --no-color --unified=3`` output into structured files."""
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    hunk: dict[str, Any] | None = None
    old_no = 0
    new_no = 0
    file_line_count = 0

    for line in raw.splitlines():
        if line.startswith("diff --git "):
            # diff --git a/foo b/bar
            rest = line[len("diff --git "):]
            parts = rest.split(" b/", 1)
            old_p = parts[0][2:] if parts[0].startswith("a/") else parts[0]
            new_p = parts[1] if len(parts) == 2 else old_p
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
            file_line_count = 0
            continue

        if current is None:
            continue

        if line.startswith("new file mode "):
            current["status"] = "A"
            continue
        if line.startswith("deleted file mode "):
            current["status"] = "D"
            continue
        if line.startswith("rename from "):
            current["status"] = "R"
            current["old_path"] = line[len("rename from "):]
            continue
        if line.startswith("rename to "):
            current["status"] = "R"
            current["path"] = line[len("rename to "):]
            continue
        if line.startswith("Binary files ") or line == "GIT binary patch":
            current["binary"] = True
            continue
        if line.startswith("--- ") or line.startswith("+++ ") or line.startswith("index "):
            continue

        match = _HUNK_RE.match(line)
        if match:
            old_no = int(match.group(1))
            new_no = int(match.group(3))
            hunk = {"header": line, "lines": []}
            if not current["truncated"]:
                current["hunks"].append(hunk)
            continue

        if hunk is None:
            continue
        if line == r"\ No newline at end of file":
            continue

        if line.startswith("+"):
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
        elif line.startswith("-"):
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
        elif line.startswith(" "):
            if file_line_count < max_lines_per_file:
                hunk["lines"].append({
                    "kind": "ctx",
                    "old_no": old_no,
                    "new_no": new_no,
                    "text": line[1:],
                })
                file_line_count += 1
            else:
                current["truncated"] = True
            old_no += 1
            new_no += 1

    return files


def _run_diff(
    argv: list[str], cwd: Path, max_bytes: int
) -> tuple[str, bool]:
    proc = subprocess.run(
        ["git", *argv],
        cwd=str(cwd),
        env=gitops.git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode not in (0, 1):
        return "", False
    raw = proc.stdout or b""
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    return raw.decode("utf-8", errors="replace"), truncated


def task_diff(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    file_path: str | None = None,
    max_bytes: int = _MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    """Return structured committed (and optional uncommitted) diff for ``sheet``."""
    safe_file = _validate_file_path(file_path)
    if not sheet.base or not sheet.branch:
        return {
            "id": sheet.id,
            "base": sheet.base or "",
            "branch": sheet.branch or "",
            "truncated": False,
            "files": [],
            "uncommitted_files": [],
        }

    base_ref = checks.task_base_rev(sheet, cfg, repo_root)
    argv = ["diff", "--no-color", "--unified=3", "-M", f"{base_ref}...{sheet.branch}"]
    if safe_file:
        argv.extend(["--", safe_file])
    raw_committed, trunc_committed = _run_diff(argv, repo_root, max_bytes)
    committed_files = parse_unified_diff(raw_committed)

    uncommitted_files: list[dict[str, Any]] = []
    trunc_uncommitted = False
    worktree = checks.resolve_worktree(cfg, sheet)
    if worktree.is_dir():
        wt_argv = ["diff", "--no-color", "--unified=3", "HEAD"]
        if safe_file:
            wt_argv.extend(["--", safe_file])
        raw_wt, trunc_uncommitted = _run_diff(wt_argv, worktree, max_bytes // 2)
        if raw_wt.strip():
            uncommitted_files = parse_unified_diff(raw_wt)

    return {
        "id": sheet.id,
        "base": base_ref,
        "branch": sheet.branch,
        "truncated": bool(trunc_committed or trunc_uncommitted),
        "files": committed_files,
        "uncommitted_files": uncommitted_files,
    }
