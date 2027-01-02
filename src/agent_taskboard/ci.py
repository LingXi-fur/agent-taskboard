"""Read-only CI status inspector (``atb ci``).

Queries GitHub Actions via the local ``gh`` CLI and classifies recent workflow
runs on a repository's default branch (or an explicitly requested branch) into:

- ``ok``: completed with ``success``, ``skipped``, or ``neutral``
- ``real-failure``: at least one job or step failed / timed out (lists up to 3
  failing ``job / step`` pairs), even if other jobs were cancelled for runner
  capacity
- ``runner-capacity``: every non-successful job was cancelled before acquiring
  a hosted runner (no ``runner_name``, ``runner_id == 0``, 0 steps)
- ``superseded``: whole run cancelled while a newer run exists for the same
  workflow on the same branch
- ``running``: run or any job is not yet ``completed``
- ``unknown``: anything else (e.g. manual cancellation after starting)

All classification logic is written as pure functions over decoded ``gh`` JSON
payloads.  Every subprocess invocation goes through :func:`run_gh` so tests
never spawn ``gh`` or touch the network.  Only read-only ``gh`` commands are
ever invoked.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import unicodedata
from datetime import datetime, timezone
from typing import Any, Callable

from .errors import AtbError

CATEGORIES = (
    "ok",
    "real-failure",
    "runner-capacity",
    "superseded",
    "running",
    "unknown",
)

MAX_FAILURES = 3

_OK_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
_FAIL_CONCLUSIONS = frozenset({
    "failure",
    "timed_out",
    "action_required",
    "startup_failure",
})
_STEP_FAIL_CONCLUSIONS = frozenset({"failure", "timed_out"})

_RUN_LIST_FIELDS = (
    "databaseId,workflowName,workflowDatabaseId,headBranch,event,"
    "status,conclusion,createdAt,updatedAt,number,attempt,url"
)

GhRunner = Callable[[list[str]], tuple[int, str, str]]


# --------------------------------------------------------------------------- #
# Subprocess seam (read-only)
# --------------------------------------------------------------------------- #

def run_gh(args: list[str], *, timeout: float = 20) -> tuple[int, str, str]:
    """Run ``gh`` with ``args`` and return ``(returncode, stdout, stderr)``.

    This is the sole subprocess entry point in this module so tests can
    replace it without invoking ``gh`` or accessing the network.
    """
    proc = subprocess.run(
        ["gh", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


# --------------------------------------------------------------------------- #
# Localized messages
# --------------------------------------------------------------------------- #

_TEXTS = {
    "zh": {
        "headers": ("时间", "工作流", "分支", "触发", "结论", "分类"),
        "summary": {
            "green": "{branch} 当前：绿",
            "real-failure": "{branch} 当前：红（真失败）",
            "runner-capacity": "{branch} 当前：红（仅 runner 容量）",
            "running": "{branch} 当前：运行中",
            "unknown": "{branch} 当前：状态未知",
            "empty": "{branch} 当前：无运行记录",
        },
        "errors": {
            "gh_missing": "未找到 gh 命令；请先安装 GitHub CLI（https://cli.github.com/）",
            "not_git_repo": "当前目录不是 GitHub git 仓库；请在仓库内运行，或使用 --repo OWNER/NAME",
            "not_logged_in": "gh 未登录；请先运行 gh auth login",
            "network": "无法连接 GitHub（请检查网络）：{detail}",
            "timeout": "gh 执行超时（请检查网络或认证状态）：{detail}",
            "gh_failed": "gh 执行失败（退出码 {rc}）：{detail}",
            "bad_json": "gh 返回了无法解析的 JSON：{detail}",
            "bad_limit": "--limit 必须为正整数",
            "bad_repo": "--repo 格式无效，请使用 OWNER/NAME",
        },
    },
    "en": {
        "headers": ("TIME", "WORKFLOW", "BRANCH", "EVENT", "CONCLUSION", "CLASS"),
        "summary": {
            "green": "{branch}: green",
            "real-failure": "{branch}: red (real failure)",
            "runner-capacity": "{branch}: red (runner capacity only)",
            "running": "{branch}: running",
            "unknown": "{branch}: unknown",
            "empty": "{branch}: no runs",
        },
        "errors": {
            "gh_missing": "gh CLI not found; install GitHub CLI (https://cli.github.com/) first",
            "not_git_repo": "not inside a GitHub git repository; run in one or pass --repo OWNER/NAME",
            "not_logged_in": "gh is not authenticated; run 'gh auth login' first",
            "network": "cannot reach GitHub (check your network): {detail}",
            "timeout": "gh command timed out (check network or auth): {detail}",
            "gh_failed": "gh command failed (exit {rc}): {detail}",
            "bad_json": "gh returned invalid JSON: {detail}",
            "bad_limit": "--limit must be a positive integer",
            "bad_repo": "invalid --repo value; expected OWNER/NAME",
        },
    },
}

_NOT_GIT_MARKERS = (
    "not a git repository",
    "none of the git remotes configured for this repository",
    "could not determine base repository",
    "no git remotes found",
)

_AUTH_MARKERS = (
    "gh auth login",
    "not logged into",
    "bad credentials",
    "http 401",
    "requires authentication",
    "authentication failed",
)

_NETWORK_MARKERS = (
    "dial tcp",
    "no such host",
    "network is unreachable",
    "connection refused",
    "connection timed out",
    "i/o timeout",
    "tls handshake timeout",
    "error connecting to",
    "temporary failure in name resolution",
    "could not resolve host",
    "eof",
    "context deadline exceeded",
)


def _texts(lang: str) -> dict[str, Any]:
    return _TEXTS["en"] if lang == "en" else _TEXTS["zh"]


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]")
_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b"
    r"|(?i:\bauthorization\s*:\s*(?:bearer|token|basic)\s+\S+)"
    r"|(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{6,})"
    r"|(?i:\b(?:access_)?token(?:\s*[:=]\s*|\s+)(?:(?=[A-Za-z0-9._~+/=-]*[0-9_+/=-])[A-Za-z0-9._~+/=-]{8,}|[A-Za-z0-9._~+/=-]{20,}))"
)
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _first_error_line(text: str) -> str:
    for line in re.split(r"\r\n|\n|\r", text):
        cleaned = _ANSI_RE.sub("", line)
        cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", cleaned)
        cleaned = _TOKEN_RE.sub("[redacted]", cleaned).strip()
        if cleaned:
            return cleaned[:240]
    return ""


def _classify_gh_error(
    rc: int,
    stderr: str,
    *,
    lang: str = "zh",
    explicit_repo: bool = False,
) -> str:
    errors = _texts(lang)["errors"]
    lower = stderr.lower()
    detail = _first_error_line(stderr) or f"exit {rc}"

    if rc == 4 or any(marker in lower for marker in _AUTH_MARKERS):
        return errors["not_logged_in"]
    if (not explicit_repo) and any(marker in lower for marker in _NOT_GIT_MARKERS):
        return errors["not_git_repo"]
    if any(marker in lower for marker in _NETWORK_MARKERS):
        return errors["network"].format(detail=detail)
    return errors["gh_failed"].format(rc=rc, detail=detail)


# --------------------------------------------------------------------------- #
# Pure classification logic
# --------------------------------------------------------------------------- #

def _parse_iso(stamp: Any) -> datetime | None:
    if not stamp or not isinstance(stamp, str):
        return None
    raw = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _format_local_time(stamp: Any) -> str:
    dt = _parse_iso(stamp)
    if dt is None:
        return str(stamp) if stamp else "—"
    try:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return dt.strftime("%Y-%m-%d %H:%M")


def _run_id(run: dict[str, Any]) -> int | None:
    if not isinstance(run, dict):
        return None
    raw = run.get("databaseId")
    if raw is None:
        raw = run.get("id")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _run_number(run: dict[str, Any]) -> int | None:
    raw = run.get("number")
    if raw is None:
        raw = run.get("run_number")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _run_attempt(run: dict[str, Any]) -> int:
    raw = run.get("attempt")
    if raw is None:
        raw = run.get("run_attempt")
    try:
        value = int(raw) if raw is not None else 1
    except (TypeError, ValueError):
        value = 1
    return max(1, value)


def is_runner_capacity_job(job: dict[str, Any]) -> bool:
    """Return True iff ``job`` was cancelled before acquiring a hosted runner."""
    if job.get("conclusion") != "cancelled":
        return False
    runner_id = job.get("runner_id")
    if runner_id is None:
        runner_id = job.get("runnerId")
    runner_name = job.get("runner_name")
    if runner_name is None:
        runner_name = job.get("runnerName")
    steps = job.get("steps") or []
    return (not runner_id) and (not str(runner_name or "").strip()) and len(steps) == 0


def extract_failures(
    jobs: list[dict[str, Any]],
    *,
    max_items: int = MAX_FAILURES,
) -> list[dict[str, str | None]]:
    """Return up to ``max_items`` ``{"job": ..., "step": ...}`` failure entries."""
    failures: list[dict[str, str | None]] = []
    for job in jobs:
        job_name = str(job.get("name") or "<unknown>")
        steps = job.get("steps") or []
        bad_steps = [
            str(step.get("name") or "<step>")
            for step in steps
            if step.get("conclusion") in _STEP_FAIL_CONCLUSIONS
        ]
        if bad_steps:
            failures.append({"job": job_name, "step": bad_steps[0]})
        elif job.get("conclusion") in _FAIL_CONCLUSIONS:
            failures.append({"job": job_name, "step": None})
        if len(failures) >= max_items:
            break
    return failures


def has_newer_run(run: dict[str, Any], all_runs: list[dict[str, Any]]) -> bool:
    """Return True if ``all_runs`` has a newer run on the same branch & workflow."""
    if not isinstance(run, dict):
        return False
    branch = str(run.get("headBranch") or run.get("head_branch") or "")
    if not branch:
        return False

    rid = _run_id(run)
    number = _run_number(run)
    created = _parse_iso(run.get("createdAt") or run.get("created_at"))
    wf_id = run.get("workflowDatabaseId")
    if wf_id is None:
        wf_id = run.get("workflow_id")
    wf_name = str(run.get("workflowName") or run.get("name") or "")

    for other in all_runs:
        if not isinstance(other, dict):
            continue
        other_id = _run_id(other)
        if rid is not None and other_id == rid:
            continue
        other_branch = str(other.get("headBranch") or other.get("head_branch") or "")
        if other_branch != branch:
            continue

        other_wf_id = other.get("workflowDatabaseId")
        if other_wf_id is None:
            other_wf_id = other.get("workflow_id")
        other_wf_name = str(other.get("workflowName") or other.get("name") or "")
        if wf_id is not None and other_wf_id is not None:
            if other_wf_id != wf_id:
                continue
        elif wf_name and other_wf_name and other_wf_name != wf_name:
            continue

        other_num = _run_number(other)
        if number is not None and other_num is not None:
            if other_num > number:
                return True
            continue
        other_created = _parse_iso(other.get("createdAt") or other.get("created_at"))
        if created is not None and other_created is not None and other_created > created:
            return True
    return False


def classify_attempt(
    jobs: list[dict[str, Any]] | None,
    *,
    status: str | None = None,
    conclusion: str | None = None,
    superseded: bool = False,
) -> tuple[str, list[dict[str, str | None]]]:
    """Classify a single workflow run attempt into one of :data:`CATEGORIES`."""
    if status is not None and status != "completed":
        return "running", []

    if jobs:
        if any(job.get("status") not in (None, "completed") for job in jobs):
            return "running", []

        failures = extract_failures(jobs)
        if failures:
            return "real-failure", failures

        if conclusion == "cancelled" and superseded:
            return "superseded", []

        non_ok = [job for job in jobs if job.get("conclusion") not in _OK_CONCLUSIONS]
        if not non_ok:
            if conclusion is None or conclusion in _OK_CONCLUSIONS:
                return "ok", []
            return "unknown", []

        if all(is_runner_capacity_job(job) for job in non_ok):
            return "runner-capacity", []

        if (
            conclusion in (None, "cancelled")
            and all(job.get("conclusion") == "cancelled" for job in non_ok)
            and superseded
        ):
            return "superseded", []

        return "unknown", []

    if conclusion in _OK_CONCLUSIONS:
        return "ok", []
    if conclusion == "cancelled" and superseded:
        return "superseded", []
    if conclusion == "startup_failure":
        return "real-failure", []
    return "unknown", []


def classify_runs(
    runs: list[dict[str, Any]],
    jobs_by_run_attempt: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Classify decoded ``gh run list`` entries using decoded job lists.

    ``jobs_by_run_attempt`` maps ``(run_id, attempt)`` to the list of job dicts
    returned by ``gh api repos/.../actions/runs/{id}/attempts/{attempt}/jobs``.
    """
    jobs_map = jobs_by_run_attempt or {}
    classified: list[dict[str, Any]] = []

    for run in runs:
        if not isinstance(run, dict):
            continue
        rid = _run_id(run)
        attempt = _run_attempt(run)
        status = run.get("status")
        conclusion = run.get("conclusion")
        superseded = has_newer_run(run, runs)

        latest_jobs: list[dict[str, Any]] | None = None
        if rid is not None:
            latest_jobs = jobs_map.get((rid, attempt))
        if latest_jobs is None and isinstance(run.get("jobs"), list):
            latest_jobs = run["jobs"]

        category, failures = classify_attempt(
            latest_jobs,
            status=status,
            conclusion=conclusion,
            superseded=superseded,
        )

        first_category: str | None = None
        if attempt > 1:
            first_jobs = jobs_map.get((rid, 1)) if rid is not None else None
            if first_jobs is not None:
                first_category, _ = classify_attempt(first_jobs, superseded=False)
            else:
                first_category = "unknown"

        classified.append({
            "id": rid,
            "number": _run_number(run),
            "workflow": str(run.get("workflowName") or run.get("name") or ""),
            "branch": str(run.get("headBranch") or run.get("head_branch") or ""),
            "event": str(run.get("event") or ""),
            "status": str(status or ""),
            "conclusion": conclusion,
            "created_at": run.get("createdAt") or run.get("created_at"),
            "updated_at": run.get("updatedAt") or run.get("updated_at"),
            "attempt": attempt,
            "reruns": attempt - 1,
            "category": category,
            "first_attempt_category": first_category,
            "failures": failures,
            "url": str(run.get("url") or run.get("html_url") or ""),
        })
    return classified


