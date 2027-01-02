"""Task-sheet parsing and serialization (TOML header + Markdown body).

A task sheet looks like::

    +++
    id = "T001"
    title = "Skeleton"
    status = "todo"
    +++

    ## 背景
    ...

The ``+++`` fence encloses a small TOML table; everything after the closing
fence is the Markdown body.  ``tomllib`` can only read TOML, so serialization
is done with a small hand-written TOML writer that supports the value types a
task sheet can contain.

Parsing accepts both LF and CRLF line endings (a leading UTF-8 BOM is also
tolerated); ``dump`` *always* emits LF (``\\n``) regardless of the input, and
never emits a BOM.  Unknown header keys are preserved: keys that are not a
bare ``[A-Za-z0-9_-]+`` token are quoted, and nested dict values are written
as inline tables so the sheet survives a parse/dump round trip.
"""

from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterator

from .errors import SheetError

#: The six statuses atb understands (DESIGN.md section 3).
STATUSES = ("todo", "doing", "review", "rework", "done", "dropped")

TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def task_id_sort_key(task_id: str) -> tuple[int, str, int, str]:
    idx = len(task_id.rstrip("0123456789"))
    if idx < len(task_id) <= 128 and task_id.isascii():
        return (0, task_id[:idx], int(task_id[idx:]), task_id)
    return (1, task_id, 0, task_id)


def validate_task_id(task_id: str) -> str:
    """Require a single safe task name before deriving any paths from it."""
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise SheetError(f"invalid task id: {task_id!r}")
    return task_id


#: Fixed output order for the well-known header fields.
HEADER_FIELDS = (
    "id",
    "title",
    "agent",
    "window",
    "status",
    "base",
    "branch",
    "allow",
    "deny",
    "depends",
    "test",
    "created",
    "reviewed",
)

#: Body used by ``atb new``.  Must contain the three sections; the ``## 验收``
#: section carries two unchecked placeholders.
TEMPLATE_BODY = (
    "\n"
    "## 背景\n"
    "\n"
    "（说明为什么要做这个任务。）\n"
    "\n"
    "## 要做的事\n"
    "\n"
    "（列出具体步骤。）\n"
    "\n"
    "## 验收\n"
    "\n"
    "- [ ] \n"
    "- [ ] \n"
    "\n"
    "做完运行 `atb report <ID>`，按骨架填写回报。\n"
)


def render_new_sheet(lang: str = "zh") -> str:
    """Return the default Markdown body, leaving custom templates untouched."""
    if lang != "en":
        return TEMPLATE_BODY
    return (
        "\n## Goal\n\nDescribe the desired outcome.\n"
        "\n## Scope\n\nList the changes to make.\n"
        "\n## Acceptance\n\n- [ ] \n- [ ] \n"
        "\n## Notes\n\nWhen finished, run `atb report <ID>` and fill in the report.\n"
    )


@dataclass
class Sheet:
    """A parsed task sheet."""

    id: str
    title: str
    status: str
    agent: str = ""
    window: str = ""
    base: str = ""
    branch: str = ""
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)
    test: str = ""
    created: datetime | str | None = None
    reviewed: str = ""
    body: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def _split(text: str) -> tuple[str, str]:
    """Split a sheet into ``(toml_header, body)``.

    Accepts LF and CRLF line endings (so ``+++\\r`` is a valid closing line)
    and strips a leading UTF-8 BOM.  The returned header and body are
    normalized to LF.  ``dump`` always writes LF, so parsing is stable across
    a parse/dump round trip even for CRLF or BOM-prefixed input.
    """
    if text.startswith("\ufeff"):
        text = text[len("\ufeff"):]
    # Split on \n but treat a trailing \r on each line as part of the CRLF
    # pair, so ``+++\\r`` counts as a closing ``+++`` line.  Using split("\n")
    # (rather than splitlines()) keeps the body's trailing newline intact.
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    if lines[0] != "+++":
        raise SheetError("task sheet must begin with a '+++' header line")
    close: int | None = None
    for index in range(1, len(lines)):
        if lines[index] == "+++":
            close = index
            break
    if close is None:
        raise SheetError("unterminated '+++' header: no closing '+++' line found")
    header = "\n".join(lines[1:close])
    body = "\n".join(lines[close + 1:])
    return header, body


