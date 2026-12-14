"""Parse peer-review verdict Markdown files for ``atb done --reviewed``.

A verdict file (such as ``R7.md``) holds one section per reviewed task, e.g.::

    ## T052：some title

    - **分支**：`agent/branch`（审前提交 `c03615e` → 审后提交 `f10fb0f`）
    - **结论**：已小修可合并

This module locates the section for a given task id, checks whether the verdict
field says the task is mergeable (and does not call for rework), and extracts
the post-review commit hash when present.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .errors import AtbError

_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^(?:---+|\*\*\*+|___+)\s*$")
_PLAIN_TASK_HEADER_RE = re.compile(
    r"^(?:\*\*|__|`)?[A-Za-z]+\d+(?:\*\*|__|`)?\s*[：:]"
)

_VERDICT_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?"
    r"(?:\*\*|__)?\s*"
    r"(?:结论|审查结论|verdict|conclusion)"
    r"\s*(?:(?:\*\*|__)\s*[：:]|[：:]\s*(?:\*\*|__)?)"
    r"\s*(.*?)\s*$",
    re.IGNORECASE,
)

_POST_COMMIT_RE = re.compile(
    r"(?:审后提交|post-review\s+commit|reviewed\s+commit)"
    r"\s*(?:\*\*|__)?\s*[：:=]?\s*(?:\*\*|__)?\s*"
    r"[`'\"]?"
    r"([0-9a-fA-F]{7,40})"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_ZH_MERGEABLE_RE = re.compile(r"(?<!不)(?<!未)(?<!非)可合并")
_EN_MERGEABLE_RE = re.compile(r"\bmergeable\b", re.IGNORECASE)
_EN_REJECT_RE = re.compile(
    r"\b(?:needs?\s+rework|rework\s+required|not\s+mergeable|"
    r"unmergeable|non[- ]mergeable|do\s+not\s+merge)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VerdictResult:
    """Parsed review verdict for a single task."""

    task_id: str
    found: bool
    mergeable: bool
    verdict_line: str = ""
    verdict_value: str = ""
    post_commit: str | None = None
    heading_line: str = ""


def _normalize_lines(text: str) -> list[str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _iter_non_fence_lines(lines: list[str]):
    """Yield ``(index, line)`` pairs outside fenced Markdown code blocks."""
    fence_char: str | None = None
    fence_len = 0
    for idx, line in enumerate(lines):
        if fence_char is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                token = match.group(1)
                fence_char = token[0]
                fence_len = len(token)
                continue
            yield idx, line
        else:
            stripped = line.lstrip()
            if (
                stripped.startswith(fence_char * fence_len)
                and stripped.rstrip() == fence_char * len(stripped.rstrip())
            ):
                fence_char = None
                fence_len = 0


def _compile_heading_body_re(task_id: str) -> re.Pattern[str]:
    tid = re.escape(task_id)
    return re.compile(
        rf"^(?:\d+[.)、]\s*)?"
        rf"(?:(?:任务|task)\s+)?"
        rf"[*_`]*"
        rf"{tid}"
        rf"(?![A-Za-z0-9_])"
        rf"[*_`]*"
        rf"(?:$|[\s：:（(—–\-/|])",
        re.IGNORECASE,
    )


def _compile_plain_header_re(task_id: str) -> re.Pattern[str]:
    tid = re.escape(task_id)
    return re.compile(
        rf"^(?:\*\*|__|`)?{tid}(?![A-Za-z0-9_])(?:\*\*|__|`)?\s*[：:]",
        re.IGNORECASE,
    )


def extract_task_section(text: str, task_id: str) -> tuple[str, str] | None:
    """Locate the section for ``task_id`` and return ``(heading_line, section_text)``.

    Matches headings such as ``## T052`` / ``## T052：...`` / ``### T052: ...``
    first, then level-1 ``# T052`` headings, and finally standalone ``T052：...``
    header lines.  Returns ``None`` when no matching section exists.
    """
    if not task_id:
        return None
    lines = _normalize_lines(text)
    heading_body_re = _compile_heading_body_re(task_id)
    plain_header_re = _compile_plain_header_re(task_id)

    sub_heading_match: tuple[int, int] | None = None
    h1_match: tuple[int, int] | None = None
    plain_match: int | None = None

    for idx, line in _iter_non_fence_lines(lines):
        h_match = _HEADING_RE.match(line)
        if h_match:
            level = len(h_match.group(1))
            title = h_match.group(2).strip()
            if heading_body_re.match(title):
                if level >= 2 and sub_heading_match is None:
                    sub_heading_match = (idx, level)
                elif level == 1 and h1_match is None:
                    h1_match = (idx, level)
        elif plain_match is None and plain_header_re.match(line):
            plain_match = idx

    if sub_heading_match is not None:
        start, level = sub_heading_match
    elif h1_match is not None:
        start, level = h1_match
    elif plain_match is not None:
        start, level = plain_match, 0
    else:
        return None

    end = len(lines)
    for idx, line in _iter_non_fence_lines(lines):
        if idx <= start:
            continue
        h_match = _HEADING_RE.match(line)
        if level > 0:
            if h_match and len(h_match.group(1)) <= level:
                end = idx
                break
        else:
            if h_match or _HR_RE.match(line) or _PLAIN_TASK_HEADER_RE.match(line):
                end = idx
                break

    heading_line = lines[start].strip()
    section_text = "\n".join(lines[start:end])
    return heading_line, section_text


def extract_verdict_line(section_text: str) -> tuple[str, str] | None:
    """Return ``(raw_line, value)`` for the verdict field in ``section_text``."""
    lines = _normalize_lines(section_text)
    fallback: tuple[str, str] | None = None
    for idx, line in _iter_non_fence_lines(lines):
        if idx == 0:
            continue
        match = _VERDICT_LINE_RE.match(line)
        if not match:
            continue
        pair = (line.strip(), match.group(1).strip())
        if not line.startswith((" ", "\t")):
            return pair
        if fallback is None:
            fallback = pair
    return fallback


def is_verdict_mergeable(value: str) -> bool:
    """Return ``True`` only when ``value`` approves merging without rework."""
    cleaned = re.sub(r"[*`]", "", value).strip()
    if not cleaned:
        return False
    if "需返工" in cleaned:
        return False
    if _EN_REJECT_RE.search(cleaned):
        return False
    if _ZH_MERGEABLE_RE.search(cleaned):
        return True
    if _EN_MERGEABLE_RE.search(cleaned):
        return True
    return False


def extract_post_commit(section_text: str) -> str | None:
    """Extract the post-review commit hash (``审后提交``) from ``section_text``."""
    lines = _normalize_lines(section_text)
    for _, line in _iter_non_fence_lines(lines):
        match = _POST_COMMIT_RE.search(line)
        if match:
            return match.group(1)
    return None


def format_reviewed_ref(verdict_path: str, post_commit: str | None) -> str:
    """Format the ``reviewed`` sheet header value as ``path#hash`` or ``path``."""
    if post_commit:
        return f"{verdict_path}#{post_commit}"
    return verdict_path


