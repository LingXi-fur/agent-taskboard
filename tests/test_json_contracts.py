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

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_taskboard import ci, cli  # noqa: E402
from agent_taskboard import sheet as sheet_mod  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "json_contracts"
UPDATE = os.environ.get("UPDATE_JSON_CONTRACTS") == "1"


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
        "ATB_CLAUDE_HOME": str(home / "claude"),
        "ATB_CLINE_HOME": str(home / "cline"),
        "ATB_CODEX_HOME": str(home / "codex"),
        "ATB_CURSOR_HOME": str(home / "cursor"),
        "ATB_GEMINI_HOME": str(home / "gemini"),
        "ATB_OPENCODE_HOME": str(home / "opencode"),
        "ATB_WINDSURF_HOME": str(home / "windsurf"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    for path in (home, home / "claude", home / "codex", home / "gemini", home / "opencode"):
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


def _collect() -> dict[str, tuple[int, dict]]:
    commands: list[tuple[str, list[str], int]] = [
        ("init", ["init", "--json"], 0),
        ("list", ["list", "--json"], 0),
        ("show", ["show", "T002", "--json"], 0),
        ("prompt", ["prompt", "T002", "--json"], 0),
        ("check", ["check", "T002", "--test", "--json"], 0),
        ("status", ["status", "--json"], 0),
        ("next", ["next", "--json"], 0),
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
    return results


class JsonContractTests(unittest.TestCase):
    maxDiff = None

    def test_every_json_command_matches_its_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _scenario(Path(tmp)):
                results = _collect()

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
        expected = {
            "init", "new", "list", "show", "start", "prompt", "check",
            "status", "next", "conflicts", "review", "dispatch", "report",
            "gc", "watch", "doctor", "lint", "log", "note", "stats",
            "export", "sessions", "ci",
        }
        present = {path.stem for path in FIXTURES.glob("*.json")}
        self.assertEqual(expected - present, set())


if __name__ == "__main__":
    unittest.main()
