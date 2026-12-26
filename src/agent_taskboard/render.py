"""Pure output rendering: review Markdown (zh/en) and the HTML board.

Everything here is a pure function of already-computed data; no git or file
access happens in this module.  The board is a single self-contained HTML file
with inline CSS, no external resources, and every task field is HTML-escaped.
"""

from __future__ import annotations

import html
import re
from datetime import datetime

# --------------------------------------------------------------------------- #
# Review sheet (Markdown)
# --------------------------------------------------------------------------- #

_TEST_ZH = {"ok": "✓ 通过", "fail": "✗ 失败", "stale": "⚠ 测试记录已过期"}
_TEST_EN = {"ok": "✓ passed", "fail": "✗ failed", "stale": "⚠ stale"}


def test_evidence_fields(evidence: dict | None) -> dict:
    """Expose the decision without copying test command output into reports."""
    return {key: value for key, value in (evidence or {}).items() if key != "record"}


def _test_message(evidence: dict, zh: bool) -> str:
    if evidence.get("stale"):
        reason = evidence["reason"]
        if zh:
            tested, current = evidence.get("tested_head"), evidence.get("current_head")
            if tested and current and tested != current:
                reason = f"测试记录已过期，测试时为 {tested[:7]}，当前 HEAD 为 {current[:7]}"
            elif (evidence.get("record") or {}).get("dirty"):
                reason = "测试时有未提交改动，请先提交或清理改动"
            elif current:
                reason = f"测试记录已过期或时间无效，无法确认覆盖当前 HEAD {current[:7]}"
            else:
                reason = "无法确认测试记录覆盖当前 HEAD"
        else:
            reason = f"stale test evidence: {reason}"
    elif evidence.get("home_writes"):
        reason = "测试写入了隔离的 HOME" if zh else evidence["reason"]
    else:
        reason = "最近一次测试未通过或无记录" if zh else "last test run did not pass or has no record"
    return f"{reason}。请运行 {evidence['next_step']}" if zh else f"{reason}. Run {evidence['next_step']}"


def _conflict_lines(info: dict, zh: bool) -> list[str]:
    lines: list[str] = []
    if info["conflicts"]:
        for entry in info["conflicts"]:
            other = entry["b"] if entry["a"] == info["id"] else entry["a"]
            label = "真实冲突" if zh else "real conflict"
            lines.append(f"- {label} <-> {other}: {', '.join(entry['files'])}")
    for entry in info.get("pending", []):
        other = entry["b"] if entry["a"] == info["id"] else entry["a"]
        label = "未提交重叠，提交后复查" if zh else "uncommitted overlap, recheck after commit"
        lines.append(f"- {label} <-> {other}: {', '.join(entry['files'])}")
    if info["mergeable"]:
        for entry in info["mergeable"]:
            other = entry["b"] if entry["a"] == info["id"] else entry["a"]
            label = "同文件但可自动合并" if zh else "same files, auto-mergeable"
            lines.append(f"- {label} <-> {other}: {', '.join(entry['files'])}")
    if info["drift"]:
        for entry in info["drift"]:
            label = "基线漂移" if zh else "baseline drift"
            lines.append(f"- {label}: {', '.join(entry['files'])}")
    if not lines:
        lines.append("- 无" if zh else "- none")
    return lines


def _format_last_test_detail(detail: dict | None, *, zh: bool) -> str:
    if not detail:
        return "— 无记录" if zh else "— no record"
    time_local = detail.get("time_local", "—")
    exit_code = detail.get("exit_code")
    duration = detail.get("duration")
    if zh:
        dur = f"（{float(duration):.1f}s）" if isinstance(duration, (int, float)) else ""
        return f"{time_local}，exit {exit_code}{dur}"
    dur = f" ({float(duration):.1f}s)" if isinstance(duration, (int, float)) else ""
    return f"{time_local}, exit {exit_code}{dur}"