def parse_verdict(text: str, task_id: str) -> VerdictResult:
    """Parse ``text`` and return the :class:`VerdictResult` for ``task_id``."""
    located = extract_task_section(text, task_id)
    if located is None:
        return VerdictResult(task_id=task_id, found=False, mergeable=False)

    heading_line, section_text = located
    post_commit = extract_post_commit(section_text)
    verdict = extract_verdict_line(section_text)
    if verdict is None:
        return VerdictResult(
            task_id=task_id,
            found=True,
            mergeable=False,
            post_commit=post_commit,
            heading_line=heading_line,
        )

    verdict_line, verdict_value = verdict
    return VerdictResult(
        task_id=task_id,
        found=True,
        mergeable=is_verdict_mergeable(verdict_value),
        verdict_line=verdict_line,
        verdict_value=verdict_value,
        post_commit=post_commit,
        heading_line=heading_line,
    )


def parse_verdict_file(path: str | Path, task_id: str) -> VerdictResult:
    """Read a verdict Markdown file and parse the verdict for ``task_id``."""
    resolved = Path(path).expanduser()
    if not resolved.exists():
        raise AtbError(f"verdict file not found: {path}")
    if not resolved.is_file():
        raise AtbError(f"verdict path is not a file: {path}")
    try:
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise AtbError(
            f"verdict file {path} is not valid UTF-8: {exc}"
        ) from exc
    except OSError as exc:
        raise AtbError(f"cannot read verdict file {path}: {exc}") from exc
    return parse_verdict(text, task_id)
