"""Generate a self-contained peer-review sheet bundling multiple tasks.

Read-only: inspects git refs, ``git merge-tree`` conflicts, worktree paths,
and task sheets without mutating any task sheet or git state.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gitops
from .sheet import TEMPLATE_BODY, Sheet

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.*)$")
_CHECKBOX_RE = re.compile(r"^\[[ xX]\](?:\s+(.*))?$")
_HR_RE = re.compile(r"^(?:---+|\*\*\*+|___+)$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_TEMPLATE_BOILERPLATE = frozenset(
    line.strip()
    for line in TEMPLATE_BODY.splitlines()
    if line.strip() and not line.lstrip().startswith("#") and not _LIST_ITEM_RE.match(line.strip())
)

_ACCEPTANCE_HEADINGS = ("验收", "验收标准", "验收项", "acceptance", "acceptance criteria", "acceptance checklist")
_RULES_HEADINGS = ("规则", "rules", "rule")


def is_reviewable_row(row: dict[str, Any]) -> bool:
    """Return True if a board/status row is committed and awaiting review.

    Matches the reviewable condition shared with ``atb status`` / ``atb next``:
    status is ``doing`` or ``review``, branch and worktree exist, the branch
    has at least one commit ahead of target, and the worktree is clean.
    """
    return (
        row.get("status") in ("doing", "review")
        and not row.get("missing")
        and (row.get("ahead") or 0) > 0
        and row.get("dirty") == 0
    )


def select_reviewable_ids(rows: list[dict[str, Any]]) -> list[str]:
    """Return task ids from ``_build_board_rows`` output that await review."""
    return [row["id"] for row in rows if is_reviewable_row(row)]


def _classify_heading(heading_text: str) -> str | None:
    """Return ``'acceptance'``, ``'rules'``, or ``None`` for a ``## `` heading."""
    cleaned = heading_text.strip()
    lower = cleaned.lower()
    if lower in _ACCEPTANCE_HEADINGS or cleaned in _ACCEPTANCE_HEADINGS:
        return "acceptance"
    if lower in _RULES_HEADINGS or cleaned in _RULES_HEADINGS:
        return "rules"
    return None


def _extract_sections(body: str) -> dict[str, list[str]]:
    """Extract raw lines of the first acceptance and rules ``## `` sections."""
    sections: dict[str, list[str]] = {"acceptance": [], "rules": []}
    captured: set[str] = set()
    current_kind: str | None = None
    in_fence: str | None = None

    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)[0]
            if in_fence is None:
                in_fence = marker
            elif in_fence == marker:
                in_fence = None
            continue
        if in_fence is not None:
            continue

        if line.startswith("## "):
            kind = _classify_heading(line[3:])
            if kind is not None and kind not in captured:
                current_kind = kind
                captured.add(kind)
            else:
                current_kind = None
            continue

        if current_kind is not None:
            sections[current_kind].append(line)

    return sections


def _strip_bullet_text(text: str) -> str:
    """Strip optional Markdown checkbox prefix and trim whitespace."""
    stripped = text.strip()
    box = _CHECKBOX_RE.match(stripped)
    if box:
        stripped = (box.group(1) or "").strip()
    return stripped


def _fold_item(head: str, subs: list[str]) -> str:
    """Combine a top-level item and its sub-items without inventing words."""
    if not subs:
        return head.rstrip("：:").strip()
    has_cjk = bool(_CJK_RE.search(head) or any(_CJK_RE.search(s) for s in subs))
    sep = "；" if has_cjk else "; "
    cleaned_subs = [s.rstrip("；;。.").strip() for s in subs if s.strip()]
    if not cleaned_subs:
        return head.rstrip("：:").strip()
    joined = sep.join(cleaned_subs)
    if head.endswith(("：", ":")):
        return f"{head}{joined}"
    if has_cjk:
        return f"{head}（{joined}）"
    return f"{head} ({joined})"


def _parse_section_items(lines: list[str]) -> list[str]:
    """Extract concise non-empty items verbatim from a Markdown section."""
    entries: list[tuple[str, list[str]]] = []
    for raw in lines:
        if not raw.strip():
            continue
        stripped = raw.strip()
        if _HR_RE.fullmatch(stripped):
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        if stripped in _TEMPLATE_BOILERPLATE:
            continue

        indent = len(raw) - len(raw.lstrip(" \t"))
        list_match = _LIST_ITEM_RE.match(stripped)
        if list_match:
            text = _strip_bullet_text(list_match.group(1))
            if not text:
                continue
            if indent >= 2 and entries:
                entries[-1][1].append(text)
            else:
                entries.append((text, []))
        else:
            if indent >= 2 and entries:
                entries[-1][1].append(stripped)
            else:
                entries.append((stripped, []))

    return [_fold_item(head, subs) for head, subs in entries if head]


