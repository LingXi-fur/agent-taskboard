"""Read-only evidence-backed GitHub PR description generator (``atb pr``).

This module is strictly read-only: it never runs ``gh``, never pushes, and
never modifies any worktree, index, or task sheet.  It gathers git commits,
structured diffstat, scope classification, the latest recorded test run,
merge-tree conflict check against the target branch, parsed acceptance
checkboxes, and optional progress notes, then renders a GitHub-ready Markdown
PR body (in English or Chinese) alongside a shell-quoted ``gh pr create``
command that the user can review and run themselves.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from . import checks, config, gitops, issues, notes, render, report
from .errors import AtbError
from .sheet import Sheet

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(#{1,6})\s*(.+?)\s*$")
_CHECKBOX_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s*(.+?)\s*$")
_EMPTY_CHECKBOX_RE = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s*$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")

#: Internal rework headings stripped from public PR summaries and checklists.
_REWORK_HEADING_RE = re.compile(r"返工|\brework\b", re.IGNORECASE)
#: Acceptance headings stripped from PR summaries (rendered in their own section).
_ACCEPTANCE_HEADING_RE = re.compile(r"验收|\bacceptance\b", re.IGNORECASE)


def _is_zh(lang: str) -> bool:
    return str(lang).lower().startswith("zh")


def _update_fence(line: str, fence_marker: str | None) -> tuple[str | None, bool]:
    """Track fenced code blocks; return ``(new_marker, is_fence_line)``."""
    match = _FENCE_RE.match(line)
    if not match:
        return fence_marker, False
    token = match.group(1)
    if fence_marker is None:
        return token, True
    if token[0] == fence_marker[0] and len(token) >= len(fence_marker):
        # Closing fence lines contain only fence chars and optional whitespace.
        stripped = line.strip()
        if stripped == token[0] * len(stripped):
            return None, True
    return fence_marker, False


def _extract_summary_markdown(body: str) -> str:
    """Return a clean PR summary from a task sheet's Markdown body.

    Strips internal ``## 返工`` / ``## Rework`` sections (and any nested
    sub-headings inside them) so internal coordinator feedback never leaks into
    a public PR description, and strips ``## 验收`` / ``## Acceptance`` sections
    because acceptance items are rendered in their own checklist section.
    Leading/trailing blank lines are removed and excess consecutive blank lines
    are collapsed.
    """
    if not body:
        return ""

    text = body.replace("\r\n", "\n").replace("\r", "\n")
    kept: list[str] = []
    skip_level: int | None = None
    fence_marker: str | None = None

    for line in text.split("\n"):
        new_marker, is_fence = _update_fence(line, fence_marker)
        if is_fence:
            fence_marker = new_marker
            if skip_level is None:
                kept.append(line)
            continue

        if fence_marker is not None:
            if skip_level is None:
                kept.append(line)
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2)
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if skip_level is None and (
                _REWORK_HEADING_RE.search(title)
                or _ACCEPTANCE_HEADING_RE.search(title)
            ):
                skip_level = level
                continue

        if skip_level is None:
            kept.append(line)

    # Collapse runs of multiple blank lines into a single blank line.
    collapsed: list[str] = []
    prev_blank = False
    for line in kept:
        is_blank = not line.strip()
        if is_blank:
            if not prev_blank:
                collapsed.append("")
            prev_blank = True
        else:
            collapsed.append(line.rstrip())
            prev_blank = False

    while collapsed and not collapsed[0].strip():
        collapsed.pop(0)
    while collapsed and not collapsed[-1].strip():
        collapsed.pop()

    return "\n".join(collapsed)


def _extract_acceptance(body: str) -> list[dict[str, Any]]:
    """Parse acceptance checklist items from ``body`` with checked state.

    Skips fenced code blocks and internal ``## 返工`` / ``## Rework`` sections.
    Collects ``- [x]`` / ``- [ ]`` checkboxes anywhere else in the sheet, plus
    plain list bullets under ``## 验收`` / ``## Acceptance`` headings (marked
    unchecked).  Empty placeholder checkboxes (``- [ ] ``) are ignored and
    duplicates keep their first occurrence.
    """
    if not body:
        return []

    text = body.replace("\r\n", "\n").replace("\r", "\n")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    in_acceptance = False
    acceptance_level = 0
    rework_level: int | None = None
    fence_marker: str | None = None

    def add(item_text: str, checked: bool) -> None:
        cleaned = item_text.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            items.append({"text": cleaned, "checked": checked})

    for line in text.split("\n"):
        new_marker, is_fence = _update_fence(line, fence_marker)
        if is_fence:
            fence_marker = new_marker
            continue
        if fence_marker is not None:
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2)
            if rework_level is not None and level <= rework_level:
                rework_level = None
            if in_acceptance and level <= acceptance_level:
                in_acceptance = False

            if rework_level is None and _REWORK_HEADING_RE.search(title):
                rework_level = level
                in_acceptance = False
            elif rework_level is None and _ACCEPTANCE_HEADING_RE.search(title):
                in_acceptance = True
                acceptance_level = level
            continue

        if rework_level is not None:
            continue

        if _EMPTY_CHECKBOX_RE.match(line):
            continue

        checkbox = _CHECKBOX_RE.match(line)
        if checkbox:
            add(checkbox.group(2), checkbox.group(1).lower() == "x")
            continue

        if in_acceptance:
            bullet = _LIST_RE.match(line)
            if bullet:
                add(bullet.group(1), False)

    return items


def _structured_diffstat(
    base_ref: str, branch: str, repo_root: Path
) -> dict[str, Any]:
    """Return structured per-file insertions/deletions and totals."""
    proc = subprocess.run(
        ["git", "diff", "--numstat", "-z", "-M", f"{base_ref}...{branch}"],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=gitops.git_env(),
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or "git diff --numstat failed"
        raise gitops.GitError(detail)

    tokens = proc.stdout.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()

    files: list[dict[str, Any]] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        parts = entry.split("\t", 2)
        if len(parts) != 3:
            continue
        ins_raw, del_raw, path_part = parts
        binary = ins_raw == "-" or del_raw == "-"
        insertions = None if binary else int(ins_raw)
        deletions = None if binary else int(del_raw)
        if path_part == "" and i + 1 < len(tokens):
            old_path = tokens[i]
            new_path = tokens[i + 1]
            i += 2
            files.append({
                "path": new_path,
                "old_path": old_path,
                "insertions": insertions,
                "deletions": deletions,
                "binary": binary,
            })
        else:
            files.append({
                "path": path_part,
                "insertions": insertions,
                "deletions": deletions,
                "binary": binary,
            })

    return {
        "files": files,
        "totals": {
            "files": len(files),
            "insertions": sum(f["insertions"] or 0 for f in files),
            "deletions": sum(f["deletions"] or 0 for f in files),
        },
    }


def _md_cell(text: str) -> str:
    """Escape text for safe inclusion inside a Markdown table cell."""
    return text.replace("\r\n", " ").replace("\n", " ").replace("|", r"\|")


def _md_code(text: str) -> str:
    """Wrap ``text`` in an inline code span safe for Markdown tables."""
    cleaned = _md_cell(text)
    ticks = "`"
    while ticks in cleaned:
        ticks += "`"
    if cleaned.startswith("`") or cleaned.endswith("`"):
        cleaned = f" {cleaned} "
    return f"{ticks}{cleaned}{ticks}"


def _format_path_list(paths: list[str], *, zh: bool, limit: int = 5) -> str:
    sep = "、" if zh else ", "
    shown = [_md_code(p) for p in paths[:limit]]
    result = sep.join(shown)
    extra = len(paths) - limit
    if extra > 0:
        result += f"（另 {extra} 个）" if zh else f" (+{extra} more)"
    return result


def _extract_closes_ref(sheet: Sheet) -> str | None:
    """Return ``#N`` or ``owner/repo#N`` when ``sheet.extra`` links an issue."""
    extra = sheet.extra or {}
    for key in ("issue", "issue_url"):
        raw = extra.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        text = str(raw).strip()
        if not text:
            continue
        try:
            number, repo = issues.parse_issue_ref(text)
        except AtbError:
            continue
        return f"{repo}#{number}" if repo else f"#{number}"
    return None


