"""Tests for structured git diff view (diffview) and opt-in agent runner (atb run)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
            self.assertEqual(payload["files"][0]["scope"], "ok")
            self.assertEqual(len(payload["uncommitted_files"]), 1)
            self.assertEqual(payload["uncommitted_files"][0]["additions"], 1)
            self.assertEqual(payload["uncommitted_files"][0]["scope"], "ok")

    def test_task_diff_scope_classification_and_renames(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            (repo / "src" / "secret.py").write_text("KEY = 'a'\n", encoding="utf-8")
            (repo / "src" / "secret_orig.py").write_text("TOKEN = '1'\nLINE2 = '2'\n", encoding="utf-8")
            (repo / "src" / "keep.py").write_text("KEEP = 1\nKEEP2 = 2\n", encoding="utf-8")
            (repo / "docs").mkdir()
            (repo / "docs" / "notes.md").write_text("# Notes\n", encoding="utf-8")
            (repo / "other").mkdir()
            (repo / "other" / "moved_in.py").write_text("X = 1\nY = 2\n", encoding="utf-8")
            self._git(repo, base, "add", "-A")
            self._git(repo, base, "commit", "-qm", "seed files")

            s = sheet_mod.Sheet(
                id="T001",
                title="Scope diff test",
                agent="claude",
                status="todo",
                allow=["src/**"],
                deny=["src/secret*.py"],
            )
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(s), encoding="utf-8"
            )
            self.assertEqual(self._atb(repo, base, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"

            # Committed changes spanning ok, outside, denied, and renames across scopes
            (wt / "src" / "app.py").write_text("a = 1\nb = 20\nc = 30\n", encoding="utf-8")
            (wt / "docs" / "notes.md").write_text("# Notes\nupdated\n", encoding="utf-8")
            (wt / "src" / "secret.py").write_text("KEY = 'leaked'\n", encoding="utf-8")
            self._git(wt, base, "mv", "other/moved_in.py", "src/moved_in.py")
            self._git(wt, base, "mv", "src/secret_orig.py", "src/innocent.py")
            self._git(wt, base, "mv", "src/keep.py", "src/renamed_ok.py")
            self._git(wt, base, "add", "-A")
            self._git(wt, base, "commit", "-qm", "mixed scope changes")

            # Uncommitted changes across all three severities
            (wt / "src" / "app.py").write_text("a = 1\nb = 20\nc = 30\nd = 40\n", encoding="utf-8")
            (wt / "docs" / "notes.md").write_text("# Notes\nupdated\nwip\n", encoding="utf-8")
            (wt / "src" / "secret.py").write_text("KEY = 'leaked2'\n", encoding="utf-8")

            cfg = config.load_config(repo)
            sheet = sheet_mod.parse(
                (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8")
            )
            payload = diffview.task_diff(repo, cfg, sheet)

            # Backwards-compatible top-level keys preserved
            self.assertEqual(
                set(payload.keys()),
                {"id", "base", "branch", "truncated", "files", "uncommitted_files"},
            )

            committed_by_path = {f["path"]: f for f in payload["files"]}
            self.assertEqual(committed_by_path["src/app.py"]["scope"], "ok")
            self.assertEqual(committed_by_path["docs/notes.md"]["scope"], "outside")
            self.assertEqual(committed_by_path["src/secret.py"]["scope"], "denied")

            # Renamed files pick worst severity across old_path and path
            self.assertEqual(committed_by_path["src/moved_in.py"]["old_path"], "other/moved_in.py")
            self.assertEqual(committed_by_path["src/moved_in.py"]["status"], "R")
            self.assertEqual(committed_by_path["src/moved_in.py"]["scope"], "outside")

            self.assertEqual(committed_by_path["src/innocent.py"]["old_path"], "src/secret_orig.py")
            self.assertEqual(committed_by_path["src/innocent.py"]["status"], "R")
            self.assertEqual(committed_by_path["src/innocent.py"]["scope"], "denied")

            self.assertEqual(committed_by_path["src/renamed_ok.py"]["old_path"], "src/keep.py")
            self.assertEqual(committed_by_path["src/renamed_ok.py"]["status"], "R")
            self.assertEqual(committed_by_path["src/renamed_ok.py"]["scope"], "ok")

            uncommitted_by_path = {f["path"]: f for f in payload["uncommitted_files"]}
            self.assertEqual(uncommitted_by_path["src/app.py"]["scope"], "ok")
            self.assertEqual(uncommitted_by_path["docs/notes.md"]["scope"], "outside")
            self.assertEqual(uncommitted_by_path["src/secret.py"]["scope"], "denied")

            # Direct severity ordering check for outside vs denied rename
            self.assertEqual(
                diffview._classify_file_scope(
                    {"old_path": "docs/notes.md", "path": "src/secret.py"},
                    ["src/**"],
                    ["src/secret*.py"],
                ),
                "denied",
            )

            # max_lines_per_file parameter bounds hunk lines cleanly
            bounded = diffview.task_diff(
                repo, cfg, sheet, file_path="src/app.py", max_lines_per_file=1
            )
            self.assertTrue(bounded["files"][0]["truncated"])
            self.assertEqual(len(bounded["files"][0]["hunks"][0]["lines"]), 1)
            self.assertTrue(bounded["uncommitted_files"][0]["truncated"])
            self.assertEqual(len(bounded["uncommitted_files"][0]["hunks"][0]["lines"]), 1)

            with self.assertRaises(AtbError):
                diffview.task_diff(repo, cfg, sheet, max_lines_per_file=-1)

    def _sample_diff_payload(self) -> dict:
        return {
            "id": "T001",
            "base": "main",
            "branch": "task/T001-demo",
            "truncated": False,
            "files": [
                {
                    "path": "src/app.py",
                    "old_path": "src/app.py",
                    "status": "M",
                    "binary": False,
                    "additions": 2,
                    "deletions": 1,
                    "truncated": False,
                    "scope": "ok",
                    "hunks": [
                        {
                            "header": "@@ -1,2 +1,3 @@",
                            "lines": [
                                {"kind": "ctx", "old_no": 1, "new_no": 1, "text": "a = 1"},
                                {"kind": "del", "old_no": 2, "new_no": None, "text": "b = 2"},
                                {"kind": "add", "old_no": None, "new_no": 2, "text": "b = 20"},
                                {"kind": "add", "old_no": None, "new_no": 3, "text": "c = 3"},
                            ],
                        }
                    ],
                },
                {
                    "path": "src/new.py",
                    "old_path": "other/old.py",
                    "status": "R",
                    "binary": False,
                    "additions": 1,
                    "deletions": 0,
                    "truncated": False,
                    "scope": "outside",
                    "hunks": [
                        {
                            "header": "@@ -1 +1,2 @@",
                            "lines": [
                                {"kind": "ctx", "old_no": 1, "new_no": 1, "text": "x = 1"},
                                {"kind": "add", "old_no": None, "new_no": 2, "text": "y = 2"},
                            ],
                        }
                    ],
                },
                {
                    "path": ".env",
                    "old_path": ".env",
                    "status": "M",
                    "binary": False,
                    "additions": 1,
                    "deletions": 0,
                    "truncated": False,
                    "scope": "denied",
                    "hunks": [
                        {
                            "header": "@@ -1 +1,2 @@",
                            "lines": [
                                {"kind": "add", "old_no": None, "new_no": 2, "text": "SECRET=1"},
                            ],
                        }
                    ],
                },
                {
                    "path": "assets/logo.png",
                    "old_path": "assets/logo.png",
                    "status": "A",
                    "binary": True,
                    "additions": 0,
                    "deletions": 0,
                    "truncated": False,
                    "scope": "ok",
                    "hunks": [],
                },
            ],
            "uncommitted_files": [
                {
                    "path": "src/wip.py",
                    "old_path": "src/wip.py",
                    "status": "M",
                    "binary": False,
                    "additions": 1,
                    "deletions": 1,
                    "truncated": False,
                    "scope": "ok",
                    "hunks": [
                        {
                            "header": "@@ -1 +1 @@",
                            "lines": [
                                {"kind": "del", "old_no": 1, "new_no": None, "text": "old = 0"},
                                {"kind": "add", "old_no": None, "new_no": 1, "text": "new = 1"},
                            ],
                        }
                    ],
                }
            ],
        }

    def test_render_terminal_diff_stat_and_full_colors(self):
        payload = self._sample_diff_payload()

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_COLOR", None)

            # stat_only=True, color=False
            stat_plain = diffview.render_terminal_diff(payload, stat_only=True, color=False)
            self.assertNotIn("\x1b[", stat_plain)
            stat_lines = stat_plain.splitlines()
            self.assertIn("other/old.py -> src/new.py", stat_plain)
            self.assertIn("[ok]", stat_plain)
            self.assertIn("[OUTSIDE]", stat_plain)
            self.assertIn("[DENIED]", stat_plain)
            self.assertIn("(binary)", stat_plain)
            self.assertIn("4 files changed, +4/-1 (1 outside, 1 denied)", stat_plain)
            self.assertIn("Uncommitted worktree changes:", stat_plain)
            self.assertIn("src/wip.py", stat_plain)
            self.assertIn("1 file changed, +1/-1", stat_plain)
            # Check aligned columns across the 4 committed file rows
            badge_cols = [line.index("[") for line in stat_lines[:4]]
            self.assertEqual(len(set(badge_cols)), 1, stat_plain)

            # stat_only=True, color=True
            stat_color = diffview.render_terminal_diff(payload, stat_only=True, color=True)
            self.assertIn("\x1b[32m[ok]\x1b[0m", stat_color)
            self.assertIn("\x1b[33m[OUTSIDE]\x1b[0m", stat_color)
            self.assertIn("\x1b[1;31m[DENIED]\x1b[0m", stat_color)
            self.assertIn("\x1b[1mUncommitted worktree changes:\x1b[0m", stat_color)

            # stat_only=False, color=True
            full_color = diffview.render_terminal_diff(payload, stat_only=False, color=True)
            self.assertIn(
                "\x1b[1mdiff --git a/src/app.py b/src/app.py  M  +2/-1\x1b[0m  \x1b[32m[ok]\x1b[0m",
                full_color,
            )
            self.assertIn("\x1b[33m[OUTSIDE]\x1b[0m", full_color)
            self.assertIn("\x1b[1;31m[DENIED]\x1b[0m", full_color)
            self.assertIn("\x1b[36m@@ -1,2 +1,3 @@\x1b[0m", full_color)
            self.assertIn("\x1b[2m a = 1\x1b[0m", full_color)
            self.assertIn("\x1b[31m-b = 2\x1b[0m", full_color)
            self.assertIn("\x1b[32m+b = 20\x1b[0m", full_color)
            self.assertIn("rename from other/old.py", full_color)
            self.assertIn("rename to src/new.py", full_color)
            self.assertIn("Binary files differ", full_color)
            self.assertIn("\x1b[1mUncommitted worktree changes:\x1b[0m", full_color)
            self.assertNotIn("truncated", full_color.lower())

            # stat_only=False, color=False
            full_plain = diffview.render_terminal_diff(payload, stat_only=False, color=False)
            self.assertNotIn("\x1b[", full_plain)
            self.assertIn("diff --git a/src/app.py b/src/app.py  M  +2/-1  [ok]", full_plain)
            self.assertIn("@@ -1,2 +1,3 @@", full_plain)
            self.assertIn("-b = 2", full_plain)
            self.assertIn("+b = 20", full_plain)
            self.assertIn("Uncommitted worktree changes:", full_plain)

        # NO_COLOR=1 disables ANSI even when color=True
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
            no_color_full = diffview.render_terminal_diff(payload, stat_only=False, color=True)
            no_color_stat = diffview.render_terminal_diff(payload, stat_only=True, color=True)
            self.assertNotIn("\x1b[", no_color_full)
            self.assertNotIn("\x1b[", no_color_stat)
            self.assertEqual(no_color_full, full_plain)
            self.assertEqual(no_color_stat, stat_plain)

    def test_render_terminal_diff_filters_empty_and_truncation(self):
        payload = self._sample_diff_payload()

        # include_committed=False shows only uncommitted changes
        only_wt_full = diffview.render_terminal_diff(
            payload, stat_only=False, color=False, include_committed=False
        )
        self.assertNotIn("src/app.py", only_wt_full)
        self.assertIn("Uncommitted worktree changes:", only_wt_full)
        self.assertIn("src/wip.py", only_wt_full)

        only_wt_stat = diffview.render_terminal_diff(
            payload, stat_only=True, color=False, include_committed=False
        )
        self.assertNotIn("src/app.py", only_wt_stat)
        self.assertIn("Uncommitted worktree changes:", only_wt_stat)
        self.assertIn("src/wip.py", only_wt_stat)

        # include_uncommitted=False hides uncommitted changes
        only_committed_full = diffview.render_terminal_diff(
            payload, stat_only=False, color=False, include_uncommitted=False
        )
        self.assertIn("src/app.py", only_committed_full)
        self.assertNotIn("Uncommitted worktree changes:", only_committed_full)
        self.assertNotIn("src/wip.py", only_committed_full)

        only_committed_stat = diffview.render_terminal_diff(
            payload, stat_only=True, color=False, include_uncommitted=False
        )
        self.assertIn("src/app.py", only_committed_stat)
        self.assertNotIn("Uncommitted worktree changes:", only_committed_stat)
        self.assertNotIn("src/wip.py", only_committed_stat)

        # Empty / fully filtered payload returns "(no diff)"
        empty_payload = {
            "id": "T001",
            "base": "main",
            "branch": "task/T001-demo",
            "truncated": False,
            "files": [],
            "uncommitted_files": [],
        }
        self.assertEqual(diffview.render_terminal_diff(empty_payload, stat_only=False), "(no diff)")
        self.assertEqual(diffview.render_terminal_diff(empty_payload, stat_only=True), "(no diff)")
        self.assertEqual(
            diffview.render_terminal_diff(
                payload, include_committed=False, include_uncommitted=False
            ),
            "(no diff)",
        )

        # Truncation notice when payload["truncated"] is True
        payload_trunc = self._sample_diff_payload()
        payload_trunc["truncated"] = True
        rendered_payload_trunc = diffview.render_terminal_diff(
            payload_trunc, stat_only=False, color=False
        )
        self.assertIn("truncated", rendered_payload_trunc.lower())
        self.assertIn("truncated", rendered_payload_trunc.splitlines()[-1].lower())

        # Truncation notice when only a file has file["truncated"] == True
        file_trunc = self._sample_diff_payload()
        file_trunc["files"][0]["truncated"] = True
        rendered_file_trunc = diffview.render_terminal_diff(
            file_trunc, stat_only=False, color=False
        )
        self.assertIn("... (truncated: src/app.py)", rendered_file_trunc)
        self.assertIn("truncated", rendered_file_trunc.splitlines()[-1].lower())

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

            # Dry-run with --start is strictly read-only: previews command without creating worktree or prompt files
            dry = self._atb(repo, base, "run", "T001", "--start", "--dry-run", "--json")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            dry_data = json.loads(dry.stdout)
            self.assertTrue(dry_data["dry_run"])
            self.assertFalse(dry_data["started"])
            self.assertFalse(dry_data["worktree_exists"])
            self.assertEqual(dry_data["prompt_path"], dry_data["prompt_file"])
            self.assertFalse(Path(dry_data["prompt_file"]).exists())
            self.assertFalse((repo / ".taskboard" / "agent-runs").exists())

            # Real run with --start --check creates worktree, executes, captures log, and verifies scope+tests
            ran = self._atb(repo, base, "run", "T001", "--start", "--check", "--json")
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