def _activity_history_lines(info: dict, *, zh: bool) -> list[str]:
    dirty = info.get("dirty")
    dirty_text = str(dirty) if dirty is not None else "—"
    idle_text = info.get("idle") or "—"
    rework_count = info.get("rework_count", 0)
    last_test_text = _format_last_test_detail(info.get("last_test_detail"), zh=zh)
    status_history = info.get("status_history") or []
    doctor_fails = info.get("doctor_fails") or []

    lines: list[str] = []
    if zh:
        lines.append("## 活动与历史")
        lines.append("")
        lines.append(f"- DIRTY（未提交数）: {dirty_text}")
        lines.append(f"- IDLE（无活动时长）: {idle_text}")
        lines.append(f"- 返工次数: {rework_count}")
        lines.append(f"- 最近测试详情: {last_test_text}")
        if status_history:
            lines.append("- 状态变化时间线:")
            for evt in status_history:
                lines.append(
                    f"  - {evt['time_local']}  {evt['commit']}  {evt['from']} → {evt['to']}"
                )
        else:
            lines.append("- 状态变化时间线: （无）")
        if doctor_fails:
            lines.append("- doctor 异常:")
            for msg in doctor_fails:
                lines.append(f"  - {msg}")
        else:
            lines.append("- doctor 异常: 无")
    else:
        lines.append("## Activity and history")
        lines.append("")
        lines.append(f"- DIRTY (uncommitted count): {dirty_text}")
        lines.append(f"- IDLE: {idle_text}")
        lines.append(f"- Rework count: {rework_count}")
        lines.append(f"- Last test detail: {last_test_text}")
        if status_history:
            lines.append("- Status history:")
            for evt in status_history:
                lines.append(
                    f"  - {evt['time_local']}  {evt['commit']}  {evt['from']} -> {evt['to']}"
                )
        else:
            lines.append("- Status history: (none)")
        if doctor_fails:
            lines.append("- Doctor issues:")
            for msg in doctor_fails:
                lines.append(f"  - {msg}")
        else:
            lines.append("- Doctor issues: none")
    return lines


def _notes_lines(info: dict, zh: bool) -> list[str]:
    notes = list(info.get("notes") or [])
    if not notes:
        return ["（无备注）" if zh else "(no notes)"]
    out: list[str] = []
    for note in notes:
        stamp = str(note.get("timestamp") or "")
        raw = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        try:
            when = datetime.fromisoformat(raw).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            when = stamp
        by = note.get("by") or "—"
        note_lines = str(note.get("text") or "").splitlines() or [""]
        out.append(f"- {when}  {by}: {note_lines[0]}")
        out.extend(f"  {line}" for line in note_lines[1:])
    return out


def _usage_lines(info: dict, zh: bool) -> list[str]:
    """Render the per-task token usage block (tokens only, never money)."""
    usage = info.get("usage") or {}
    sessions = int(usage.get("sessions") or 0)
    if sessions == 0:
        return [
            "（没有找到与该任务对应的会话）" if zh
            else "(no sessions mapped to this task)"
        ]
    lines = [
        (
            f"- 会话：{sessions} 个（有用量数据 {usage.get('with_usage', 0)} 个，"
            f"没有 {usage.get('missing', 0)} 个）"
            if zh else
            f"- sessions: {sessions} ({usage.get('with_usage', 0)} with usage, "
            f"{usage.get('missing', 0)} without)"
        )
    ]
    parts = [
        f"{key}: {int(usage[key]):,}"
        for key in ("input", "output", "cache_read", "cache_write")
        if key in usage
    ]
    if parts:
        lines.append("- " + " · ".join(parts))
    if "total" in usage:
        lines.append(f"- total: {int(usage['total']):,}")
    elif not parts:
        lines.append("- （没有可用的 token 数据）" if zh else "- (no token data available)")
    return lines


def _render_review_zh(info: dict) -> str:
    lines: list[str] = []
    lines.append(f"# 审查：{info['id']} {info['title']}")
    lines.append("")
    uncommitted_count = len(info["uncommitted"])
    if uncommitted_count > 0:
        lines.append(
            f"> **注意：worktree 里还有 {uncommitted_count} 个未提交文件，审查的是已提交部分。**"
        )
        lines.append("")
    lines.append(f"- ID: {info['id']}")
    lines.append(f"- Agent: {info['agent']}")
    lines.append(f"- 状态: {info['status']}")
    lines.append(f"- 分支: {info['branch']}")
    lines.append(f"- 基线: {info['base']}")
    lines.append("")
    lines.append("## 检查结果")
    lines.append("")
    lines.append(f"- 越界 (denied): {len(info['denied'])}")
    lines.append(f"- 越界 (outside): {len(info['outside'])}")
    lines.append(f"- 未提交改动: {uncommitted_count}")
    lines.append("")
    lines.append("## 最近一次测试")
    lines.append("")
    lines.append(f"- {_TEST_ZH.get(info['test'], '— 无记录')}")
    if (evidence := info.get("test_evidence")) and not evidence["passed"]:
        lines.append(f"- {_test_message(evidence, True)}")
    lines.append("")
    lines.append("## Token 用量")
    lines.append("")
    lines.extend(_usage_lines(info, zh=True))
    lines.append("")
    lines.extend(_activity_history_lines(info, zh=True))
    lines.append("")
    lines.append("## diffstat")
    lines.append("")
    lines.append("```text")
    lines.append(info["diffstat"] or "(no changes)")
    lines.append("```")
    lines.append("")
    lines.append("## 冲突情况")
    lines.append("")
    lines.extend(_conflict_lines(info, zh=True))
    warning_message = _task_conflict_message(
        info["id"], list(info.get("conflicts") or []), True
    )
    if warning_message:
        lines.append("")
        lines.append("## 提示")
        lines.append("")
        lines.append(f"- {warning_message}")
    lines.append("")
    lines.append("## 验收清单")
    lines.append("")
    lines.append(info["acceptance"] or "（无验收小节）")
    lines.append("")
    lines.append("## 最近备注")
    lines.append("")
    lines.extend(_notes_lines(info, zh=True))
    lines.append("")
    lines.append("## 审查意见")
    lines.append("")
    lines.append("（待填写）")
    return "\n".join(lines)


