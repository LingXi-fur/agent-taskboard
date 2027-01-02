"""Read-only linter for task sheets (``atb lint``).

Catches common mistakes before a task sheet is handed off to an agent window:
wrong task IDs in commands, missing paths in ``allow``, rule-section paths not
covered by ``allow``, ``allow`` entries shadowed by ``deny``, missing
acceptance criteria, missing dependencies, and empty ``allow`` lists.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import gitops, scope, storage
from .errors import AtbError
from .sheet import TASK_ID_RE, Sheet, _split, acceptance_items, load_archived_statuses, parse, scan_markdown

#: File extensions recognized for root-level paths without a ``/``.
_KNOWN_EXTENSIONS = frozenset({
    "py", "md", "toml", "json", "yml", "yaml", "sh", "bash", "zsh", "fish",
    "js", "ts", "tsx", "jsx", "css", "html", "htm", "txt", "cfg", "ini",
    "in", "rst", "lock", "sql", "csv", "xml", "svg", "png", "jpg", "jpeg",
    "go", "rs", "c", "h", "cpp", "hpp", "java", "rb", "php", "pl",
})

#: Well-known root-level files without a slash or standard extension.
_KNOWN_ROOT_FILES = frozenset({
    "LICENSE", "Makefile", "Dockerfile", "README", "CHANGELOG", "CONTRIBUTING",
    ".gitignore", ".gitattributes", ".editorconfig", ".env",
})

#: Prohibitive verbs indicating a mentioned path is *forbidden*, not to be edited.
_NEGATION_RE = re.compile(
    r"(?:不改|不要改|不要直接改|不得改|禁止改|不修改|不要修改|"
    r"不碰|不要碰|不得碰|也不改|也不碰|"
    r"do not (?:edit|modify|touch)|don't (?:edit|modify|touch)|"
    r"never (?:edit|modify|touch))",
    re.IGNORECASE,
)

#: Explicit "new file" cues safe for whole-body detection (Chinese + specific English phrases).
_NEW_FILE_BODY_RE = re.compile(
    r"(?:新文件|新建|\bnew\s+files?\b|"
    r"\bcreate(?:d|s|ing)?\s+(?:a\s+|the\s+)?(?:new\s+)?(?:file|module|script|test|doc|sheet|page|component)s?\b|"
    r"\badd(?:ed|s|ing)?\s+(?:a\s+)?new\s+(?:file|module|script|test|doc|sheet|page|component)s?\b)",
    re.IGNORECASE,
)

#: Broader creation verbs recognized when appearing on the exact line mentioning the path.
_NEW_FILE_LINE_RE = re.compile(
    r"(?:新文件|新建|\bnew\s+files?\b|\bcreate(?:d|s|ing)?\b|\badd(?:ed|s|ing)?\s+(?:a\s+)?new\b|\bintroduce(?:d|s|ing)?\b)",
    re.IGNORECASE,
)

#: Explicit "modify existing" verbs used to avoid over-broad "new file" suppression.
_EDIT_ONLY_RE = re.compile(
    r"(?:修改|改动|更新|\b(?:edit|edits|edited|editing|modify|modifies|modified|modifying|update|updates|updated|updating)\b)",
    re.IGNORECASE,
)

@dataclass(frozen=True)
class Finding:
    """A single lint finding for one task sheet."""

    level: str  # "error" or "warn"
    id: str
    rule: str
    message: str
    excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "id": self.id,
            "rule": self.rule,
            "message": self.message,
        }

    def format_line(self) -> str:
        return f"{self.level} {self.id} {self.rule}: {self.message}"


# --------------------------------------------------------------------------- #
# Git tree helpers (read-only, cached per ref)
# --------------------------------------------------------------------------- #

def _git_tree_paths(
    repo_root: Path, ref: str
) -> tuple[set[str], set[str]] | None:
    """Return ``(files, dirs)`` present in ``ref`` via ``git ls-tree``.

    Returns ``None`` if ``ref`` cannot be resolved (for example, an unborn
    repository with no commits yet).  Uses ``GIT_OPTIONAL_LOCKS=0`` via
    :func:`gitops.git_env` and ``-z`` so non-ASCII filenames are never quoted.
    """
    if not isinstance(ref, str) or not ref or "\0" in ref or ref.startswith("-"):
        return None
    try:
        proc = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "-z", ref, "--"],
            cwd=str(repo_root),
            env=gitops.git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    files: set[str] = set()
    dirs: set[str] = set()
    for entry in proc.stdout.split("\0"):
        if not entry:
            continue
        files.add(entry)
        parts = entry.split("/")
        for index in range(1, len(parts)):
            dirs.add("/".join(parts[:index]))
    return files, dirs


def _is_glob(pattern: str) -> bool:
    return "*" in pattern or "?" in pattern


def _sheet_prefix(sheet_id: str, fallback: str = "T") -> str:
    prefix = sheet_id.rstrip("0123456789")
    if prefix and prefix != sheet_id:
        return prefix
    return fallback or "T"


# --------------------------------------------------------------------------- #
# Individual lint rules
# --------------------------------------------------------------------------- #

def _strip_background_sections(body: str) -> str:
    """Drop ``## 背景`` / ``## Background`` sections (historical narrative)."""
    return "\n".join(row.text for row in scan_markdown(body)
                     if row.section != "background" and not row.fenced)