def build_pr(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    include_notes: bool = True,
    lang: str = "en",
) -> dict[str, Any]:
    """Collect read-only evidence for ``sheet`` and build the PR payload."""
    if not sheet.branch or not sheet.base:
        raise AtbError(
            f"task {sheet.id} has not been started yet (missing branch or base); "
            f"run `atb start {sheet.id}` first"
        )
    if not gitops.branch_exists(sheet.branch, cwd=repo_root):
        raise AtbError(
            f"task {sheet.id} branch {sheet.branch!r} does not exist"
        )

    norm_lang = "zh" if _is_zh(lang) else "en"
    base_ref = checks.task_base_rev(sheet, cfg, repo_root)
    commits = report._commits(repo_root, cfg, sheet)
    diffstat = _structured_diffstat(base_ref, sheet.branch, repo_root)

    committed = checks.task_committed(sheet, cfg, repo_root)
    uncommitted = checks.task_uncommitted(sheet, cfg)
    all_paths = list(dict.fromkeys(committed + uncommitted))
    denied, outside = checks.classify_violations(all_paths, sheet.allow, sheet.deny)
    scope_ok = not (denied or outside)

    evidence = checks.evaluate_test_evidence(repo_root, cfg, sheet, uncommitted=uncommitted)
    last_test = evidence["record"]
    test_result = checks.test_status(evidence)
    last_run: dict[str, Any] | None = None
    if last_test is not None:
        last_run = {
            "command": last_test.get("command"),
            "exit_code": last_test.get("exit_code"),
            "duration": last_test.get("duration"),
            "timestamp": last_test.get("timestamp"),
        }

    try:
        target_conflicts = gitops.merge_tree_conflicts(
            cfg.target, sheet.branch, cwd=repo_root
        )
        target_merge_error: str | None = None
    except gitops.GitError as exc:
        target_conflicts = []
        target_merge_error = str(exc)

    acceptance = _extract_acceptance(sheet.body)
    task_notes = notes.load_notes(repo_root, sheet.id) if include_notes else []

    ready, blockers, _warnings = render.evaluate_readiness(
        task_id=sheet.id,
        denied=denied,
        outside=outside,
        uncommitted=uncommitted,
        test_result=test_result,
        test_evidence=evidence,
        target=cfg.target,
        target_conflicts=target_conflicts,
        target_merge_error=target_merge_error,
        lang=norm_lang,
    )

    pr_title = f"{sheet.id}: {sheet.title}"
    gh_command = shlex.join([
        "gh",
        "pr",
        "create",
        "--base",
        cfg.target,
        "--head",
        sheet.branch,
        "--title",
        pr_title,
        "--body-file",
        "-",
    ])
    summary = _extract_summary_markdown(sheet.body)
    closes = _extract_closes_ref(sheet)

    payload: dict[str, Any] = {
        "id": sheet.id,
        "title": sheet.title,
        "status": sheet.status,
        "agent": sheet.agent,
        "target": cfg.target,
        "base": sheet.base,
        "base_ref": base_ref,
        "branch": sheet.branch,
        "pr_title": pr_title,
        "gh_command": gh_command,
        "closes": closes,
        "ready": ready,
        "blockers": blockers,
        "summary": summary,
        "commits": commits,
        "diffstat": diffstat,
        "scope": {
            "ok": scope_ok,
            "committed": committed,
            "uncommitted": uncommitted,
            "denied": denied,
            "outside": outside,
            "allow": list(sheet.allow),
            "deny": list(sheet.deny),
        },
        "test": {
            **render.test_evidence_fields(evidence),
            "ok": evidence["passed"],
            "result": test_result,
            "last_run": last_run,
        },
        "merge": {
            "target": cfg.target,
            "clean": not target_conflicts and target_merge_error is None,
            "conflicts": target_conflicts,
            "error": target_merge_error,
        },
        "target_conflicts": target_conflicts,
        "acceptance": acceptance,
        "notes": task_notes,
    }
    payload["markdown"] = render_pr_markdown(payload, lang=norm_lang)
    return payload


