"""Static security and guardrail tests for .github/workflows/*.yml.

Uses pure Python 3.11+ stdlib only (no PyYAML or third-party dependencies).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
import tomllib
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"

_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?:\s+(.*))?$")
_BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]?\d*|\d*[+-]?)$")

_EXPR_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<OP>&&|\|\||==|!=|[!(),])
        | '(?P<STR>(?:''|[^'])*)'
        | (?P<NUM>\d+)
        | (?P<IDENT>[A-Za-z_][A-Za-z0-9_.-]*)
    )
    """,
    re.VERBOSE,
)

# High-confidence provider token and private-key patterns.
_HARDCODED_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "GitHub token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("PyPI API token", re.compile(r"\bpypi-[A-Za-z0-9_-]{16,}\b")),
    ("AWS access key ID", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "Provider API secret key",
        re.compile(
            r"\b(?:sk-(?:live|test|proj|ant-api)[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{35})\b"
        ),
    ),
    (
        "Private key block",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
    ),
    (
        "Embedded URL credentials",
        re.compile(r"https?://[^/\s:@$'\"{}]+:[^/\s@$'\"{}]+@[A-Za-z0-9.-]+"),
    ),
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|[_-])(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?token)$",
    re.IGNORECASE,
)
_SAFE_SECRET_VALUE_RE = re.compile(
    r"^(?:\$\{\{\s*(?:secrets\.[A-Za-z0-9_]+|github\.token)\s*\}\}|\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})$"
)
_SHELL_SECRET_ASSIGN_RE = re.compile(
    r"(?:^|[;&|])\s*(?:export\s+)?([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|PRIVATE_KEY))=(\"[^\"]*\"|'[^']*'|[^\s;|&]+)",
    re.MULTILINE,
)
_AUTH_HEADER_LITERAL_RE = re.compile(
    r"Authorization:\s*(?:Bearer|token|Basic)\s+([^\s'\"$]+)",
    re.IGNORECASE,
)
_UNTRUSTED_RUN_EXPR_RE = re.compile(
    r"\$\{\{\s*(?:github\.event\.|github\.head_ref\b|inputs\.)"
)


