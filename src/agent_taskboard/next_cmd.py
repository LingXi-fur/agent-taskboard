"""Read-only coordinator triage view: ``atb next``.

Answers three questions without querying git for historical ``done`` tasks:
1. Awaiting review: ``doing``/``review`` tasks with branch commits and a clean
   worktree, oldest last commit first.
2. In progress: ``doing`` tasks without commits yet, or active tasks with
   uncommitted worktree changes, showing ``status``-style idle duration.
3. Dispatchable: ``todo`` tasks whose ``depends`` are all ``done``, plus
   per-agent ``doing`` counts.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import time
from pathlib import Path
from typing import Any

from . import checks, config, gitops
from .sheet import Sheet, load_archived_statuses

MAX_SECTION_ITEMS = 10
_INSPECT_STATUSES = ("doing", "review", "rework")
_ID_RE = re.compile(r"^([A-Za-z_-]*)(\d+)$")


def _cli():
    """Import ``cli`` lazily to avoid a circular import at module load time."""
    from . import cli

    return cli


def _id_sort_key(task_id: str) -> tuple[str, int, str]:
    """Natural sort key for task IDs such as ``T001``, ``T056``, ``T1000``."""
    match = _ID_RE.match(task_id)
    if match:
        return (match.group(1), int(match.group(2)), task_id)
    return (task_id, -1, task_id)


def _agent_doing_counts(
    sheets: list[Sheet], *, agent: str | None = None
) -> dict[str, int]:
    """Count current ``doing`` tasks per known agent."""
    counts: dict[str, int] = {}
    for sheet in sheets:
        if not sheet.agent:
            continue
        if agent is not None and sheet.agent != agent:
            continue
        counts.setdefault(sheet.agent, 0)
        if sheet.status == "doing":
            counts[sheet.agent] += 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return dict(ordered)


def _idle_seconds(
    sheet: Sheet,
    worktree: Path,
    repo_root: Path,
    uncommitted_paths: list[str],
    *,
    commit_ts: float | None,
    now: float,
) -> int | None:
    """Compute idle duration using the same activity algorithm as ``status``."""
    cli_mod = _cli()
    if worktree.exists() and sheet.branch and commit_ts is not None:
        activity = cli_mod._last_activity(
            worktree,
            sheet.branch,
            repo_root,
            uncommitted_paths,
            commit_ts=commit_ts,
        )
        return max(0, int(now - activity))
    if commit_ts is not None:
        return max(0, int(now - commit_ts))
    if worktree.exists():
        activity: float | None = gitops.latest_mtime(worktree, uncommitted_paths)
        try:
            wt_mtime = (worktree / ".git").stat().st_mtime
        except OSError:
            wt_mtime = None
        if wt_mtime is not None:
            activity = wt_mtime if activity is None else max(activity, wt_mtime)
        if activity is not None:
            return max(0, int(now - activity))
    return None


def collect_next(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    agent: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Collect the three ``atb next`` sections without querying git for ``done`` tasks."""
    cli_mod = _cli()
    current_time = time.time() if now is None else float(now)

    # Dependencies are always evaluated against the full board, even with --agent.
    # Active task sheets always take precedence over any same-ID archive entry.
    active_ids = {sheet.id for sheet in sheets}
    archived_done = {
        tid
        for tid, st in load_archived_statuses(repo_root).items()
        if st == "done" and tid not in active_ids
    }
    done_ids = {sheet.id for sheet in sheets if sheet.status == "done"} | archived_done
    agent_doing = _agent_doing_counts(sheets, agent=agent)

    visible = (
        [sheet for sheet in sheets if sheet.agent == agent]
        if agent is not None
        else list(sheets)
    )

    dispatchable: list[dict[str, Any]] = []
    inspect_sheets: list[Sheet] = []
    for sheet in visible:
        if sheet.status == "todo":
            if all(dep in done_ids for dep in sheet.depends):
                dispatchable.append({
                    "id": sheet.id,
                    "status": sheet.status,
                    "agent": sheet.agent,
                    "title": sheet.title,
                    "depends": list(sheet.depends),
                })
        elif sheet.status in _INSPECT_STATUSES:
            inspect_sheets.append(sheet)
        # done / dropped: intentionally skipped with zero git calls.

    dispatchable.sort(key=lambda item: _id_sort_key(item["id"]))

    awaiting_review: list[dict[str, Any]] = []
    in_progress: list[dict[str, Any]] = []

    if inspect_sheets:
        branches = cli_mod._branch_snapshot(cfg, repo_root, ahead_behind=True)
        target_tip = checks.snapshot_target_tip(cfg.target, branches, repo_root)
        count = functools.cache(gitops.rev_list_count)
        # Share reads within this view only. Each task still applies its own scope.
        status = functools.cache(gitops.uncommitted_entries_and_branch)
        changed_files = functools.cache(gitops.changed_files)

        for sheet in inspect_sheets:
            entry = branches.get(sheet.branch) if sheet.branch else None
            worktree = checks.resolve_worktree(cfg, sheet, repo_root=repo_root)

            entries: list[tuple[str, list[str]]] = []
            status_known = False
            checkout_matches = False
            if worktree.exists():
                try:
                    entries, branch, head = status(worktree)
                    status_known = not isinstance(branch, gitops.GitError)
                    checkout_matches = (
                        status_known
                        and entry is not None
                        and branch == sheet.branch
                        and head == entry["tip"]
                    )
                except (gitops.GitError, OSError):
                    pass
            uncommitted_paths = [
                path for _status, paths in entries for path in paths
            ]
            dirty = len(entries) if status_known or entries else None

            commits = 0
            if entry is not None:
                try:
                    commits, _ = checks.snapshot_counts(entry, target_tip, sheet.base, repo_root, count)
                except gitops.GitError:
                    commits = 0

            commit_ts = (
                float(entry["committer_time"]) if entry is not None else None
            )

            if (
                sheet.status in ("doing", "review")
                and entry is not None
                and checkout_matches
                and commits > 0
                and dirty == 0
            ):
                base_rev = target_tip or sheet.base
                try:
                    committed = (
                        changed_files(base_rev, entry["tip"], cwd=repo_root)
                        if base_rev
                        else []
                    )
                except gitops.GitError:
                    committed = []
                denied, outside = checks.classify_violations(
                    committed, sheet.allow, sheet.deny
                )
                violations = len(denied) + len(outside)
                wait_seconds = max(0, int(current_time - (commit_ts or 0.0)))
                awaiting_review.append({
                    "id": sheet.id,
                    "status": sheet.status,
                    "agent": sheet.agent,
                    "title": sheet.title,
                    "branch": sheet.branch,
                    "commits": commits,
                    "last_commit_at": int(commit_ts or 0),
                    "wait_seconds": wait_seconds,
                    "wait": cli_mod.format_idle(wait_seconds),
                    "violations": violations,
                })
            else:
                idle_sec = _idle_seconds(
                    sheet,
                    worktree,
                    repo_root,
                    uncommitted_paths,
                    commit_ts=commit_ts,
                    now=current_time,
                )
                in_progress.append({
                    "id": sheet.id,
                    "status": sheet.status,
                    "agent": sheet.agent,
                    "title": sheet.title,
                    "branch": sheet.branch,
                    "commits": commits,
                    "dirty": dirty,
                    "idle_seconds": idle_sec,
                    "idle": (
                        cli_mod.format_idle(idle_sec)
                        if idle_sec is not None
                        else None
                    ),
                })

    awaiting_review.sort(
        key=lambda item: (item["last_commit_at"], _id_sort_key(item["id"]))
    )
    in_progress.sort(
        key=lambda item: (
            item["idle_seconds"] is None,
            -(item["idle_seconds"] or 0),
            _id_sort_key(item["id"]),
        )
    )

    return {
        "agent": agent,
        "awaiting_review": awaiting_review,
        "in_progress": in_progress,
        "dispatchable": dispatchable,
        "agent_doing": agent_doing,
        "counts": {
            "awaiting_review": len(awaiting_review),
            "in_progress": len(in_progress),
            "dispatchable": len(dispatchable),
        },
    }


