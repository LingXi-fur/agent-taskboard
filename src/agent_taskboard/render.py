"""Pure output rendering: review Markdown (zh/en) and the HTML board.

Everything here is a pure function of already-computed data; no git or file
access happens in this module.  The board is a single self-contained HTML file
with inline CSS, no external resources, and every task field is HTML-escaped.
"""

from __future__ import annotations

import html
import re
import unicodedata
from datetime import datetime
from typing import Any

# --------------------------------------------------------------------------- #
# Review sheet (Markdown)
# --------------------------------------------------------------------------- #

_TEST_ZH = {"disabled": "— 未配置测试命令", "ok": "✓ 通过", "fail": "✗ 失败", "stale": "⚠ 测试记录已过期"}
_TEST_EN = {"disabled": "— no test command configured", "ok": "✓ passed", "fail": "✗ failed", "stale": "⚠ stale"}


def test_evidence_fields(evidence: dict | None) -> dict:
    """Expose the decision without copying test command output into reports."""
    fields = {key: value for key, value in (evidence or {}).items() if key != "record"}
    if fields.get("state") == "disabled":
        fields["passed"] = False  # The gate is satisfied, but no tests passed.
    return fields


def _test_message(evidence: dict, zh: bool) -> str:
    if evidence.get("stale"):
        reason = evidence["reason"]
        if zh:
            tested, current = evidence.get("tested_head"), evidence.get("current_head")
            if reason == "test command changed since the last run":
                reason = "测试命令已更改，原测试记录已过期"
            elif tested and current and tested != current:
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
        except (ValueError, OverflowError, OSError):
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


def parse_acceptance_items(acceptance_text: str) -> list[dict[str, object]]:
    from .sheet import acceptance_items

    return acceptance_items("## Acceptance\n" + acceptance_text)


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
    test_command: str | None = None,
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
    required = test_result != "disabled" if test_command is None else bool(test_command)
    if required and not test_passed and not missing_reason:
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
        test_command=info.get("test_command"),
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