def _check_id_mismatch(sheet: Sheet, id_prefix: str = "T") -> list[Finding]:
    """Error when start/check/prompt/worktree commands in body name another ID."""
    prefix = re.escape(_sheet_prefix(sheet.id, id_prefix))
    patterns = (
        # Explicit commands can refer to a different family on a mixed board.
        re.compile(rf"\b(?:atb|agent_taskboard)\s+(?:start|check|prompt)\s+({TASK_ID_RE.pattern})(?![\w-])"),
        re.compile(rf"\b(?:start|check)\s+({prefix}\d+)(?![\w-])"),
        re.compile(rf"\bworktree\b(?:\s+add)?[:\s]+[^\s`\"']*[\\/]({prefix}\d+)(?![\w-])(?!\.md\b)"),
        re.compile(rf"\bcd\s+[^\s`\"';&|]*[\\/]({prefix}\d+)(?![\w-])(?!\.md\b)"),
    )
    scan_text = _strip_background_sections(sheet.body)
    snippets_by_id: dict[str, list[str]] = {}
    for pattern in patterns:
        for match in pattern.finditer(scan_text):
            found = match.group(1)
            if found == sheet.id or re.fullmatch(rf"{prefix}[0-9]*[Xx]+", found):
                continue
            snippet = match.group(0).strip()
            bucket = snippets_by_id.setdefault(found, [])
            if snippet not in bucket:
                bucket.append(snippet)

    findings: list[Finding] = []
    for wrong_id, snippets in snippets_by_id.items():
        shown = ", ".join(snippets[:3])
        findings.append(
            Finding(
                level="error",
                id=sheet.id,
                rule="id-mismatch",
                excerpt=snippets[0],
                message=f"body references {wrong_id} instead of {sheet.id} ({shown})",
            )
        )
    return findings


def _body_marks_path_new(body: str, path: str) -> bool:
    """Return whether ``body`` marks ``path`` as a newly created file (zh/en)."""
    if not _NEW_FILE_LINE_RE.search(body):
        return False
    norm = path.strip("/")
    if not norm:
        return False
    lines = body.splitlines()
    basename = norm.rsplit("/", 1)[-1] if "/" in norm else ""
    if norm not in body:
        if basename and "." in basename:
            return any(
                basename in line and bool(_NEW_FILE_LINE_RE.search(line))
                for line in lines
            )
        return False

    path_lines = [line for line in lines if norm in line]
    if any(_NEW_FILE_LINE_RE.search(line) for line in path_lines):
        return True
    # Only apply whole-body new-file suppression when the body contains a
    # specific file-creation cue (avoiding generic prose like "create a PR").
    if not _NEW_FILE_BODY_RE.search(body):
        return False
    # If every mention of the path explicitly says "modify/update" without
    # mentioning creation, treat it as an edit of an expected existing file.
    if path_lines and all(_EDIT_ONLY_RE.search(line) for line in path_lines):
        return False
    return True