def _align_rows(rows: list[tuple[str, ...]]) -> list[str]:
    if not rows:
        return []
    cli_mod = _cli()
    ncols = len(rows[0])
    widths = [
        max(cli_mod._display_width(row[i]) for row in rows)
        for i in range(ncols)
    ]
    lines: list[str] = []
    for row in rows:
        cells = [
            cli_mod._pad(row[i], widths[i]) if i < ncols - 1 else row[i]
            for i in range(ncols)
        ]
        lines.append("  " + "  ".join(cells))
    return lines


def _section_heading(label: str, total: int, limit: int, lang: str = "zh") -> str:
    if lang == "en":
        return f"{label} (first {limit} of {total}):" if total > limit else f"{label}:"
    if total > limit:
        return f"{label}（共 {total} 项，仅显示前 {limit} 项）："
    return f"{label}："


def _progress_status(
    dirty: int | None, en: bool, *, status: str = "", commits: int = 0
) -> str:
    if dirty is None:
        return "unknown" if en else "状态未知"
    if dirty:
        return f"{dirty} uncommitted" if en else f"未提交 {dirty}"
    if status == "rework":
        return "rework" if en else "返工"
    if commits > 0:
        return f"{commits} commits" if en else f"{commits} 提交"
    return "0 commits" if en else "0 提交"


