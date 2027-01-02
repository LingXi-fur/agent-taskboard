"""Parse peer-review verdict Markdown files for ``atb done --reviewed``.

A verdict file (such as ``R7.md``) holds one section per reviewed task, e.g.::

    ## T052：some title

    - **分支**：`agent/branch`（审前提交 `c03615e` → 审后提交 `f10fb0f`）
    - **结论**：已小修可合并

This module locates the section for a given task id, checks whether the verdict
field says the task is mergeable (and does not call for rework), and extracts
the post-review commit hash when present.  Single-task verdict files that name
only that task in a level-1 heading (with no per-task sub-sections) are also
accepted; level-1 headings that list multiple tasks without per-task sections
are rejected.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .errors import AtbError, CheckError

_MAX_VERDICT_BYTES = 1024 * 1024

_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^(?:---+|\*\*\*+|___+)\s*$")
_TASK_ID_SPLIT_RE = re.compile(r"^([A-Za-z]+(?:[-_][A-Za-z]+)*[-_]?)(\d+)$")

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
    r"([0-9a-fA-F]{7,64})"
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


def _task_id_token_pattern(task_id: str) -> str:
    """Return a regex fragment matching any task id sharing ``task_id``'s prefix."""
    match = _TASK_ID_SPLIT_RE.match(task_id)
    if match:
        return rf"{re.escape(match.group(1))}\d+"
    return re.escape(task_id)