def _check_allow_missing_path(
    sheet: Sheet,
    tree: tuple[set[str], set[str]] | None,
    ref_label: str,
) -> list[Finding]:
    """Warn when a non-glob ``allow`` entry does not exist in base/HEAD."""
    if tree is None or not sheet.allow:
        return []
    files, dirs = tree
    findings: list[Finding] = []
    for entry in sheet.allow:
        if _is_glob(entry):
            continue
        norm = entry.strip("/")
        if not norm:
            continue
        if entry.endswith("/"):
            exists = norm in dirs
        else:
            exists = norm in files or norm in dirs
        if exists:
            continue
        if _body_marks_path_new(sheet.body, norm):
            continue
        findings.append(
            Finding(
                level="warn",
                id=sheet.id,
                rule="allow-missing-path",
                message=f"`{entry}` does not exist in {ref_label}",
            )
        )
    return findings


def _looks_like_repo_path(
    token: str, tree: tuple[set[str], set[str]] | None
) -> bool:
    """Heuristically decide if a backticked token is a repo-relative path."""
    if not token or any(ch.isspace() for ch in token):
        return False
    if token.startswith("-") or token.startswith("/"):
        return False
    if any(ch in token for ch in "()=:<>|$;&\"'"):
        return False
    norm = token[2:] if token.startswith("./") else token
    if not norm:
        return False
    if "/" in norm:
        if norm.endswith("/") or _is_glob(norm):
            return True
        parts = [p for p in norm.split("/") if p]
        if not parts:
            return False
        if parts[0].startswith("."):
            return True
        if "." in parts[-1] or parts[-1] in _KNOWN_ROOT_FILES:
            return True
        if tree is not None:
            files, dirs = tree
            stripped = norm.strip("/")
            if stripped in files or stripped in dirs:
                return True
        return False
    if norm in _KNOWN_ROOT_FILES:
        return True
    if "." in norm and not norm.startswith("."):
        ext = norm.rsplit(".", 1)[-1]
        if ext in _KNOWN_EXTENSIONS:
            return True
    if tree is not None:
        files, dirs = tree
        if norm in files or norm in dirs:
            return True
    return False


def _extract_rule_chunks(body: str) -> list[str]:
    """Collect lines from '规则'/'Rules' sections and '只改以下文件' blocks."""
    rows = list(scan_markdown(body))
    chunks = []
    current = []
    for index, row in enumerate(rows):
        if row.fenced:
            continue
        if row.section == "rules" and not row.level:
            current.append(row.text)
            continue
        if current:
            chunks.append("\n".join(current))
            current = []
        if not row.level and "只改以下文件" in row.text:
            block = [row.text]
            base = len(row.text) - len(row.text.lstrip())
            for child in rows[index + 1:]:
                if child.fenced or child.level or len(child.text) - len(child.text.lstrip()) <= base:
                    break
                block.append(child.text)
            chunks.append("\n".join(block))
    if current:
        chunks.append("\n".join(current))
    return chunks


def _extract_rule_paths(
    body: str,
    tree: tuple[set[str], set[str]] | None,
    *,
    chunks: list[str] | None = None,
) -> list[str]:
    """Extract backticked paths to be edited from rule / only-edit sections."""
    paths: list[str] = []
    for chunk in (chunks if chunks is not None else _extract_rule_chunks(body)):
        negated_indent: int | None = None
        for line in chunk.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if negated_indent is not None:
                if indent > negated_indent:
                    continue
                negated_indent = None
            # A parent bullet ending with a colon whose text is prohibitive
            # (e.g. "- 不要改以下文件：") skips its indented children too.
            if _NEGATION_RE.search(line) and stripped.endswith(("：", ":")):
                negated_indent = indent
                continue
            for clause in re.split(r"[。；;]", line):
                for sub in re.split(r"[，,]", clause):
                    if _NEGATION_RE.search(sub):
                        continue
                    for match in re.finditer(r"`([^`]+)`", sub):
                        token = match.group(1).strip()
                        if _looks_like_repo_path(token, tree):
                            norm = token[2:] if token.startswith("./") else token
                            if norm not in paths:
                                paths.append(norm)
    return paths