def extract_review_focus(body: str) -> dict[str, list[str]]:
    """Extract review focus points from ``## 验收`` and ``## 规则`` sections.

    Returns ``{"acceptance": [...], "rules": [...]}``. Empty placeholders such
    as ``- [ ] `` are ignored; nothing is fabricated when sections are absent
    or empty.
    """
    sections = _extract_sections(body)
    return {
        "acceptance": _parse_section_items(sections["acceptance"]),
        "rules": _parse_section_items(sections["rules"]),
    }


def _effective_test_cmd(cfg: config.Config, repo_root: Path) -> str:
    cmd = (cfg.test or "").strip() or config.DEFAULTS["test"]
    if (
        (repo_root / "src").is_dir()
        and "PYTHONPATH=" not in cmd
        and (cmd.startswith("python3 ") or cmd.startswith("python "))
    ):
        return f"PYTHONPATH=src {cmd}"
    return cmd


def _format_commit_time(ts: float | None) -> str | None:
    if not ts or ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def _read_branches(cfg: config.Config, repo_root: Path) -> dict[str, dict[str, Any]]:
    version = config.git_version()
    if version is not None and version >= (2, 41):
        try:
            return gitops.branch_snapshot(cfg.target, cwd=repo_root, ahead_behind=True)
        except gitops.GitError:
            pass
    return gitops.branch_snapshot(cfg.target, cwd=repo_root, ahead_behind=False)


