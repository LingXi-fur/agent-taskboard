"""Read-only linter for task sheets (``atb lint``).

Catches common mistakes before a task sheet is handed off to an agent window:
wrong task IDs in commands, missing paths in ``allow``, rule-section paths not
covered by ``allow``, ``allow`` entries shadowed by ``deny``, missing
acceptance criteria, missing dependencies, and empty ``allow`` lists.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import gitops, scope
from .errors import AtbError
from .sheet import Sheet, parse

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

#: Explicit "modify existing" verbs used to avoid over-broad "new file" suppression.
_EDIT_ONLY_RE = re.compile(r"(?:修改|改动|更新)")

#: Non-empty list item or checkbox inside an acceptance section.
_ACCEPTANCE_ITEM_RE = re.compile(
    r"^\s*(?:[-*+]\s+(?:\[[ xX]\]\s+)?|\d+\.\s+)(?!\[[ xX]\]\s*$)\S"
)

_ID_PREFIX_RE = re.compile(r"^([A-Za-z]+)\d+$")


@dataclass(frozen=True)
class Finding:
    """A single lint finding for one task sheet."""

    level: str  # "error" or "warn"
    id: str
    rule: str
    message: str

    def to_dict(self) -> dict[str, str]:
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
    proc = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "-z", ref],
        cwd=str(repo_root),
        env=gitops.git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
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
    match = _ID_PREFIX_RE.match(sheet_id)
    if match:
        return match.group(1)
    return fallback or "T"


# --------------------------------------------------------------------------- #
# Individual lint rules
# --------------------------------------------------------------------------- #

def _strip_background_sections(body: str) -> str:
    """Drop ``## 背景`` / ``## Background`` sections (historical narrative)."""
    kept: list[str] = []
    skipping = False
    for line in body.splitlines():
        if line.startswith("## "):
            title = line[3:].strip()
            low = title.lower()
            skipping = (
                title == "背景"
                or title.startswith("背景")
                or low == "background"
                or low.startswith("background ")
                or low.startswith("background:")
            )
            if not skipping:
                kept.append(line)
            continue
        if not skipping:
            kept.append(line)
    return "\n".join(kept)


def _check_id_mismatch(sheet: Sheet, id_prefix: str = "T") -> list[Finding]:
    """Error when start/check/prompt/worktree commands in body name another ID."""
    prefix = re.escape(_sheet_prefix(sheet.id, id_prefix))
    patterns = (
        re.compile(rf"(?:\batb\s+|\bagent_taskboard\s+)?\b(?:start|check)\s+({prefix}\d+)\b"),
        re.compile(rf"(?:\batb\s+|\bagent_taskboard\s+)prompt\s+({prefix}\d+)\b"),
        re.compile(rf"\bworktree\b(?:\s+add)?[:\s]+[^\s`\"']*[\\/]({prefix}\d+)\b(?!\.md\b)"),
        re.compile(rf"\bcd\s+[^\s`\"';&|]*[\\/]({prefix}\d+)\b(?!\.md\b)"),
    )
    scan_text = _strip_background_sections(sheet.body)
    snippets_by_id: dict[str, list[str]] = {}
    for pattern in patterns:
        for match in pattern.finditer(scan_text):
            found = match.group(1)
            if found == sheet.id:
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
                message=f"body references {wrong_id} instead of {sheet.id} ({shown})",
            )
        )
    return findings


def _body_marks_path_new(body: str, path: str) -> bool:
    """Return whether ``body`` mentions ``path`` alongside '新文件' or '新建'."""
    if "新文件" not in body and "新建" not in body:
        return False
    norm = path.strip("/")
    if not norm:
        return False
    lines = body.splitlines()
    basename = norm.rsplit("/", 1)[-1] if "/" in norm else ""
    if norm not in body:
        if basename and "." in basename:
            return any(
                basename in line and ("新文件" in line or "新建" in line)
                for line in lines
            )
        return False

    path_lines = [line for line in lines if norm in line]
    if any("新文件" in line or "新建" in line for line in path_lines):
        return True
    # If every mention of the path explicitly says "modify/update" without
    # mentioning "新文件"/"新建", treat it as an edit of an expected existing
    # file rather than a new file.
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
    lines = body.splitlines()
    chunks: list[str] = []
    covered_ranges: list[tuple[int, int]] = []

    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("## "):
            title = line[3:].strip()
            low = title.lower()
            if (
                title.startswith("规则")
                or title.startswith("只改以下文件")
                or low == "rules"
                or low.startswith("rules ")
                or low.startswith("rules:")
                or low.startswith("rules(")
            ):
                end = index + 1
                while end < len(lines) and not lines[end].startswith("## "):
                    end += 1
                chunks.append("\n".join(lines[index + 1:end]))
                covered_ranges.append((index, end))
                index = end
                continue
        index += 1

    def _in_covered(line_idx: int) -> bool:
        return any(start <= line_idx < end for start, end in covered_ranges)

    for line_idx, line in enumerate(lines):
        if _in_covered(line_idx) or "只改以下文件" not in line:
            continue
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            end = line_idx + 1
            while end < len(lines):
                nxt = lines[end]
                if nxt.startswith("#") and (len(nxt) - len(nxt.lstrip("#"))) <= level:
                    break
                end += 1
            chunks.append("\n".join(lines[line_idx + 1:end]))
        else:
            block = [line]
            base_indent = len(line) - len(line.lstrip(" "))
            for nxt in lines[line_idx + 1:]:
                if not nxt.strip() or nxt.startswith("#"):
                    break
                indent = len(nxt) - len(nxt.lstrip(" "))
                if indent > base_indent:
                    block.append(nxt)
                else:
                    break
            chunks.append("\n".join(block))
    return chunks


