"""Fill-in Markdown report skeleton for ``atb report``.

The skeleton is deliberately mechanical: it reuses the same ``check``
calculation for scope, reads the run log written by ``check --test``, and
extracts acceptance items from the sheet without inventing any. An agent
fills in the ``结果``/``证据`` lines; nothing here claims a test passed.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from . import checks, config, gitops
from .sheet import Sheet

#: ``- [ ] item`` / ``- [x] item`` anywhere in the sheet.
_CHECKLIST_RE = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s*(.+?)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s*(.+?)\s*$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
#: A heading that starts an acceptance section (English or Chinese).
_ACCEPTANCE_HEADING_RE = re.compile(r"验收|acceptance", re.IGNORECASE)


def extract_acceptance(body: str) -> list[str]:
    """Return acceptance items in document order.

    Rules (kept here so the behaviour is testable and documented):

    * fenced code blocks (`` ``` `` / ``~~~``) are skipped so code comments or
      shell flags are never misread as headings or list items;
    * every ``- [ ]`` / ``- [x]`` checkbox line is an item;
    * inside a heading whose text contains ``验收`` or ``acceptance``,
      every list bullet (``-``, ``*``, ``+`` or ``1.``) is an item until
      the next heading at the same or a higher level;
    * duplicates keep their first occurrence.
    """
    items: list[str] = []
    seen: set[str] = set()
    in_acceptance = False
    acceptance_level = 0
    fence_marker: str | None = None

    def add(text: str) -> None:
        text = text.strip()
        if text and text not in seen:
            seen.add(text)
            items.append(text)

    for line in body.splitlines():
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if fence_marker is None:
                fence_marker = marker
            elif marker[0] == fence_marker[0] and len(marker) >= len(fence_marker):
                fence_marker = None
            continue
        if fence_marker is not None:
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2)
            if _ACCEPTANCE_HEADING_RE.search(title):
                in_acceptance = True
                acceptance_level = level
            elif in_acceptance and level <= acceptance_level:
                in_acceptance = False
            continue
        checklist = _CHECKLIST_RE.match(line)
        if checklist:
            add(checklist.group(1))
            continue
        if in_acceptance:
            bullet = _LIST_RE.match(line)
            if bullet:
                add(bullet.group(1))
    return items


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=gitops.git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _commits(repo_root: Path, cfg: config.Config, sheet: Sheet) -> list[dict]:
    if not sheet.branch:
        return []
    start = checks.task_base_rev(sheet, cfg, repo_root)
    proc = _git(["log", "--format=%h%x09%s", f"{start}..{sheet.branch}"], repo_root)
    if proc.returncode != 0:
        return []
    commits = []
    for line in proc.stdout.splitlines():
        short, _, subject = line.partition("\t")
        if short:
            commits.append({"hash": short, "subject": subject})
    return commits


def _diffstat(repo_root: Path, cfg: config.Config, sheet: Sheet) -> dict:
    if not sheet.branch:
        return {"files": 0, "insertions": 0, "deletions": 0}
    start = checks.task_base_rev(sheet, cfg, repo_root)
    proc = _git(["diff", "--numstat", f"{start}...{sheet.branch}"], repo_root)
    if proc.returncode != 0:
        return {"files": 0, "insertions": 0, "deletions": 0}
    files = insertions = deletions = 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        if parts[0].isdigit():
            insertions += int(parts[0])
        if parts[1].isdigit():
            deletions += int(parts[1])
    return {"files": files, "insertions": insertions, "deletions": deletions}


def build_report(repo_root: Path, cfg: config.Config, sheet: Sheet) -> dict[str, Any]:
    """Build the machine-readable report skeleton for one task."""
    worktree = checks.resolve_worktree(cfg, sheet)
    committed = checks.task_committed(sheet, cfg, repo_root) if sheet.branch else []
    uncommitted = (
        gitops.uncommitted_files(worktree) if worktree.exists() else []
    )
    paths = list(dict.fromkeys(committed + uncommitted))
    denied, outside = checks.classify_violations(paths, sheet.allow, sheet.deny)

    acceptance = extract_acceptance(sheet.body)
    return {
        "id": sheet.id,
        "title": sheet.title,
        "status": sheet.status,
        "branch": sheet.branch or "",
        "commits": _commits(repo_root, cfg, sheet),
        "diffstat": _diffstat(repo_root, cfg, sheet),
        "scope": {
            "changed_files": len(paths),
            "denied": denied,
            "outside": outside,
            "uncommitted": uncommitted,
            "ok": not denied and not outside,
        },
        "test": checks.last_test_record(repo_root, sheet.id),
        "acceptance": acceptance,
        "acceptance_hint": (
            None if acceptance else
            "未从任务单提取到验收项；请使用 `- [ ]` 清单或 `## 验收` 小节。"
        ),
        "decisions": [],
    }


def render_markdown(data: dict[str, Any]) -> str:
    """Render the skeleton Markdown with blank fill-in fields."""
    diffstat = data["diffstat"]
    lines = [
        f"# {data['id']} 回报：{data['title']}",
        "",
        "## 概要",
        "",
        f"- 任务：{data['id']}",
        f"- 分支：{data['branch'] or '（无）'}",
        "- 提交：",
    ]
    if data["commits"]:
        lines.extend(
            f"  - `{item['hash']}` {item['subject']}"
            for item in data["commits"]
        )
    else:
        lines.append("  - （无提交）")
    lines.append(
        f"- Diffstat：{diffstat['files']} 个文件，"
        f"+{diffstat['insertions']}/-{diffstat['deletions']}"
    )

    scope_data = data["scope"]
    lines.extend([
        "",
        "## 范围检查",
        "",
        f"- 改动文件：{scope_data['changed_files']}",
        "- deny 命中：" + ("、".join(scope_data["denied"]) or "（无）"),
        "- allow 外：" + ("、".join(scope_data["outside"]) or "（无）"),
        "- 未提交：" + ("、".join(scope_data["uncommitted"]) or "（无）"),
        "- 结论：" + ("通过" if scope_data["ok"] else "有越界或 deny 命中，需说明"),
    ])

    lines.extend(["", "## 测试", ""])
    test = data["test"]
    if test is None:
        lines.append("- 结果：未运行（未找到 `check --test` 记录）")
    else:
        status = "通过" if test.get("exit_code") == 0 else "失败"
        lines.extend([
            f"- 命令：`{test.get('command') or '（未记录）'}`",
            f"- 时间：{test.get('timestamp') or '（未记录）'}",
            f"- 结果：{status}（exit {test.get('exit_code')}）",
        ])

    lines.extend(["", "## 验收项", ""])
    if data["acceptance"]:
        for item in data["acceptance"]:
            lines.extend([
                f"- [ ] {item}",
                "  - 结果：____",
                "  - 证据：____",
            ])
    else:
        lines.append(f"- {data['acceptance_hint']}")

    lines.extend([
        "",
        "## 需要协调者决定的事",
        "",
        "- （无）",
        "",
    ])
    return "\n".join(lines)


def write_output(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