def parse(text: str) -> Sheet:
    """Parse task-sheet ``text`` into a :class:`Sheet`."""
    header_text, body = _split(text)
    try:
        data = tomllib.loads(header_text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError) as exc:
        raise SheetError(f"invalid TOML header: {exc}") from exc
    if not isinstance(data, dict):
        raise SheetError("task sheet header must be a TOML table")

    missing = [key for key in ("id", "title", "status") if key not in data]
    if missing:
        raise SheetError("missing required field(s): " + ", ".join(missing))

    for key in ("id", "title", "status", "agent", "window", "base", "branch", "test", "reviewed"):
        if key in data and not isinstance(data[key], str):
            raise SheetError(
                f"field {key!r} must be a string, got {type(data[key]).__name__}"
            )

    status = data["status"]
    if status not in STATUSES:
        raise SheetError(
            f"invalid status {status!r}; must be one of {list(STATUSES)}"
        )

    def list_field(key: str) -> list[str]:
        value = data.get(key)
        if value is None:
            return []
        if not isinstance(value, list):
            raise SheetError(
                f"field {key!r} must be an array of strings, got {type(value).__name__}"
            )
        for item in value:
            if not isinstance(item, str):
                raise SheetError(
                    f"field {key!r} must contain only strings, got {type(item).__name__}"
                )
        return list(value)

    created = data.get("created")
    if created is not None and not isinstance(created, (datetime, str)):
        raise SheetError(
            f"field 'created' must be a datetime or string, got {type(created).__name__}"
        )

    known = set(HEADER_FIELDS)
    extra = {key: value for key, value in data.items() if key not in known}

    return Sheet(
        id=validate_task_id(data["id"]),
        title=data["title"],
        status=status,
        agent=data.get("agent", ""),
        window=data.get("window", ""),
        base=data.get("base", ""),
        branch=data.get("branch", ""),
        allow=list_field("allow"),
        deny=list_field("deny"),
        depends=[validate_task_id(dep) for dep in list_field("depends")],
        test=data.get("test", "").strip(),
        created=created,
        reviewed=data.get("reviewed", ""),
        body=body,
        extra=extra,
    )


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #

def _format_string(value: str) -> str:
    """Quote a string as a single-line TOML basic string."""
    out = ['"']
    for char in value:
        code = ord(char)
        if char == '"':
            out.append('\\"')
        elif char == "\\":
            out.append("\\\\")
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif char == "\b":
            out.append("\\b")
        elif char == "\f":
            out.append("\\f")
        elif code < 0x20 or code == 0x7F:
            out.append("\\u%04X" % code)
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def _format_datetime(value: datetime) -> str:
    """Format a datetime as a TOML offset (or local) date-time."""
    if value.tzinfo is None:
        return value.isoformat()
    if value.utcoffset() == timedelta(0):
        return value.replace(tzinfo=None).isoformat() + "Z"
    return value.isoformat()


