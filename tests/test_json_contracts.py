"""Contract tests for every ``atb ... --json`` output (T074).

The fixtures in ``tests/fixtures/json_contracts/`` describe the keys and value
types each command printed in a small, deterministic scenario.  A real run must
contain every contract key with a matching type; new keys are allowed.  Array
items are merged across the whole array so heterogeneous rows still describe
one common shape.

Regenerate the fixtures after an intentional output change with::

    UPDATE_JSON_CONTRACTS=1 PYTHONPATH=src python3 -m unittest tests.test_json_contracts

The scenario intentionally covers todo/doing/review tasks, a worktree with
commits, a conflicting branch, notes, a recorded test run and a mocked ``gh``
call.  No network or real ``gh`` invocation happens here.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_taskboard import ci, cli, workspace as workspace_mod  # noqa: E402
from agent_taskboard import sheet as sheet_mod  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "json_contracts"
UPDATE = os.environ.get("UPDATE_JSON_CONTRACTS") == "1"

#: Top-level CLI subcommands accepting ``--json`` that are intentionally exempt
#: from contract fixtures. Kept empty so every ``--json`` command is covered.
EXEMPT_COMMANDS: frozenset[str] = frozenset()

_PRIMITIVE_TYPES = frozenset({"string", "number", "boolean", "null", "any"})
_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unix absolute path", re.compile(r"(?:/Users/|/home/|/tmp/|/var/|/private/)")),
    ("windows drive path", re.compile(r"[A-Za-z]:\\\\")),
    ("iso date/timestamp", re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")),
)


def _json_cli_commands() -> set[str]:
    """Return every top-level CLI subcommand whose parser accepts ``--json``."""
    parser = cli.build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return {
                name
                for name, sub in action.choices.items()
                if any("--json" in opt.option_strings for opt in sub._actions)
            }
    raise AssertionError("atb parser has no subcommands")


def _norm_path(value: str | Path) -> Path:
    """Normalize a path for cross-platform (POSIX/macOS/Windows) comparisons."""
    return Path(value).resolve()


def _validate_contract_schema(spec, path: str, errors: list[str]) -> None:
    """Verify a fixture contains only pure structural schema nodes."""
    if spec is None:
        return
    if isinstance(spec, str):
        if spec not in _PRIMITIVE_TYPES:
            errors.append(f"{path}: unexpected schema type token {spec!r}")
        return
    if isinstance(spec, list):
        if not spec or not all(isinstance(item, str) and item in _PRIMITIVE_TYPES for item in spec):
            errors.append(f"{path}: unexpected union schema {spec!r}")
        return
    if isinstance(spec, dict):
        kind = spec.get("type")
        if kind == "object":
            extra_keys = set(spec) - {"type", "keys", "optional"}
            if extra_keys:
                errors.append(f"{path}: unexpected object schema keys {sorted(extra_keys)}")
            for section in ("keys", "optional"):
                mapping = spec.get(section)
                if mapping is None:
                    continue
                if not isinstance(mapping, dict):
                    errors.append(f"{path}.{section}: expected dict")
                    continue
                for key, child in mapping.items():
                    _validate_contract_schema(child, f"{path}.{key}", errors)
            return
        if kind == "array":
            extra_keys = set(spec) - {"type", "items"}
            if extra_keys:
                errors.append(f"{path}: unexpected array schema keys {sorted(extra_keys)}")
            _validate_contract_schema(spec.get("items"), f"{path}[]", errors)
            return
    errors.append(f"{path}: unsupported contract node {spec!r}")


def _type_name(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _shape(value):
    """Describe one JSON value as a recursive contract fragment."""
    kind = _type_name(value)
    if kind == "object":
        return {
            "type": "object",
            "keys": {key: _shape(item) for key, item in value.items()},
        }
    if kind == "array":
        items = None
        for item in value:
            items = _merge(items, _shape(item))
        return {"type": "array", "items": items}
    return kind


def _merge(left, right):
    """Merge two contract fragments, widening where values differ."""
    if left is None:
        return right
    if right is None:
        return left
    if left == right:
        return left
    if left == "any" or right == "any":
        return "any"
    if isinstance(left, str) and isinstance(right, str):
        if "null" in (left, right):
            # A null value says nothing about the populated type, so treat it
            # as an unconstrained key instead of a strict null contract.
            return "any"
        return sorted({left, right})
    if isinstance(left, list) or isinstance(right, list):
        types = set(left if isinstance(left, list) else [left])
        types |= set(right if isinstance(right, list) else [right])
        if "any" in types or "null" in types:
            return "any"
        return sorted(types)
    if (
        isinstance(left, dict)
        and isinstance(right, dict)
        and left.get("type") == right.get("type") == "object"
    ):
        left_keys = left.get("keys", {})
        right_keys = right.get("keys", {})
        common = set(left_keys) & set(right_keys)
        merged = {
            "type": "object",
            "keys": {
                key: _merge(left_keys[key], right_keys[key])
                for key in sorted(common)
            },
        }
        optional = {}
        for key in sorted((set(left_keys) | set(right_keys)) - common):
            spec = left_keys.get(key) or right_keys.get(key)
            spec = spec or left.get("optional", {}).get(key)
            spec = spec or right.get("optional", {}).get(key)
            if spec is not None:
                optional[key] = spec
        for source in (left.get("optional", {}), right.get("optional", {})):
            for key, spec in source.items():
                if key in merged["keys"]:
                    continue
                optional[key] = _merge(optional.get(key), spec)
        if optional:
            merged["optional"] = {key: optional[key] for key in sorted(optional)}
        return merged
    if (
        isinstance(left, dict)
        and isinstance(right, dict)
        and left.get("type") == right.get("type") == "array"
    ):
        return {
            "type": "array",
            "items": _merge(left.get("items"), right.get("items")),
        }
    return "any"


def _check(value, spec, path, errors):
    if spec is None or spec == "any":
        return
    if isinstance(spec, str):
        if spec == "null":
            # Nullable/unknown at capture time: require the key, not a type.
            return
        actual = _type_name(value)
        if actual != spec:
            errors.append(f"{path}: expected {spec}, got {actual}")
        return
    if isinstance(spec, list):
        actual = _type_name(value)
        if actual not in spec:
            errors.append(f"{path}: expected one of {spec}, got {actual}")
        return
    kind = spec.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            errors.append(f"{path}: expected object, got {_type_name(value)}")
            return
        for key, child in spec.get("keys", {}).items():
            if key not in value:
                errors.append(f"{path}.{key}: missing key")
            else:
                _check(value[key], child, f"{path}.{key}", errors)
        for key, child in spec.get("optional", {}).items():
            if key in value:
                _check(value[key], child, f"{path}.{key}", errors)
        return
    if kind == "array":
        if not isinstance(value, list):
            errors.append(f"{path}: expected array, got {_type_name(value)}")
            return
        items = spec.get("items")
        for index, item in enumerate(value):
            _check(item, items, f"{path}[{index}]", errors)
        return
    errors.append(f"{path}: unsupported contract node {spec!r}")


def _atb(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def _git(repo: Path, *argv: str) -> None:
    subprocess.run(
        ["git", *argv], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )


def _fake_gh(argv: list[str]):
    if argv[:2] == ["run", "list"]:
        return 0, json.dumps([{
            "databaseId": 1,
            "number": 1,
            "workflowName": "CI",
            "workflowDatabaseId": 10,
            "headBranch": "main",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "attempt": 1,
            "createdAt": "2026-12-09T17:11:14Z",
            "updatedAt": "2026-12-09T17:20:00Z",
            "url": "https://example.invalid/runs/1",
        }]), ""
    raise AssertionError(f"unexpected gh call: {argv}")


@contextlib.contextmanager
def _scenario(base: Path):
    home = base / "home"
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "ATB_ANTIGRAVITY_DIR": str(home / "antigravity"),
        "ATB_CACHE_DIR": str(home / "cache"),
        "ATB_CLAUDE_HOME": str(home / "claude"),
        "ATB_CLINE_HOME": str(home / "cline"),
        "ATB_CODEX_HOME": str(home / "codex"),
        "ATB_CURSOR_HOME": str(home / "cursor"),
        "ATB_GEMINI_HOME": str(home / "gemini"),
        "ATB_OPENCODE_HOME": str(home / "opencode"),
        "ATB_WINDSURF_HOME": str(home / "windsurf"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    for path in (
        home,
        home / ".config",
        home / "antigravity",
        home / "cache",
        home / "claude",
        home / "codex",
        home / "gemini",
        home / "opencode",
    ):
        path.mkdir(parents=True, exist_ok=True)

    previous = os.getcwd()
    with mock.patch.dict(os.environ, env):
        repo = base / "demo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "t")
        _git(repo, "config", "user.email", "t@t")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("x\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")
        os.chdir(repo)
        try:
            assert _atb("init")[0] == 0
            body = "## 验收\n\n- [ ] 完成\n"
            for task_id, title, agent in (
                ("T001", "List task", "gemini"),
                ("T002", "Check task", "claude"),
                ("T003", "Review task", "gemini"),
                ("T004", "Idle task", "zcode"),
            ):
                code, _, err = _atb(
                    "new", title, "--agent", agent,
                    "--allow", "src/**", "--body", body,
                )
                assert code == 0, err
            for task_id in ("T002", "T003", "T004"):
                code, _, err = _atb("start", task_id)
                assert code == 0, err

            sheet_path = repo / ".taskboard" / "tasks" / "T002.md"
            sheet = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
            sheet.test = "python3 -c 'pass'"
            sheet_path.write_text(sheet_mod.dump(sheet), encoding="utf-8")

            worktrees = base / "demo-tasks"
            wt2 = worktrees / "T002"
            (wt2 / "src" / "two.py").write_text("two\n", encoding="utf-8")
            (wt2 / "src" / "shared.py").write_text("two\n", encoding="utf-8")
            _git(wt2, "add", "-A")
            _git(wt2, "commit", "-qm", "T002 work")

            wt3 = worktrees / "T003"
            (wt3 / "src" / "three.py").write_text("three\n", encoding="utf-8")
            (wt3 / "src" / "shared.py").write_text("three\n", encoding="utf-8")
            _git(wt3, "add", "-A")
            _git(wt3, "commit", "-qm", "T003 work")

            assert _atb("review", "T003")[0] == 0
            assert _atb("note", "T001", "first note", "--by", "gemini")[0] == 0
            assert _atb("check", "T002", "--test")[0] == 0
            yield repo
        finally:
            os.chdir(previous)


def _seed_archive_sheets(repo: Path) -> None:
    """Create two deterministic finished sheets for ``atb archive --json`` dry-run."""
    tasks_dir = repo / ".taskboard" / "tasks"
    candidate = sheet_mod.Sheet(
        id="T006",
        title="Archived candidate",
        agent="claude",
        status="done",
        created=datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc),
        body="\n## 验收\n\n- [x] 完成\n",
    )
    skipped = sheet_mod.Sheet(
        id="T007",
        title="Skipped leftover branch task",
        agent="codex",
        status="done",
        branch="main",
        created=datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc),
        body="\n## 验收\n\n- [x] 完成\n",
    )
    (tasks_dir / "T006.md").write_text(sheet_mod.dump(candidate), encoding="utf-8")
    (tasks_dir / "T007.md").write_text(sheet_mod.dump(skipped), encoding="utf-8")


def _collect(
    repo: Path | None = None, base: Path | None = None
) -> dict[str, tuple[int, dict]]:
    repo = Path.cwd() if repo is None else repo
    base = repo.parent if base is None else base

    ws_file = base / "workspace.toml"
    ws_file.write_text(
        workspace_mod.render_workspace_toml([("demo", repo)]),
        encoding="utf-8",
    )

    commands: list[tuple[str, list[str], int]] = [
        ("init", ["init", "--json"], 0),
        ("list", ["list", "--json"], 0),
        ("show", ["show", "T002", "--json"], 0),
        ("prompt", ["prompt", "T002", "--json"], 0),
        ("check", ["check", "T002", "--test", "--json"], 0),
        ("status", ["status", "--json"], 0),
        ("next", ["next", "--json"], 0),
        ("scan", ["scan", "--json"], 1),
        ("conflicts", ["conflicts", "--json"], 1),
        ("review", ["review", "T002", "--json"], 0),
        ("report", ["report", "T002", "--json"], 0),
        ("gc", ["gc", "--json"], 0),
        ("watch", ["watch", "--json", "--timeout", "0.1"], 3),
        ("doctor", ["doctor", "--json"], 0),
        ("lint", ["lint", "T001", "--json"], 0),
        ("log", ["log", "T002", "--json"], 0),
        ("note", ["note", "T001", "--json"], 0),
        ("stats", ["stats", "--json"], 0),
        ("export", ["export", "--json"], 0),
        ("sessions", ["sessions", "--json"], 0),
        ("ci", ["ci", "--repo", "org/repo", "--branch", "main", "--json"], 0),
        ("dispatch", ["dispatch", "--json"], 0),
        ("new", ["new", "Another task", "--agent", "gemini",
                 "--body", "## 验收\n\n- [ ] 完成\n", "--json"], 0),
        ("start", ["start", "T005", "--json"], 0),
        ("sync", ["sync", "T002", "--dry-run", "--json"], 0),
        ("diff", ["diff", "T002", "--json"], 0),
        ("pr", ["pr", "T002", "--json"], 0),
        ("hooks", ["hooks", "status", "--json"], 0),
        ("run", ["run", "--list-presets", "--json"], 0),
        ("standup", ["standup", "--json"], 0),
        ("mcp", ["mcp", "--install", "claude", "--json"], 0),
        ("workspace", ["workspace", "status", "--file", str(ws_file), "--json"], 0),
    ]
    results: dict[str, tuple[int, dict]] = {}
    for name, argv, expected in commands:
        if name == "ci":
            with mock.patch.object(ci, "run_gh", _fake_gh):
                code, out, err = _atb(*argv)
        else:
            code, out, err = _atb(*argv)
        assert code == expected, f"{name}: rc={code}, stderr={err}"
        assert "Traceback" not in out + err, f"{name}: traceback"
        results[name] = (code, json.loads(out))

    # Run archive dry-run after workspace so synthetic finished sheets do not alter any
    # earlier command's scenario counts or shapes.
    _seed_archive_sheets(repo)
    code, out, err = _atb("archive", "--json")
    assert code == 0, f"archive: rc={code}, stderr={err}"
    assert "Traceback" not in out + err, "archive: traceback"
    results["archive"] = (code, json.loads(out))

    external = base / "external checkout"
    _git(repo, "worktree", "add", "-q", "-b", "codex/fix-login", str(external), "main")
    (external / "src" / "login.py").write_text("login\n", encoding="utf-8")
    code, out, err = _atb(
        "adopt", str(external), "--agent", "codex", "--deny", "src/private/**",
        "--depends", "T001", "--json",
    )
    assert code == 0, f"adopt: rc={code}, stderr={err}"
    results["adopt"] = (code, json.loads(out))

    return results


class JsonContractTests(unittest.TestCase):
    maxDiff = None

    def test_every_json_command_matches_its_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with _scenario(base) as repo:
                results = _collect(repo, base)

        expected = _json_cli_commands() - EXEMPT_COMMANDS
        self.assertEqual(set(results.keys()), expected)

        problems: list[str] = []
        for name, (_code, payload) in results.items():
            fixture = FIXTURES / f"{name}.json"
            actual = _shape(payload)
            if UPDATE:
                FIXTURES.mkdir(parents=True, exist_ok=True)
                fixture.write_text(
                    json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                continue
            if not fixture.is_file():
                problems.append(
                    f"{name}: missing fixture {fixture}; "
                    "run UPDATE_JSON_CONTRACTS=1"
                )
                continue
            contract = json.loads(fixture.read_text(encoding="utf-8"))
            errors: list[str] = []
            _check(payload, contract, name, errors)
            problems.extend(errors)

        if problems:
            self.fail(
                "JSON contracts changed:\n  " + "\n  ".join(problems)
                + "\n(New keys are allowed; update docs/api.md and, for an "
                  "intentional removal/type change, regenerate the fixture.)"
            )

    def test_fixture_set_covers_all_json_commands(self):
        if UPDATE:
            self.skipTest("fixtures are being regenerated")
        expected = _json_cli_commands() - EXEMPT_COMMANDS
        present = {path.stem for path in FIXTURES.glob("*.json")}
        self.assertEqual(expected - present, set(), "missing JSON contract fixtures")
        self.assertEqual(present - expected, set(), "stale JSON contract fixtures")

    def test_fixtures_have_no_path_or_timestamp_leaks(self):
        if UPDATE:
            self.skipTest("fixtures are being regenerated")
        problems: list[str] = []
        for path in sorted(FIXTURES.glob("*.json")):
            raw = path.read_text(encoding="utf-8")
            for label, pattern in _LEAK_PATTERNS:
                match = pattern.search(raw)
                if match:
                    problems.append(f"{path.name}: leaked {label} ({match.group(0)!r})")
            spec = json.loads(raw)
            _validate_contract_schema(spec, path.stem, problems)
        self.assertEqual(problems, [])

    def test_new_json_commands_scenario_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with _scenario(base) as repo:
                results = _collect(repo, base)

                # adopt (outside the configured worktree root)
                adopted = results["adopt"][1]
                self.assertTrue(adopted["adopted"])
                self.assertFalse(adopted["dry_run"])
                self.assertEqual(adopted["branch"], "codex/fix-login")
                self.assertEqual(adopted["title"], "Fix login")
                self.assertEqual(adopted["allow"], ["src/**"])
                self.assertEqual(adopted["deny"], ["src/private/**"])
                self.assertEqual(adopted["depends"], ["T001"])
                self.assertEqual(adopted["uncommitted_files"], ["src/login.py"])
                self.assertEqual(_norm_path(adopted["worktree"]), _norm_path(base / "external checkout"))
                task_id = adopted["id"]
                self.assertEqual(_norm_path(adopted["path"]), _norm_path(
                    repo / ".taskboard" / "tasks" / f"{task_id}.md"
                ))
                rc, out, err = _atb("check", task_id, "--json")
                self.assertEqual(rc, 0, err)
                self.assertEqual(json.loads(out)["uncommitted"], ["src/login.py"])

                rc, out, err = _atb(
                    "run", task_id, "--dry-run", "--cmd", "echo {worktree}", "--json"
                )
                self.assertEqual(rc, 0, err)
                self.assertEqual(json.loads(out)["worktree"], adopted["worktree"])
                for flag, key in (("--status", "running"), ("--tail", "has_run"), ("--cancel", "cancelled")):
                    with self.subTest(flag=flag):
                        rc, out, err = _atb("run", task_id, flag, "--json")
                        self.assertEqual(rc, 0, err)
                        receipt = json.loads(out)
                        self.assertEqual(receipt["id"], task_id)
                        self.assertFalse(receipt[key])

                # sync (--dry-run)
                sync_payload = results["sync"][1]
                self.assertEqual(sync_payload["id"], "T002")
                self.assertEqual(sync_payload["target"], "main")
                self.assertEqual(sync_payload["mode"], "rebase")
                self.assertTrue(sync_payload["dry_run"])
                self.assertEqual(sync_payload["behind"], 0)
                self.assertTrue(sync_payload["up_to_date"])
                self.assertFalse(sync_payload["synced"])
                self.assertTrue(sync_payload["clean"])
                self.assertEqual(sync_payload["conflicts"], [])

                # diff
                diff_payload = results["diff"][1]
                self.assertEqual(diff_payload["id"], "T002")
                self.assertFalse(diff_payload["truncated"])
                self.assertEqual(diff_payload["uncommitted_files"], [])
                diff_paths = [entry["path"] for entry in diff_payload["files"]]
                self.assertEqual(diff_paths, ["src/shared.py", "src/two.py"])
                for entry in diff_payload["files"]:
                    self.assertEqual(entry["scope"], "ok")
                    self.assertEqual(entry["status"], "A")
                    self.assertEqual(entry["additions"], 1)
                    self.assertEqual(entry["deletions"], 0)
                    self.assertGreaterEqual(len(entry["hunks"]), 1)

                # pr
                pr_payload = results["pr"][1]
                self.assertEqual(pr_payload["id"], "T002")
                self.assertEqual(pr_payload["target"], "main")
                self.assertEqual(pr_payload["pr_title"], "T002: Check task")
                self.assertTrue(pr_payload["ready"])
                self.assertEqual(pr_payload["blockers"], [])
                self.assertTrue(pr_payload["scope"]["ok"])
                self.assertTrue(pr_payload["test"]["ok"])
                self.assertEqual(pr_payload["test"]["result"], "ok")
                self.assertTrue(pr_payload["merge"]["clean"])
                self.assertEqual(pr_payload["diffstat"]["totals"]["files"], 2)
                self.assertEqual(pr_payload["diffstat"]["totals"]["insertions"], 2)
                self.assertTrue(pr_payload["gh_command"].startswith("gh pr create "))
                self.assertIn("## Summary", pr_payload["markdown"])
                self.assertIn("## Verification", pr_payload["markdown"])

                # hooks status (+ install/uninstall JSON round-trip)
                hooks_payload = results["hooks"][1]
                expected_hooks_dir = _norm_path(repo / ".git" / "hooks")
                self.assertEqual(_norm_path(hooks_payload["hooks_dir"]), expected_hooks_dir)
                self.assertEqual(hooks_payload["installed_count"], 0)
                self.assertEqual(hooks_payload["total"], 2)
                for hook_name in ("pre-commit", "pre-push"):
                    info = hooks_payload["hooks"][hook_name]
                    self.assertFalse(info["installed"])
                    self.assertFalse(info["custom_present"])
                    self.assertFalse(info["executable"])
                    self.assertEqual(
                        _norm_path(info["path"]),
                        _norm_path(expected_hooks_dir / hook_name),
                    )

                rc, out, err = _atb("hooks", "install", "--json")
                self.assertEqual(rc, 0, err)
                installed = json.loads(out)
                self.assertEqual(_norm_path(installed["hooks_dir"]), expected_hooks_dir)
                self.assertEqual(installed["installed"], ["pre-commit", "pre-push"])

                rc, out, err = _atb("hooks", "uninstall", "--json")
                self.assertEqual(rc, 0, err)
                uninstalled = json.loads(out)
                self.assertEqual(_norm_path(uninstalled["hooks_dir"]), expected_hooks_dir)
                self.assertEqual(uninstalled["removed"], ["pre-commit", "pre-push"])

                # run (--list-presets + --dry-run)
                run_payload = results["run"][1]
                presets = run_payload["presets"]
                self.assertTrue(
                    {"claude", "codex", "opencode", "gemini", "aider"}.issubset(presets.keys())
                )
                for preset in presets.values():
                    self.assertTrue(preset["command"].strip())
                    self.assertTrue(preset["note"].strip())

                rc, out, err = _atb("run", "T002", "--dry-run", "--cmd", "echo {id}", "--json")
                self.assertEqual(rc, 0, err)
                run_dry = json.loads(out)
                self.assertEqual(run_dry["id"], "T002")
                self.assertTrue(run_dry["dry_run"])
                self.assertFalse(run_dry["started"])
                self.assertEqual(
                    _norm_path(run_dry["worktree"]),
                    _norm_path(base / "demo-tasks" / "T002"),
                )
                self.assertEqual(
                    _norm_path(run_dry["prompt_file"]).parent,
                    _norm_path(repo / ".taskboard" / "agent-runs"),
                )
                rc, out, err = _atb(
                    "run", "T001", "--start", "--dry-run", "--cmd", "echo {id}", "--json"
                )
                self.assertEqual(rc, 0, err)
                preview = json.loads(out)
                self.assertFalse(preview["started"])
                self.assertFalse(preview["worktree_exists"])
                self.assertFalse(Path(preview["worktree"]).exists())
                self.assertFalse(Path(preview["prompt_file"]).parent.exists())
                self.assertEqual(cli._load_task(repo, "T001").status, "todo")

                # archive (strict dry-run, deterministic UTC timestamp, normalized paths)
                archive_payload = results["archive"][1]
                self.assertFalse(archive_payload["applied"])
                self.assertEqual(archive_payload["moved"], [])
                self.assertEqual(archive_payload["errors"], [])
                self.assertEqual([c["id"] for c in archive_payload["candidates"]], ["T006"])
                candidate = archive_payload["candidates"][0]
                self.assertEqual(candidate["created"], "2026-01-15T12:00:00Z")
                self.assertEqual(
                    _norm_path(candidate["source"]),
                    _norm_path(repo / ".taskboard" / "tasks" / "T006.md"),
                )
                self.assertEqual(
                    _norm_path(candidate["destination"]),
                    _norm_path(repo / ".taskboard" / "archive" / "T006.md"),
                )
                self.assertEqual([s["id"] for s in archive_payload["skipped"]], ["T007"])
                # Dry-run must never move files or create .taskboard/archive/
                self.assertTrue((repo / ".taskboard" / "tasks" / "T006.md").is_file())
                self.assertFalse((repo / ".taskboard" / "archive").exists())

                # workspace (status + init --out -)
                ws_payload = results["workspace"][1]
                self.assertTrue(ws_payload["enabled"])
                self.assertIsNone(ws_payload["active"])
                self.assertEqual(ws_payload["totals"]["repos"], 1)
                self.assertEqual(ws_payload["totals"]["available"], 1)
                self.assertEqual(ws_payload["totals"]["total"], 5)
                self.assertEqual(ws_payload["totals"]["review"], 2)
                self.assertEqual(ws_payload["totals"]["ready"], 1)
                self.assertEqual(ws_payload["totals"]["blocked"], 1)
                self.assertEqual(ws_payload["totals"]["conflicts"], 1)
                self.assertEqual(ws_payload["totals"]["stale"], 0)
                self.assertEqual(
                    [item["kind"] for item in ws_payload["attention"]],
                    ["conflict", "blocked", "ready"],
                )
                gen_dt = datetime.fromisoformat(ws_payload["generated_at"])
                self.assertEqual(gen_dt.utcoffset(), timedelta(0))

                rc, out, err = _atb("workspace", "init", ".", "--out", "-", "--json")
                self.assertEqual(rc, 0, err)
                ws_init = json.loads(out)
                self.assertEqual(ws_init["out"], "-")
                self.assertEqual(len(ws_init["repos"]), 1)
                self.assertEqual(ws_init["repos"][0]["name"], "demo")
                self.assertEqual(_norm_path(ws_init["repos"][0]["path"]), _norm_path(repo))
                parsed_toml = tomllib.loads(ws_init["toml"])
                self.assertEqual(len(parsed_toml["repos"]), 1)
                self.assertEqual(parsed_toml["repos"][0]["name"], "demo")
                self.assertEqual(
                    _norm_path(parsed_toml["repos"][0]["path"]),
                    _norm_path(repo),
                )


if __name__ == "__main__":
    unittest.main()