def _check_body_path_not_allowed(
    sheet: Sheet,
    tree: tuple[set[str], set[str]] | None,
    *,
    chunks: list[str] | None = None,
) -> list[Finding]:
    """Warn when paths listed in rule / only-edit sections are not allowed.

    Reuses :func:`scope.classify` (which delegates to :func:`scope.match`) so
    lint matches ``atb check`` exactly.
    """
    paths = _extract_rule_paths(sheet.body, tree, chunks=chunks)
    if not paths:
        return []
    classification = scope.classify(paths, sheet.allow, sheet.deny)
    files, dirs = tree if tree is not None else (set(), set())
    by_basename: dict[str, list[str]] | None = None
    findings: list[Finding] = []
    for path in paths:
        status = classification[path]
        if status != "ok":
            # A bare filename shorthand like `cli.py` that does not exist at
            # repo root may refer to a tracked file in a subdirectory (e.g.
            # `src/agent_taskboard/cli.py`); if every tracked file with that
            # basename is allowed by scope, do not emit a false positive.
            if (
                "/" not in path
                and tree is not None
                and path not in files
                and path not in dirs
            ):
                if by_basename is None:
                    by_basename = {}
                    for tracked in files:
                        if "/" in tracked:
                            by_basename.setdefault(tracked.rsplit("/", 1)[1], []).append(tracked)
                sub_matches = by_basename.get(path, [])
                if sub_matches and all(
                    v == "ok"
                    for v in scope.classify(sub_matches, sheet.allow, sheet.deny).values()
                ):
                    continue
            findings.append(
                Finding(
                    level="warn",
                    id=sheet.id,
                    rule="body-path-not-allowed",
                    excerpt=path,
                    message=f"`{path}` is not allowed by scope ({status})",
                )
            )
    return findings


def _check_allow_deny_overlap(sheet: Sheet) -> list[Finding]:
    """Error when an ``allow`` entry is shadowed by ``deny``.

    Uses :func:`scope.match` directly.  Narrowing a broader ``allow`` glob with
    a more specific ``deny`` entry (e.g. ``allow=["src/**"]``,
    ``deny=["src/secret.py"]``) is intentionally permitted because ``deny``
    takes precedence; putting a concrete path or pattern in ``allow`` that is
    already matched by ``deny`` (e.g. ``allow=["CHANGELOG.md"]``,
    ``deny=["CHANGELOG.md"]`` or ``allow=["docs/guide.md"]``,
    ``deny=["docs/**"]``) is contradictory and flagged as an error.
    """
    if not sheet.allow or not sheet.deny:
        return []
    findings: list[Finding] = []
    for allow_pat in sheet.allow:
        allow_norm = allow_pat.strip("/")
        for deny_pat in sheet.deny:
            if allow_norm == deny_pat.strip("/") or scope.match(allow_pat, deny_pat):
                findings.append(
                    Finding(
                        level="error",
                        id=sheet.id,
                        rule="allow-deny-overlap",
                        message=(
                            f"`{allow_pat}` matches both allow and deny (`{deny_pat}`)"
                        ),
                    )
                )
                break
    return findings


def _check_no_acceptance(sheet: Sheet, *, lang: str = "zh") -> list[Finding]:
    """Warn when there is no acceptance section or it has no checklist/list items."""
    if not any(row.section == "acceptance" for row in scan_markdown(sheet.body)):
        return [
            Finding(
                level="warn",
                id=sheet.id,
                rule="no-acceptance",
                message="missing acceptance section (## Acceptance)" if lang == "en" else "missing acceptance section (## 验收)",
            )
        ]

    if acceptance_items(sheet.body):
        return []

    return [
        Finding(
            level="warn",
            id=sheet.id,
            rule="no-acceptance",
            message="acceptance section has no `- [ ]` or list items",
        )
    ]