def _format_value(value: Any) -> str:
    """Serialize a single TOML value (string, bool, number, datetime/date/time, array)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _format_string(value)
    if isinstance(value, datetime):
        return _format_datetime(value)
    if isinstance(value, time) and value.tzinfo is not None:
        raise SheetError("TOML local time cannot include a timezone offset")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise SheetError("cannot serialize a non-finite float into a TOML header")
        return repr(value)
    if isinstance(value, dict):
        return "{" + ", ".join(
            f"{_format_key(key)} = {_format_value(item)}"
            for key, item in value.items()
        ) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_value(item) for item in value) + "]"
    raise SheetError(f"unsupported value type for TOML header: {type(value).__name__}")


def _json_value(value: Any) -> Any:
    """Recursively convert TOML header values into JSON-serializable primitives."""
    if isinstance(value, datetime):
        return _format_datetime(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return value


_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")


def _format_key(key: str) -> str:
    """Format a TOML key: bare when ``[A-Za-z0-9_-]+``, otherwise quoted."""
    if _BARE_KEY_RE.fullmatch(key):
        return key
    return _format_string(key)


def dump(sheet: Sheet) -> str:
    """Serialize ``sheet`` back to text so that ``parse(dump(x)) == x``.

    The output always uses LF (``\\n``) line endings, never CRLF, and never
    includes a BOM, even if the original input had either.
    """
    parts = ["+++"]
    for key in HEADER_FIELDS:
        value = getattr(sheet, key)
        if value is None:
            continue
        if key in ("window", "reviewed") and value == "":
            continue  # optional fields: omit when unset
        parts.append(f"{key} = {_format_value(value)}")
    for key, value in sheet.extra.items():
        parts.append(f"{_format_key(key)} = {_format_value(value)}")
    parts.append("+++")
    return "\n".join(parts) + "\n" + sheet.body


def to_dict(sheet: Sheet) -> dict[str, Any]:
    """Flatten a sheet into a JSON-friendly dict (stable key order)."""
    result: dict[str, Any] = {}
    for key in HEADER_FIELDS:
        value = getattr(sheet, key)
        if value is None:
            continue
        if key in ("window", "reviewed") and value == "":
            continue  # optional fields: omit when unset
        result[key] = _json_value(value)
    for key, value in sheet.extra.items():
        result[key] = _json_value(value)
    result["body"] = sheet.body
    return result


# --------------------------------------------------------------------------- #
# Helpers for the CLI
# --------------------------------------------------------------------------- #

def load_archived_statuses(repo_root: str | Path) -> dict[str, str]:
    """Return ``{task_id: status}`` for valid, non-symlinked archived task sheets."""
    root = Path(repo_root)
    board_dir = root / ".taskboard"
    archive_dir = board_dir / "archive"
    for directory in (board_dir, archive_dir):
        try:
            dinfo = directory.lstat()
        except OSError:
            return {}
        if (
            stat.S_ISLNK(dinfo.st_mode)
            or getattr(dinfo, "st_reparse_tag", 0)
            or getattr(dinfo, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            or not stat.S_ISDIR(dinfo.st_mode)
        ):
            return {}
    try:
        resolved_archive = archive_dir.resolve()
        entries = sorted(archive_dir.iterdir(), key=lambda p: (p.suffix == ".md", p.name))
    except OSError:
        return {}
    statuses: dict[str, str] = {}
    for path in entries:
        if path.suffix.lower() != ".md":
            continue
        try:
            info = path.lstat()
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_reparse_tag", 0)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                or not stat.S_ISREG(info.st_mode)
            ):
                continue
            if not path.resolve().is_relative_to(resolved_archive):
                continue
            from . import storage

            sheet = parse(storage._read_regular_bytes(path).decode("utf-8"))
        except (SheetError, UnicodeDecodeError, OSError, RuntimeError, ValueError):
            continue
        if sheet.id == path.stem:
            statuses[sheet.id] = sheet.status
    return statuses


def next_id(tasks_dir: str | Path, prefix: str = "T") -> str:
    """Return the next free task id such as ``T001``, ``T002``, ...

    Also avoids colliding with archived task sheets in sibling
    ``.taskboard/archive/`` when ``tasks_dir`` is ``.taskboard/tasks``.
    """
    tasks_dir = Path(tasks_dir)
    taken: set[str] = set()
    scan_dirs: list[Path] = [tasks_dir]
    if tasks_dir.name == "tasks" and tasks_dir.parent.name == ".taskboard":
        arch_dir = tasks_dir.parent / "archive"
        try:
            ainfo = arch_dir.lstat()
        except OSError:
            ainfo = None
        if (
            ainfo is not None
            and stat.S_ISDIR(ainfo.st_mode)
            and not stat.S_ISLNK(ainfo.st_mode)
            and not getattr(ainfo, "st_reparse_tag", 0)
            and not (getattr(ainfo, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
        ):
            scan_dirs.append(arch_dir)
    for folder in scan_dirs:
        if folder.is_dir():
            for path in folder.iterdir():
                if path.suffix.lower() == ".md":
                    taken.add(path.stem)
    number = 1
    while True:
        candidate = f"{prefix}{number:03d}"
        if candidate not in taken:
            validate_task_id(candidate)
            # A differently cased filename or dangling symlink can occupy this name
            # on Windows and case-insensitive macOS volumes.
            if not any(os.path.lexists(folder / f"{candidate}.md") for folder in scan_dirs):
                return candidate
        number += 1


def slugify(title: str, fallback: str = "") -> str:
    """Turn ``title`` into a branch-name slug.

    Lowercased, only ``[a-z0-9-]`` survive, capped at 40 characters.  If the
    result is empty (e.g. a Chinese-only title), fall back to the task id in
    lower case (``t003``).
    """
    slug = re.sub(r"[^a-z0-9-]+", "-", title.lower())
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if not slug:
        return fallback.lower()
    return slug[:40].rstrip("-")


# --------------------------------------------------------------------------- #
# Markdown body helpers
# --------------------------------------------------------------------------- #

def normalize_body(body: str) -> str:
    """Normalize a Markdown body for storage in a task sheet.

    The serialized sheet must have exactly one blank line between the closing
    ``+++`` fence and the body, and the file must end with a single newline.
    ``dump`` writes the closing fence as ``+++\\n`` followed by ``body``, so a
    normalized body starts with exactly one ``\\n`` and ends with one ``\\n``.
    """
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return "\n"
    return "\n" + "\n".join(lines) + "\n"


_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
_FENCE = re.compile(r"^ {0,3}(~{3,}|`{3,})(.*)$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_BOX = re.compile(r"^\[([ xX])\](?:\s+(.*))?$")
_REWORK_ENTRY = re.compile(r"^\s*[-*+]\s+\[\d{4}-\d{2}-\d{2}T[^\]]+\]")


def _section_name(title: str) -> str:
    title = re.sub(r"[ \t]+#+$", "", title.rstrip()).strip().casefold()
    if "返工" in title or re.search(r"\brework\b", title):
        return "rework"
    if "验收" in title or re.search(r"\bacceptance\b", title):
        return "acceptance"
    if title.startswith(("规则", "只改以下文件")) or re.match(r"rules?\b", title):
        return "rules"
    if title.startswith("背景") or re.match(r"background\b", title):
        return "background"
    return title


@dataclass(frozen=True)
class MarkdownLine:
    text: str
    level: int
    section: str
    fenced: bool
    open_fence: str = ""


def scan_markdown(body: str) -> Iterator[MarkdownLine]:
    """Track active ATX sections. Nested headings cannot expose private rework."""
    fence = ""
    list_indent = 0
    stack: list[tuple[int, str]] = []
    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        level = 0
        fenced = bool(fence)
        expanded = line.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(" "))
        if not fence and line.strip() and indent < list_indent:
            list_indent = 0
        continuation = bool(list_indent and indent >= list_indent)
        fence_candidate = (
            expanded[list_indent:]
            if continuation and indent <= list_indent + 3
            else expanded
        )
        marker = _FENCE.match(fence_candidate) or _FENCE.match(expanded)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif indent >= list_indent + 4:
            # Indented code is literal, including tabs and code nested in lists.
            fenced = True
        elif marker and not (marker[1][0] == "`" and "`" in marker[2]):
            fence = marker[1]
            fenced = True
        elif heading := _ATX.match(line):
            name = _section_name(heading[2] or "")
            # An indented heading in a note is its content, even after a
            # blank line. Always err toward hiding a new private section.
            if not continuation or name == "rework":
                level = len(heading[1])
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, name))
        elif not continuation and (bullet := _BULLET.match(line)):
            list_indent = len(line[:bullet.start(1)].expandtabs(4))
            bullet_fence = _FENCE.match(bullet[1])
            if bullet_fence and not (bullet_fence[1][0] == "`" and "`" in bullet_fence[2]):
                fence = bullet_fence[1]
                fenced = True
        names = [name for _, name in stack]
        section = next((name for name in ("rework", "acceptance", "rules", "background")
                        if name in names), names[-1] if names else "")
        yield MarkdownLine(line, level, section, fenced, fence)


def unclosed_fence(rows: list[MarkdownLine]) -> int | None:
    """Index of the opening marker still active at EOF, if any."""
    if not rows or not rows[-1].open_fence:
        return None
    start = len(rows) - 1
    while start and rows[start - 1].open_fence:
        start -= 1
    return start


def _trapped_rework_heading(rows: list[MarkdownLine], limit: int | None = None) -> int | None:
    """Locate a timestamped rework heading trapped inside an enclosing fence."""
    stop = len(rows) if limit is None else limit
    for idx in range(stop):
        if not rows[idx].open_fence or not matches_heading(rows[idx].text, "## Rework"):
            continue
        for nxt in range(idx + 1, len(rows)):
            if not rows[nxt].open_fence:
                break
            if _REWORK_ENTRY.match(rows[nxt].text):
                return idx
            heading = _ATX.match(rows[nxt].text)
            if heading and len(heading[1]) <= 2 and _section_name(heading[2] or "") != "rework":
                break
    return None


def unclosed_fence_cutoff(rows: list[MarkdownLine]) -> int | None:
    """Earliest unsafe line when an unclosed or trapped-rework fence exists."""
    start = unclosed_fence(rows)
    trapped = _trapped_rework_heading(rows)
    if trapped is not None and (start is None or trapped < start):
        return trapped
    return start


def matches_heading(line: str, heading: str) -> bool:
    """Compare an isolated ATX heading using the scanner's aliases."""
    row = next(scan_markdown(line))
    return row.level == 2 and row.section == _section_name(heading.lstrip("# "))


