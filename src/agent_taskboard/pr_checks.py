"""A bounded, on-demand view of GitHub Actions for one pull request head.

All reads go to github.com. A workflow run is the unit of display. GitHub
can copy seven earlier successes into a retry of the eighth job, so never
add up job counts across attempts or assume every job ran twice.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Callable

from .errors import AtbError

_PULL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})/pull/([1-9][0-9]{0,15})/?")
_SHA = re.compile(r"[0-9a-f]{40}")
MAX_RUNS = 20
MAX_HISTORY = 2
MAX_ATTEMPTS = 8
BUDGET = 20.0

# Filter in gh. Do not collect log text, PR bodies, actor data or URLs
# supplied by the API. Only the validated request supplies link targets.
_HEAD = "{url:.html_url, head:.head.sha, state:.state, merged:.merged}"
_RUNS = """{total:.total_count, runs:[.workflow_runs[] |
  {id, name, event, head_sha, run_attempt, status, conclusion}]}"""
_JOBS = """{total:.total_count, jobs:[.jobs[] |
  {name, run_id, run_attempt, status, conclusion, runner_id,
   runner_name, steps:(if (.steps|type) == "array" then
     [.steps[] | {name, conclusion}] else null end)}]}"""
Read = Callable[[str, str], dict[str, Any]]


class Unavailable(AtbError):
    """A machine-readable reason, never raw subprocess output or command arguments."""


def pull_url(value: Any) -> str | None:
    match = _PULL.fullmatch(value) if isinstance(value, str) else None
    if not match or any(part in (".", "..") for part in match.groups()[:2]):
        return None
    return value


def revision(value: Any) -> str | None:
    return value if isinstance(value, str) and _SHA.fullmatch(value) else None


def _label(value: Any, fallback: str = "") -> str:
    if not isinstance(value, str):
        return fallback
    # Names can originate in a workflow on an untrusted branch.
    safe = "".join(" " if unicodedata.category(c).startswith("C") else c for c in value[:300])
    return " ".join(safe.split())[:120] or fallback


def _number(n: Any, minimum: int = 1) -> bool:
    return type(n) is int and minimum <= n < 2**53


def _reader() -> Read:
    deadline = time.monotonic() + BUDGET

    def get(path: str, projection: str) -> dict:
        left = deadline - time.monotonic()
        if left <= 0:
            raise Unavailable("timeout")
        try:
            p = subprocess.run(
                ["gh", "api", "--hostname", "github.com", "--method", "GET", path, "--jq", projection],
                env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
                stdin=subprocess.DEVNULL, capture_output=True, check=False,
                timeout=min(left, 9.0), text=True, encoding="utf-8", errors="replace",
            )
        except FileNotFoundError:
            raise Unavailable("missing") from None
        except subprocess.TimeoutExpired:
            raise Unavailable("timeout") from None
        except OSError:
            raise Unavailable("unavailable") from None
        if p.returncode:
            if p.returncode == 4 or "gh auth login" in p.stderr or "HTTP 401" in p.stderr:
                raise Unavailable("login")
            raise Unavailable("unavailable")
        try:
            obj = json.loads(p.stdout)
        except (ValueError, RecursionError):
            raise Unavailable("invalid") from None
        if not isinstance(obj, dict):
            raise Unavailable("invalid")
        return obj

    return get


def _head(raw: dict, url: str) -> tuple[str, str]:
    sha = revision(raw.get("head"))
    if (not sha or str(raw.get("url", "")).lower() != url.lower()
            or raw.get("state") not in ("open", "closed") or type(raw.get("merged")) is not bool):
        raise Unavailable("invalid")
    return sha, "merged" if raw["merged"] else raw["state"]


def _outcome(run: dict) -> str:
    if run.get("status") in ("in_progress", "queued", "waiting", "requested", "pending"):
        return "running"
    if run.get("status") != "completed" or not isinstance(run.get("conclusion"), str):
        return "unknown"
    return {
        "failure": "failed", "timed_out": "failed", "startup_failure": "failed",
        "action_required": "action", "success": "passed", "cancelled": "cancelled",
        "skipped": "skipped", "neutral": "neutral",
    }.get(run.get("conclusion"), "unknown")


def _evidence(jobs: list[dict], partial: bool, outcome: str | None) -> dict:
    from . import ci

    # A failed step in an otherwise successful job can be continue-on-error.
    # A successful conclusion must never be overturned by that step alone.
    problems = [j for j in jobs if j.get("conclusion") not in ("success", "neutral", "skipped")]
    failures = ci.extract_failures([j for j in problems if j.get("conclusion") != "action_required"], max_items=1)
    stalled = [j for j in problems if type(j.get("runner_id")) is int and j["runner_id"] == 0
               and j.get("steps") == [] and "runner_name" in j
               and j["runner_name"] in (None, "") and ci.is_runner_capacity_job(j)]
    evidence: dict[str, Any] = {"outcome": outcome or "unknown"}
    if stalled:
        evidence.update(unassigned=len(stalled), runner_job=_label(stalled[0].get("name")))
    if failures:
        evidence.update(job=_label(failures[0]["job"]), step=_label(failures[0]["step"]))
        if not outcome:
            evidence["outcome"] = "failed"
    elif (stalled and len(stalled) == len(problems) and outcome in (None, "failed")
          and not partial and all(j.get("status") == "completed" for j in jobs)):
        # This proves only that the affected jobs never started. The cause
        # might be capacity, a manual cancellation or another scheduling issue.
        evidence["outcome"] = "unassigned"
    elif not outcome and any(j.get("conclusion") == "action_required" for j in problems):
        evidence["outcome"] = "action"
    elif not outcome and not partial and problems and all(j.get("conclusion") == "cancelled" for j in problems):
        evidence["outcome"] = "cancelled"
    return evidence


def _history(run: dict, raw: dict) -> None:
    jobs, total = raw.get("jobs"), raw.get("total")
    if (not isinstance(jobs, list) or not 1 <= len(jobs) <= 100 or not _number(total) or total < len(jobs)):
        raise Unavailable("invalid")
    grouped: dict[int, list[dict]] = {}
    for job in jobs:
        if (not isinstance(job, dict) or not _number(job.get("run_id")) or job["run_id"] != run["id"]
                or not isinstance(job.get("conclusion"), (str, type(None)))
                or not _number(job.get("run_attempt")) or job["run_attempt"] > run["attempt"]):
            raise Unavailable("invalid")
        steps = job.get("steps")
        if steps is not None and (not isinstance(steps, list) or any(
            not isinstance(s, dict) or not isinstance(s.get("conclusion"), (str, type(None))) for s in steps
        )):
            raise Unavailable("invalid")
        grouped.setdefault(job["run_attempt"], []).append(job)

    partial = total > len(jobs)
    history = []
    for number in sorted(grouped):
        outcome = run["outcome"] if number == run["attempt"] else None
        item = _evidence(grouped[number], partial, outcome)
        history.append({"attempt": number, **item})
        if outcome:
            run.update(item)
    # Preserve the first observed failed job even in a long retry sequence.
    if len(history) > MAX_ATTEMPTS:
        first = next((r for r in history if r.get("job")), history[0])
        early = history[:1] + history[-(MAX_ATTEMPTS - 2):]
        if first not in early:
            early.insert(1, first)
        history = early
    run["history"] = history
    run["limited"] = (partial or len(history) != run["attempt"]
                      or any(item["outcome"] == "unknown" for item in history))


def inspect_pr(url: str, *, limit: int = 10, read: Read | None = None) -> dict:
    """Read up to five small projections. No persistence, rerun or polling."""
    if not pull_url(url):
        raise Unavailable("url")
    if not _number(limit) or limit > MAX_RUNS:
        raise Unavailable("limit")
    url = url.rstrip("/")
    owner, repo, _, number = url.removeprefix("https://github.com/").split("/")
    base = f"repos/{owner}/{repo}"
    pull = f"{base}/pulls/{number}"
    get = read or _reader()
    head, state = _head(get(pull, _HEAD), url)
    raw = get(f"{base}/actions/runs?head_sha={head}&per_page={limit}", _RUNS)
    rows, total = raw.get("runs"), raw.get("total")
    if not isinstance(rows, list) or not _number(total, 0) or len(rows) > min(limit, total):
        raise Unavailable("invalid")

    runs = []
    ids: set[int] = set()
    for row in rows:
        if (not isinstance(row, dict) or row.get("head_sha") != head or not _number(row.get("id"))
                or not _number(row.get("run_attempt")) or row["id"] in ids):
            raise Unavailable("invalid")
        ids.add(row["id"])
        runs.append({
            "id": row["id"], "name": _label(row.get("name"), "Actions"),
            "event": _label(row.get("event")), "attempt": row["run_attempt"],
            "url": f"https://github.com/{owner}/{repo}/actions/runs/{row['id']}",
            "conclusion": _label(row.get("conclusion")) or None,
            "outcome": _outcome(row), "history": [], "limited": False,
        })

    # Inspect current failures before recovered runs. A missing jobs permission
    # is a detail gap, not a reason to discard a valid run-level conclusion.
    needs = [r for r in runs if r["outcome"] == "failed" or r["attempt"] > 1]
    needs.sort(key=lambda r: r["outcome"] != "failed")
    # A cancelled workflow may still have a failed job. Only use lookup
    # slots left after failures and retries, preserving their existing order.
    needs.extend(r for r in runs if r["attempt"] == 1 and r["outcome"] == "cancelled")
    for i, run in enumerate(needs):
        if i >= MAX_HISTORY:
            run["limited"] = True
            continue
        try:
            path = f"{base}/actions/runs/{run['id']}/jobs?filter=all&per_page=100"
            _history(run, get(path, _JOBS))
        except Unavailable:
            run["limited"] = True

    if _head(get(pull, _HEAD), url) != (head, state):
        raise Unavailable("changed")
    return {
        "url": url, "head": head, "state": state,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total": total, "partial": total != len(runs), "runs": runs,
    }


_MESSAGES = {
    "url": ("请提供完整的 https://github.com/OWNER/REPO/pull/123 链接", "Use a full https://github.com/OWNER/REPO/pull/123 URL"),
    "limit": ("PR 最多读取 20 条运行记录，请选择 1 到 20", "For a PR use --limit 1 to 20"),
    "scope": ("--pr 不能与 --branch 或 --repo 同用", "--pr cannot be combined with --branch or --repo"),
    "missing": ("未找到 GitHub CLI（gh）", "GitHub CLI (gh) is missing"),
    "login": ("请检查 gh 的登录状态", "Check your GitHub CLI authentication"),
    "timeout": ("读取超时，请稍后重试", "The GitHub read timed out. Try again later."),
    "changed": ("查询期间 PR 状态或提交有变化，请重新核对", "The PR changed during the read. Check again."),
    "invalid": ("GitHub 数据不完整或与目标不符", "Incomplete or mismatched GitHub response"),
    "unavailable": ("无法读取 PR 或 Actions，请核对链接、访问权限和网络", "Cannot read the PR or Actions. Check access, URL and network."),
}


def message(code: str, lang: str) -> str:
    return _MESSAGES.get(code, _MESSAGES["unavailable"])[lang == "en"]


def render(report: dict, lang: str) -> str:
    def tr(zh: str, en: str) -> str:
        return en if lang == "en" else zh

    titles = {
        "passed": "成功", "failed": "失败", "unassigned": "取消前未分配运行机",
        "running": "未结束", "skipped": "跳过", "neutral": "中性",
        "cancelled": "取消", "action": "需处理", "unknown": "未知",
    }

    def label(item: dict) -> str:
        text = tr(titles[item["outcome"]], item["outcome"])
        if item["outcome"] == "unassigned" and item.get("conclusion"):
            text = item["conclusion"] + " · " + text
        if item.get("job"):
            if item["outcome"] == "cancelled":
                text += tr(" · 有失败记录", " · failure recorded")
            text += " · " + " / ".join(filter(None, [item["job"], item["step"]]))
        if item.get("unassigned"):
            text += f" · {item['runner_job']} " + tr("未获运行机", "unassigned jobs") + f" ×{item['unassigned']}"
        return text

    lines = [
        f"{report['url']} · {report['state']} · {report['head']}",
        f"{report['checked_at']} · Actions {len(report['runs'])}/{report['total']} · "
        + tr("仅核对同提交的工作流。审批和合并条件另查。", "Same commit only. Check approvals and merge requirements separately."),
    ]
    if report["partial"]:
        lines.append(tr("仅列出部分运行。", "Only a subset of runs is shown."))
    for run in report["runs"]:
        lines.append(f"{run['name']} · {run['event']} · #{run['attempt']} · {label(run)}")
        for prior in run["history"]:
            if prior["attempt"] != run["attempt"]:
                lines.append(f"  #{prior['attempt']} · {label(prior)}")
        if run["limited"]:
            lines.append(tr("  部分作业或历史未核对", "  Limited job or attempt details"))
        lines.append("  " + run["url"])
    return "\n".join(lines)