def summarize_branch(
    branch: str,
    classified_runs: list[dict[str, Any]],
    *,
    lang: str = "zh",
) -> dict[str, str]:
    """Compute the top summary line from the latest run of each workflow."""
    summary_texts = _texts(lang)["summary"]
    target_runs = [r for r in classified_runs if not branch or r.get("branch") == branch]
    if not target_runs:
        target_runs = list(classified_runs)

    label_branch = branch or (target_runs[0]["branch"] if target_runs else "main")
    if not target_runs:
        return {
            "branch": label_branch,
            "status": "empty",
            "text": summary_texts["empty"].format(branch=label_branch),
        }

    # Latest run per workflow (classified_runs is newest-first).
    latest_by_workflow: dict[str, dict[str, Any]] = {}
    for item in target_runs:
        wf = item.get("workflow") or ""
        if wf not in latest_by_workflow:
            latest_by_workflow[wf] = item

    latest_cats = [item["category"] for item in latest_by_workflow.values()]
    if "real-failure" in latest_cats:
        state = "real-failure"
    elif "runner-capacity" in latest_cats:
        state = "runner-capacity"
    elif "unknown" in latest_cats:
        state = "unknown"
    elif "running" in latest_cats:
        state = "running"
    elif all(cat == "ok" for cat in latest_cats):
        state = "green"
    else:
        state = "unknown"

    return {
        "branch": label_branch,
        "status": state,
        "text": summary_texts[state].format(branch=label_branch),
    }


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #

