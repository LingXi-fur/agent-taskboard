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
from unittest import mock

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
            self.assertEqual(self._atb(repo, "init", "--test", "pytest").returncode, 0)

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
            self.assertIn("commits exist but no check --test record", text.stdout)
            self.assertIn(old_id, text.stdout)
            self.assertNotIn(fresh_id, text.stdout)

            # Console payload (/api/v1/tasks) carries the same additive stale fields.
            from agent_taskboard import cli, config, serve
            empty_stores = base / "empty-stores"
            empty_stores.mkdir()
            store_env = {
                "ATB_ANTIGRAVITY_DIR": str(empty_stores),
                "ATB_CLAUDE_HOME": str(empty_stores),
                "ATB_CODEX_HOME": str(empty_stores),
                "ATB_GEMINI_HOME": str(empty_stores),
                "ATB_OPENCODE_HOME": str(empty_stores),
                "ATB_CACHE_DIR": str(empty_stores),
            }
            with mock.patch.dict(os.environ, store_env):
                cfg = config.load_config(repo)
                sheets = cli._load_tasks(repo)
                tasks_payload = serve._payload_tasks(repo, cfg, sheets)
            by_id = {item["id"]: item for item in tasks_payload["tasks"]}
            self.assertTrue(by_id[old_id]["stale"])
            self.assertEqual(
                by_id[old_id]["stale_reason"],
                "commits exist but no check --test record",
            )
            self.assertIsNotNone(by_id[old_id]["file_activity_at"])
            self.assertIsNone(by_id[old_id]["session_activity_at"])
            self.assertFalse(by_id[fresh_id]["stale"])

    def test_deleted_worktree_and_cleaned_done_branch_never_crash_status_or_export(self):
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
            self.assertEqual(self._atb(repo, "init", "--test", "pytest").returncode, 0)

            done_id, done_wt = self._task(repo, "Done cleaned task")
            doing_id, doing_wt = self._task(repo, "Deleted wt task")
            todo_res = self._atb(repo, "new", "Todo task", "--agent", "gemini", "--json")
            self.assertEqual(todo_res.returncode, 0, todo_res.stderr)

            # Remove worktree + branch of done_id, and mark it done.
            done_sheet_path = repo / ".taskboard" / "tasks" / f"{done_id}.md"
            done_branch = json.loads(
                self._atb(repo, "status", "--json").stdout
            )["tasks"][0]["branch"]
            self._git(repo, "worktree", "remove", "--force", str(done_wt))
            self._git(repo, "branch", "-D", done_branch)
            done_sheet_path.write_text(
                done_sheet_path.read_text(encoding="utf-8").replace(
                    'status = "doing"', 'status = "done"', 1
                ),
                encoding="utf-8",
            )

            # Delete worktree of doing_id while leaving sheet as doing.
            self._git(repo, "worktree", "remove", "--force", str(doing_wt))

            st = self._atb(repo, "status", "--stale", "--json")
            self.assertEqual(st.returncode, 0, st.stderr)
            self.assertEqual(json.loads(st.stdout)["tasks"], [])

            exp = self._atb(repo, "export", "--json", "--no-cache")
            self.assertEqual(exp.returncode, 0, exp.stderr)
            exported = {t["id"]: t for t in json.loads(exp.stdout)["tasks"]}
            self.assertFalse(exported[done_id]["stale"])
            self.assertIsNone(exported[done_id]["file_activity_at"])
            self.assertFalse(exported[doing_id]["stale"])
            self.assertIsNone(exported[doing_id]["file_activity_at"])


if __name__ == "__main__":
    unittest.main()