def _extract_rule_paths(
    body: str, tree: tuple[set[str], set[str]] | None
) -> list[str]:
    """Extract backticked paths to be edited from rule / only-edit sections."""
    paths: list[str] = []
    for chunk in _extract_rule_chunks(body):
        in_fence = False
        negated_indent: int | None = None
        for line in chunk.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence or not stripped or stripped.startswith("#"):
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
    sheet: Sheet, tree: tuple[set[str], set[str]] | None
) -> list[Finding]:
    """Warn when paths listed in rule / only-edit sections are not allowed.

    Reuses :func:`scope.classify` (which delegates to :func:`scope.match`) so
    lint matches ``atb check`` exactly.
    """
    paths = _extract_rule_paths(sheet.body, tree)
    if not paths:
        return []
    classification = scope.classify(paths, sheet.allow, sheet.deny)
    files, dirs = tree if tree is not None else (set(), set())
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
                suffix = "/" + path
                sub_matches = [f for f in files if f.endswith(suffix)]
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


def _check_no_acceptance(sheet: Sheet) -> list[Finding]:
    """Warn when there is no acceptance section or it has no checklist/list items."""
    lines = sheet.body.splitlines()
    acc_sections: list[list[str]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("## "):
            title = line[3:].strip()
            if "验收" in title or "acceptance" in title.lower():
                end = index + 1
                while end < len(lines) and not lines[end].startswith("## "):
                    end += 1
                acc_sections.append(lines[index + 1:end])
                index = end
                continue
        index += 1

    if not acc_sections:
        return [
            Finding(
                level="warn",
                id=sheet.id,
                rule="no-acceptance",
                message="missing acceptance section (## 验收)",
            )
        ]

    for section_lines in acc_sections:
        in_fence = False
        for line in section_lines:
            if line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if _ACCEPTANCE_ITEM_RE.match(line):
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

def lint_sheet(
    sheet: Sheet,
    repo_root: Path,
    *,
    known_ids: set[str] | None = None,
    id_prefix: str = "T",
    tree_cache: dict[str, tuple[set[str], set[str]] | None] | None = None,
) -> list[Finding]:
    """Run all lint rules on one :class:`Sheet` and return its findings."""
    if known_ids is None:
        tasks_dir = repo_root / ".taskboard" / "tasks"
        known_ids = (
            {p.stem for p in tasks_dir.glob("*.md")} if tasks_dir.is_dir() else set()
        )
    ref = sheet.base or "HEAD"
    ref_label = sheet.base[:12] if sheet.base else "HEAD"
    if tree_cache is not None:
        if ref not in tree_cache:
            tree_cache[ref] = _git_tree_paths(repo_root, ref)
        tree = tree_cache[ref]
    else:
        tree = _git_tree_paths(repo_root, ref)

    findings: list[Finding] = []
    findings.extend(_check_id_mismatch(sheet, id_prefix=id_prefix))
    findings.extend(_check_allow_missing_path(sheet, tree, ref_label))
    findings.extend(_check_body_path_not_allowed(sheet, tree))
    findings.extend(_check_allow_deny_overlap(sheet))
    findings.extend(_check_no_acceptance(sheet))
    findings.extend(_check_depends_missing(sheet, known_ids))
    findings.extend(_check_empty_allow(sheet))
    return findings


def run_lint(
    repo_root: Path,
    sheets: Iterable[Sheet],
    *,
    all_known_ids: set[str] | None = None,
    id_prefix: str = "T",
) -> tuple[dict[str, Any], int]:
    """Lint ``sheets`` and return ``(payload, exit_code)``."""
    target_sheets = list(sheets)
    if all_known_ids is None:
        tasks_dir = repo_root / ".taskboard" / "tasks"
        known: set[str] = set()
        if tasks_dir.is_dir():
            for path in sorted(tasks_dir.glob("*.md")):
                try:
                    known.add(parse(path.read_text(encoding="utf-8")).id)
                except (AtbError, UnicodeDecodeError, OSError):
                    known.add(path.stem)
        all_known_ids = known

    tree_cache: dict[str, tuple[set[str], set[str]] | None] = {}
    findings: list[Finding] = []
    for sheet in target_sheets:
        findings.extend(
            lint_sheet(
                sheet,
                repo_root,
                known_ids=all_known_ids,
                id_prefix=id_prefix,
                tree_cache=tree_cache,
            )
        )

    errors = sum(1 for item in findings if item.level == "error")
    warnings = sum(1 for item in findings if item.level == "warn")
    exit_code = 1 if errors > 0 else 0
    payload: dict[str, Any] = {
        "checked": [sheet.id for sheet in target_sheets],
        "errors": errors,
        "warnings": warnings,
        "ok": errors == 0,
        "exit_code": exit_code,
        "findings": [item.to_dict() for item in findings],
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