def _check_depends_missing(sheet: Sheet, known_ids: set[str]) -> list[Finding]:
    """Error when any task in ``depends`` does not exist."""
    findings: list[Finding] = []
    for dep in sheet.depends:
        if dep not in known_ids:
            findings.append(
                Finding(
                    level="error",
                    id=sheet.id,
                    rule="depends-missing",
                    message=f"dependency {dep!r} does not exist",
                )
            )
    return findings


def _check_empty_allow(sheet: Sheet) -> list[Finding]:
    """Warn when ``allow`` is empty."""
    if not sheet.allow:
        return [
            Finding(
                level="warn",
                id=sheet.id,
                rule="empty-allow",
                message="allow is empty (no path restriction)",
            )
        ]
    return []


# --------------------------------------------------------------------------- #
# Public entry points
# --------------------------------------------------------------------------- #

def _scan_known_task_ids(repo_root: Path) -> set[str]:
    """Safely collect known active and archived task IDs under ``repo_root``."""
    root = Path(repo_root)
    board_dir = root / ".taskboard"
    tasks_dir = board_dir / "tasks"
    known: set[str] = set()
    try:
        if not storage._is_linked(board_dir) and not storage._is_linked(tasks_dir) and tasks_dir.is_dir():
            resolved_repo = root.resolve()
            resolved_tasks = tasks_dir.resolve()
            if resolved_tasks.is_relative_to(resolved_repo):
                entries = sorted(
                    (p for p in tasks_dir.iterdir() if p.suffix.lower() == ".md"),
                    key=lambda p: (p.name.casefold(), p.suffix != ".md", p.name),
                )
                for path in entries:
                    try:
                        if storage._is_linked(path) or not path.is_file():
                            continue
                        if not path.resolve().is_relative_to(resolved_tasks):
                            continue
                        raw_bytes = storage._read_regular_bytes(path)
                    except (OSError, RuntimeError):
                        continue
                    try:
                        parsed = parse(raw_bytes.decode("utf-8"))
                    except (AtbError, UnicodeDecodeError, RecursionError):
                        if TASK_ID_RE.fullmatch(path.stem):
                            known.add(path.stem)
                        continue
                    if parsed.id == path.stem:
                        known.add(parsed.id)
    except (OSError, RuntimeError):
        pass
    return known | set(load_archived_statuses(root))


def lint_sheet(
    sheet: Sheet,
    repo_root: Path,
    *,
    known_ids: set[str] | None = None,
    id_prefix: str = "T",
    lang: str = "zh",
    tree_cache: dict[str, tuple[set[str], set[str]] | None] | None = None,
) -> list[Finding]:
    """Run all lint rules on one :class:`Sheet` and return its findings."""
    if known_ids is None:
        known_ids = _scan_known_task_ids(repo_root)
    rule_chunks = _extract_rule_chunks(sheet.body)
    needs_tree = any(
        not _is_glob(entry) and entry.strip("/") for entry in sheet.allow
    ) or any("`" in chunk for chunk in rule_chunks)
    ref = sheet.base or "HEAD"
    ref_label = sheet.base[:12] if sheet.base else "HEAD"
    tree: tuple[set[str], set[str]] | None = None
    if needs_tree:
        if tree_cache is not None:
            if ref not in tree_cache:
                tree_cache[ref] = _git_tree_paths(repo_root, ref)
            tree = tree_cache[ref]
        else:
            tree = _git_tree_paths(repo_root, ref)

    findings: list[Finding] = []
    findings.extend(_check_id_mismatch(sheet, id_prefix=id_prefix))
    findings.extend(_check_allow_missing_path(sheet, tree, ref_label))
    findings.extend(_check_body_path_not_allowed(sheet, tree, chunks=rule_chunks))
    findings.extend(_check_allow_deny_overlap(sheet))
    findings.extend(_check_no_acceptance(sheet, lang=lang))
    findings.extend(_check_depends_missing(sheet, known_ids))
    findings.extend(_check_empty_allow(sheet))
    return findings


