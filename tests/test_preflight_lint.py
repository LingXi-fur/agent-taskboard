"""T070: atb start/dispatch preflight lint (warn by default, strict blocks)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class PreflightLintTests(unittest.TestCase):
    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str):
        return subprocess.run(
            ["git", *args], cwd=str(cwd), env=self._env(cwd),
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=True,
        )

    def _atb(self, cwd: Path, *args: str):
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cwd), env=self._env(cwd), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    def _repo(self, tmp: Path, body: str) -> Path:
        repo = tmp / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "user.email", "t@t")
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "base")
        self.assertEqual(self._atb(repo, "init").returncode, 0)
        sheet = sheet_mod.Sheet(
            id="T001", title="Preflight", agent="gemini", status="todo",
            allow=["**"], body=body,
        )
        (repo / ".taskboard" / "tasks" / "T001.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8")
        self._git(repo, "add", ".taskboard")
        self._git(repo, "commit", "-qm", "sheet")
        return repo

    def test_good_sheet_has_no_lint_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp), "\n## 验收\n\n- [ ] okay\n")
            result = self._atb(repo, "start", "T001", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            data = json.loads(result.stdout)
            self.assertEqual(data["lint"]["findings"], [])
            self.assertTrue(data["lint"]["ok"])

    def test_bad_sheet_warns_and_continues_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp), "\nRun atb start T999\n## 验收\n\n- [ ] x\n")
            result = self._atb(repo, "start", "T001", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("error T001 id-mismatch", result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["status"], "doing")
            self.assertTrue(any(
                f["rule"] == "id-mismatch" for f in data["lint"]["findings"]))
            self.assertTrue(Path(data["worktree"]).exists())

    def test_strict_refuses_start_without_creating_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._repo(base, "\nRun atb start T999\n## 验收\n\n- [ ] x\n")
            result = self._atb(repo, "start", "T001", "--strict")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("id-mismatch", result.stderr)
            self.assertFalse((base / "repo-tasks" / "T001").exists())
            sheet = sheet_mod.parse(
                (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))
            self.assertEqual(sheet.status, "todo")

    def test_no_lint_skips_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._repo(base, "\nRun atb start T999\n## 验收\n\n- [ ] x\n")
            result = self._atb(repo, "start", "T001", "--no-lint", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            data = json.loads(result.stdout)
            self.assertIsNone(data["lint"])
            self.assertTrue((base / "repo-tasks" / "T001").exists())

    def test_dispatch_warns_by_default_and_strict_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp), "\nRun atb start T999\n## 验收\n\n- [ ] x\n")
            default = self._atb(repo, "dispatch", "--json")
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertIn("id-mismatch", default.stderr)
            data = json.loads(default.stdout)
            self.assertEqual(len(data["groups"]), 1)
            self.assertEqual(data["lint"]["checked"], ["T001"])

            strict = self._atb(repo, "dispatch", "--strict", "--json")
            self.assertNotEqual(strict.returncode, 0)
            self.assertIn("id-mismatch", strict.stderr)
            self.assertEqual(strict.stdout, "")

            skipped = self._atb(repo, "dispatch", "--no-lint", "--json")
            self.assertEqual(skipped.returncode, 0, skipped.stderr)
            self.assertEqual(skipped.stderr, "")
            self.assertIsNone(json.loads(skipped.stdout)["lint"])

    def test_strict_and_no_lint_conflict_and_warn_blocks_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp), "\n## 背景\n\nNo acceptance checklist here.\n")
            conflict_start = self._atb(repo, "start", "T001", "--strict", "--no-lint")
            self.assertEqual(conflict_start.returncode, 2)
            self.assertIn("not allowed with", conflict_start.stderr)

            conflict_dispatch = self._atb(repo, "dispatch", "--strict", "--no-lint")
            self.assertEqual(conflict_dispatch.returncode, 2)
            self.assertIn("not allowed with", conflict_dispatch.stderr)

            warn_strict = self._atb(repo, "start", "T001", "--strict")
            self.assertEqual(warn_strict.returncode, 1)
            self.assertIn("warn T001 no-acceptance", warn_strict.stderr)


if __name__ == "__main__":
    unittest.main()