def _display_width(text: str) -> int:
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def format_classification(run: dict[str, Any]) -> str:
    """Format the classification column for one classified run."""
    category = run["category"]
    parts = [category]

    reruns = int(run.get("reruns") or 0)
    if reruns > 0:
        first_cat = run.get("first_attempt_category")
        if first_cat:
            parts.append(f"(rerun ×{reruns}, first: {first_cat})")
        else:
            parts.append(f"(rerun ×{reruns})")

    failures = run.get("failures") or []
    if category == "real-failure" and failures:
        formatted = [
            f"{item['job']} / {item['step']}" if item.get("step") else str(item["job"])
            for item in failures[:MAX_FAILURES]
        ]
        parts.append(f"[{'; '.join(formatted)}]")

    return " ".join(parts)


def render_ci(report: dict[str, Any], *, lang: str = "zh") -> str:
    """Render a classified CI report as human-readable text."""
    texts = _texts(lang)
    lines = [report["summary"]["text"]]
    runs = report.get("runs") or []
    if not runs:
        return "\n".join(lines)

    headers = texts["headers"]
    rows: list[tuple[str, ...]] = []
    for item in runs:
        conclusion = item.get("conclusion") or item.get("status") or "—"
        rows.append((
            _format_local_time(item.get("created_at")),
            item.get("workflow") or "—",
            item.get("branch") or "—",
            item.get("event") or "—",
            str(conclusion),
            format_classification(item),
        ))

    # Pad all columns except the last so lines have no trailing whitespace.
    widths = [
        max(_display_width(headers[col]), *(_display_width(row[col]) for row in rows))
        for col in range(len(headers) - 1)
    ]

    def fmt(cells: tuple[str, ...]) -> str:
        padded = [_pad(cells[col], widths[col]) for col in range(len(widths))]
        padded.append(cells[-1])
        return "  ".join(padded)

    lines.append(fmt(headers))
    lines.extend(fmt(row) for row in rows)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# gh orchestration (strictly read-only)
