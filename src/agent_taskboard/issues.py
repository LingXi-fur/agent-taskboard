"""Read-only GitHub Issue bridge (``atb new --from-issue``).

Fetches a GitHub issue via the local ``gh`` CLI, parses issue references in
common formats, extracts Markdown acceptance checkboxes, and renders a clean
task-sheet body in English or Chinese.

Every subprocess invocation goes through :func:`run_gh` so tests never spawn
``gh`` or touch the network.  Only read-only ``gh`` commands are ever invoked.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .errors import AtbError
from .sheet import scan_markdown

_ISSUE_FIELDS = "number,title,body,labels,url,state"

#: Positive integer issue number (ASCII digits only, no leading zeros).
_ISSUE_NUMBER_RE = re.compile(r"\A[1-9][0-9]*\Z")
#: GitHub ``owner/repo`` slug (ASCII letters, digits, ``_``, ``.``, ``-``).
_REPO_SLUG_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")

_UNCHECKED_TASK_RE = re.compile(r"^\s*[-*+]\s+\[\s\]\s+(.+?)\s*$")

MAX_ACCEPTANCE_ITEMS = 12
MAX_EXCERPT_CHARS = 2000

_GH_MISSING_MSG = (
    "gh CLI not found; install GitHub CLI (https://cli.github.com/) first"
)

_AUTH_MARKERS = (
    "gh auth login",
    "not logged into",
    "bad credentials",
    "http 401",
    "requires authentication",
    "authentication failed",
)

_NOT_GIT_MARKERS = (
    "not a git repository",
    "none of the git remotes configured for this repository",
    "could not determine base repository",
    "no git remotes found",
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


# --------------------------------------------------------------------------- #
# Subprocess seam (read-only)
# --------------------------------------------------------------------------- #

def run_gh(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 20,
) -> tuple[int, str, str]:
    """Run ``gh`` with ``args`` and return ``(returncode, stdout, stderr)``.

    This is the sole subprocess entry point in this module so tests can
    replace it without invoking ``gh`` or accessing the network.
    """
    try:
        proc = subprocess.run(
            ["gh", *args],
            cwd=str(cwd) if cwd is not None else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AtbError(_GH_MISSING_MSG) from exc
    except subprocess.TimeoutExpired as exc:
        raise AtbError(f"gh command timed out after {timeout}s") from exc
    except OSError as exc:
        raise AtbError(f"failed to run gh CLI: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


# --------------------------------------------------------------------------- #
# Issue reference parsing & validation
# --------------------------------------------------------------------------- #

def _validate_number(raw: str) -> str:
    if not _ISSUE_NUMBER_RE.fullmatch(raw):
        raise AtbError(
            f"invalid issue number {raw!r}; expected a positive integer"
        )
    return raw


def _validate_repo(raw: str) -> str:
    if not isinstance(raw, str):
        raise AtbError("repo must be a string in 'owner/repo' format")
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in raw):
        raise AtbError(
            f"invalid repository {raw!r}; expected 'owner/repo'"
        )
    cleaned = raw.strip()
    if not _REPO_SLUG_RE.fullmatch(cleaned) or cleaned.startswith("-"):
        raise AtbError(
            f"invalid repository {raw!r}; expected 'owner/repo'"
        )
    owner, name = cleaned.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or owner.startswith("-") or name.startswith("-"):
        raise AtbError(
            f"invalid repository {raw!r}; expected 'owner/repo'"
        )
    return cleaned


def parse_issue_ref(raw: str) -> tuple[str, str | None]:
    """Parse a GitHub issue reference into ``(number, repo)``.

    Accepted formats:

    - ``"42"`` or ``"#42"`` → ``("42", None)``
    - ``"owner/repo#42"`` → ``("42", "owner/repo")``
    - ``"https://github.com/owner/repo/issues/42"`` (optional trailing slash,
      query string, or fragment) → ``("42", "owner/repo")``

    Raises :class:`AtbError` for any malformed or unsafe input.
    """
    if not isinstance(raw, str):
        raise AtbError("issue reference must be a string")
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in raw):
        raise AtbError(f"invalid issue reference {raw!r}")
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text):
        raise AtbError(f"invalid issue reference {raw!r}")

    if "://" in text:
        parsed = urlparse(text)
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() != "github.com"
            or parsed.params
        ):
            raise AtbError(
                f"invalid GitHub issue URL {raw!r}; "
                "expected 'https://github.com/owner/repo/issues/<number>'"
            )
        path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
        parts = path.split("/")
        if len(parts) != 5 or parts[0] != "" or parts[3] != "issues":
            raise AtbError(
                f"invalid GitHub issue URL {raw!r}; "
                "expected 'https://github.com/owner/repo/issues/<number>'"
            )
        repo = _validate_repo(f"{parts[1]}/{parts[2]}")
        number = _validate_number(parts[4])
        return number, repo

    if "#" in text and not text.startswith("#"):
        repo_part, _, num_part = text.partition("#")
        repo = _validate_repo(repo_part)
        number = _validate_number(num_part)
        return number, repo

    num_part = text[1:] if text.startswith("#") else text
    number = _validate_number(num_part)
    return number, None


# --------------------------------------------------------------------------- #
# Fetching via gh (read-only)
# --------------------------------------------------------------------------- #

_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x9b[0-9;?]*[ -/]*[@-~]|\x1b[@-_]"
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b"
    r"|(?i:\bauthorization\s*:\s*(?:bearer|token|basic)\s+\S+)"
    r"|(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{6,})"
    r'|(?i:(?<![A-Za-z0-9_-])(?:[A-Za-z0-9_-]{0,32}[_-])?token["\']?(?:\s*[:=]\s*|\s+)["\']?(?:(?=[A-Za-z0-9._~+/=-]*[0-9_+/=-])[A-Za-z0-9._~+/=-]{8,}|[A-Za-z0-9._~+/=-]{20,})["\']?)'
)


def _clean_single_line(value: Any) -> str:
    raw = str(value or "")
    cleaned = _ANSI_RE.sub("", raw)
    cleaned = re.sub(r"[\r\n\x00-\x1f\x7f-\x9f]+", " ", cleaned)
    return cleaned.strip()


def _first_error_line(text: str) -> str:
    for line in re.split(r"\r\n|\n|\r", text):
        cleaned = _ANSI_RE.sub("", line)
        cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", cleaned)
        cleaned = _SECRET_TOKEN_RE.sub("[redacted]", cleaned).strip()
        if cleaned:
            return cleaned[:200]
    return ""


def _classify_gh_error(
    rc: int,
    stderr: str,
    *,
    explicit_repo: bool = False,
) -> str:
    lower = stderr.lower()
    detail = _first_error_line(stderr) or f"exit {rc}"

    if rc == 4 or any(marker in lower for marker in _AUTH_MARKERS):
        return "gh is not authenticated; run 'gh auth login' first"
    if (not explicit_repo) and any(marker in lower for marker in _NOT_GIT_MARKERS):
        return (
            "not inside a GitHub git repository; pass 'owner/repo#N', "
            "a GitHub issue URL, or --repo OWNER/NAME"
        )
    if any(marker in lower for marker in _NETWORK_MARKERS):
        return f"cannot reach GitHub (check your network): {detail}"
    return f"gh command failed (exit {rc}): {detail}"


def sanitize_issue_error(exc: Exception) -> str:
    """Return a transport-safe error message without raw ``gh`` stderr/diagnostics."""
    msg = str(exc).strip() or "failed to fetch GitHub issue"
    if msg.startswith("gh command failed"):
        return "failed to fetch GitHub issue via gh CLI"
    if msg.startswith("cannot reach GitHub"):
        return "cannot reach GitHub (check your network)"
    if msg.startswith("failed to run gh CLI"):
        return "failed to run gh CLI"
    if msg.startswith("gh returned invalid JSON"):
        return "gh returned invalid JSON"
    return msg


def fetch_issue(
    ref: str,
    *,
    repo: str | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Fetch a GitHub issue with read-only ``gh issue view`` and normalize it."""
    number_str, ref_repo = parse_issue_ref(ref)
    target_repo: str | None = _validate_repo(repo) if repo is not None else ref_repo

    gh_args = [
        "issue",
        "view",
        number_str,
        "--json",
        _ISSUE_FIELDS,
    ]
    if target_repo is not None:
        gh_args.extend(["-R", target_repo])

    try:
        rc, stdout, stderr = run_gh(gh_args, cwd=cwd)
    except FileNotFoundError as exc:
        raise AtbError(_GH_MISSING_MSG) from exc
    except subprocess.TimeoutExpired as exc:
        raise AtbError(f"gh command timed out after {exc.timeout}s") from exc
    except OSError as exc:
        raise AtbError(f"failed to run gh CLI: {exc}") from exc

    if rc != 0:
        raise AtbError(
            _classify_gh_error(
                rc,
                stderr or stdout,
                explicit_repo=target_repo is not None,
            )
        )

    text = stdout.strip()
    if not text:
        raise AtbError("gh returned invalid JSON: empty output")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AtbError(f"gh returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise AtbError("gh returned invalid JSON: expected object")

    raw_number = payload.get("number")
    if isinstance(raw_number, int) and not isinstance(raw_number, bool) and raw_number > 0:
        issue_number = raw_number
    else:
        issue_number = int(number_str)

    raw_labels = payload.get("labels")
    labels: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, dict):
                name = _clean_single_line(item.get("name"))
            elif isinstance(item, str):
                name = _clean_single_line(item)
            else:
                name = ""
            if name and name not in labels:
                labels.append(name)

    canonical_ref = (
        f"{target_repo}#{issue_number}" if target_repo else f"#{issue_number}"
    )
    return {
        "number": issue_number,
        "ref": canonical_ref,
        "title": _clean_single_line(payload.get("title")),
        "body": str(payload.get("body") or ""),
        "labels": labels,
        "url": _clean_single_line(payload.get("url")),
        "state": _clean_single_line(payload.get("state")),
        "repo": target_repo,
    }