def header_line(text: str, key: str) -> int | None:
    """Locate a root TOML key, ignoring lookalikes in strings and tables."""
    header, _ = _split(text)
    pattern = rf"""(?m)^[ \t]*(?:{key}|"{key}"|'{key}')[ \t]*="""
    matches = list(re.finditer(pattern, header))
    if len(matches) != 1:
        return None
    match = matches[0]
    try:
        # A truncated multiline value is invalid. A table's key is nested.
        prefix = tomllib.loads(header[:match.end()] + " 0")
    except (ValueError, RecursionError):
        return None
    if prefix.get(key) == 0:
        return header.count("\n", 0, match.start()) + 2
    return None


def invalid_line(text: str, exc: Exception) -> int | None:
    """Only point at an invalid field when the sheet parser identified it."""
    field = re.match(r"field '([a-z_]+)' must ", str(exc))
    if field:
        return header_line(text, field[1])
    if str(exc).startswith("invalid status "):
        return header_line(text, "status")
    if str(exc) == "task id does not match its filename":
        return header_line(text, "id")
    return None


def _finding_line(text: str, finding: Finding) -> int | None:
    key = {
        "depends-missing": "depends", "empty-allow": "allow",
        "allow-missing-path": "allow", "allow-deny-overlap": "deny",
    }.get(finding.rule)
    if key:
        return header_line(text, key)
    header, body = _split(text)
    first = header.count("\n") + 4
    rows = enumerate(scan_markdown(body), first)
    if finding.rule == "no-acceptance":
        return next((n for n, row in rows if row.level and row.section == "acceptance"), None)
    if finding.excerpt:
        hits = [n for n, row in rows if not row.fenced and row.section != "background"
                and finding.excerpt in row.text]
        if len(hits) == 1:
            return hits[0]
    return None


def run_lint(
    repo_root: Path,
    sheets: Iterable[Sheet],
    *,
    all_known_ids: set[str] | None = None,
    sources: dict[int, tuple[str, str]] | None = None,
    invalid_files: list[tuple[str, str, int | None]] | None = None,
    id_prefix: str = "T",
    lang: str = "zh",
) -> tuple[dict[str, Any], int]:
    """Lint ``sheets`` and return ``(payload, exit_code)``."""
    target_sheets = list(sheets)
    if all_known_ids is None:
        all_known_ids = _scan_known_task_ids(repo_root)

    tree_cache: dict[str, tuple[set[str], set[str]] | None] = {}
    items: list[dict[str, Any]] = []
    for sheet in target_sheets:
        findings = lint_sheet(
            sheet, repo_root, known_ids=all_known_ids, id_prefix=id_prefix,
            tree_cache=tree_cache, lang=lang,
        )
        for finding in findings:
            item = finding.to_dict()
            if sources is not None:
                filename, text = sources[id(sheet)]
                item["sheet_file"] = filename
                line = _finding_line(text, finding)
                if line is not None:
                    item["line"] = line
            items.append(item)

    for task_id, filename, line in invalid_files or ():
        item = Finding("error", task_id, "invalid-sheet", "Malformed or unreadable task sheet").to_dict()
        if sources is not None:
            item["sheet_file"] = filename
            if line is not None:
                item["line"] = line
        items.append(item)

    errors = sum(1 for item in items if item["level"] == "error")
    warnings = sum(1 for item in items if item["level"] == "warn")
    exit_code = 1 if errors > 0 else 0
    payload: dict[str, Any] = {
        "checked": [sheet.id for sheet in target_sheets],
        "errors": errors,
        "warnings": warnings,
        "ok": errors == 0,
        "exit_code": exit_code,
        "findings": items,
    }
    return payload, exit_code


def render_findings(findings: Iterable[Finding | dict[str, str]]) -> str:
    """Render findings as one ``<level> <id> <rule>: <message>`` line each."""
    lines: list[str] = []
    for item in findings:
        if isinstance(item, Finding):
            lines.append(item.format_line())
        else:
            lines.append(
                f"{item['level']} {item['id']} {item['rule']}: {item['message']}"
            )
    return "\n".join(lines)


def render_lint(result: dict[str, Any]) -> str:
    """Render a :func:`run_lint` result for terminal display."""
    findings = result.get("findings", [])
    if not findings:
        count = len(result.get("checked", []))
        return f"ok: {count} task(s) checked, 0 error(s), 0 warning(s)"
    return render_findings(findings)