def _render_review_en(info: dict) -> str:
    lines: list[str] = []
    lines.append(f"# Review: {info['id']} {info['title']}")
    lines.append("")
    uncommitted_count = len(info["uncommitted"])
    if uncommitted_count > 0:
        lines.append(
            f"> **Warning: {uncommitted_count} uncommitted file(s) remain in the worktree; this review covers committed changes only.**"
        )
        lines.append("")
    lines.append(f"- ID: {info['id']}")
    lines.append(f"- Agent: {info['agent']}")
    lines.append(f"- Status: {info['status']}")
    lines.append(f"- Branch: {info['branch']}")
    lines.append(f"- Base: {info['base']}")
    lines.append("")
    lines.append("## Check results")
    lines.append("")
    lines.append(f"- Violations (denied): {len(info['denied'])}")
    lines.append(f"- Violations (outside): {len(info['outside'])}")
    lines.append(f"- Uncommitted changes: {uncommitted_count}")
    lines.append("")
    lines.append("## Last test run")
    lines.append("")
    lines.append(f"- {_TEST_EN.get(info['test'], '— no record')}")
    if (evidence := info.get("test_evidence")) and not evidence["passed"]:
        lines.append(f"- {_test_message(evidence, False)}")
    lines.append("")
    lines.append("## Token usage")
    lines.append("")
    lines.extend(_usage_lines(info, zh=False))
    lines.append("")
    lines.extend(_activity_history_lines(info, zh=False))
    lines.append("")
    lines.append("## diffstat")
    lines.append("")
    lines.append("```text")
    lines.append(info["diffstat"] or "(no changes)")
    lines.append("```")
    lines.append("")
    lines.append("## Conflicts")
    lines.append("")
    lines.extend(_conflict_lines(info, zh=False))
    warning_message = _task_conflict_message(
        info["id"], list(info.get("conflicts") or []), False
    )
    if warning_message:
        lines.append("")
        lines.append("## Warnings")
        lines.append("")
        lines.append(f"- {warning_message}")
    lines.append("")
    lines.append("## Acceptance checklist")
    lines.append("")
    lines.append(info["acceptance"] or "(no acceptance section)")
    lines.append("")
    lines.append("## Recent notes")
    lines.append("")
    lines.extend(_notes_lines(info, zh=False))
    lines.append("")
    lines.append("## Review notes")
    lines.append("")
    lines.append("(to be filled in)")
    return "\n".join(lines)


def render_review(info: dict, lang: str = "zh") -> str:
    """Render the review Markdown for ``info`` in ``lang`` (``zh``/``en``)."""
    if lang == "en":
        return _render_review_en(info)
    return _render_review_zh(info)


_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s*(.*)$")


def parse_acceptance_items(acceptance_text: str) -> list[dict[str, object]]:
    """Parse Markdown checklist items into ``{"text": str, "checked": bool}``."""
    items: list[dict[str, object]] = []
    for line in acceptance_text.splitlines():
        match = _CHECKBOX_RE.match(line)
        if not match:
            continue
        items.append({
            "text": match.group(2).strip(),
            "checked": match.group(1).lower() == "x",
        })
    return items