# Reuse both palettes for system preferences and explicit overrides.
_DARK = """
  color-scheme: dark;
  --bg: #000000; --panel: #1C1C1E; --panel-2: #2C2C2E;
  --fg: #F5F5F7; --muted: #98989D; --faint: #6E6E73;
  --border: rgba(84, 84, 88, 0.60); --accent: #0A84FF;
  --ok: #30D158; --warn: #FF9F0A; --bad: #FF453A;
"""
_LIGHT = """
  color-scheme: light;
  --bg: #F5F5F7; --panel: #FFFFFF; --panel-2: #F5F5F7;
  --fg: #1D1D1F; --muted: #6E6E73; --faint: #86868B;
  --border: rgba(60, 60, 67, 0.29); --accent: #0071E3;
  --ok: #248A3D; --warn: #B25000; --bad: #D70015;
"""
_BOARD_CSS = f"""
:root {{{_DARK}}}
@media (prefers-color-scheme: light) {{
  :root {{{_LIGHT}}}
}}
:root[data-theme="dark"] {{{_DARK}}}
:root[data-theme="light"] {{{_LIGHT}}}
""" + """
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: clamp(12px, 3vw, 36px);
  background: var(--bg);
  color: var(--fg);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif;
  font-variant-numeric: tabular-nums;
  line-height: 1.5;
  overflow-wrap: anywhere;
}
h1 { margin: 0 0 8px; font-size: 1.5rem; letter-spacing: -0.02em; }
h2 { margin: 24px 0 6px; font-size: 1.05rem; }
.board-upstream { margin: 0 0 6px; color: var(--accent); }
.board-meta, .summary, .muted, [data-board-count] {
  color: var(--muted);
  font-size: .875rem;
}
.board-meta { margin: 0 0 18px; }
.kpis {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 8px;
  margin: 0 0 16px;
}
@media (max-width: 720px) { .kpis { grid-template-columns: repeat(3, 1fr); } }
@media (max-width: 360px) { .kpis { grid-template-columns: repeat(2, 1fr); } }
.kpis div, .table-wrap {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
}
.kpis div { padding: 10px 14px; }
dt { color: var(--muted); font-size: .8rem; }
dd { margin: 0; font-size: 1.5rem; font-weight: 600; }
.toolbar:not([hidden]) {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 12px;
}
button, input {
  font: inherit;
  color: inherit;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 5px 10px;
}
.toolbar { font-size: .85rem; }
input { flex: 1 1 15rem; min-width: 0; }
button:enabled { cursor: pointer; }
button:hover { border-color: var(--accent); }
.filter-btn[aria-pressed="true"] {
  background: var(--accent);
  border-color: var(--accent);
  color: #000000;
  font-weight: 600;
}
@media (prefers-color-scheme: light) {
  :root:not([data-theme]) .filter-btn[aria-pressed="true"] { color: #FFFFFF; }
}
:root[data-theme="light"] .filter-btn[aria-pressed="true"] { color: #FFFFFF; }
[data-board-count] { margin: 0 6px; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-spacing: 0; white-space: nowrap; font-size: .875rem; }
th, td { text-align: left; padding: 10px 12px; }
td:nth-child(4), td:nth-child(5) {
  white-space: normal;
  overflow-wrap: anywhere;
  max-width: 28rem;
}
td:nth-child(5) { max-width: 22rem; }
tbody tr + tr td { border-top: 1px solid var(--border); }
tbody tr:hover, th { background: var(--panel-2); }
th { color: var(--muted); font-size: .8rem; padding-block: 0; }
.sort-btn { background: none; border: 0; padding: 10px 0; opacity: 1; }
[aria-sort="none"] button:enabled::after { content: " ↕"; }
[aria-sort="ascending"] button::after { content: " ↑"; }
[aria-sort="descending"] button::after { content: " ↓"; }
th[aria-sort="ascending"] .sort-btn, th[aria-sort="descending"] .sort-btn {
  color: var(--fg);
  text-decoration: underline;
  text-decoration-color: var(--accent);
  text-underline-offset: 4px;
}
.badge, .stall-tag {
  display: inline-block;
  border-radius: 6px;
  padding: 2px 8px;
  font-size: .8rem;
  font-weight: 500;
  color: var(--muted);
  background: color-mix(in srgb, currentColor 14%, transparent);
}
.badge.doing { color: var(--accent); }
.badge.review, .badge.rework { color: var(--warn); }
.badge.done, .ready-ok { color: var(--ok); }
.badge.dropped { text-decoration: line-through; }
.stall-tag { margin-left: 6px; }
.stall-tag, .stall-count-alert, .missing, .violations-bad, .ready-bad, .conflict-bad {
  color: var(--bad);
  font-weight: 600;
}
tr.stall-row td:first-child { position: relative; }
tr.stall-row td:first-child::before {
  content: "";
  position: absolute;
  inset: 0 auto 0 0;
  width: 3px;
  background: var(--bad);
}
ul { padding-left: 20px; margin: 0; font-size: .9rem; }
li::marker { color: var(--faint); }
"""

