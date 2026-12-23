"""Tests for structured git diff view (diffview) and opt-in agent runner (atb run)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import config, diffview, runner, sheet as sheet_mod
from agent_taskboard.errors import AtbError, ConfigError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class DiffviewAndRunnerTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, base: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _atb(self, repo: Path, base: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo),
            env=self._env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def _make_repo(self, base: Path, extra_config: str = "") -> Path:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "t")
        self._git(repo, base, "config", "user.email", "t@t")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../wts"\n'
            'test = "python3 -c \'pass\'"\n'
            + extra_config,
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "base")
        return repo

    def test_parse_unified_diff_and_path_traversal_guard(self):
        sample = (
            "diff --git a/src/app.py b/src/app.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,2 +1,3 @@\n"
            " a = 1\n"
            "-b = 2\n"
            "+b = 20\n"
            "+c = 3\n"
            "diff --git a/assets/logo.png b/assets/logo.png\n"
            "new file mode 100644\n"
            "Binary files /dev/null and b/assets/logo.png differ\n"
        )
        parsed = diffview.parse_unified_diff(sample)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["path"], "src/app.py")
        self.assertEqual(parsed[0]["additions"], 2)
        self.assertEqual(parsed[0]["deletions"], 1)
        self.assertEqual(len(parsed[0]["hunks"]), 1)
        kinds = [line["kind"] for line in parsed[0]["hunks"][0]["lines"]]
        self.assertEqual(kinds, ["ctx", "del", "add", "add"])
        self.assertTrue(parsed[1]["binary"])
        self.assertEqual(parsed[1]["status"], "A")

        # Line truncation guard
        trunc = diffview.parse_unified_diff(sample, max_lines_per_file=2)
        self.assertTrue(trunc[0]["truncated"])
        self.assertEqual(len(trunc[0]["hunks"][0]["lines"]), 2)

        # Path traversal & option injection rejected
        for bad in ("../secret", "/etc/passwd", "--cached", "a\x00b"):
            with self.assertRaises(AtbError):
                diffview._validate_file_path(bad)

    def test_task_diff_committed_and_uncommitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            s = sheet_mod.Sheet(
                id="T001", title="Diff test", agent="claude", status="todo", allow=["src/**"]
            )
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(s), encoding="utf-8"
            )
            self.assertEqual(self._atb(repo, base, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"
            (wt / "src" / "app.py").write_text("a = 1\nb = 99\n", encoding="utf-8")
            self._git(wt, base, "add", "-A")
            self._git(wt, base, "commit", "-qm", "change b")
            # Add an uncommitted edit as well
            (wt / "src" / "app.py").write_text("a = 1\nb = 99\nc = 3\n", encoding="utf-8")

            cfg = config.load_config(repo)
            sheet = sheet_mod.parse((repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))
            payload = diffview.task_diff(repo, cfg, sheet, file_path="src/app.py")
            self.assertEqual(payload["id"], "T001")
            self.assertEqual(len(payload["files"]), 1)
            self.assertEqual(payload["files"][0]["additions"], 1)
            self.assertEqual(payload["files"][0]["deletions"], 1)
            self.assertEqual(len(payload["uncommitted_files"]), 1)
            self.assertEqual(payload["uncommitted_files"][0]["additions"], 1)

    def test_runner_placeholders_and_presets(self):
        rendered = runner.render_command(
            "my-agent --prompt {prompt_file} --id {id}",
            {"prompt_file": "/tmp/a b/T001.md", "id": "T001"},
        )
        self.assertIn("T001.md", rendered)
        with self.assertRaises(ConfigError):
            runner.render_command("echo {unknown_key}", {})

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            proc = self._atb(repo, base, "run", "--list-presets", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertIn("claude", data["presets"])
            self.assertIn("codex", data["presets"])
            self.assertIn("opencode", data["presets"])

    def test_atb_run_dry_run_exec_start_and_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Configure a safe Python one-liner runner that writes an in-scope file and commits
            py_exe = json.dumps(sys.executable)
            script = (
                f"{sys.executable} -c "
                + json.dumps(
                    "import pathlib, subprocess, sys; "
                    "p = pathlib.Path('src/app.py'); "
                    "p.write_text('a = 42\\n', encoding='utf-8'); "
                    "subprocess.run(['git', 'add', '-A'], check=True); "
                    "subprocess.run(['git', 'commit', '-qm', 'agent edit'], check=True); "
                    "print('agent completed', sys.argv[1])"
                )
                + " {prompt_file}"
            )
            extra = f"\n[runners.claude]\ncommand = {json.dumps(script)}\ntimeout = 60\n"
            repo = self._make_repo(base, extra_config=extra)
            s = sheet_mod.Sheet(
                id="T001",
                title="Headless agent edit",
                agent="claude",
                status="todo",
                allow=["src/**"],
            )
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(s), encoding="utf-8"
            )
            self._git(repo, base, "add", ".taskboard")
            self._git(repo, base, "commit", "-qm", "add T001")

            # Dry-run with --start starts worktree and prints resolved command without running
            dry = self._atb(repo, base, "run", "T001", "--start", "--dry-run", "--json")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            dry_data = json.loads(dry.stdout)
            self.assertTrue(dry_data["dry_run"])
            self.assertTrue(dry_data["started"])
            self.assertTrue(Path(dry_data["prompt_file"]).is_file())

            # Real run with --check executes inside worktree, captures log, and verifies scope+tests
            ran = self._atb(repo, base, "run", "T001", "--check", "--json")
            self.assertEqual(ran.returncode, 0, ran.stderr + ran.stdout)
            ran_data = json.loads(ran.stdout)
            self.assertEqual(ran_data["exit_code"], 0)
            self.assertTrue(ran_data["check"]["ok"])
            self.assertIn("agent completed", ran_data["output_tail"])

            # Verify read_last_run_log reads captured log cleanly
            log_info = runner.read_last_run_log(repo, "T001")
            self.assertTrue(log_info["has_run"])
            self.assertEqual(log_info["last_run"]["exit_code"], 0)
            self.assertIn("agent completed", log_info["log_tail"])


if __name__ == "__main__":
    unittest.main()
