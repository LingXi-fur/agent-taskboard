"""T050: atb status --stale and the additive stale fields."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class StatusStaleTests(unittest.TestCase):
    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str, env_extra=None):
        env = self._env(cwd)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            ["git", *args], cwd=str(cwd), env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace", check=True)

    def _atb(self, cwd: Path, *args: str):
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cwd), env=self._env(cwd), capture_output=True,
            text=True, encoding="utf-8", errors="replace")

    def _task(self, repo: Path, title: str) -> tuple[str, Path]:
        created = self._atb(
            repo, "new", title, "--agent", "gemini", "--allow", "**", "--json")
        self.assertEqual(created.returncode, 0, created.stderr)
        tid = json.loads(created.stdout)["id"]
        self._git(repo, "add", ".taskboard")
        self._git(repo, "commit", "-qm", f"sheet {tid}")
        started = self._atb(repo, "start", tid, "--json")
        self.assertEqual(started.returncode, 0, started.stderr)
        return tid, Path(json.loads(started.stdout)["worktree"])

    def test_status_stale_flag_json_and_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self._git(repo, "init", "-q", "-b", "main")
            self._git(repo, "config", "user.name", "t")
            self._git(repo, "config", "user.email", "t@t")
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "base")
            self.assertEqual(self._atb(repo, "init").returncode, 0)

            old_id, old_wt = self._task(repo, "Old task")
            fresh_id, _fresh_wt = self._task(repo, "Fresh task")

            old_time = time.time() - 4 * 3600 - 60
            stamp = datetime.fromtimestamp(
                old_time, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            (old_wt / "old.txt").write_text("old\n", encoding="utf-8")
            self._git(old_wt, "add", "old.txt")
            self._git(old_wt, "commit", "-qm", "old work", env_extra={
                "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
            os.utime(old_wt / ".git", (old_time, old_time))

            result = self._atb(repo, "status", "--stale", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            ids = [row["id"] for row in data["tasks"]]
            self.assertEqual([old_id], ids)
            row = data["tasks"][0]
            self.assertTrue(row["stale"])
            self.assertIsNotNone(row["file_activity_at"])
            self.assertIsNone(row["session_activity_at"])
            self.assertEqual(row["stale_reason"],
                             "commits exist but no check --test record")
            self.assertGreater(row["idle_seconds"], 3600)
            self.assertNotIn(fresh_id, ids)

            text = self._atb(repo, "status", "--stale")
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn("⚠", text.stdout)
            self.assertIn(old_id, text.stdout)
            self.assertNotIn(fresh_id, text.stdout)


if __name__ == "__main__":
    unittest.main()