# --------------------------------------------------------------------------- #

def _call_gh_json(
    args: list[str],
    *,
    runner: GhRunner,
    lang: str = "zh",
    explicit_repo: bool = False,
) -> Any:
    errors = _texts(lang)["errors"]
    try:
        rc, stdout, stderr = runner(args)
    except FileNotFoundError as exc:
        raise AtbError(errors["gh_missing"]) from exc
    except subprocess.TimeoutExpired as exc:
        raise AtbError(errors["timeout"].format(detail=str(exc))) from exc
    except OSError as exc:
        raise AtbError(errors["gh_failed"].format(rc=2, detail=str(exc))) from exc

    if rc != 0:
        raise AtbError(
            _classify_gh_error(
                rc,
                stderr or stdout,
                lang=lang,
                explicit_repo=explicit_repo,
            )
        )

    text = stdout.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise AtbError(errors["bad_json"].format(detail=str(exc))) from exc


def _validate_repo(repo: str, *, lang: str) -> str:
    if not isinstance(repo, str):
        raise AtbError(_texts(lang)["errors"]["bad_repo"])
    cleaned = repo.strip()
    if not _REPO_SLUG_RE.fullmatch(cleaned):
        raise AtbError(_texts(lang)["errors"]["bad_repo"])
    owner, name = cleaned.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or owner.startswith("-") or name.startswith("-"):
        raise AtbError(_texts(lang)["errors"]["bad_repo"])
    return cleaned