def _strip_comment(line: str) -> str:
    """Strip an unquoted trailing YAML comment."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _is_block_scalar(value: str) -> bool:
    return bool(_BLOCK_SCALAR_RE.fullmatch(value.strip()))


def _first_indent(lines: list[str]) -> int | None:
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return len(line) - len(line.lstrip(" "))
    return None


def _parse_mapping_blocks(
    lines: list[str], base_indent: int | None = None
) -> dict[str, tuple[str, list[str]]]:
    """Parse a YAML mapping at base_indent into {key: (inline_value, body_lines)}."""
    if base_indent is None:
        base_indent = _first_indent(lines)
        if base_indent is None:
            return {}

    result: dict[str, tuple[str, list[str]]] = {}
    current_key: str | None = None
    current_inline = ""
    current_body: list[str] = []
    in_block_scalar = False

    def flush() -> None:
        if current_key is not None:
            result[current_key] = (current_inline, current_body.copy())

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if current_key is not None:
                current_body.append(line)
            continue
        indent = len(line) - len(line.lstrip(" "))
        if in_block_scalar and indent > base_indent:
            current_body.append(line)
            continue
        if stripped.startswith("#"):
            if current_key is not None and indent > base_indent:
                current_body.append(line)
            continue
        if indent == base_indent:
            code = _strip_comment(line[base_indent:])
            match = _KEY_RE.match(code)
            if match:
                flush()
                current_key = match.group(1)
                current_inline = (match.group(2) or "").strip()
                current_body = []
                in_block_scalar = _is_block_scalar(current_inline)
                continue
        if current_key is not None and indent > base_indent:
            current_body.append(line)

    flush()
    return result


def _parse_scalar(inline: str, body: list[str]) -> str:
    """Resolve an inline, folded (>), or literal (|) YAML scalar."""
    indicator = inline.strip()
    if _is_block_scalar(indicator):
        if indicator.startswith(">"):
            return " ".join(line.strip() for line in body if line.strip())
        return textwrap.dedent("\n".join(body)).strip("\n")
    return _unquote(indicator)


def _parse_flat_mapping(lines: list[str]) -> dict[str, str]:
    blocks = _parse_mapping_blocks(lines)
    return {k: _parse_scalar(inline, body) for k, (inline, body) in blocks.items()}


def _parse_list_or_inline(inline: str, body: list[str]) -> list[str]:
    """Parse either an inline YAML sequence [a, b] or a block '- item' list."""
    raw = inline.strip()
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_unquote(part) for part in inner.split(",") if part.strip()]
    items: list[str] = []
    for line in body:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- "):
            items.append(_unquote(_strip_comment(stripped[2:])))
    return items


def _parse_sequence_of_mappings(lines: list[str]) -> list[dict[str, tuple[str, list[str]]]]:
    """Parse a YAML list of mapping items (such as job steps or matrix.include)."""
    item_indent: int | None = None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "-" or stripped.startswith("- "):
            item_indent = len(line) - len(line.lstrip(" "))
            break
    if item_indent is None:
        return []

    chunks: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if current is not None:
                current.append(line)
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == item_indent and (stripped == "-" or stripped.startswith("- ")):
            if current is not None:
                chunks.append(current)
            current = [line]
            continue
        if current is not None and indent > item_indent:
            current.append(line)
    if current is not None:
        chunks.append(current)

    parsed: list[dict[str, tuple[str, list[str]]]] = []
    for chunk in chunks:
        first = chunk[0]
        after_dash = first[item_indent + 1 :]
        if after_dash.strip():
            extra_spaces = len(after_dash) - len(after_dash.lstrip(" "))
            mapping_indent = item_indent + 1 + extra_spaces
            normalized = [(" " * mapping_indent) + first[mapping_indent:]] + chunk[1:]
        else:
            normalized = chunk[1:]
            mapping_indent = _first_indent(normalized)
        parsed.append(_parse_mapping_blocks(normalized, mapping_indent))
    return parsed


def _parse_permissions(inline: str, body: list[str]) -> dict[str, str] | str:
    raw = inline.strip()
    if raw == "{}":
        return {}
    if raw:
        return _unquote(raw)
    return _parse_flat_mapping(body)


def _parse_needs(inline: str, body: list[str]) -> set[str]:
    raw = inline.strip()
    if raw.startswith("[") or (not raw and body):
        return set(_parse_list_or_inline(inline, body))
    val = _unquote(raw)
    return {val} if val else set()


def _load_workflow(path: Path) -> tuple[str, dict[str, tuple[str, list[str]]]]:
    text = path.read_bytes().decode("utf-8")
    return text, _parse_mapping_blocks(text.splitlines(), base_indent=0)


def _workflow_jobs(
    top: dict[str, tuple[str, list[str]]],
) -> dict[str, dict[str, tuple[str, list[str]]]]:
    if "jobs" not in top:
        return {}
    _, jobs_body = top["jobs"]
    raw_jobs = _parse_mapping_blocks(jobs_body)
    return {
        job_name: _parse_mapping_blocks(job_body)
        for job_name, (_, job_body) in raw_jobs.items()
    }


def _job_steps(
    job: dict[str, tuple[str, list[str]]],
) -> list[dict[str, tuple[str, list[str]]]]:
    if "steps" not in job:
        return []
    _, steps_body = job["steps"]
    return _parse_sequence_of_mappings(steps_body)


def _eval_gha_condition(expr: str, context: dict[str, Any]) -> bool:
    """Evaluate a GitHub Actions boolean `if:` expression over a test context."""
    cleaned = expr.strip()
    if cleaned.startswith("${{") and cleaned.endswith("}}"):
        cleaned = cleaned[3:-2].strip()

    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(cleaned):
        match = _EXPR_TOKEN_RE.match(cleaned, pos)
        if not match:
            raise ValueError(f"Unexpected token in expression at {pos}: {cleaned[pos:]!r}")
        kind = match.lastgroup
        assert kind is not None
        tokens.append((kind, match.group(kind)))
        pos = match.end()
    if not tokens:
        raise ValueError("Empty expression")

    idx = 0

    def peek() -> tuple[str, str] | None:
        return tokens[idx] if idx < len(tokens) else None

    def consume(expected_kind: str | None = None, expected_val: str | None = None) -> tuple[str, str]:
        nonlocal idx
        tok = peek()
        if tok is None:
            raise ValueError("Unexpected end of expression")
        if expected_kind is not None and tok[0] != expected_kind:
            raise ValueError(f"Expected {expected_kind}, got {tok!r}")
        if expected_val is not None and tok[1] != expected_val:
            raise ValueError(f"Expected {expected_val!r}, got {tok!r}")
        idx += 1
        return tok

    def parse_or() -> Any:
        left = parse_and()
        while peek() == ("OP", "||"):
            consume("OP", "||")
            right = parse_and()
            left = bool(left) or bool(right)
        return left

    def parse_and() -> Any:
        left = parse_not()
        while peek() == ("OP", "&&"):
            consume("OP", "&&")
            right = parse_not()
            left = bool(left) and bool(right)
        return left

    def parse_not() -> Any:
        if peek() == ("OP", "!"):
            consume("OP", "!")
            return not bool(parse_not())
        return parse_cmp()

    def parse_cmp() -> Any:
        left = parse_primary()
        tok = peek()
        if tok in (("OP", "=="), ("OP", "!=")):
            _, op = consume("OP")
            right = parse_primary()
            return (left == right) if op == "==" else (left != right)
        return left

    def parse_primary() -> Any:
        tok = peek()
        if tok is None:
            raise ValueError("Unexpected end of expression")
        kind, val = tok
        if tok == ("OP", "("):
            consume("OP", "(")
            inner = parse_or()
            consume("OP", ")")
            return inner
        if kind == "STR":
            consume("STR")
            return val.replace("''", "'")
        if kind == "NUM":
            consume("NUM")
            return int(val)
        if kind == "IDENT":
            consume("IDENT")
            if peek() == ("OP", "("):
                consume("OP", "(")
                args: list[Any] = []
                if peek() != ("OP", ")"):
                    args.append(parse_or())
                    while peek() == ("OP", ","):
                        consume("OP", ",")
                        args.append(parse_or())
                consume("OP", ")")
                fn = val.lower()
                if fn == "startswith" and len(args) == 2:
                    return str(args[0]).lower().startswith(str(args[1]).lower())
                if fn == "endswith" and len(args) == 2:
                    return str(args[0]).lower().endswith(str(args[1]).lower())
                if fn == "contains" and len(args) == 2:
                    return str(args[1]).lower() in str(args[0]).lower()
                raise ValueError(f"Unsupported function call: {val}({len(args)} args)")
            if val == "true":
                return True
            if val == "false":
                return False
            if val not in context:
                raise KeyError(f"Unknown context variable {val!r} in {expr!r}")
            return context[val]
        raise ValueError(f"Unexpected token: {tok!r}")

    value = bool(parse_or())
    if idx != len(tokens):
        raise ValueError(f"Trailing tokens in expression: {tokens[idx:]!r}")
    return value


def _find_hardcoded_secrets(text: str, workflow_name: str = "<workflow>") -> list[str]:
    """Scan a GitHub Actions workflow for hardcoded tokens, secrets, or credentials."""
    findings: list[str] = []

    for label, pattern in _HARDCODED_SECRET_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(f"{workflow_name}: matched {label} pattern")

    top = _parse_mapping_blocks(text.splitlines(), base_indent=0)

    def check_kv_mapping(scope: str, mapping_body: list[str]) -> None:
        for key, val in _parse_flat_mapping(mapping_body).items():
            if not _SENSITIVE_KEY_RE.search(key):
                continue
            stripped = val.strip()
            if not stripped:
                continue
            if not _SAFE_SECRET_VALUE_RE.fullmatch(stripped):
                findings.append(
                    f"{workflow_name} ({scope}): sensitive key {key!r} has non-secret literal value"
                )

    if "env" in top:
        check_kv_mapping("workflow env", top["env"][1])

    for job_name, job in _workflow_jobs(top).items():
        if "env" in job:
            check_kv_mapping(f"job {job_name} env", job["env"][1])
        for idx, step in enumerate(_job_steps(job), start=1):
            step_label = (
                _parse_scalar(*step["name"]) if "name" in step else f"step #{idx}"
            )
            if "env" in step:
                check_kv_mapping(f"{job_name}/{step_label} env", step["env"][1])
            if "with" in step:
                check_kv_mapping(f"{job_name}/{step_label} with", step["with"][1])
            if "run" in step:
                run_text = _parse_scalar(*step["run"])
                for match in _SHELL_SECRET_ASSIGN_RE.finditer(run_text):
                    var_name, rhs = match.group(1), _unquote(match.group(2))
                    if rhs and not rhs.startswith(("$", "${{")):
                        findings.append(
                            f"{workflow_name} ({job_name}/{step_label}): "
                            f"hardcoded shell assignment to {var_name}"
                        )
                for match in _AUTH_HEADER_LITERAL_RE.finditer(run_text):
                    cred = match.group(1)
                    if not cred.startswith(("$", "${{")):
                        findings.append(
                            f"{workflow_name} ({job_name}/{step_label}): "
                            "hardcoded Authorization header credential"
                        )

    return findings


class AllWorkflowsSecurityTests(unittest.TestCase):
    def _workflow_files(self) -> list[Path]:
        files = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertTrue(files, f"No workflow files found in {WORKFLOWS_DIR}")
        return files

    def test_all_workflows_are_valid_utf8_and_declare_explicit_permissions(self):
        allowed_levels = {"read", "write", "none"}
        for path in self._workflow_files():
            with self.subTest(workflow=path.name):
                _, top = _load_workflow(path)
                self.assertIn(
                    "permissions",
                    top,
                    f"{path.name} must declare explicit top-level permissions:",
                )
                perms = _parse_permissions(*top["permissions"])
                self.assertIsInstance(
                    perms,
                    dict,
                    f"{path.name} permissions must be an explicit mapping, not {perms!r}",
                )
                assert isinstance(perms, dict)
                for scope, level in perms.items():
                    self.assertIn(
                        level,
                        allowed_levels,
                        f"{path.name} has invalid permission {scope}: {level!r}",
                    )
                for job_name, job in _workflow_jobs(top).items():
                    if "permissions" in job:
                        job_perms = _parse_permissions(*job["permissions"])
                        self.assertIsInstance(
                            job_perms,
                            dict,
                            f"{path.name}:{job_name} permissions must be a mapping, not {job_perms!r}",
                        )
                        assert isinstance(job_perms, dict)
                        for scope, level in job_perms.items():
                            self.assertIn(
                                level,
                                allowed_levels,
                                f"{path.name}:{job_name} has invalid permission {scope}: {level!r}",
                            )

    def test_every_checkout_step_across_all_workflows_disables_persist_credentials(self):
        total_checkouts = 0
        for path in self._workflow_files():
            _, top = _load_workflow(path)
            for job_name, job in _workflow_jobs(top).items():
                for idx, step in enumerate(_job_steps(job), start=1):
                    uses = _parse_scalar(*step["uses"]) if "uses" in step else ""
                    if not uses.startswith("actions/checkout@"):
                        continue
                    total_checkouts += 1
                    with self.subTest(workflow=path.name, job=job_name, step=idx):
                        self.assertIn(
                            "with",
                            step,
                            f"{path.name}:{job_name} step #{idx} checkout missing 'with:' block",
                        )
                        with_map = _parse_flat_mapping(step["with"][1])
                        self.assertEqual(
                            with_map.get("persist-credentials"),
                            "false",
                            f"{path.name}:{job_name} step #{idx} checkout must set persist-credentials: false",
                        )
        self.assertGreaterEqual(total_checkouts, 2)

    def test_zero_hardcoded_secrets_or_plaintext_tokens_across_workflows(self):
        for path in self._workflow_files():
            with self.subTest(workflow=path.name):
                text = path.read_bytes().decode("utf-8")
                findings = _find_hardcoded_secrets(text, path.name)
                self.assertEqual(findings, [], "\n".join(findings))

    def test_no_untrusted_github_expressions_interpolated_directly_in_run_scripts(self):
        for path in self._workflow_files():
            _, top = _load_workflow(path)
            for job_name, job in _workflow_jobs(top).items():
                for idx, step in enumerate(_job_steps(job), start=1):
                    if "run" not in step:
                        continue
                    run_text = _parse_scalar(*step["run"])
                    with self.subTest(workflow=path.name, job=job_name, step=idx):
                        self.assertIsNone(
                            _UNTRUSTED_RUN_EXPR_RE.search(run_text),
                            f"{path.name}:{job_name} step #{idx} interpolates untrusted "
                            "GitHub expression directly inside run: (pass via env: instead)",
                        )


class CIWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.path = WORKFLOWS_DIR / "ci.yml"
        cls.text, cls.top = _load_workflow(cls.path)
        cls.jobs = _workflow_jobs(cls.top)

    def _all_steps(self) -> list[dict[str, tuple[str, list[str]]]]:
        steps: list[dict[str, tuple[str, list[str]]]] = []
        for job in self.jobs.values():
            steps.extend(_job_steps(job))
        return steps

    def test_ci_declares_minimal_contents_read_permissions(self):
        self.assertIn("permissions", self.top)
        perms = _parse_permissions(*self.top["permissions"])
        self.assertEqual(perms, {"contents": "read"})
        for job_name, job in self.jobs.items():
            if "permissions" in job:
                job_perms = _parse_permissions(*job["permissions"])
                self.assertEqual(
                    job_perms,
                    {"contents": "read"},
                    f"ci.yml job {job_name} must not elevate permissions beyond contents: read",
                )

    def test_ci_checkouts_enforce_persist_credentials_false(self):
        checkouts = [
            step
            for step in self._all_steps()
            if "uses" in step and _parse_scalar(*step["uses"]).startswith("actions/checkout@")
        ]
        self.assertGreaterEqual(len(checkouts), 1, "ci.yml must have an actions/checkout step")
        for idx, step in enumerate(checkouts, start=1):
            with self.subTest(checkout=idx):
                self.assertIn("with", step)
                with_map = _parse_flat_mapping(step["with"][1])
                self.assertEqual(with_map.get("persist-credentials"), "false")

    def test_ci_matrix_covers_required_platforms_and_python_versions(self):
        oses: set[str] = set()
        pythons: set[str] = set()
        for job in self.jobs.values():
            if "strategy" not in job:
                continue
            strategy = _parse_mapping_blocks(job["strategy"][1])
            if "matrix" not in strategy:
                continue
            matrix = _parse_mapping_blocks(strategy["matrix"][1])
            if "os" in matrix:
                oses.update(_parse_list_or_inline(*matrix["os"]))
            if "python-version" in matrix:
                pythons.update(_parse_list_or_inline(*matrix["python-version"]))
            if "include" in matrix:
                for entry in _parse_sequence_of_mappings(matrix["include"][1]):
                    if "os" in entry:
                        oses.add(_parse_scalar(*entry["os"]))
                    if "python-version" in entry:
                        pythons.add(_parse_scalar(*entry["python-version"]))

        required_oses = {"ubuntu-latest", "macos-15", "windows-latest"}
        required_pythons = {"3.11", "3.12", "3.13", "3.14"}
        self.assertTrue(
            required_oses <= oses,
            f"ci.yml matrix missing OS runners: {sorted(required_oses - oses)} (found: {sorted(oses)})",
        )
        self.assertTrue(
            required_pythons <= pythons,
            f"ci.yml matrix missing Python versions: {sorted(required_pythons - pythons)} (found: {sorted(pythons)})",
        )

    def test_ci_runs_unit_tests_in_both_utc_and_asia_shanghai(self):
        tested_timezones: set[str] = set()
        for step in self._all_steps():
            if "run" not in step:
                continue
            run_text = _parse_scalar(*step["run"])
            if not re.search(r"\bunittest\s+discover\b", run_text):
                continue
            env_map = _parse_flat_mapping(step["env"][1]) if "env" in step else {}
            if "TZ" in env_map:
                tested_timezones.add(env_map["TZ"])
            for line in run_text.splitlines():
                if line.lstrip().startswith("#"):
                    continue
                for tz in re.findall(r"\bTZ=([A-Za-z0-9_/+:-]+)", line):
                    tested_timezones.add(tz)

        required_tzs = {"UTC", "Asia/Shanghai"}
        self.assertTrue(
            required_tzs <= tested_timezones,
            f"ci.yml must run unittest discover in both UTC and Asia/Shanghai; found {sorted(tested_timezones)}",
        )

    def test_ci_runs_walkthrough_example(self):
        self.assertTrue((ROOT / "examples" / "walkthrough.sh").is_file())
        runs = [_parse_scalar(*step["run"]) for step in self._all_steps() if "run" in step]
        self.assertTrue(
            any("examples/walkthrough.sh" in cmd for cmd in runs),
            "ci.yml must run examples/walkthrough.sh",
        )

    def test_ci_builds_wheel_and_sdist_and_runs_strict_twine_check(self):
        runs = [_parse_scalar(*step["run"]) for step in self._all_steps() if "run" in step]
        build_steps = [cmd for cmd in runs if re.search(r"\bpython3?\s+-m\s+build\b", cmd)]
        self.assertTrue(build_steps, "ci.yml must build sdist and wheel via `python -m build`")
        for cmd in build_steps:
            self.assertIsNone(
                re.search(r"\bpython3?\s+-m\s+build\b[^\n]*\s--(?:sdist|wheel)\b", cmd),
                "ci.yml must build both sdist and wheel (not only one distribution format)",
            )
        self.assertTrue(
            any(re.search(r"\btwine\s+check\s+--strict\b", cmd) for cmd in runs),
            "ci.yml must run `twine check --strict`",
        )
        self.assertTrue(
            any("dist/*.whl" in cmd for cmd in runs),
            "ci.yml must install and smoke-test the built wheel (dist/*.whl)",
        )

    def test_ci_validates_docs_relative_links(self):
        runs = [_parse_scalar(*step["run"]) for step in self._all_steps() if "run" in step]
        docs_link_steps = [
            cmd
            for cmd in runs
            if ('Path("docs").glob("*.md")' in cmd or "docs/*.md" in cmd)
            and ("is_file()" in cmd or "exists()" in cmd)
            and "https://" in cmd
        ]
        self.assertTrue(
            docs_link_steps,
            "ci.yml must validate relative links across docs/*.md",
        )

    def test_ci_runs_browser_smoke_script(self):
        self.assertTrue((ROOT / "scripts" / "browser_smoke.py").is_file())
        runs = [_parse_scalar(*step["run"]) for step in self._all_steps() if "run" in step]
        self.assertTrue(
            any("scripts/browser_smoke.py" in cmd for cmd in runs),
            "ci.yml must run scripts/browser_smoke.py",
        )


class ReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.path = WORKFLOWS_DIR / "release.yml"
        if not cls.path.is_file():
            raise AssertionError(f"Missing required release workflow: {cls.path}")
        cls.text, cls.top = _load_workflow(cls.path)
        cls.jobs = _workflow_jobs(cls.top)

    def _all_steps(self) -> list[dict[str, tuple[str, list[str]]]]:
        steps: list[dict[str, tuple[str, list[str]]]] = []
        for job in self.jobs.values():
            steps.extend(_job_steps(job))
        return steps

    def test_release_workflow_exists_and_is_valid_utf8(self):
        self.assertTrue(self.path.is_file(), ".github/workflows/release.yml must exist")
        decoded = self.path.read_bytes().decode("utf-8")
        self.assertGreater(len(decoded.strip()), 0)

    def test_release_permissions_are_clean_and_least_privilege(self):
        self.assertIn("permissions", self.top)
        top_perms = _parse_permissions(*self.top["permissions"])
        self.assertEqual(
            top_perms,
            {"contents": "read"},
            "release.yml top-level permissions must stay minimal (contents: read)",
        )

        self.assertIn("verify-and-build", self.jobs)
        verify_job = self.jobs["verify-and-build"]
        if "permissions" in verify_job:
            self.assertEqual(
                _parse_permissions(*verify_job["permissions"]),
                {"contents": "read"},
            )

        self.assertIn("publish-pypi", self.jobs)
        pypi_job = self.jobs["publish-pypi"]
        self.assertIn("permissions", pypi_job)
        self.assertEqual(
            _parse_permissions(*pypi_job["permissions"]),
            {"id-token": "write"},
            "publish-pypi must scope permissions strictly to id-token: write (OIDC)",
        )

        self.assertIn("github-release", self.jobs)
        gh_job = self.jobs["github-release"]
        self.assertIn("permissions", gh_job)
        self.assertEqual(
            _parse_permissions(*gh_job["permissions"]),
            {"contents": "write"},
            "github-release must scope permissions strictly to contents: write",
        )

    def test_release_checkouts_enforce_persist_credentials_false(self):
        checkouts = [
            step
            for step in self._all_steps()
            if "uses" in step and _parse_scalar(*step["uses"]).startswith("actions/checkout@")
        ]
        self.assertGreaterEqual(
            len(checkouts),
            1,
            "release.yml must have actions/checkout steps",
        )
        for idx, step in enumerate(checkouts, start=1):
            with self.subTest(checkout=idx):
                self.assertIn("with", step)
                with_map = _parse_flat_mapping(step["with"][1])
                self.assertEqual(with_map.get("persist-credentials"), "false")

    def test_release_verifies_semver_tag_matches_pyproject_version(self):
        # Trigger must watch v*.*.* tags.
        on_map = _parse_mapping_blocks(self.top["on"][1])
        self.assertIn("push", on_map)
        push_map = _parse_mapping_blocks(on_map["push"][1])
        self.assertIn("tags", push_map)
        tags = _parse_list_or_inline(*push_map["tags"])
        self.assertIn("v*.*.*", tags)

        verify_steps = _job_steps(self.jobs["verify-and-build"])
        matching_steps = [
            step
            for step in verify_steps
            if "run" in step
            and "pyproject.toml" in _parse_scalar(*step["run"])
            and "refs/tags/v" in _parse_scalar(*step["run"])
        ]
        self.assertEqual(
            len(matching_steps),
            1,
            "verify-and-build must contain a tag vs pyproject.toml version check step",
        )
        verify_step = matching_steps[0]
        self.assertIn("if", verify_step)
        step_if = _parse_scalar(*verify_step["if"])
        self.assertTrue(
            _eval_gha_condition(
                step_if,
                {"github.event_name": "push", "inputs.publish_pypi": False},
            )
        )
        self.assertTrue(
            _eval_gha_condition(
                step_if,
                {"github.event_name": "workflow_dispatch", "inputs.publish_pypi": True},
            )
        )

        # Execute the step's embedded Python check to ensure it enforces vX.Y.Z == pyproject.toml.
        run_script = _parse_scalar(*verify_step["run"])
        heredoc = re.search(
            r"python3?\s+-\s+<<'PY'\n(.*?)\nPY(?:\s|$)",
            run_script,
            re.DOTALL,
        )
        self.assertIsNotNone(heredoc, "Tag verification step must run an embedded Python check")
        py_code = textwrap.dedent(heredoc.group(1))
        version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
            "project"
        ]["version"]

        for ref, should_pass in (
            (f"refs/tags/v{version}", True),
            ("refs/heads/main", False),
            (f"refs/heads/v{version}", False),
            (f"refs/tags/{version}", False),
            ("refs/tags/v0.0.0", False),
            (f"refs/tags/v{version}-rc1", False),
        ):
            with self.subTest(ref=ref):
                proc = subprocess.run(
                    [sys.executable, "-c", py_code],
                    cwd=ROOT,
                    env={**os.environ, "GITHUB_REF": ref},
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(
                    proc.returncode == 0,
                    should_pass,
                    f"Unexpected result for {ref!r}: rc={proc.returncode}, stderr={proc.stderr!r}",
                )

    def test_release_blocks_untagged_workflow_dispatch_pypi_publication(self):
        # workflow_dispatch input publish_pypi must default to false.
        on_map = _parse_mapping_blocks(self.top["on"][1])
        self.assertIn("workflow_dispatch", on_map)
        wd_map = _parse_mapping_blocks(on_map["workflow_dispatch"][1])
        inputs_map = _parse_mapping_blocks(wd_map["inputs"][1])
        publish_input = _parse_flat_mapping(inputs_map["publish_pypi"][1])
        self.assertEqual(publish_input.get("default"), "false")

        # Both publish-pypi and github-release must depend on verify-and-build and
        # require a v* tag even when workflow_dispatch sets publish_pypi=true.
        truth_table = (
            ("push", "refs/tags/v1.2.3", False, True),
            ("workflow_dispatch", "refs/tags/v1.2.3", True, True),
            ("workflow_dispatch", "refs/tags/v1.2.3", False, False),
            ("workflow_dispatch", "refs/heads/main", True, False),
            ("workflow_dispatch", "refs/heads/main", False, False),
            ("push", "refs/heads/main", False, False),
        )
        for job_name in ("publish-pypi", "github-release"):
            job = self.jobs[job_name]
            self.assertIn("needs", job)
            needs = _parse_needs(*job["needs"])
            self.assertIn("verify-and-build", needs)
            self.assertIn("if", job)
            cond = _parse_scalar(*job["if"])
            for event_name, ref, publish_pypi, expected in truth_table:
                with self.subTest(
                    job=job_name,
                    event=event_name,
                    ref=ref,
                    publish_pypi=publish_pypi,
                ):
                    actual = _eval_gha_condition(
                        cond,
                        {
                            "github.event_name": event_name,
                            "github.ref": ref,
                            "inputs.publish_pypi": publish_pypi,
                        },
                    )
                    self.assertEqual(
                        actual,
                        expected,
                        f"{job_name} if-condition {cond!r} returned {actual} instead of {expected}",
                    )

    def test_release_builds_wheel_sdist_sha256sums_and_runs_strict_twine_check(self):
        verify_runs = [
            _parse_scalar(*step["run"])
            for step in _job_steps(self.jobs["verify-and-build"])
            if "run" in step
        ]
        build_runs = [
            cmd for cmd in verify_runs if re.search(r"\bpython3?\s+-m\s+build\b", cmd)
        ]
        self.assertTrue(build_runs, "verify-and-build must build sdist and wheel")
        for cmd in build_runs:
            self.assertIsNone(
                re.search(r"\bpython3?\s+-m\s+build\b[^\n]*\s--(?:sdist|wheel)\b", cmd),
                "release build must produce both sdist and wheel",
            )
        self.assertTrue(
            any(re.search(r"\btwine\s+check\s+--strict\b", cmd) for cmd in verify_runs),
            "verify-and-build must run `twine check --strict`",
        )
        self.assertTrue(
            any(
                "SHA256SUMS.txt" in cmd and "*.whl" in cmd and "*.tar.gz" in cmd
                for cmd in verify_runs
            ),
            "verify-and-build must generate SHA256SUMS.txt covering *.whl and *.tar.gz",
        )

        # PyPI publication must strip SHA256SUMS.txt and publish via Trusted Publishing.
        pypi_steps = _job_steps(self.jobs["publish-pypi"])
        self.assertTrue(
            any(
                "run" in step and "SHA256SUMS.txt" in _parse_scalar(*step["run"])
                for step in pypi_steps
            ),
            "publish-pypi must remove SHA256SUMS.txt before uploading to PyPI",
        )
        pypi_publish_steps = [
            step
            for step in pypi_steps
            if "uses" in step
            and _parse_scalar(*step["uses"]).startswith("pypa/gh-action-pypi-publish@")
        ]
        self.assertEqual(len(pypi_publish_steps), 1)
        if "with" in pypi_publish_steps[0]:
            with_map = _parse_flat_mapping(pypi_publish_steps[0]["with"][1])
            self.assertNotIn("password", with_map)
            self.assertNotIn("user", with_map)

    def test_release_references_homebrew_formula_generator(self):
        self.assertTrue((ROOT / "scripts" / "gen_homebrew_formula.py").is_file())
        gh_runs = [
            _parse_scalar(*step["run"])
            for step in _job_steps(self.jobs["github-release"])
            if "run" in step
        ]
        self.assertTrue(
            any("scripts/gen_homebrew_formula.py" in cmd for cmd in gh_runs),
            "github-release job must invoke scripts/gen_homebrew_formula.py",
        )
        self.assertTrue(
            any("agent-taskboard.rb" in cmd for cmd in gh_runs),
            "github-release job must emit and attach agent-taskboard.rb",
        )


class CIRetryInfraWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.path = WORKFLOWS_DIR / "ci-retry-infra.yml"
        cls.text, cls.top = _load_workflow(cls.path)
        cls.jobs = _workflow_jobs(cls.top)

    def test_retry_workflow_permissions_and_single_attempt_guardrail(self):
        self.assertEqual(_parse_permissions(*self.top["permissions"]), {"actions": "write"})
        self.assertIn("retry-capacity-cancellation", self.jobs)
        job = self.jobs["retry-capacity-cancellation"]
        self.assertIn("if", job)
        cond = _parse_scalar(*job["if"])
        self.assertTrue(
            _eval_gha_condition(
                cond,
                {
                    "github.event.workflow_run.conclusion": "failure",
                    "github.event.workflow_run.run_attempt": 1,
                },
            )
        )
        self.assertFalse(
            _eval_gha_condition(
                cond,
                {
                    "github.event.workflow_run.conclusion": "failure",
                    "github.event.workflow_run.run_attempt": 2,
                },
            )
        )
        self.assertFalse(
            _eval_gha_condition(
                cond,
                {
                    "github.event.workflow_run.conclusion": "cancelled",
                    "github.event.workflow_run.run_attempt": 1,
                },
            )
        )


class GuardrailDetectorSelfTests(unittest.TestCase):
    def test_secret_scanner_detects_hardcoded_tokens_and_literals(self):
        synthetic_ghp = "ghp_" + ("A" * 36)
        synthetic_pypi = "pypi-" + ("B" * 24)
        sample_yml = textwrap.dedent(
            f"""\
            name: Bad
            permissions:
              contents: read
            jobs:
              t:
                runs-on: ubuntu-latest
                steps:
                  - name: Leak
                    env:
                      API_TOKEN: hardcoded-value
                      SAFE_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}
                    run: |
                      echo {synthetic_ghp}
                      echo {synthetic_pypi}
                      if true; then
                        export TWINE_PASSWORD="plaintext-password"
                      fi
            """
        )
        findings = _find_hardcoded_secrets(sample_yml, "bad.yml")
        self.assertTrue(any("GitHub token" in f for f in findings), findings)
        self.assertTrue(any("PyPI API token" in f for f in findings), findings)
        self.assertTrue(any("API_TOKEN" in f for f in findings), findings)
        self.assertTrue(any("TWINE_PASSWORD" in f for f in findings), findings)
        self.assertFalse(any("SAFE_TOKEN" in f for f in findings), findings)

    def test_condition_evaluator_catches_untagged_dispatch_bypass(self):
        vulnerable = (
            "startsWith(github.ref, 'refs/tags/v') || "
            "(github.event_name == 'workflow_dispatch' && inputs.publish_pypi == true)"
        )
        self.assertTrue(
            _eval_gha_condition(
                vulnerable,
                {
                    "github.event_name": "workflow_dispatch",
                    "github.ref": "refs/heads/main",
                    "inputs.publish_pypi": True,
                },
            )
        )


if __name__ == "__main__":
    unittest.main()