def _compile_task_id_token_re(task_id: str) -> re.Pattern[str]:
    token = _task_id_token_pattern(task_id)
    return re.compile(
        rf"(?<![A-Za-z0-9_]){token}(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )


def _find_task_ids(text: str, token_re: re.Pattern[str]) -> list[str]:
    """Return distinct task-id tokens in ``text`` in first-seen order."""
    seen: set[str] = set()
    found: list[str] = []
    for match in token_re.finditer(text):
        token = match.group(0)
        key = token.upper()
        if key not in seen:
            seen.add(key)
            found.append(token)
    return found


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


def _compile_any_task_heading_body_re(task_id: str) -> re.Pattern[str]:
    token = _task_id_token_pattern(task_id)
    return re.compile(
        rf"^(?:\d+[.)、]\s*)?"
        rf"(?:(?:任务|task)\s+)?"
        rf"[*_`]*"
        rf"{token}"
        rf"(?![A-Za-z0-9_])"
        rf"[*_`]*"
        rf"(?:$|[\s：:（(—–\-/|、,，])",
        re.IGNORECASE,
    )


def _other_task_subsection_indices(
    lines: list[str],
    target_key: str,
    token_re: re.Pattern[str],
) -> set[int]:
    """Return line indices inside level>=2 subsections naming another task id."""
    excluded: set[int] = set()
    skip_level: int | None = None
    non_fence = dict(_iter_non_fence_lines(lines))
    for idx, line in enumerate(lines):
        if idx in non_fence:
            h_match = _HEADING_RE.match(line)
            if h_match:
                level = len(h_match.group(1))
                if skip_level is not None and level <= skip_level:
                    skip_level = None
                if level >= 2 and skip_level is None:
                    sub_ids = _find_task_ids(h_match.group(2).strip(), token_re)
                    if any(tid.upper() != target_key for tid in sub_ids):
                        skip_level = level
        if skip_level is not None:
            excluded.add(idx)
    return excluded


def _compile_plain_header_re(task_id: str) -> re.Pattern[str]:
    tid = re.escape(task_id)
    return re.compile(
        rf"^(?:\*\*|__|`)?{tid}(?![A-Za-z0-9_])(?:\*\*|__|`)?\s*[：:]",
        re.IGNORECASE,
    )


def _compile_any_plain_header_re(task_id: str) -> re.Pattern[str]:
    token = _task_id_token_pattern(task_id)
    return re.compile(
        rf"^(?:\*\*|__|`)?{token}(?![A-Za-z0-9_])(?:\*\*|__|`)?\s*[：:]",
        re.IGNORECASE,
    )


def extract_task_section(text: str, task_id: str) -> tuple[str, str] | None:
    """Locate the section for ``task_id`` and return ``(heading_line, section_text)``.

    Matches headings such as ``## T052`` / ``## T052：...`` / ``### T052: ...``
    first, then level-1 ``# T052`` headings, and finally standalone ``T052：...``
    header lines.

    When the file contains no per-task section headings at all, a single-task
    file whose level-1 heading mentions only ``task_id`` (e.g. ``# 审查结论 R14：
    atb T065 ...``) treats the whole file as that task's section.  If level-1
    headings mention multiple task ids without per-task sections, raises
    :class:`CheckError` asking the reviewer to split by task.  Returns ``None``
    when no matching section exists.
    """
    if not task_id:
        return None
    lines = _normalize_lines(text)
    heading_body_re = _compile_heading_body_re(task_id)
    plain_header_re = _compile_plain_header_re(task_id)
    any_task_heading_body_re = _compile_any_task_heading_body_re(task_id)
    any_plain_header_re = _compile_any_plain_header_re(task_id)
    token_re = _compile_task_id_token_re(task_id)

    sub_heading_match: tuple[int, int] | None = None
    h1_match: tuple[int, int] | None = None
    plain_match: int | None = None
    has_task_section_heading = False
    h1_headings: list[tuple[int, list[str]]] = []

    for idx, line in _iter_non_fence_lines(lines):
        h_match = _HEADING_RE.match(line)
        if h_match:
            level = len(h_match.group(1))
            title = h_match.group(2).strip()
            if level >= 2:
                if any_task_heading_body_re.match(title):
                    has_task_section_heading = True
                if sub_heading_match is None and heading_body_re.match(title):
                    sub_heading_match = (idx, level)
            else:
                ids_in_title = _find_task_ids(title, token_re)
                h1_headings.append((idx, ids_in_title))
                if (
                    h1_match is None
                    and len(ids_in_title) <= 1
                    and heading_body_re.match(title)
                ):
                    h1_match = (idx, level)
        else:
            if any_plain_header_re.match(line):
                has_task_section_heading = True
            if plain_match is None and plain_header_re.match(line):
                plain_match = idx

    if sub_heading_match is not None:
        start, level = sub_heading_match
    elif h1_match is not None and not has_task_section_heading:
        start, level = h1_match
    elif plain_match is not None:
        start, level = plain_match, 0
    else:
        if has_task_section_heading:
            return None
        target_key = task_id.upper()
        all_h1_ids: list[str] = []
        seen_h1_keys: set[str] = set()
        target_h1_idx: int | None = None
        for h1_idx, ids_in_title in h1_headings:
            for tid in ids_in_title:
                key = tid.upper()
                if key not in seen_h1_keys:
                    seen_h1_keys.add(key)
                    all_h1_ids.append(tid)
                if key == target_key and target_h1_idx is None:
                    target_h1_idx = h1_idx
        if target_h1_idx is None:
            return None
        if len(all_h1_ids) > 1:
            listed = ", ".join(all_h1_ids)
            raise CheckError(
                f"verdict file lists multiple tasks ({listed}) in its level-1 "
                f"heading without per-task sections; 请按任务分段（如 ## {task_id}）"
            )
        heading_line = lines[target_h1_idx].strip()
        excluded = _other_task_subsection_indices(lines, target_key, token_re)
        section_lines = [
            lines[target_h1_idx],
            *(
                line
                for idx, line in enumerate(lines)
                if idx != target_h1_idx and idx not in excluded
            ),
        ]
        return heading_line, "\n".join(section_lines)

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
            if h_match or _HR_RE.match(line) or any_plain_header_re.match(line):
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
    raw_path = str(path)
    if not raw_path:
        raise AtbError(f"verdict file not found: {path}")
    try:
        resolved = Path(path).expanduser()
    except (OSError, ValueError, RuntimeError) as exc:
        raise AtbError(f"cannot read verdict file {path}: {exc}") from exc
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(resolved, flags)
    except FileNotFoundError as exc:
        raise AtbError(f"verdict file not found: {path}") from exc
    except IsADirectoryError as exc:
        raise AtbError(f"verdict path is not a file: {path}") from exc
    except PermissionError as exc:
        try:
            is_dir = resolved.is_dir()
        except OSError:
            is_dir = False
        if is_dir:
            raise AtbError(f"verdict path is not a file: {path}") from exc
        raise AtbError(f"cannot read verdict file {path}: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise AtbError(f"cannot read verdict file {path}: {exc}") from exc
    handle = None
    try:
        try:
            info = os.fstat(fd)
        except OSError as exc:
            raise AtbError(f"cannot read verdict file {path}: {exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise AtbError(f"verdict path is not a file: {path}")
        if info.st_size > _MAX_VERDICT_BYTES:
            raise AtbError(
                f"verdict file {path} is too large (limit {_MAX_VERDICT_BYTES} bytes)"
            )
        handle = os.fdopen(fd, "rb")
    finally:
        if handle is None:
            os.close(fd)
    try:
        with handle:
            raw = handle.read(_MAX_VERDICT_BYTES + 1)
    except OSError as exc:
        raise AtbError(f"cannot read verdict file {path}: {exc}") from exc
    if len(raw) > _MAX_VERDICT_BYTES:
        raise AtbError(
            f"verdict file {path} is too large (limit {_MAX_VERDICT_BYTES} bytes)"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AtbError(
            f"verdict file {path} is not valid UTF-8: {exc}"
        ) from exc
    return parse_verdict(text, task_id)
