"""Pure GitHub Actions and SARIF renderers for lint and check payloads."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from . import __version__
from .sheet import TASK_ID_RE

FORMATS = ("text", "json", "github", "sarif")

# Strip whole sequences before removing individual controls, including C1
# introducers and an unterminated OSC. CR and LF are escaped at the wire.
_ANSI = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]",
    re.DOTALL,
)
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
_DRIVE = re.compile(r"[a-zA-Z]:")
# Free-form diagnostics need conservative redaction. For literal Git names
# check dot components separately so a directory like "a.." remains valid.
_HOST_PATH = re.compile(r"\\|[A-Za-z]:/|//|(?<!\w)/")
_EMBEDDED_PATH = re.compile(r"\\|[A-Za-z]:/|//|(?<![\w.])/")


def _clean(value: str) -> str:
    # The runner recognizes legacy commands anywhere, even after a log prefix.
    return _CONTROLS.sub("", _ANSI.sub("", value)).replace("##[", "# #[")


def _data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _property(value: str) -> str:
    return _data(value).replace(":", "%3A").replace(",", "%2C")


def _safe_rel_path(raw: str) -> str | None:
    """Validate the original Git name. Never rewrite it to point at another file."""
    # isprintable rejects controls and lone surrogates before URI encoding;
    # U+FFFD rejects replacement-decoded non-UTF-8 names that could collide.
    if not isinstance(raw, str) or not raw.strip() or not raw.isprintable() or "\ufffd" in raw:
        return None
    start = raw.lstrip()
    if start.startswith(("=", "/")) or start.lower().startswith("file:"):
        return None
    if _EMBEDDED_PATH.search(raw):
        return None
    if any(part.strip() in ("", ".", "..") or _DRIVE.match(part.lstrip()) for part in raw.split("/")):
        return None
    return raw


def _task(task_id: str, sheet_file: str | None = None) -> tuple[str, str | None]:
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        return "unknown", None
    if (
        isinstance(sheet_file, str)
        and "/" not in sheet_file
        and "\\" not in sheet_file
        and ".." not in sheet_file
        and sheet_file.lower().endswith(".md")
        and sheet_file[:-3] == task_id
    ):
        return task_id, f".taskboard/tasks/{sheet_file}"
    return task_id, f".taskboard/tasks/{task_id}.md"


def _error_message(value: str) -> str:
    # Git stderr and worktree errors can include arbitrary host paths, even
    # quoted, multiline or containing spaces. Never forward path-bearing details.
    message = _clean(value)
    if "/" in message or "\\" in message:
        if message.startswith("invalid config file "):
            return "Invalid taskboard configuration"
        if message.startswith("no .taskboard/"):
            return "Taskboard is not initialized. Run 'atb init' first"
        if message.startswith("worktree ") and message.endswith(" does not exist"):
            return "Worktree does not exist"
        return "Check the task branch, worktree and repository configuration"
    return message or "Task check failed"


@dataclass(frozen=True)
class _Finding:
    task_id: str
    rule: str
    level: str
    message: str
    path: str | None
    sheet: str | None = None
    line: int | None = None


def _line(item: dict[str, Any]) -> int | None:
    value = item.get("line")
    return value if type(value) is int and value > 0 else None


def _lint_findings(result: dict[str, Any]) -> Iterator[_Finding]:
    for item in result["findings"]:
        task_id, path = _task(item["id"], item.get("sheet_file"))
        rule = _clean(item["rule"])
        if not rule or "/" in rule or "\\" in rule:
            rule = "unknown"
        message = _clean(item["message"])
        # A task sheet may contain absolute paths in allow/deny patterns.
        if _HOST_PATH.search(message):
            message = "Check the paths in the task sheet"
        level = "warning" if item["level"] == "warn" else "error"
        yield _Finding(task_id, rule, level, f"{task_id} {rule}: {message}", path, line=_line(item))


def _check_findings(payload: dict[str, Any], *, strict: bool = False) -> Iterator[_Finding]:
    for item in (*payload.get("tasks", [payload]), *payload.get("skipped", [])):
        task_id, sheet = _task(item["id"], item.get("sheet_file"))
        for key, reason in (("denied", "denied by scope"), ("outside", "outside allowed scope")):
            for name in item.get(key, []):
                line = None
                if isinstance(name, dict):
                    line = _line(name)
                    name = name.get("path")
                path = _safe_rel_path(name)
                message = f"{task_id}: {_clean(path) if path else '[path omitted]'} is {reason}"
                yield _Finding(task_id, f"scope-{key}", "error", message, path, sheet, line)
        test = item.get("test") or {}
        code = test.get("exit_code", 0)
        home_writes = test.get("home_writes") or item.get("home_writes")
        if code or home_writes:
            # Never echo a test command or its captured output into a CI log.
            reasons = []
            if code:
                reasons.append(f"tests exited with code {code}" if isinstance(code, int) else "tests failed")
            if home_writes:
                reasons.append("tests wrote to isolated HOME")
            yield _Finding(task_id, "test-failed", "error", f"{task_id}: {', '.join(reasons)}", sheet)
        if item.get("error") is not None:
            message = _error_message(item["error"])
            yield _Finding(task_id, "task-error", "error", f"{task_id}: {message}", sheet, line=_line(item))
        if item.get("warning"):
            message = _error_message(item["warning"])
            yield _Finding(task_id, "incomplete-coverage", "warning", f"{task_id}: {message}", sheet, line=_line(item))
        if item.get("uncommitted"):
            message = f"{task_id}: uncommitted changes in {len(item['uncommitted'])} file(s)"
            yield _Finding(task_id, "uncommitted", "error" if strict else "warning", message, sheet)


def _github(command: str, findings: Iterable[_Finding]) -> str:
    lines = []
    for finding in findings:
        label = finding.rule
        if command == "check" and finding.task_id:
            kind = "error" if finding.rule == "task-error" else finding.rule
            label = f"{finding.task_id} / {kind}"
        title = _property(f"atb {command} ({label})")
        # A literal legacy marker cannot be sent as a truthful file property.
        file = f"file={_property(finding.path)}," if finding.path and "##[" not in finding.path else ""
        if file and finding.line:
            file += f"line={finding.line},"
        lines.append(f"::{finding.level} {file}title={title}::{_data(finding.message)}")
    return "\n".join(lines)


def _sarif_text(value: str) -> str:
    # SARIF 2.1.0 §3.11.5 reserves single braces for argument placeholders.
    return value.replace("{", "{{").replace("}", "}}")


def _sarif(command: str, findings: Iterable[_Finding]) -> str:
    rules = {}
    results = []
    for finding in findings:
        rule_id = f"atb/{command}/{finding.rule}"
        if rule_id not in rules or finding.level == "error":
            rules[rule_id] = {
                "id": rule_id,
                "shortDescription": {"text": _sarif_text(finding.rule.replace("-", " ").capitalize())},
                "defaultConfiguration": {"level": finding.level},
            }
        result = {
            "ruleId": rule_id,
            "level": finding.level,
            "message": {"text": _sarif_text(finding.message)},
            "properties": {"taskId": finding.task_id},
        }
        path = finding.path or finding.sheet or ".taskboard/config.toml"
        uri = quote(path, safe="/")
        physical = {"artifactLocation": {"uri": uri}}
        if finding.path and finding.line:
            physical["region"] = {"startLine": finding.line}
        result["locations"] = [{"physicalLocation": physical}]
        results.append(result)
    driver = {
        "name": "agent-taskboard",
        "version": __version__,
        "informationUri": "https://github.com/LingXi-fur/agent-taskboard",
        "rules": [rules[key] for key in sorted(rules)],
    }
    return json.dumps({
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{"tool": {"driver": driver}, "results": results}],
    }, indent=2)


def render_error(command: str, fmt: str, message: str, *, task_id: str = "", line: int | None = None) -> str:
    """Report a command failure before a task result is available."""
    path = _task(task_id)[1] if task_id else None
    finding = _Finding(task_id, "error", "error", _error_message(message), path, line=line)
    return (_github if fmt == "github" else _sarif)(command, [finding])


def render_lint_github(result: dict[str, Any]) -> str:
    return _github("lint", _lint_findings(result))


def render_lint_sarif(result: dict[str, Any]) -> str:
    return _sarif("lint", _lint_findings(result))


def render_check_github(payload: dict[str, Any], *, strict: bool = False) -> str:
    return _github("check", _check_findings(payload, strict=strict))


def render_check_sarif(payload: dict[str, Any], *, strict: bool = False) -> str:
    return _sarif("check", _check_findings(payload, strict=strict))