def _validate_branch(branch: str, *, lang: str) -> str:
    if not isinstance(branch, str):
        raise AtbError("invalid --branch: must be a non-empty branch name" if lang == "en" else "无效的 --branch：必须为非空分支名")
    cleaned = branch.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.endswith(".")
        or ".." in cleaned
        or "@{" in cleaned
        or "//" in cleaned
        or any(
            ord(ch) < 0x20
            or 0x7F <= ord(ch) <= 0x9F
            or ch.isspace()
            or ch in "?#*[~^:\\"
            for ch in cleaned
        )
    ):
        raise AtbError(
            f"invalid --branch {branch!r}: must not be empty, start with '-', or contain whitespace/control/invalid ref characters"
            if lang == "en"
            else f"无效的 --branch {branch!r}：不能为空、以 '-' 开头或包含空白/控制/非法引用字符"
        )
    return cleaned


def _needs_latest_jobs(run: dict[str, Any]) -> bool:
    if run.get("status") != "completed":
        return False
    return run.get("conclusion") not in _OK_CONCLUSIONS


def _fetch_attempt_jobs(
    repo: str,
    run_id: int,
    attempt: int,
    *,
    runner: GhRunner,
    lang: str,
    explicit_repo: bool,
    allow_not_found: bool = False,
) -> list[dict[str, Any]] | None:
    path = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
    try:
        rc, stdout, stderr = runner(["api", path])
    except FileNotFoundError as exc:
        raise AtbError(_texts(lang)["errors"]["gh_missing"]) from exc
    except subprocess.TimeoutExpired as exc:
        raise AtbError(
            _texts(lang)["errors"]["timeout"].format(detail=str(exc))
        ) from exc
    except OSError as exc:
        raise AtbError(
            _texts(lang)["errors"]["gh_failed"].format(rc=2, detail=str(exc))
        ) from exc

    if rc != 0:
        combined = stderr or stdout
        if allow_not_found and "404" in combined:
            return None
        raise AtbError(
            _classify_gh_error(rc, combined, lang=lang, explicit_repo=explicit_repo)
        )

    text = stdout.strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AtbError(
            _texts(lang)["errors"]["bad_json"].format(detail=str(exc))
        ) from exc
    if isinstance(payload, dict):
        jobs = payload.get("jobs")
        return jobs if isinstance(jobs, list) else []
    if isinstance(payload, list):
        return payload
    return []


