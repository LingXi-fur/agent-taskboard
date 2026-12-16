"""T075: bad CLI input yields clear errors, exit codes, and no traceback."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class BadInputTests(unittest.TestCase):
    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _atb(self, cwd: Path, *args: str):
        p = subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cwd), env=self._env(cwd), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        return p

    def _repo(self, tmp: Path) -> Path:
        repo = tmp / "repo"
        repo.mkdir()
        env = self._env(tmp)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo, env=env, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, env=env, check=True)
        (repo / "a").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, env=env, check=True)
        self.assertEqual(self._atb(repo, "init").returncode, 0)
        self.assertEqual(self._atb(
            repo, "new", "Task", "--agent", "gemini").returncode, 0)
        return repo

    def _assert_bad(self, result, *, code=2, needle=None):
        combined = result.stdout + result.stderr
        self.assertEqual(result.returncode, code, combined)
        self.assertNotIn("Traceback", combined)
        if needle:
            self.assertIn(needle, combined)

    def test_unknown_and_malformed_task_ids_are_friendly(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            for command in ("show", "review", "start", "done", "check", "lint", "log", "note"):
                with self.subTest(command=command):
                    result = self._atb(repo, command, "T999")
                    self._assert_bad(result, needle="T999")
            self._assert_bad(self._atb(repo, "show", "abc"))

    def test_invalid_status_and_empty_agent_are_usage_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            self._assert_bad(self._atb(repo, "list", "--status", "bogus"), needle="--status")
            self._assert_bad(self._atb(repo, "edit", "T001", "--agent", ""), needle="--agent")
            self._assert_bad(self._atb(repo, "stats", "--agent", ""), needle="--agent")
            self._assert_bad(self._atb(repo, "next", "--agent", ""), needle="--agent")
            self._assert_bad(self._atb(repo, "new", "X", "--agent", ""), needle="--agent")

    def test_watch_and_serve_range_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            self._assert_bad(self._atb(repo, "watch", "--interval", "0"))
            self._assert_bad(self._atb(repo, "watch", "--interval", "inf"))
            self._assert_bad(self._atb(repo, "watch", "--stall", "0"))
            self._assert_bad(self._atb(repo, "watch", "--timeout", "-1"))
            self._assert_bad(self._atb(repo, "serve", "--port", "-1"))
            self._assert_bad(self._atb(repo, "serve", "--port", "70000"))
            self._assert_bad(self._atb(repo, "serve", "--poll", "0"))
            self._assert_bad(self._atb(repo, "serve", "--poll", "inf"))

    def test_report_unwritable_output_is_friendly(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            result = self._atb(
                repo, "report", "T001", "--output", str(repo))
            self._assert_bad(result, needle="cannot write report")
            board_res = self._atb(repo, "board", "--html", str(repo))
            self._assert_bad(board_res, needle="cannot write board")

    def test_missing_body_file_and_conflicting_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            self._assert_bad(self._atb(
                repo, "new", "X", "--agent", "gemini", "--body", "@/no/such.md"),
                needle="body file")
            self._assert_bad(self._atb(
                repo, "done", "T001", "--force", "--reviewed", "verdict.md"),
                needle="cannot be used together")
            self._assert_bad(self._atb(repo, "sync", "T001", "--rebase", "--merge"))

    def test_unsupported_json_flag_is_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            self._assert_bad(self._atb(repo, "completion", "zsh", "--json"))
            self._assert_bad(self._atb(repo, "lint", "T001", "--json", "--bogus"))


if __name__ == "__main__":
    unittest.main()