def render_pr_markdown(data: dict[str, Any], *, lang: str = "en") -> str:
    """Render a GitHub-ready Markdown PR description from a ``build_pr`` payload."""
    zh = _is_zh(lang)
    task_id = str(data.get("id") or "")
    title = str(data.get("title") or "")
    base_ref = str(data.get("base_ref") or data.get("target") or "main")
    target = str(data.get("target") or "main")
    blockers = list(data.get("blockers") or [])
    ready = bool(data.get("ready", len(blockers) == 0))

    sections: list[str] = []

    # 1. Prominent blocker callout when the branch is not ready.
    if not ready or blockers:
        warn_lines = ["> [!WARNING]"]
        if blockers:
            warn_lines.append(
                "> **暂未达到可合并状态** — 合并前请先处理以下阻塞项："
                if zh
                else "> **Not ready to merge** — resolve the following blocker(s) before merging:"
            )
            for blocker in blockers:
                code = str(blocker.get("code") or "blocker")
                msg = str(blocker.get("message") or "").replace("\r\n", "\n")
                msg_lines = msg.split("\n") if msg else [""]
                sep = "：" if zh else ": "
                warn_lines.append(f"> - `{code}`{sep}{msg_lines[0]}")
                for extra in msg_lines[1:]:
                    warn_lines.append(f">   {extra}" if extra.strip() else ">")
        else:
            warn_lines.append(
                "> **暂未达到可合并状态。**"
                if zh
                else "> **Not ready to merge.**"
            )
        sections.append("\n".join(warn_lines))

    # 2. Summary + commits
    summary_lines = ["## 变更摘要" if zh else "## Summary", ""]
    summary_text = str(data.get("summary") or "").strip()
    if summary_text:
        summary_lines.append(summary_text)
    elif task_id or title:
        summary_lines.append(
            f"任务 `{task_id}`：{title}" if zh else f"Task `{task_id}`: {title}"
        )

    commits = list(data.get("commits") or [])
    summary_lines.extend(["", "### 提交记录" if zh else "### Commits", ""])
    if commits:
        for commit in commits:
            short_hash = str(commit.get("hash") or "")
            subject = str(commit.get("subject") or "")
            summary_lines.append(f"- `{short_hash}` {subject}")
    else:
        summary_lines.append(
            f"- _暂无领先于 `{base_ref}` 的提交。_"
            if zh
            else f"- _No commits ahead of `{base_ref}` yet._"
        )
    sections.append("\n".join(summary_lines))

    # 3. Changes (diffstat totals + collapsible per-file table)
    diffstat = data.get("diffstat") or {}
    diff_files = list(diffstat.get("files") or [])
    totals = diffstat.get("totals") or {}
    file_count = totals.get("files", len(diff_files))
    insertions = totals.get("insertions", 0)
    deletions = totals.get("deletions", 0)

    changes_lines = [
        "## 变更明细" if zh else "## Changes",
        "",
        (
            f"**共 {file_count} 个文件，+{insertions} / -{deletions}**"
            if zh
            else f"**{file_count} file(s), +{insertions} / -{deletions}**"
        ),
    ]
    if diff_files:
        summary_label = (
            f"变更文件列表 ({len(diff_files)})"
            if zh
            else f"Changed files ({len(diff_files)})"
        )
        changes_lines.extend([
            "",
            f"<details><summary>{summary_label}</summary>",
            "",
            "| 文件 | 新增 | 删除 |" if zh else "| File | Insertions | Deletions |",
            "| --- | ---: | ---: |",
        ])
        for entry in diff_files:
            path = str(entry.get("path") or "")
            old_path = entry.get("old_path")
            if old_path:
                path_cell = f"{_md_code(str(old_path))} → {_md_code(path)}"
            else:
                path_cell = _md_code(path)
            if entry.get("binary"):
                bin_label = "（二进制）" if zh else " (binary)"
                changes_lines.append(f"| {path_cell}{bin_label} | — | — |")
            else:
                ins = entry.get("insertions") or 0
                dels = entry.get("deletions") or 0
                changes_lines.append(f"| {path_cell} | +{ins} | -{dels} |")
        changes_lines.extend(["", "</details>"])
    sections.append("\n".join(changes_lines))

    # 4. Verification evidence table
    scope_info = data.get("scope") or {}
    denied = list(scope_info.get("denied") or [])
    outside = list(scope_info.get("outside") or [])
    uncommitted = list(scope_info.get("uncommitted") or [])
    allow_rules = list(scope_info.get("allow") or [])
    deny_rules = list(scope_info.get("deny") or [])
    scope_ok = bool(scope_info.get("ok", not (denied or outside)))

    if scope_ok:
        scope_status = "✅ 通过" if zh else "✅ Pass"
        rule_parts: list[str] = []
        if allow_rules:
            allow_text = _format_path_list(allow_rules, zh=zh)
            rule_parts.append(f"`allow`: {allow_text}" if not zh else f"`allow`：{allow_text}")
        if deny_rules:
            deny_text = _format_path_list(deny_rules, zh=zh)
            rule_parts.append(f"`deny`: {deny_text}" if not zh else f"`deny`：{deny_text}")
        if rule_parts:
            sep = "；" if zh else "; "
            scope_detail = (
                f"符合范围（{sep.join(rule_parts)}）"
                if zh
                else f"Within scope ({sep.join(rule_parts)})"
            )
        else:
            scope_detail = "无 allow/deny 越界" if zh else "No allow/deny violations"
    else:
        scope_status = "❌ 越界" if zh else "❌ Fail"
        viol_parts: list[str] = []
        if denied:
            paths_str = _format_path_list(denied, zh=zh)
            viol_parts.append(f"命中 `deny`：{paths_str}" if zh else f"`deny`: {paths_str}")
        if outside:
            paths_str = _format_path_list(outside, zh=zh)
            viol_parts.append(f"超出 `allow`：{paths_str}" if zh else f"outside `allow`: {paths_str}")
        scope_detail = ("；" if zh else "; ").join(viol_parts)

    test_info = data.get("test") or {}
    last_run = test_info.get("last_run")
    test_ok = bool(test_info.get("ok"))
    if last_run is None:
        test_status = "⚠️ 未记录" if zh else "⚠️ Not recorded"
        test_detail = (
            "未找到 `atb check --test` 运行记录"
            if zh
            else "No `atb check --test` run recorded"
        )
    else:
        test_status = (
            ("✅ 通过" if test_ok else "❌ 失败")
            if zh
            else ("✅ Pass" if test_ok else "❌ Fail")
        )
        if test_info.get("stale"):
            test_status = "⚠️ 已过期" if zh else "⚠️ Stale"
        cmd = str(last_run.get("command") or "")
        exit_code = last_run.get("exit_code")
        duration = last_run.get("duration")
        cmd_str = _md_code(cmd) if cmd else ("（未记录命令）" if zh else "(command not recorded)")
        meta_parts = [f"exit `{exit_code}`"]
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            meta_parts.append(f"{float(duration):.1f}s")
        if zh:
            test_detail = f"{cmd_str}（{'，'.join(meta_parts)}）"
        else:
            test_detail = f"{cmd_str} ({', '.join(meta_parts)})"

    merge_info = data.get("merge") or {}
    merge_target = str(merge_info.get("target") or target)
    target_conflicts = list(
        merge_info["conflicts"]
        if "conflicts" in merge_info
        else (data.get("target_conflicts") or [])
    )
    merge_error = merge_info.get("error")
    if merge_error:
        merge_status = "❌ 检查失败" if zh else "❌ Error"
        merge_detail = (
            f"无法检测合并到 {_md_code(merge_target)}：{_md_cell(str(merge_error))}"
            if zh
            else f"Cannot check merge into {_md_code(merge_target)}: {_md_cell(str(merge_error))}"
        )
    elif target_conflicts:
        merge_status = "❌ 存在冲突" if zh else "❌ Conflict"
        conflict_list = _format_path_list(target_conflicts, zh=zh)
        merge_detail = (
            f"与 {_md_code(merge_target)} 冲突：{conflict_list}"
            if zh
            else f"Conflicts against {_md_code(merge_target)}: {conflict_list}"
        )
    else:
        merge_status = "✅ 无冲突" if zh else "✅ Clean"
        merge_detail = (
            f"与 {_md_code(merge_target)} 合并预检无冲突"
            if zh
            else f"Clean merge-tree against {_md_code(merge_target)}"
        )

    if not uncommitted:
        wt_status = "✅ 干净" if zh else "✅ Clean"
        wt_detail = "无未提交改动" if zh else "No uncommitted changes"
    else:
        wt_status = "⚠️ 有未提交" if zh else "⚠️ Dirty"
        uncommitted_list = _format_path_list(uncommitted, zh=zh)
        wt_detail = (
            f"{len(uncommitted)} 个未提交文件：{uncommitted_list}"
            if zh
            else f"{len(uncommitted)} uncommitted file(s): {uncommitted_list}"
        )

    verif_lines = [
        "## 验证证据" if zh else "## Verification",
        "",
        "| 检查项 | 状态 | 详情 |" if zh else "| Check | Status | Details |",
        "| --- | --- | --- |",
        f"| {'范围检查' if zh else 'Scope'} | {scope_status} | {scope_detail} |",
        f"| {'测试结果' if zh else 'Tests'} | {test_status} | {test_detail} |",
        f"| {'合并预检' if zh else 'Merge Check'} | {merge_status} | {merge_detail} |",
        f"| {'工作区状态' if zh else 'Working Tree'} | {wt_status} | {wt_detail} |",
    ]
    sections.append("\n".join(verif_lines))

    # 5. Acceptance checklist (optional)
    acceptance = list(data.get("acceptance") or [])
    if acceptance:
        acc_lines = ["## 验收清单" if zh else "## Acceptance Checklist", ""]
        for item in acceptance:
            mark = "x" if item.get("checked") else " "
            acc_lines.append(f"- [{mark}] {item.get('text', '')}")
        sections.append("\n".join(acc_lines))

    # 6. Progress notes (optional, collapsible)
    task_notes = list(data.get("notes") or [])
    if task_notes:
        notes_title = (
            f"进度备注 ({len(task_notes)})"
            if zh
            else f"Progress Notes ({len(task_notes)})"
        )
        note_lines = [f"<details><summary>{notes_title}</summary>", ""]
        for note in task_notes:
            ts = str(note.get("timestamp") or "").strip()
            author = str(note.get("by") or "").strip()
            raw_text = str(note.get("text") or "").replace("\r\n", "\n")
            text_lines = raw_text.split("\n") if raw_text else [""]
            prefix_parts: list[str] = []
            if ts:
                prefix_parts.append(f"`{ts}`")
            if author:
                prefix_parts.append(f"**{author}**")
            if prefix_parts:
                sep = "：" if zh else ": "
                note_lines.append(f"- {' '.join(prefix_parts)}{sep}{text_lines[0]}")
            else:
                note_lines.append(f"- {text_lines[0]}")
            for extra in text_lines[1:]:
                note_lines.append(f"  {extra}" if extra.strip() else "")
        note_lines.extend(["", "</details>"])
        sections.append("\n".join(note_lines))

    # 6.5. Linked GitHub issue auto-close keyword
    closes = str(data.get("closes") or "").strip()
    if closes:
        sections.append(f"Closes {closes}")

    # 7. Footer comment
    sections.append(f"<!-- Generated by agent-taskboard (atb pr {task_id}) -->")

    return "\n\n".join(sections) + "\n"