def collect_task_entry(
    sheet: Sheet,
    cfg: config.Config,
    repo_root: Path,
    *,
    branches: dict[str, dict[str, Any]] | None = None,
    row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect read-only git and task-sheet metadata for one peer-review item."""
    worktree = checks.resolve_worktree(cfg, sheet)
    sheet_path = repo_root / ".taskboard" / "tasks" / f"{sheet.id}.md"
    entry: dict[str, Any] = {
        "id": sheet.id,
        "title": sheet.title,
        "agent": sheet.agent,
        "status": sheet.status,
        "branch": sheet.branch or "",
        "branch_exists": False,
        "worktree": str(worktree),
        "worktree_exists": worktree.exists(),
        "sheet_path": str(sheet_path),
        "ahead": None,
        "behind": None,
        "last_commit_time": None,
        "target_conflicts": [],
        "conflict_error": None,
        "focus": extract_review_focus(sheet.body),
    }

    if not sheet.branch:
        entry["conflict_error"] = "no_branch"
        return entry

    branch_info = branches.get(sheet.branch) if branches is not None else None
    exists = branch_info is not None if branches is not None else gitops.branch_exists(sheet.branch, cwd=repo_root)
    if not exists:
        entry["conflict_error"] = "branch_missing"
        return entry

    entry["branch_exists"] = True

    if row is not None and row.get("ahead") is not None and row.get("behind") is not None:
        entry["ahead"] = row["ahead"]
        entry["behind"] = row["behind"]
    elif branch_info is not None and "ahead" in branch_info:
        entry["ahead"] = branch_info["ahead"]
        entry["behind"] = branch_info["behind"]
    else:
        try:
            ahead, behind = gitops.rev_list_count(cfg.target, sheet.branch, cwd=repo_root)
            entry["ahead"] = ahead
            entry["behind"] = behind
        except gitops.GitError:
            pass

    commit_ts: float | None = None
    if branch_info is not None and "committer_time" in branch_info:
        commit_ts = branch_info["committer_time"]
    else:
        try:
            commit_ts = gitops.commit_time(sheet.branch, cwd=repo_root)
        except gitops.GitError:
            commit_ts = None
    entry["last_commit_time"] = _format_commit_time(commit_ts)

    try:
        conflicts = gitops.merge_tree_conflicts(cfg.target, sheet.branch, cwd=repo_root)
        entry["target_conflicts"] = sorted(set(conflicts))
    except gitops.GitError as exc:
        entry["conflict_error"] = str(exc)

    return entry


def _join_focus_items(items: list[str], *, zh: bool) -> str:
    sep = "；" if zh else "; "
    cleaned = [item.rstrip("；;。.:：").strip() for item in items if item.strip()]
    return sep.join(cleaned)


def _format_conflict(task: dict[str, Any], *, zh: bool) -> str:
    err = task.get("conflict_error")
    if err == "no_branch":
        return "无法检查（未创建分支）" if zh else "unable to check (no branch)"
    if err == "branch_missing":
        return "无法检查（分支不存在）" if zh else "unable to check (branch missing)"
    if err:
        return f"无法检查（{err}）" if zh else f"unable to check ({err})"
    conflicts = task.get("target_conflicts") or []
    if conflicts:
        joined = ", ".join(conflicts)
        return f"⚠️ 有冲突（{joined}）" if zh else f"CONFLICT ({joined})"
    return "无冲突" if zh else "clean"


def _format_ahead(task: dict[str, Any], *, zh: bool) -> str:
    ahead = task.get("ahead")
    behind = task.get("behind")
    if ahead is None:
        return "—"
    if zh:
        if behind:
            return f"领先 {ahead} 个提交（落后主线 {behind} 个）"
        return f"领先 {ahead} 个提交"
    if behind:
        return f"{ahead} commit(s) ahead ({behind} behind)"
    return f"{ahead} commit(s) ahead"


def _render_focus_lines(focus: dict[str, list[str]], *, zh: bool) -> list[str]:
    acceptance = focus.get("acceptance") or []
    rules = focus.get("rules") or []
    fallback = "见原任务单" if zh else "See original task sheet"
    label = "   - **审查重点：**" if zh else "   - **Review focus:**"
    if not acceptance and not rules:
        return [f"{label} {fallback}"]

    lines = [label]
    if acceptance:
        acc_prefix = "     - 验收：" if zh else "     - Acceptance: "
        lines.append(acc_prefix + _join_focus_items(acceptance, zh=zh))
    else:
        acc_prefix = "     - 验收：" if zh else "     - Acceptance: "
        lines.append(acc_prefix + fallback)
    if rules:
        rule_prefix = "     - 规则：" if zh else "     - Rules: "
        lines.append(rule_prefix + _join_focus_items(rules, zh=zh))
    return lines


def render_peer_review(context: dict[str, Any], *, lang: str = "zh") -> str:
    """Render a self-contained peer-review sheet in Chinese or English."""
    zh = lang != "en"
    repo_name = context["repo_name"]
    repo_root = context["repo_root"]
    target = context["target"]
    test_cmd = context["test_cmd"]
    has_walkthrough = bool(context.get("has_walkthrough"))
    spec = context.get("spec")
    result = context.get("result")
    tasks: list[dict[str, Any]] = context.get("tasks") or []

    lines: list[str] = []
    if zh:
        id_summary = "、".join(t["id"] for t in tasks) if tasks else "（无待审任务）"
        lines.append(f"# 【项目：{repo_name}】互审单：{id_summary}")
        lines.append("")
        lines.append("> 全程中文沟通。这是一个全新窗口，你没有之前的上下文，下面写的就是全部背景。")
        spec_parts: list[str] = []
        if spec:
            spec_parts.append(f"**先读 `{spec}`，严格照做。**")
        if result:
            spec_parts.append(f"结论写到 `{result}`。")
        if spec_parts:
            lines.append("> " + " ".join(spec_parts))
        lines.append(
            f"> 仓库：`{repo_root}`。主线是 `{target}`。不要 push、不要合并、不加 co-author 行。"
        )
        wt_tail = (
            "，再跑 `bash examples/walkthrough.sh`。"
            if has_walkthrough
            else "（如有 `examples/walkthrough.sh` 则再跑 `bash examples/walkthrough.sh`）。"
        )
        lines.append(
            f"> 测试（按顺序跑，不要并行）：`TZ=UTC {test_cmd}`、`TZ=Asia/Shanghai {test_cmd}`{wt_tail}"
        )
        lines.append("")
        lines.append("## 待审任务")
        lines.append("")
        if not tasks:
            lines.append("（当前没有已提交且工作区干净的待审任务。）")
            return "\n".join(lines)

        for index, task in enumerate(tasks, start=1):
            agent = task["agent"] or "—"
            branch = f"`{task['branch']}`" if task["branch"] else "（未创建）"
            if task["branch"] and not task["branch_exists"]:
                branch += "（不存在）"
            ahead_text = _format_ahead(task, zh=True)
            commit_time = task["last_commit_time"] or "—"
            conflict_text = _format_conflict(task, zh=True)
            wt_text = f"`{task['worktree']}`"
            if not task["worktree_exists"]:
                wt_text += "（不存在）"
            lines.append(f"{index}. **{task['id']}** `{task['title']}`（agent: `{agent}`）")
            lines.append(
                f"   - 分支：{branch}｜{ahead_text}｜最后提交：{commit_time}｜主线冲突（`git merge-tree`）：{conflict_text}"
            )
            lines.append(f"   - worktree：{wt_text}｜原任务单：`{task['sheet_path']}`")
            lines.extend(_render_focus_lines(task["focus"], zh=True))

        lines.append("")
        lines.append("## 注意")
        lines.append("")
        lines.append(
            f"- 冲突检查由只读 `git merge-tree --write-tree` 相对 `{target}` 得出；有冲突的分支请在对应 worktree 处理并追加 `review:` 提交。"
        )
    else:
        id_summary = ", ".join(t["id"] for t in tasks) if tasks else "(none)"
        lines.append(f"# [Project: {repo_name}] Peer Review: {id_summary}")
        lines.append("")
        lines.append("> This is a fresh window with no prior context; everything you need is below.")
        spec_parts = []
        if spec:
            spec_parts.append(f"**Read `{spec}` first and follow it strictly.**")
        if result:
            spec_parts.append(f"Write conclusions to `{result}`.")
        if spec_parts:
            lines.append("> " + " ".join(spec_parts))
        lines.append(
            f"> Repository: `{repo_root}`. Mainline: `{target}`. Do not push, do not merge, and do not add any co-author lines."
        )
        wt_tail = (
            ", then `bash examples/walkthrough.sh`."
            if has_walkthrough
            else " (and `bash examples/walkthrough.sh` if present)."
        )
        lines.append(
            f"> Tests (run sequentially, not in parallel): `TZ=UTC {test_cmd}`, `TZ=Asia/Shanghai {test_cmd}`{wt_tail}"
        )
        lines.append("")
        lines.append("## Tasks to review")
        lines.append("")
        if not tasks:
            lines.append("(No committed tasks with clean worktrees awaiting review.)")
            return "\n".join(lines)

        for index, task in enumerate(tasks, start=1):
            agent = task["agent"] or "—"
            branch = f"`{task['branch']}`" if task["branch"] else "(none)"
            if task["branch"] and not task["branch_exists"]:
                branch += " (missing)"
            ahead_text = _format_ahead(task, zh=False)
            commit_time = task["last_commit_time"] or "—"
            conflict_text = _format_conflict(task, zh=False)
            wt_text = f"`{task['worktree']}`"
            if not task["worktree_exists"]:
                wt_text += " (missing)"
            lines.append(f"{index}. **{task['id']}** `{task['title']}` (agent: `{agent}`)")
            lines.append(
                f"   - Branch: {branch} | {ahead_text} | Last commit: {commit_time} | Mainline conflict (`git merge-tree`): {conflict_text}"
            )
            lines.append(f"   - Worktree: {wt_text} | Task sheet: `{task['sheet_path']}`")
            lines.extend(_render_focus_lines(task["focus"], zh=False))

        lines.append("")
        lines.append("## Notes")
        lines.append("")
        lines.append(
            f"- Conflict checks above use read-only `git merge-tree --write-tree` against `{target}`; resolve conflicts in each task's worktree as a `review:` commit."
        )

    return "\n".join(lines)


def build_peer_review(
    sheets: list[Sheet],
    cfg: config.Config,
    repo_root: Path,
    *,
    spec: str | None = None,
    result: str | None = None,
    lang: str = "zh",
    rows_by_id: dict[str, dict[str, Any]] | None = None,
    branches: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Collect read-only metadata for ``sheets`` and render the peer-review sheet."""
    if branches is None and sheets:
        branches = _read_branches(cfg, repo_root)
    tasks = [
        collect_task_entry(
            sheet,
            cfg,
            repo_root,
            branches=branches,
            row=rows_by_id.get(sheet.id) if rows_by_id else None,
        )
        for sheet in sheets
    ]
    context = {
        "repo_name": repo_root.name,
        "repo_root": str(repo_root),
        "target": cfg.target,
        "test_cmd": _effective_test_cmd(cfg, repo_root),
        "has_walkthrough": (repo_root / "examples" / "walkthrough.sh").exists(),
        "spec": spec,
        "result": result,
        "tasks": tasks,
    }
    return render_peer_review(context, lang=lang)