# --------------------------------------------------------------------------- #
# Body parsing & task-sheet rendering
# --------------------------------------------------------------------------- #

def extract_acceptance_items(body: str) -> list[str]:
    """Extract unchecked Markdown task-list lines (deduplicated, trimmed, max 12)."""
    if not body:
        return []

    items: list[str] = []
    seen: set[str] = set()

    for row in scan_markdown(body):
        if row.fenced:
            continue
        match = _UNCHECKED_TASK_RE.match(row.text)
        if not match:
            continue
        cleaned = _clean_single_line(match.group(1))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
            if len(items) >= MAX_ACCEPTANCE_ITEMS:
                break

    return items


def _open_fence(text: str) -> str | None:
    """Return the active opening fence marker if ``text`` leaves a fenced block open."""
    rows = list(scan_markdown(text))
    if not rows:
        return None
    return rows[-1].open_fence or None


def _clean_excerpt(body: str, *, max_chars: int = MAX_EXCERPT_CHARS) -> str:
    """Collapse excessive blank lines and cap ``body`` to ``max_chars``."""
    if not body or max_chars <= 0:
        return ""

    text = body.replace("\r\n", "\n").replace("\r", "\n")
    collapsed: list[str] = []
    prev_blank = False
    for line in text.split("\n"):
        if not line.strip():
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

    cleaned = "\n".join(collapsed)
    if not cleaned:
        return ""
    if len(cleaned) <= max_chars:
        dangling = _open_fence(cleaned)
        if dangling is None:
            return cleaned
        closed = f"{cleaned}\n{dangling}"
        if len(closed) <= max_chars:
            return closed

    budget = max(0, max_chars - 1)
    while True:
        candidate = cleaned[:budget].rstrip()
        if not candidate:
            return "…" if max_chars >= 1 else ""
        active = _open_fence(candidate)
        if active is None:
            return f"{candidate}…"
        closing = f"\n{active}\n…"
        if len(candidate) + len(closing) <= max_chars:
            return f"{candidate}{closing}"
        next_budget = max(0, max_chars - len(closing))
        if next_budget >= budget:
            next_budget = budget - 1
        budget = next_budget