def _task_conflict_message(
    task_id: str, conflicts: list[dict] | tuple[dict, ...], zh: bool
) -> str | None:
    """Describe overlaps with other active tasks (a warning, not a blocker)."""
    if not conflicts:
        return None
    other_parts = []
    for entry in conflicts:
        other = entry["b"] if entry["a"] == task_id else entry["a"]
        other_parts.append(f"{other}: {', '.join(entry['files'])}")
    desc = "; ".join(other_parts)
    if zh:
        return (
            f"与其他活跃任务改动重叠（{desc}）；不阻止合并，"
            f"合并另一个任务时请留意冲突"
        )
    return (
        f"overlaps other active task(s) ({desc}); this does not block the "
        f"merge, but watch for conflicts when the other task lands"
    )


def evaluate_readiness(
    *,
    task_id: str,
    denied: list[str] | tuple[str, ...] = (),
    outside: list[str] | tuple[str, ...] = (),
    uncommitted: list[str] | tuple[str, ...] = (),
    test_result: str | None = None,
    test_evidence: dict | None = None,
    target: str = "main",
    target_conflicts: list[str] | tuple[str, ...] = (),
    target_merge_error: str | None = None,
    conflicts: list[dict] | tuple[dict, ...] = (),
    pending: list[dict] | tuple[dict, ...] = (),
    doctor_fails: list[str] | tuple[str, ...] = (),
    missing_reason: str | None = None,
    lang: str = "zh",
) -> tuple[bool, list[dict[str, str]], list[dict[str, str]]]:
    """Compute ``(ready, blockers, warnings)`` from review/board inputs.

    Only conflicts with the TARGET branch block a merge. Conflicts with
    other active tasks are reported as warnings: two tasks editing the same
    file should not deadlock each other when neither conflicts with main.
    """
    zh = lang != "en"
    blockers: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if missing_reason:
        blockers.append({
            "code": "missing_branch",
            "message": (
                f"分支或 worktree 缺失：{missing_reason}"
                if zh
                else f"branch or worktree missing: {missing_reason}"
            ),
        })
    if denied or outside:
        viol_paths = ", ".join(list(denied) + list(outside))
        blockers.append({
            "code": "scope_violation",
            "message": (
                f"存在范围越界文件：{viol_paths}"
                if zh
                else f"scope violations: {viol_paths}"
            ),
        })
    if uncommitted:
        paths = ", ".join(uncommitted)
        blockers.append({
            "code": "uncommitted",
            "message": (
                f"存在未提交改动：{paths}"
                if zh
                else f"uncommitted changes: {paths}"
            ),
        })
    test_passed = test_evidence["passed"] if test_evidence is not None else test_result == "ok"
    # No test can certify a missing branch. Restore it before suggesting a rerun.
    if not test_passed and not missing_reason:
        evidence = test_evidence or {"next_step": f"atb check {task_id} --test"}
        blockers.append({
            "code": "test_not_passed",
            "message": _test_message(evidence, zh),
            "next_step": evidence["next_step"],
        })
    if target_merge_error:
        blockers.append({
            "code": "merge_conflict",
            "message": (
                f"无法检测与目标分支 {target} 的合并状态：{target_merge_error}"
                if zh
                else f"cannot verify merge into target {target}: {target_merge_error}"
            ),
        })
    elif target_conflicts:
        files = ", ".join(target_conflicts)
        blockers.append({
            "code": "merge_conflict",
            "message": (
                f"与目标分支 {target} 冲突，当前不可直接合并：{files}"
                if zh
                else f"conflicts with target {target}: {files}"
            ),
        })
    warning_message = _task_conflict_message(task_id, conflicts, zh)
    if warning_message is not None:
        warnings.append({"code": "task_conflict", "message": warning_message})
    if pending:
        others = ", ".join(sorted({p["a"] if p["b"] == task_id else p["b"] for p in pending}))
        warnings.append({
            "code": "pending_overlap",
            "message": (
                f"与 {others} 修改的文件重叠，含未提交改动。请协调后再检查。"
                if zh else f"Uncommitted overlap with {others}. Coordinate and recheck after commit."
            ),
        })
    if doctor_fails:
        desc = "；".join(doctor_fails) if zh else "; ".join(doctor_fails)
        blockers.append({
            "code": "doctor_fail",
            "message": (
                f"doctor 检查存在 FAIL：{desc}"
                if zh
                else f"doctor reported FAIL(s): {desc}"
            ),
        })
    return len(blockers) == 0, blockers, warnings