def extract_section(body: str, heading: str) -> str:
    """Return all matching sections, including their original headings."""
    name = _section_name(heading.lstrip("# "))
    return "\n".join(row.text for row in scan_markdown(body) if row.section == name)


def section_ranges(lines: list[str], heading: str) -> Iterator[tuple[int, int]]:
    """Yield successive matching spans, including headings and fenced contents."""
    name = _section_name(heading.lstrip("# "))
    start = None
    for index, row in enumerate(scan_markdown("\n".join(lines))):
        if row.section == name:
            if start is None:
                start = index
        elif start is not None:
            yield start, index
            start = None
    if start is not None:
        yield start, len(lines)


def section_lines(body: str, name: str) -> Iterator[str]:
    rows = list(scan_markdown(body))
    if name != "rework":
        cutoff = unclosed_fence_cutoff(rows)
        if cutoff is not None:
            rows = rows[:cutoff]
    for row in rows:
        if row.section == name and not row.fenced and not row.level:
            yield row.text


def acceptance_items(body: str) -> list[dict[str, Any]]:
    """Only bullets within acceptance sections belong on public checklists."""
    items = {}
    for line in section_lines(body, "acceptance"):
        if bullet := _BULLET.match(line):
            text = bullet[1].strip()
            box = _BOX.match(text)
            if box:
                text = (box[2] or "").strip()
            if text:
                items.setdefault(text, {"text": text, "checked": bool(box and box[1].lower() == "x")})
    return list(items.values())