# All task data and translations live in escaped markup, never in script source.
_BOARD_JS = r"""
(() => {
let $ = s => document.querySelector(s), all = s => document.querySelectorAll(s);
let body = $('tbody'), rows = [...body.rows], total = rows.length;
let input = $('input'), count = $('[data-board-count]');
let filters = all('[data-filter]');
let norm = s => s.normalize('NFC').replace(/\s+/g,' ').trim().toLowerCase();
let filter = 'all';
function update() {
  let q = norm(input.value), n = 0;
  for (let r of rows) {
    let d = r.dataset;
    let m = filter==='all' || filter===d.status || filter==='stalled' && d.stalled==='1';
    r.hidden = !m || !norm(d.search || r.textContent || '').includes(q);
    if (!r.hidden) n++;
  }
  let f = count.dataset.countFmt || '';
  count.textContent = f.includes('{shown}') && f.includes('{total}')
    ? f.replace('{shown}',n).replace('{total}',total) : n+' / '+total;
  $('[data-empty]').hidden = n > 0;
}
input.oninput = update;
for (let b of filters) {
  b.hidden = !total;
  b.onclick = () => {
    filter = b.dataset.filter;
    for (let x of filters) x.setAttribute('aria-pressed',x===b);
    update();
  };
}
input.hidden = !total;
document.addEventListener('keydown',e => {
  if (input.hidden || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
  let t = e.target;
  if (t!==input && (t.isContentEditable || t.matches?.('input, textarea, select, [contenteditable]'))) return;
  if (e.key==='/' && t!==input) {
    e.preventDefault();
    input.focus();
  } else if (e.key==='Escape') {
    input.value = '';
    if (t===input) input.blur();
    update();
  }
});

let heads = all('[data-sort-col]');
let natural = new Intl.Collator('en',{numeric:true}).compare;
function number(s) {
  return /^-?\d+$/.test(s) ? BigInt(s) : /^[\d.e+-]+$/i.test(s) && Number.isFinite(+s) ? +s : null;
}
for (let h of heads) {
  h.querySelector('button').onclick = () => {
    let col = +h.dataset.sortCol, type = h.dataset.sortType;
    if (!Number.isInteger(col) || !rows.every(r => col >= 0 && col < r.cells.length)) return;
    let asc = h.getAttribute('aria-sort')!=='ascending';
    for (let x of heads) x.setAttribute('aria-sort','none');
    h.setAttribute('aria-sort',asc ? 'ascending' : 'descending');
    function key(r) {
      let c = r.cells[col];
      if (/(^|\s)missing(\s|$)/.test(c.className||'')) return null;
      let raw = c.dataset.sort ?? c.textContent.toLowerCase();
      if (type!=='num') return raw ? [raw] : null;
      let p = raw.split(',').map(number);
      return p.includes(null) ? null : p;
    }
    let keyed = rows.map(r => [r,key(r)]);
    keyed.sort(([,a],[,b]) => {
      if (!a || !b) return !a - !b;
      for (let i=0; i<a.length; i++) {
        let x=a[i], y=b[i], d = type==='natural' ? natural(x,y) : x<y ? -1 : x>y ? 1 : 0;
        if (d) return asc ? d : -d;
      }
      return (a.length-b.length)*(asc?1:-1);
    });
    for (let [r] of keyed) body.append(r);
  };
}

let btn = $('[data-theme-toggle]'), root = document.documentElement.dataset, tk = 'atb-board-theme';
function theme(m) {
  if (m==='dark' || m==='light') root.theme = m; else delete root.theme;
  btn.textContent = btn.dataset[root.theme || 'auto'];
}
try { theme(localStorage?.getItem(tk)); } catch { theme(); }
btn.onclick = () => {
  theme(root.theme==='dark' ? 'light' : root.theme ? 'auto' : 'dark');
  try { localStorage?.setItem(tk,root.theme || 'auto'); } catch {}
};
update();
for (let h of heads) h.querySelector('button').disabled = !total;
$('.toolbar').hidden = false;
})();
"""


_STALL_STATUSES = ("doing", "rework")
_STATUS_ORDER = {"doing": 0, "rework": 1, "review": 2, "todo": 3, "done": 4, "dropped": 5}
_SORT_TYPES = ("natural", "num", "text", "text", "text") + ("num",) * 7