_TERMINAL_ESCAPE_RE = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|\Z)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]",
    re.DOTALL,
)
_UNSAFE_CELL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)
_CELL_BREAK_RE = re.compile(r"[\r\n\u2028\u2029]+")


def _sanitize_cell(value: str) -> str:
    cleaned = _TERMINAL_ESCAPE_RE.sub("", value)
    cleaned = cleaned.replace("\t", " ")
    cleaned = _CELL_BREAK_RE.sub(" ", cleaned)
    return _UNSAFE_CELL_RE.sub("", cleaned)


def _sanitize_agent_cell(value: Any) -> str:
    cleaned = _sanitize_cell(str(value)).strip() if value else ""
    return cleaned or "—"


def render_next(
    payload: dict[str, Any], *, lang: str = "zh", limit: int = MAX_SECTION_ITEMS
) -> str:
    """Render the three-section coordinator view as concise plain text."""
    cli_mod = _cli()
    en = lang == "en"
    max_title = cli_mod.MAX_TITLE_WIDTH
    lines: list[str] = []

    review_items = payload["awaiting_review"]
    lines.append(_section_heading("Awaiting review" if en else "待审", len(review_items), limit, lang))
    if not review_items:
        lines.append("  (none)" if en else "  无")
    else:
        rows = [
            (
                _sanitize_cell(str(item["id"])),
                _sanitize_agent_cell(item["agent"]),
                cli_mod._truncate_width(_sanitize_cell(str(item["title"])), max_title),
                f"{item['commits']} commits" if en else f"{item['commits']} 提交",
                f"{item['wait']} ago" if en else f"{item['wait']} 前",
                f"{item['violations']} violations" if en else f"{item['violations']} 违规",
            )
            for item in review_items[:limit]
        ]
        lines.extend(_align_rows(rows))

    lines.append("")

    progress_items = payload["in_progress"]
    lines.append(_section_heading("In progress" if en else "在做", len(progress_items), limit, lang))
    if not progress_items:
        lines.append("  (none)" if en else "  无")
    else:
        rows = [
            (
                _sanitize_cell(str(item["id"])),
                _sanitize_agent_cell(item["agent"]),
                cli_mod._truncate_width(_sanitize_cell(str(item["title"])), max_title),
                _progress_status(
                    item["dirty"],
                    en,
                    status=item.get("status", ""),
                    commits=int(item.get("commits") or 0),
                ),
                ("idle " if en else "空闲 ") + (item["idle"] or "—"),
            )
            for item in progress_items[:limit]
        ]
        lines.extend(_align_rows(rows))

    lines.append("")

    dispatch_items = payload["dispatchable"]
    lines.append(_section_heading("Ready to dispatch" if en else "可派", len(dispatch_items), limit, lang))
    agent_doing = payload.get("agent_doing") or {}
    if agent_doing:
        summary = " · ".join(
            f"{_sanitize_agent_cell(name)}: {count} " + ("in progress" if en else "在做")
            for name, count in agent_doing.items()
        )
        lines.append(f"  {summary}")
    if not dispatch_items:
        lines.append("  (none)" if en else "  无")
    else:
        rows = [
            (
                _sanitize_cell(str(item["id"])),
                _sanitize_agent_cell(item["agent"]),
                cli_mod._truncate_width(_sanitize_cell(str(item["title"])), max_title),
            )
            for item in dispatch_items[:limit]
        ]
        lines.extend(_align_rows(rows))

    return "\n".join(lines)


def cmd_next(args: argparse.Namespace) -> int:
    """CLI entry point for ``atb next``."""
    cli_mod = _cli()
    repo_root = config.find_board_root()
    cli_mod._require_initialized(repo_root)
    cfg = config.load_config(repo_root)
    sheets = cli_mod._load_tasks(repo_root)
    payload = collect_next(repo_root, cfg, sheets, agent=args.agent)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_next(payload, lang=config.resolve_lang(args.lang, cfg)))
    return 0