def acceptance_text(body: str) -> str:
    return "\n".join(("- [x] " if item["checked"] else "- [ ] ") + item["text"]
                     for item in acceptance_items(body))


def _note_lines(timestamp: str, note: str) -> list[str]:
    """Render a rework note as a Markdown list item (multi-line friendly)."""
    text_lines = note.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = [f"- [{timestamp}] {text_lines[0]}"]
    for line in text_lines[1:]:
        out.append(f"  {line}" if line.strip() else "")
    return out


def append_rework_note(body: str, note: str, timestamp: str, *, lang: str = "zh") -> str:
    """Append a timestamped note to the ``## 返工`` section, creating it if needed.

    The section is kept at the end of the body so the prompt (which hoists it to
    the top) keeps working; repeated calls accumulate notes in order.
    """
    heading = "## Rework" if lang == "en" else "## 返工"
    rows = list(scan_markdown(body))
    lines = [row.text for row in rows]
    trapped = _trapped_rework_heading(rows)
    if trapped is not None:
        # Older sheets may have a timestamped rework section trapped inside an
        # earlier unfinished fence (even if a fenced block inside the rework
        # note later closed it). Close *before* that trapped heading, never after,
        # and demote any trailing level-1/2 headings inside the trapped rework
        # tail to level-3 subheadings so they stay inside the rework section.
        opener = trapped
        while opener and rows[opener - 1].open_fence:
            opener -= 1
        lines.insert(trapped, rows[opener].open_fence)
        tail_rows = list(scan_markdown("\n".join(lines)))
        for idx in range(trapped + 2, len(tail_rows)):
            row = tail_rows[idx]
            if not row.fenced and row.level in (1, 2) and row.section != "rework":
                heading_match = _ATX.match(lines[idx])
                if heading_match:
                    title = (heading_match[2] or "").strip()
                    lines[idx] = f"### {title}" if title else "###"
        body = "\n".join(lines)
        rows = list(scan_markdown(body))
        lines = [row.text for row in rows]
    start = unclosed_fence(rows)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines))
                    if matches_heading(lines[i], heading)), len(lines))
        lines.insert(end, rows[start].open_fence)
        body = "\n".join(lines)
    bounds = next(reversed(list(section_ranges(lines, heading))), None)
    if bounds is None:
        block = [heading, ""] + _note_lines(timestamp, note)
        return body.rstrip("\n") + "\n\n" + "\n".join(block) + "\n"

    heading_index, end = bounds
    last_content = heading_index
    for index in range(heading_index + 1, end):
        if lines[index].strip():
            last_content = index
    for offset, line in enumerate(_note_lines(timestamp, note)):
        lines.insert(last_content + 1 + offset, line)
    return "\n".join(lines)