def readiness_from_info(
    info: dict, *, lang: str = "zh"
) -> tuple[bool, list[dict[str, str]], list[dict[str, str]]]:
    """Evaluate ``(ready, blockers, warnings)`` from a review ``info`` dict.

    This is the single entry point used by ``review --json``, the board
    READY column and ``done --merge`` so they can never disagree.
    """
    return evaluate_readiness(
        task_id=info["id"],
        denied=list(info["denied"]),
        outside=list(info["outside"]),
        uncommitted=list(info["uncommitted"]),
        test_result=info["test"],
        test_evidence=info.get("test_evidence"),
        target=info.get("target") or "main",
        target_conflicts=list(info.get("target_conflicts") or []),
        target_merge_error=info.get("target_merge_error"),
        conflicts=list(info["conflicts"]),
        pending=list(info.get("pending") or []),
        doctor_fails=list(info.get("doctor_fails") or []),
        missing_reason=info.get("missing_reason"),
        lang=lang,
    )


def build_review_json(info: dict, *, lang: str = "zh") -> dict:
    """Build a structured JSON dict corresponding to the review sheet."""
    denied = list(info["denied"])
    outside = list(info["outside"])
    uncommitted = list(info["uncommitted"])
    doctor_fails = list(info.get("doctor_fails") or [])
    conflicts = list(info["conflicts"])
    target_conflicts = list(info.get("target_conflicts") or [])
    target_merge_error = info.get("target_merge_error")
    target = info.get("target") or "main"

    ready, blockers, warnings = readiness_from_info(
        info,
        lang=lang,
    )

    last_detail = info.get("last_test_detail")
    last_run = None
    if last_detail is not None:
        last_run = {
            "timestamp": last_detail.get("timestamp"),
            "time_local": last_detail.get("time_local"),
            "exit_code": last_detail.get("exit_code"),
            "duration": last_detail.get("duration"),
        }

    return {
        "id": info["id"],
        "title": info["title"],
        "agent": info["agent"],
        "status": info["status"],
        "branch": info["branch"],
        "base": info["base"],
        "scope": {
            "denied": denied,
            "outside": outside,
            "uncommitted": uncommitted,
        },
        "test": {
            **test_evidence_fields(info.get("test_evidence")),
            "result": info["test"],
            "last_run": last_run,
        },
        "activity": {
            "dirty": info.get("dirty"),
            "idle_seconds": info.get("idle_seconds"),
            "rework_count": info.get("rework_count", 0),
            "status_history": list(info.get("status_history") or []),
        },
        "doctor_fails": doctor_fails,
        "diffstat": info.get("structured_diffstat") or {"files": [], "totals": {"files": 0, "insertions": 0, "deletions": 0}},
        "conflicts": conflicts,
        "mergeable": list(info["mergeable"]),
        "pending": list(info.get("pending") or []),
        "drift": list(info["drift"]),
        "acceptance": parse_acceptance_items(info.get("acceptance") or ""),
        "notes": list(info.get("notes") or []),
        "usage": dict(info.get("usage") or {}),
        "ready": ready,
        "blockers": blockers,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- #
# HTML board
# --------------------------------------------------------------------------- #

#: Inline, dark-first Apple-style stylesheet.  No external fonts, images or URLs anywhere.
_BOARD_CSS = """
:root {
  color-scheme: dark light;
  --bg: #000000;
  --panel: #1C1C1E;
  --panel-2: #2C2C2E;
  --border: rgba(84, 84, 88, 0.60);
  --fg: #F5F5F7;
  --muted: #98989D;
  --faint: #6E6E73;
  --accent: #0A84FF;
  --ok: #30D158;
  --warn: #FF9F0A;
  --bad: #FF453A;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #F5F5F7;
    --panel: #FFFFFF;
    --panel-2: #F5F5F7;
    --border: rgba(60, 60, 67, 0.29);
    --fg: #1D1D1F;
    --muted: #6E6E73;
    --faint: #86868B;
    --accent: #0071E3;
    --ok: #248A3D;
    --warn: #B25000;
    --bad: #D70015;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 2rem;
  background: var(--bg);
  color: var(--fg);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}
h1 {
  font-size: 1.5rem;
  font-weight: 600;
  letter-spacing: -0.02em;
  margin: 0 0 0.75rem;
}
h2 {
  font-size: 1.05rem;
  font-weight: 600;
  letter-spacing: -0.01em;
  margin: 2rem 0 0.5rem;
}
table {
  width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  background: var(--panel);
  border-radius: 12px;
  overflow: hidden;
}
th, td {
  padding: 0.65rem 0.85rem;
  text-align: left;
  border-bottom: 1px solid var(--border);
  font-size: 0.875rem;
  vertical-align: middle;
}
th {
  background: var(--panel-2);
  color: var(--muted);
  font-weight: 600;
  font-size: 0.8rem;
  white-space: nowrap;
}
tbody tr:last-child td { border-bottom: none; }
tbody tr:hover { background: color-mix(in srgb, var(--panel-2) 45%, transparent); }
td:nth-child(1),
td:nth-child(6),
td:nth-child(7),
td:nth-child(8),
td:nth-child(9),
td:nth-child(10),
.board-meta,
.summary {
  font-variant-numeric: tabular-nums;
}
td:nth-child(1),
td:nth-child(2),
td:nth-child(6),
td:nth-child(7),
td:nth-child(8),
td:nth-child(9),
td:nth-child(10),
td:nth-child(11) {
  white-space: nowrap;
}
.badge {
  display: inline-block;
  padding: 0.125rem 0.5rem;
  border-radius: 6px;
  border: none;
  font-size: 0.8rem;
  font-weight: 500;
  line-height: 1.4;
  white-space: nowrap;
}
.badge.todo {
  color: var(--muted);
  background: color-mix(in srgb, var(--muted) 15%, transparent);
}
.badge.doing {
  color: var(--accent);
  background: color-mix(in srgb, var(--accent) 15%, transparent);
}
.badge.review,
.badge.rework {
  color: var(--warn);
  background: color-mix(in srgb, var(--warn) 15%, transparent);
}
.badge.done {
  color: var(--ok);
  background: color-mix(in srgb, var(--ok) 15%, transparent);
}
.badge.dropped {
  color: var(--muted);
  background: color-mix(in srgb, var(--muted) 12%, transparent);
  text-decoration: line-through;
  text-decoration-color: var(--faint);
}
.missing { color: var(--bad); }
.violations-bad { color: var(--bad); font-weight: 600; }
.ready-ok { color: var(--ok); font-weight: 600; }
.ready-bad { color: var(--bad); font-weight: 600; }
.muted { color: var(--muted); }
.summary { margin-top: 1rem; color: var(--muted); font-size: 0.875rem; }
.board-meta { margin: 0 0 1.25rem; color: var(--muted); font-size: 0.875rem; }
.board-upstream { margin: 0 0 0.5rem; color: var(--accent); font-size: 0.9rem; font-weight: 500; }
.board-meta .stall-count-alert { color: var(--bad); font-weight: 600; }
tr.stall-row td:first-child { position: relative; }
tr.stall-row td:first-child::before {
  content: "";
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 3px;
  background: var(--bad);
}
.stall-tag {
  display: inline-block;
  margin-left: 0.4rem;
  padding: 0.1rem 0.45rem;
  border-radius: 6px;
  border: none;
  background: color-mix(in srgb, var(--bad) 15%, transparent);
  color: var(--bad);
  font-size: 0.75rem;
  font-weight: 600;
  line-height: 1.4;
  white-space: nowrap;
}
ul { padding-left: 1.25rem; margin: 0.35rem 0 0; }
li { margin: 0.2rem 0; font-size: 0.9rem; }
li::marker { color: var(--faint); }
.conflict-bad { color: var(--bad); }
@media (prefers-color-scheme: light) {
  table { border: 1px solid var(--border); }
  .board-upstream { color: color-mix(in srgb, var(--accent) 92%, #000000); }
  .ready-ok { color: color-mix(in srgb, var(--ok) 95%, #000000); }
}
"""


_STALL_STATUSES = ("doing", "rework")

_BOARD_I18N: dict[str, dict[str, Any]] = {
    "zh": {
        "html_lang": "zh-CN",
        "title": "atb 任务看板",
        "heading": "atb 任务看板",
        "headers": (
            "ID", "状态", "Agent", "标题", "分支",
            "领先/落后", "文件", "未提交", "越界", "空闲", "测试", "可合并",
        ),
        "statuses": {
            "todo": "待办",
            "doing": "进行中",
            "review": "待审查",
            "rework": "返工",
            "done": "已完成",
            "dropped": "已废弃",
        },
        "missing": "缺失",
        "stall_tag": "可能卡住",
        "meta_prefix": "生成于",
        "threshold_fmt": "（阈值 {minutes} 分钟）",
        "stall_summary": "可能卡住：",
        "conflicts_real": "真实冲突",
        "conflicts_pending": "未提交重叠，提交后复查",
        "conflicts_mergeable": "同文件（可自动合并）",
        "conflicts_drift": "基线漂移",
        "conflicts_errors": "无法判断",
        "none": "无",
    },
    "en": {
        "html_lang": "en",
        "title": "atb board",
        "heading": "atb board",
        "headers": (
            "ID", "Status", "Agent", "Title", "Branch",
            "Ahead/Behind", "Files", "Dirty", "Violations", "Idle", "Test", "Ready",
        ),
        "statuses": {
            "todo": "todo",
            "doing": "doing",
            "review": "review",
            "rework": "rework",
            "done": "done",
            "dropped": "dropped",
        },
        "missing": "missing",
        "stall_tag": "possibly stalled",
        "meta_prefix": "Generated at",
        "threshold_fmt": " (stall threshold {minutes}m)",
        "stall_summary": "Possibly stalled: ",
        "conflicts_real": "Real conflicts",
        "conflicts_pending": "Uncommitted overlap, recheck after commit",
        "conflicts_mergeable": "Same files (auto-mergeable)",
        "conflicts_drift": "Baseline drift",
        "conflicts_errors": "Unable to determine",
        "none": "none",
    },
}


def _is_stalled(row: dict, stall_minutes: int) -> bool:
    idle_seconds = row.get("idle_seconds")
    return (
        row.get("status") in _STALL_STATUSES
        and isinstance(idle_seconds, int)
        and idle_seconds >= stall_minutes * 60
    )


def _esc(value: object) -> str:
    return html.escape(str(value))


def _status_badge(status: str, label: str | None = None) -> str:
    cls = _esc(status)
    text = _esc(label if label is not None else status)
    return f'<span class="badge {cls}">{text}</span>'


def _cell(value: object, cls: str | None = None) -> str:
    attr = f' class="{cls}"' if cls else ""
    return f"<td{attr}>{_esc(value)}</td>"


def _task_row_html(
    row: dict, *, stall_minutes: int = 120, texts: dict[str, Any] | None = None
) -> str:
    i18n = texts or _BOARD_I18N["zh"]
    if row["missing"]:
        branch_cell = _cell(i18n["missing"], "missing")
    else:
        branch_cell = _cell(row["branch"] or "—")
    if row["ahead"] is None:
        ahead_behind = "—"
    else:
        ahead_behind = f"+{row['ahead']}/-{row['behind']}"
    files = row["changed_files"] if row["changed_files"] is not None else "—"
    dirty = row["dirty"] if row.get("dirty") is not None else "—"
    violations = row["violations"] if row["violations"] is not None else "—"
    viol_cls = "violations-bad" if isinstance(row["violations"], int) and row["violations"] > 0 else None
    idle_text = row.get("idle_text") or "—"
    stalled = _is_stalled(row, stall_minutes)
    if stalled:
        stall_tag = _esc(i18n["stall_tag"])
        idle_cell = f'<td>{_esc(idle_text)}<span class="stall-tag">{stall_tag}</span></td>'
    else:
        idle_cell = _cell(idle_text)
    test_mark = {"ok": "✓", "fail": "✗", "stale": "⚠"}.get(row["test"], "—")
    ready = row.get("ready")
    if ready is None:
        ready_cell = _cell("—")
    elif ready is True:
        ready_cell = '<td class="ready-ok">✓</td>'
    else:
        blockers = row.get("blockers") or []
        first_code = blockers[0]["code"] if blockers else "blocked"
        tooltip = "\n".join(f"{b['code']}: {b['message']}" for b in blockers)
        title_attr = f' title="{_esc(tooltip)}"' if tooltip else ""
        ready_cell = f'<td class="ready-bad"{title_attr}>✗ {_esc(first_code)}</td>'
    row_attr = ' class="stall-row"' if stalled else ""
    status_label = i18n["statuses"].get(row["status"], row["status"])
    return (
        f"<tr{row_attr}>"
        + _cell(row["id"])
        + f"<td>{_status_badge(row['status'], status_label)}</td>"
        + _cell(row["agent"])
        + _cell(row["title"])
        + branch_cell
        + _cell(ahead_behind)
        + _cell(files)
        + _cell(dirty)
        + _cell(violations, viol_cls)
        + idle_cell
        + _cell(test_mark)
        + ready_cell
        + "</tr>"
    )


def _conflict_list_html(
    entries: list[dict], kind: str, *, empty_text: str = "none"
) -> str:
    if not entries:
        return f'<p class="muted">{_esc(empty_text)}</p>'
    items = []
    for entry in entries:
        if kind == "pair":
            body = f"{entry['a']} <-> {entry['b']}: {', '.join(entry['files'])}"
        elif kind == "task":
            body = f"{entry['task']}: {', '.join(entry['files'])}"
        else:  # errors
            body = f"{' <-> '.join(entry['tasks'])}: {entry['message']}"
        items.append(f"<li>{html.escape(body)}</li>")
    return "<ul>" + "".join(items) + "</ul>"


def render_board_html(
    tasks: list[dict],
    summary: dict,
    conflicts: dict,
    *,
    stall_minutes: int = 120,
    generated_at: str | None = None,
    lang: str = "zh",
    upstream_text: str | None = None,
) -> str:
    """Render a self-contained static HTML board."""
    i18n = _BOARD_I18N.get(lang, _BOARD_I18N["zh"])
    headers = i18n["headers"]
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    rows = "".join(
        _task_row_html(row, stall_minutes=stall_minutes, texts=i18n)
        for row in tasks
    )
    stall_count = sum(1 for row in tasks if _is_stalled(row, stall_minutes))
    summary_text = " · ".join(
        f"{_esc(i18n['statuses'].get(k, k))}: {summary[k]}" for k in summary
    )
    if generated_at is None:
        generated_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    upstream_html = (
        f'<p class="board-upstream">{_esc(upstream_text)}</p>\n'
        if upstream_text
        else ""
    )
    stall_summary_cls = "stall-count-alert" if stall_count > 0 else ""
    stall_summary_text = f"{_esc(i18n['stall_summary'])}{stall_count}"
    stall_summary_html = (
        f'<span class="{stall_summary_cls}">{stall_summary_text}</span>'
        if stall_summary_cls
        else stall_summary_text
    )
    threshold_text = i18n["threshold_fmt"].format(minutes=stall_minutes)
    top_summary_html = (
        f'<p class="board-meta">{_esc(i18n["meta_prefix"])} {_esc(generated_at)}'
        f"{_esc(threshold_text)} · {stall_summary_html} · {summary_text}</p>"
    )

    empty_text = i18n["none"]
    sections = [
        (
            i18n["conflicts_real"],
            _conflict_list_html(conflicts["conflicts"], "pair", empty_text=empty_text),
        ),
        (
            i18n["conflicts_mergeable"],
            _conflict_list_html(conflicts["mergeable"], "pair", empty_text=empty_text),
        ),
        (
            i18n["conflicts_drift"],
            _conflict_list_html(conflicts["drift"], "task", empty_text=empty_text),
        ),
    ]
    if conflicts.get("pending"):
        sections.insert(1, (
            i18n["conflicts_pending"],
            _conflict_list_html(conflicts["pending"], "pair", empty_text=empty_text),
        ))
    if conflicts.get("errors"):
        sections.append((
            i18n["conflicts_errors"],
            _conflict_list_html(conflicts["errors"], "error", empty_text=empty_text),
        ))
    conflicts_html = "".join(f"<h2>{_esc(title)}</h2>{body}" for title, body in sections)

    return (
        "<!DOCTYPE html>\n"
        f'<html lang="{_esc(i18n["html_lang"])}">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{_esc(i18n['title'])}</title>\n"
        f"<style>{_BOARD_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        f"<h1>{_esc(i18n['heading'])}</h1>\n"
        f"{upstream_html}"
        f"{top_summary_html}\n"
        f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>\n"
        f'<p class="summary">{summary_text}</p>\n'
        f"{conflicts_html}\n"
        "</body>\n"
        "</html>\n"
    )


# --------------------------------------------------------------------------- #
# Dispatch checklist (Markdown)
# --------------------------------------------------------------------------- #

def _md_cell(value: object) -> str:
    """Make a value safe inside a single Markdown table cell."""
    return str(value).replace("\n", " ").replace("|", "\\|")


def render_dispatch(project: str, groups: list[dict], lang: str = "zh") -> str:
    """Render the per-project dispatch checklist as Markdown.

    ``groups`` is a list of ``{"name": str, "tasks": [task, ...]}`` where each
    task has ``id``, ``title``, ``agent``, ``status`` and ``message``.
    """
    if lang == "en":
        lines = [f"## Project: {project}", ""]
        headers = ("ID", "Title", "Agent", "Status", "Message")
        empty = "(no active tasks)"
    else:
        lines = [f"## 项目：{project}", ""]
        headers = ("ID", "标题", "Agent", "状态", "发这句话")
        empty = "（没有活跃任务）"

    if not groups:
        lines.append(empty)
        return "\n".join(lines)

    for group in groups:
        lines.append(f"### {group['name']}")
        lines.append("")
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("|" + "|".join(["---"] * len(headers)) + "|")
        for task in group["tasks"]:
            cells = (
                task["id"],
                task["title"],
                task["agent"],
                task["status"],
                task["message"],
            )
            lines.append("| " + " | ".join(_md_cell(c) for c in cells) + " |")
        lines.append("")
    return "\n".join(lines).rstrip("\n")