def _is_zh(lang: str) -> bool:
    return str(lang).lower().startswith("zh")


def render_issue_body(issue: dict[str, Any], *, lang: str = "en") -> str:
    """Render a task-sheet Markdown body from a normalized ``issue`` dict."""
    zh = _is_zh(lang)
    url = _clean_single_line(issue.get("url"))
    number = issue.get("number")
    ref = _clean_single_line(issue.get("ref"))
    if not ref and isinstance(number, int) and not isinstance(number, bool):
        ref = f"#{number}"
    source_display = url or ref

    raw_labels = issue.get("labels") or []
    labels: list[str] = []
    for label in raw_labels:
        if isinstance(label, str):
            clean_label = _clean_single_line(label)
            if clean_label:
                labels.append(clean_label)
    raw_body = str(issue.get("body") or "")
    excerpt = _clean_excerpt(raw_body)

    context_lines = ["## 背景" if zh else "## Context", ""]
    if source_display:
        context_lines.append(
            f"来源 Issue：{source_display}"
            if zh
            else f"Source issue: {source_display}"
        )
    if labels:
        context_lines.append(
            f"标签：{', '.join(labels)}"
            if zh
            else f"Labels: {', '.join(labels)}"
        )
    if excerpt:
        if source_display or labels:
            context_lines.append("")
        context_lines.append(excerpt)

    items = extract_acceptance_items(raw_body)
    acceptance_lines = ["## 验收" if zh else "## Acceptance", ""]
    if items:
        acceptance_lines.extend(f"- [ ] {item}" for item in items)
    elif ref:
        acceptance_lines.append(
            f"- [ ] 解决 {ref} 并通过测试"
            if zh
            else f"- [ ] Resolve {ref} and pass test suite"
        )
    else:
        acceptance_lines.append(
            "- [ ] 解决该 Issue 并通过测试"
            if zh
            else "- [ ] Resolve issue and pass test suite"
        )

    return "\n".join(context_lines) + "\n\n" + "\n".join(acceptance_lines) + "\n"