_BOARD_I18N: dict[str, dict[str, Any]] = {
    "zh": {
        "html_lang": "zh-CN",
        "title": "atb 任务看板",
        "heading": "atb 任务看板",
        "kpis": ("任务总数", "活跃", "待审查", "可合并", "可能卡住", "冲突"),
        "all": "全部",
        "search": "搜索任务、Agent、分支或状态",
        "count_fmt": "显示 {shown} / {total}",
        "empty_board": "暂无任务",
        "empty_filter": "无匹配任务",
        "toggle_theme": "切换主题",
        "themes": ("主题：自动", "主题：深色", "主题：浅色"),
        "sort": "按{column}排序",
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
        "missing_reason": "分支或 worktree 缺失",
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
        "kpis": ("Total tasks", "Active", "Review", "Ready", "Stalled", "Conflicts"),
        "all": "All",
        "search": "Search tasks, agents, branches or statuses",
        "count_fmt": "Showing {shown} / {total}",
        "empty_board": "No tasks yet",
        "empty_filter": "No matching tasks",
        "toggle_theme": "Switch theme",
        "themes": ("Theme: Auto", "Theme: Dark", "Theme: Light"),
        "sort": "Sort by {column}",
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
        "missing_reason": "Branch or worktree missing",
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


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_stalled(row: dict, stall_minutes: int) -> bool:
    idle_seconds = row.get("idle_seconds")
    return (
        row.get("status") in _STALL_STATUSES
        and _integer(idle_seconds)
        and idle_seconds >= stall_minutes * 60
    )


_BIDI_CONTROLS = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _esc(value: object) -> str:
    text = _BIDI_CONTROLS.sub("", str(value))
    if not text.isascii():
        text = text.encode("utf-8", errors="replace").decode("utf-8")
    # Keep URL-like task text readable without literal URL schemes in the file.
    return html.escape(text, quote=True).replace("://", ":&#47;&#47;")


def _status_badge(status: str, label: str | None = None) -> str:
    cls = _esc(status) if status in _STATUS_ORDER else "unknown"
    text = _esc(label if label is not None else status)
    return f'<span class="badge {cls}">{text}</span>'


def _cell(value: object, cls: str | None = None, *, sort: object = None) -> str:
    attr = f' class="{_esc(cls)}"' if cls else ""
    if sort is not None:
        attr += f' data-sort="{_esc(sort)}"'
    return f"<td{attr}>{_esc(value)}</td>"


def _number_cell(value: object, cls: str | None = None) -> str:
    return _cell(value, cls, sort=value) if _integer(value) else _cell("—", cls, sort="")


def _hidden_branch_tokens(valid_tasks: list[dict]) -> tuple[str, ...]:
    tokens: set[str] = set()
    for row in valid_tasks:
        if not row.get("missing"):
            continue
        branch = _text(row.get("branch"))
        if not branch or (branch.isascii() and not branch.strip()):
            continue
        bases = [branch]
        stripped = branch.strip()
        if stripped and stripped != branch:
            bases.append(stripped)
        for base in bases:
            for variant in (
                base,
                repr(base),
                repr(base)[1:-1],
                ascii(base),
                ascii(base)[1:-1],
            ):
                if variant and not (variant.isascii() and not variant.strip()):
                    tokens.add(variant)
    return tuple(sorted(tokens, key=len, reverse=True))


def _redact_hidden(text: str, hidden_branches: tuple[str, ...], replacement: str) -> str:
    for branch in hidden_branches:
        if branch in text:
            text = text.replace(branch, replacement)
    return text


def _task_row_html(
    row: dict,
    *,
    stall_minutes: int = 120,
    texts: dict[str, Any] | None = None,
    hidden_branches: tuple[str, ...] = (),
) -> str:
    i18n = texts or _BOARD_I18N["zh"]
    missing = row.get("missing")
    branch = i18n["missing"] if missing else _text(row.get("branch"))
    if missing:
        branch_cell = _cell(branch, "missing")
    elif branch.strip():
        branch_cell = _cell(branch)
    else:
        branch_cell = _cell("—", sort="")
    ahead, behind = row.get("ahead"), row.get("behind")
    if _integer(ahead) and _integer(behind):
        ahead_cell = _cell(f"+{ahead}/-{behind}", sort=f"{ahead},{behind}")
    else:
        ahead_cell = _cell("—", sort="")
    violations = row.get("violations")
    viol_cls = "violations-bad" if _integer(violations) and violations > 0 else None
    idle = row.get("idle_seconds")
    idle_html = _esc(row.get("idle_text") or "—")
    stalled = _is_stalled(row, stall_minutes)
    if stalled:
        idle_html += f'<span class="stall-tag">{_esc(i18n["stall_tag"])}</span>'
    test = _text(row.get("test"))
    test_mark = {"ok": "✓", "fail": "✗", "stale": "⚠"}.get(test, "—")
    test_rank = {"fail": 0, "stale": 1, "ok": 2}.get(test, "")
    ready = row.get("ready")
    if not isinstance(ready, bool):
        ready_cell = _cell("—", sort="")
    elif ready is True:
        ready_cell = _cell("✓", "ready-ok", sort=1)
    else:
        blockers = [b for b in (row.get("blockers") or []) if isinstance(b, dict)]
        first_code = blockers[0].get("code", "blocked") if blockers else "blocked"
        # Git/doctor diagnostics can repeat another task's hidden ref in tooltips.
        tooltip_lines = []
        for b in blockers:
            if missing:
                msg = i18n["missing_reason"]
            else:
                msg = _text(b.get("message"))
                if hidden_branches and msg:
                    msg = _redact_hidden(msg, hidden_branches, i18n["missing"])
            tooltip_lines.append(f"{b.get('code', 'blocked')}: {msg}")
        tooltip = "\n".join(tooltip_lines)
        title_attr = f' title="{_esc(tooltip)}"' if tooltip else ""
        ready_cell = f'<td class="ready-bad" data-sort="0"{title_attr}>✗ {_esc(first_code)}</td>'
    row_attr = ' class="stall-row"' if stalled else ""
    status = _text(row.get("status"))
    status_label = i18n["statuses"].get(status, status)
    task_id = _text(row.get("id"))
    agent = _text(row.get("agent"))
    title = _text(row.get("title"))
    fields = [task_id, title, agent, branch, status]
    if status_label != status:
        fields.append(status_label)
    search = unicodedata.normalize("NFC", " ".join(" ".join(fields).split()))
    return (
        f'<tr{row_attr} data-status="{_esc(status)}" data-stalled="{_esc(int(stalled))}"'
        f' data-search="{_esc(search)}">'
        + _cell(task_id, sort=task_id)
        + f'<td data-sort="{_esc(_STATUS_ORDER.get(status, ""))}">{_status_badge(status, status_label)}</td>'
        + _cell(agent)
        + _cell(title)
        + branch_cell
        + ahead_cell
        + _number_cell(row.get("changed_files"))
        + _number_cell(row.get("dirty"))
        + _number_cell(violations, viol_cls)
        + f'<td data-sort="{_esc(idle if _integer(idle) else "")}">{idle_html}</td>'
        + _cell(test_mark, sort=test_rank)
        + ready_cell
        + "</tr>"
    )


def _conflict_list_html(
    entries: list[dict],
    kind: str,
    i18n: dict,
    *,
    missing_ids: set[str] | None = None,
    hidden_branches: tuple[str, ...] = (),
) -> str:
    items = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if kind == "error":
            ids = [str(x) for x in (entry.get("tasks") or []) if x is not None]
            # A deleted branch is named verbatim by compute_conflicts.
            message = _text(entry.get("message"))
            if missing_ids and missing_ids.intersection(ids):
                message = i18n["missing_reason"]
            elif hidden_branches and message:
                message = _redact_hidden(message, hidden_branches, i18n["missing"])
            body = f"{' <-> '.join(ids)}: {message}"
        else:
            files = ", ".join(str(x) for x in (entry.get("files") or []) if x is not None)
            if kind == "pair":
                body = f"{entry.get('a', '')} <-> {entry.get('b', '')}: {files}"
            else:
                body = f"{entry.get('task', '')}: {files}"
        items.append(f"<li>{_esc(body)}</li>")
    if not items:
        return f'<p class="muted">{_esc(i18n["none"])}</p>'
    return "<ul>" + "".join(items) + "</ul>"


def _board_head(i18n: dict) -> str:
    columns = zip(i18n["headers"], _SORT_TYPES, strict=True)
    return "".join(
        f'<th data-sort-col="{_esc(index)}" data-sort-type="{_esc(kind)}" aria-sort="none">'
        '<button type="button" class="sort-btn" disabled'
        f' aria-label="{_esc(i18n["sort"].format(column=label))}">{_esc(label)}</button></th>'
        for index, (label, kind) in enumerate(columns)
    )


def _board_kpis(tasks: list[dict], stalled: int, conflicts: int, i18n: dict) -> str:
    counts = (
        len(tasks),
        sum(row.get("status") in _STALL_STATUSES for row in tasks),
        sum(row.get("status") == "review" for row in tasks),
        sum(row.get("ready") is True for row in tasks),
        stalled,
        conflicts,
    )
    cards = []
    for label, count, alert in zip(
        i18n["kpis"], counts, ("", "", "", "", "stall-count-alert", "conflict-bad"), strict=True
    ):
        attr = f' class="{_esc(alert)}"' if alert and count else ""
        cards.append(f"<div><dt>{_esc(label)}</dt><dd{attr}>{_esc(count)}</dd></div>")
    return '<dl class="kpis">' + "".join(cards) + "</dl>"


def _board_toolbar(tasks: list[dict], stalled: int, i18n: dict) -> str:
    present = {_text(row.get("status")) for row in tasks}
    filters = {"all": i18n["all"]}
    for status in _STATUS_ORDER:
        if status in present:
            filters[status] = i18n["statuses"][status].capitalize()
    if stalled:
        filters["stalled"] = i18n["kpis"][4]
    buttons = "".join(
        f'<button type="button" class="filter-btn" data-filter="{_esc(key)}"'
        f' aria-pressed="{_esc("true" if key == "all" else "false")}">{_esc(label)}</button>'
        for key, label in filters.items()
    )
    auto, dark, light = map(_esc, i18n["themes"])
    search = _esc(i18n["search"])
    count = i18n["count_fmt"].format(shown=len(tasks), total=len(tasks))
    empty = i18n["empty_filter" if tasks else "empty_board"]
    hidden = " hidden" if tasks else ""
    return (
        '<div class="toolbar" hidden>'
        f'<input type="search" placeholder="{search} (/)" aria-label="{search}" aria-keyshortcuts="/">'
        f'{buttons}<span data-board-count data-count-fmt="{_esc(i18n["count_fmt"])}"'
        f' aria-live="polite">{_esc(count)}</span>'
        f'<button type="button" data-theme-toggle data-auto="{auto}" data-dark="{dark}"'
        f' data-light="{light}" aria-label="{_esc(i18n["toggle_theme"])}">{auto}</button></div>'
        f'<p class="muted" data-empty{hidden}>{_esc(empty)}</p>'
    )


def render_board_html(
    tasks: list[dict],
    summary: dict,
    conflicts: dict | None,
    *,
    stall_minutes: int = 120,
    generated_at: str | None = None,
    lang: str = "zh",
    upstream_text: str | None = None,
) -> str:
    """Render a self-contained static HTML board."""
    i18n = _BOARD_I18N.get(lang, _BOARD_I18N["zh"])
    valid_tasks = [row for row in (tasks or []) if isinstance(row, dict)]
    summary = summary if isinstance(summary, dict) else {}
    conflicts = conflicts if isinstance(conflicts, dict) else {}
    hidden_branches = _hidden_branch_tokens(valid_tasks)
    head = _board_head(i18n)
    rows = "".join(
        _task_row_html(
            row,
            stall_minutes=stall_minutes,
            texts=i18n,
            hidden_branches=hidden_branches,
        )
        for row in valid_tasks
    )
    stall_count = sum(1 for row in valid_tasks if _is_stalled(row, stall_minutes))
    summary_text = " · ".join(
        f"{_esc(i18n['statuses'].get(_text(k), _text(k)))}: {_esc(summary[k])}" for k in summary
    )
    if generated_at is None:
        generated_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    upstream_html = (
        f'<p class="board-upstream">{_esc(upstream_text)}</p>\n'
        if upstream_text
        else ""
    )
    stall_summary_cls = "stall-count-alert" if stall_count > 0 else ""
    stall_summary_text = f"{_esc(i18n['stall_summary'])}{_esc(stall_count)}"
    stall_summary_html = (
        f'<span class="{_esc(stall_summary_cls)}">{stall_summary_text}</span>'
        if stall_summary_cls
        else stall_summary_text
    )
    threshold_text = i18n["threshold_fmt"].format(minutes=stall_minutes)
    top_summary_html = (
        f'<p class="board-meta">{_esc(i18n["meta_prefix"])} {_esc(generated_at)}'
        f"{_esc(threshold_text)} · {stall_summary_html} · {summary_text}</p>"
    )

    real = conflicts.get("conflicts") or []
    sections = [
        (i18n["conflicts_real"], _conflict_list_html(real, "pair", i18n)),
        (i18n["conflicts_mergeable"], _conflict_list_html(conflicts.get("mergeable") or [], "pair", i18n)),
        (i18n["conflicts_drift"], _conflict_list_html(conflicts.get("drift") or [], "task", i18n)),
    ]
    if conflicts.get("pending"):
        sections.insert(1, (
            i18n["conflicts_pending"],
            _conflict_list_html(conflicts["pending"], "pair", i18n),
        ))
    if conflicts.get("errors"):
        missing_ids = {
            _text(row.get("id"))
            for row in valid_tasks
            if row.get("missing") and _text(row.get("id"))
        }
        sections.append((
            i18n["conflicts_errors"],
            _conflict_list_html(
                conflicts["errors"],
                "error",
                i18n,
                missing_ids=missing_ids,
                hidden_branches=hidden_branches,
            ),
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
        f'{_board_kpis(valid_tasks, stall_count, len(real), i18n)}\n'
        f"{_board_toolbar(valid_tasks, stall_count, i18n)}\n"
        '<div class="table-wrap">'
        f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>\n"
        f'<p class="summary">{summary_text}</p>\n'
        f"{conflicts_html}\n"
        f"<script>{_BOARD_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )


# --------------------------------------------------------------------------- #
# Dispatch checklist (Markdown)
# --------------------------------------------------------------------------- #

def _md_cell(value: object) -> str:
    """Make a value safe inside a single Markdown table cell."""
    from .prompts import _single_line

    return _single_line(str(value)).replace("|", "\\|")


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
                task["title"].replace("`", "&#96;"),
                task["agent"].replace("`", "&#96;"),
                task["status"],
                task["message"],
            )
            lines.append("| " + " | ".join(_md_cell(c) for c in cells) + " |")
        lines.append("")
    return "\n".join(lines).rstrip("\n")
