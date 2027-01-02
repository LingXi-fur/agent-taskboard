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

from . import checks, config, gitops, storage
from .errors import AtbError
from .sheet import Sheet, acceptance_items


def extract_acceptance(body: str) -> list[str]:
    """Report the same checklist as PRs, with blank result fields."""
    return [item["text"] for item in acceptance_items(body)]


def _is_safe_rev(rev: Any) -> bool:
    return isinstance(rev, str) and bool(rev) and "\x00" not in rev and not rev.startswith("-")


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=gitops.git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(["git", *args], 1, "", str(exc))


def _commits(
    repo_root: Path, cfg: config.Config, sheet: Sheet, *,
    base_rev: str | None = None, head_rev: str | None = None,
) -> list[dict]:
    if not sheet.branch and head_rev is None:
        return []
    base = base_rev if base_rev is not None else checks.base_ref(cfg, repo_root) or sheet.base
    head = head_rev if head_rev is not None else f"refs/heads/{sheet.branch}"
    if not _is_safe_rev(base) or not _is_safe_rev(head):
        return []
    if base_rev is None and head_rev is None:
        revisions = [f"{base}..{head}"]
    else:
        # A three-dot log includes target-only commits unless restricted to the right side.
        try:
            revisions = ["--right-only", gitops.revision_range(base, head, repo_root)]
        except (gitops.GitError, ValueError):
            return []
    proc = _git(["log", "--format=%h%x09%s", *revisions, "--"], repo_root)
    if proc.returncode != 0:
        return []
    commits = []
    for line in proc.stdout.splitlines():
        short, _, subject = line.partition("\t")
        if short:
            commits.append({"hash": short, "subject": subject})
    return commits


def _diffstat(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    base_rev: str | None = None,
    head_rev: str | None = None,
) -> dict:
    if not sheet.branch and head_rev is None:
        return {"files": 0, "insertions": 0, "deletions": 0}
    start = base_rev if base_rev is not None else checks.base_ref(cfg, repo_root) or sheet.base
    head = head_rev if head_rev is not None else f"refs/heads/{sheet.branch}"
    if not _is_safe_rev(start) or not _is_safe_rev(head):
        return {"files": 0, "insertions": 0, "deletions": 0}
    try:
        return gitops.structured_diffstat(start, head, cwd=repo_root)["totals"]
    except (gitops.GitError, OSError):
        return {"files": 0, "insertions": 0, "deletions": 0}


def _acceptance_hint(lang: str) -> str:
    if lang == "en":
        return "No acceptance items found. Add `- [ ]` items under `## Acceptance`."
    return "未从任务单提取到验收项；请在 `## 验收` 小节下填写 `- [ ]` 清单。"


@gitops.per_worktree()
def build_report(repo_root: Path, cfg: config.Config, sheet: Sheet, *, lang: str = "zh") -> dict[str, Any]:
    """Build the machine-readable report skeleton for one task."""
    has_wt = False
    worktree: Path | None = None
    try:
        worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)
        has_wt = (
            not storage._is_linked(worktree)
            and worktree.is_dir()
            and not storage._is_linked(worktree / ".git")
            and (worktree / ".git").exists()
        )
    except (OSError, RuntimeError, ValueError):
        has_wt = False
    uncommitted = gitops.uncommitted_files(worktree) if has_wt and worktree is not None else []

    committed: list[str] = []
    commits: list[dict] = []
    diffstat: dict[str, int] = {"files": 0, "insertions": 0, "deletions": 0}
    branch_tip: str | None = None
    head_resolved = False

    if sheet.branch:
        targets = gitops.local_branch_candidates(cfg.target, allow_full_ref=True) if cfg.target else []
        names = [sheet.branch, *targets]
        if sheet.base and not gitops._HEX_OID_RE.fullmatch(sheet.base):
            names.append(sheet.base)
        refs = gitops.local_branch_refs(names, cwd=repo_root)
        branch_ref = refs.get(sheet.branch)
        if branch_ref is None:
            raise gitops.GitError(f"task {sheet.id} branch {sheet.branch!r} does not exist")
        branch_tip = branch_ref[1]
        head_resolved = True
        target_ref = gitops.unique_branch_ref(targets, refs) if targets else None
        base_ref_entry = refs.get(sheet.base) if sheet.base else None
        base_rev = (
            (target_ref[1] if target_ref else None)
            or (base_ref_entry[1] if base_ref_entry else None)
            or sheet.base
        )
        if not base_rev:
            raise gitops.GitError(f"task {sheet.id} has no resolvable base revision")
        if not _is_safe_rev(base_rev) or not _is_safe_rev(branch_tip):
            raise gitops.GitError(f"task {sheet.id} has invalid revision range")
        raw_diffstat = gitops.structured_diffstat(base_rev, branch_tip, cwd=repo_root)
        diffstat = raw_diffstat["totals"]
        committed = gitops._dedup(
            path
            for item in raw_diffstat["files"]
            for path in (
                (item["old_path"], item["path"]) if "old_path" in item else (item["path"],)
            )
        )
        commits = _commits(repo_root, cfg, sheet, base_rev=base_rev, head_rev=branch_tip)

    paths = list(dict.fromkeys(committed + uncommitted))
    denied, outside = checks.classify_violations(paths, sheet.allow, sheet.deny)

    acceptance = extract_acceptance(sheet.body)
    evidence = checks.evaluate_test_evidence(
        repo_root, cfg, sheet,
        current_head=branch_tip, uncommitted=uncommitted, head_resolved=head_resolved,
    )
    return {
        "id": sheet.id,
        "title": sheet.title,
        "status": sheet.status,
        "branch": sheet.branch or "",
        "commits": commits,
        "diffstat": diffstat,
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
    try:
        safe = storage.prepare_safe_output_path(path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise AtbError(f"refusing to write unsafe report path {path}: {exc}") from exc
    storage.atomic_write_text(safe, text)
