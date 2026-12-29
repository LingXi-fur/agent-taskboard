"""Fill-in Markdown report skeleton for ``atb report``.

The skeleton is deliberately mechanical: it reuses the same ``check``
calculation for scope, reads the run log written by ``check --test``, and
extracts acceptance items from the sheet without inventing any. An agent
fills in the ``结果``/``证据`` lines; nothing here claims a test passed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from . import checks, config, gitops
from .sheet import Sheet, acceptance_items


def extract_acceptance(body: str) -> list[str]:
    """Report the same checklist as PRs, with blank result fields."""
    return [item["text"] for item in acceptance_items(body)]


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


def _commits(
    repo_root: Path, cfg: config.Config, sheet: Sheet, *,
    base_rev: str | None = None, head_rev: str | None = None,
) -> list[dict]:
    if not sheet.branch and head_rev is None:
        return []
    base = base_rev if base_rev is not None else checks.base_ref(cfg, repo_root) or sheet.base
    head = head_rev if head_rev is not None else f"refs/heads/{sheet.branch}"
    if base_rev is None and head_rev is None:
        revisions = [f"{base}..{head}"]
    else:
        # A three-dot log includes target-only commits unless restricted to the right side.
        revisions = ["--right-only", gitops.revision_range(base, head, repo_root)]
    proc = _git(["log", "--format=%h%x09%s", *revisions], repo_root)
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
    start = checks.base_ref(cfg, repo_root) or sheet.base
    proc = _git(["diff", "--numstat", f"{start}...refs/heads/{sheet.branch}"], repo_root)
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


def _acceptance_hint(lang: str) -> str:
    if lang == "en":
        return "No acceptance items found. Add `- [ ]` items under `## Acceptance`."
    return "未从任务单提取到验收项；请在 `## 验收` 小节下填写 `- [ ]` 清单。"


@gitops.per_worktree()
def build_report(repo_root: Path, cfg: config.Config, sheet: Sheet, *, lang: str = "zh") -> dict[str, Any]:
    """Build the machine-readable report skeleton for one task."""
    worktree = checks.resolve_worktree(cfg, sheet)
    committed = checks.task_committed(sheet, cfg, repo_root) if sheet.branch else []
    uncommitted = (
        gitops.uncommitted_files(worktree) if worktree.exists() else []
    )
    paths = list(dict.fromkeys(committed + uncommitted))
    denied, outside = checks.classify_violations(paths, sheet.allow, sheet.deny)

    acceptance = extract_acceptance(sheet.body)
    evidence = checks.evaluate_test_evidence(repo_root, cfg, sheet, uncommitted=uncommitted)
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
        "test": evidence["record"],
        "test_state": evidence["state"],
        "acceptance": acceptance,
        "acceptance_hint": None if acceptance else _acceptance_hint(lang),
        "decisions": [],
    }


def render_report(data: dict[str, Any], lang: str = "zh") -> str:
    """Render a fill-in Markdown skeleton without translating user content."""
    en = lang == "en"
    none = "(none)" if en else "（无）"
    sep = ", " if en else "、"
    diff = data["diffstat"]
    lines = [
        f"# {data['id']} Report: {data['title']}" if en else f"# {data['id']} 回报：{data['title']}",
        "",
        "## Summary" if en else "## 概要",
        "",
        ("- Task: " if en else "- 任务：") + data["id"],
        ("- Branch: " if en else "- 分支：") + (data["branch"] or none),
        "- Commits:" if en else "- 提交：",
    ]
    for item in data["commits"]:
        lines.append(f"  - `{item['hash']}` {item['subject']}")
    if not data["commits"]:
        lines.append("  - (no commits)" if en else "  - （无提交）")
    files = f"Diffstat: {diff['files']} files, " if en else f"Diffstat：{diff['files']} 个文件，"
    lines.append(f"- {files}+{diff['insertions']}/-{diff['deletions']}")

    scope = data["scope"]
    verdict = ("Passed" if en else "通过") if scope["ok"] else (
        "Explain scope violations or denied paths" if en else "有越界或 deny 命中，需说明"
    )
    lines.extend([
        "",
        "## Scope check" if en else "## 范围检查",
        "",
        ("- Changed files: " if en else "- 改动文件：") + str(scope["changed_files"]),
        ("- Denied: " if en else "- deny 命中：") + (sep.join(scope["denied"]) or none),
        ("- Outside allow list: " if en else "- allow 外：") + (sep.join(scope["outside"]) or none),
        ("- Uncommitted: " if en else "- 未提交：") + (sep.join(scope["uncommitted"]) or none),
        ("- Result: " if en else "- 结论：") + verdict,
        "",
        "## Tests" if en else "## 测试",
        "",
    ])
    test = data["test"]
    if test is None:
        lines.append("- Result: not run (no `check --test` record)" if en
                     else "- 结果：未运行（未找到 `check --test` 记录）")
    else:
        missing = "(not recorded)" if en else "（未记录）"
        labels = {"passed": ("Passed", "通过"), "failed": ("Failed", "失败"),
                  "stale": ("Stale", "已过期"), "missing": ("Missing", "缺失")}
        state = data.get("test_state", "stale")
        if state == "disabled":
            lines.append("- Tests disabled. Last recorded run:" if en else "- 已停用测试。最近一次历史记录：")
            state = "failed" if checks._failure_reason(test) else "passed"
        status = labels[state][0 if en else 1]
        code = test.get("exit_code")
        timestamp = test.get("timestamp")
        if not isinstance(timestamp, str) or not timestamp.strip():
            timestamp = missing
        lines.extend([
            ("- Command: " if en else "- 命令：") + f"`{test.get('command') or missing}`",
            ("- Time: " if en else "- 时间：") + timestamp,
            f"- Result: {status} (exit {code})" if en else f"- 结果：{status}（exit {code}）",
        ])

    lines.extend(["", "## Acceptance" if en else "## 验收项", ""])
    for item in data["acceptance"]:
        lines.extend([
            f"- [ ] {item}",
            "  - Result: ____" if en else "  - 结果：____",
            "  - Evidence: ____" if en else "  - 证据：____",
        ])
    if not data["acceptance"]:
        lines.append(f"- {_acceptance_hint(lang)}")
    lines.extend(["", "## Coordinator decisions" if en else "## 需要协调者决定的事", "", "- " + none, ""])
    return "\n".join(lines)


# Historical name used by library callers.
render_markdown = render_report


def write_output(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