def fetch_ci_report(
    *,
    repo: str | None = None,
    branch: str | None = None,
    limit: int = 10,
    lang: str = "zh",
    runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Fetch and classify recent CI runs using ``runner`` (default :func:`run_gh`)."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise AtbError(_texts(lang)["errors"]["bad_limit"])

    active_runner = runner or run_gh
    explicit_repo = repo is not None
    resolved_repo = _validate_repo(repo, lang=lang) if repo is not None else None
    resolved_branch = _validate_branch(branch, lang=lang) if branch is not None else None

    if resolved_repo is None or resolved_branch is None:
        view_args = ["repo", "view"]
        if resolved_repo is not None:
            view_args.append(resolved_repo)
        view_args.extend(["--json", "nameWithOwner,defaultBranchRef"])
        repo_info = _call_gh_json(
            view_args,
            runner=active_runner,
            lang=lang,
            explicit_repo=explicit_repo,
        )
        if not isinstance(repo_info, dict):
            raise AtbError(
                _texts(lang)["errors"]["bad_json"].format(detail="expected object")
            )
        raw_repo = repo_info.get("nameWithOwner")
        if raw_repo is None or raw_repo == "":
            raw_repo = resolved_repo
        if not raw_repo:
            raise AtbError(_texts(lang)["errors"]["not_git_repo"])
        resolved_repo = _validate_repo(raw_repo, lang=lang)
        if resolved_branch is None:
            default_ref = repo_info.get("defaultBranchRef")
            default_name = default_ref.get("name") if isinstance(default_ref, dict) else None
            resolved_branch = _validate_branch(
                "main" if default_name is None or default_name == "" else default_name,
                lang=lang,
            )

    list_args = [
        "run",
        "list",
        "--repo",
        resolved_repo,
        "--branch",
        resolved_branch,
        "--limit",
        str(limit),
        "--json",
        _RUN_LIST_FIELDS,
    ]
    raw_runs = _call_gh_json(
        list_args,
        runner=active_runner,
        lang=lang,
        explicit_repo=explicit_repo,
    )
    if not isinstance(raw_runs, list):
        raise AtbError(
            _texts(lang)["errors"]["bad_json"].format(detail="expected list")
        )
    runs = [item for item in raw_runs if isinstance(item, dict)]

    jobs_by_run_attempt: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for run in runs:
        rid = _run_id(run)
        if rid is None:
            continue
        attempt = _run_attempt(run)
        if attempt > 1:
            first_jobs = _fetch_attempt_jobs(
                resolved_repo,
                rid,
                1,
                runner=active_runner,
                lang=lang,
                explicit_repo=explicit_repo,
                allow_not_found=True,
            )
            if first_jobs is not None:
                jobs_by_run_attempt[(rid, 1)] = first_jobs
        if _needs_latest_jobs(run):
            if (rid, attempt) not in jobs_by_run_attempt:
                latest_jobs = _fetch_attempt_jobs(
                    resolved_repo,
                    rid,
                    attempt,
                    runner=active_runner,
                    lang=lang,
                    explicit_repo=explicit_repo,
                    allow_not_found=False,
                )
                if latest_jobs is not None:
                    jobs_by_run_attempt[(rid, attempt)] = latest_jobs

    classified = classify_runs(runs, jobs_by_run_attempt)
    summary = summarize_branch(resolved_branch, classified, lang=lang)
    return {
        "repo": resolved_repo,
        "branch": resolved_branch,
        "limit": limit,
        "summary": summary,
        "runs": classified,
    }


def cmd_ci(args: argparse.Namespace) -> int:
    """CLI handler for ``atb ci``."""
    report = fetch_ci_report(
        repo=args.repo,
        branch=args.branch,
        limit=args.limit,
        lang=args.lang,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_ci(report, lang=args.lang))
    return 0
