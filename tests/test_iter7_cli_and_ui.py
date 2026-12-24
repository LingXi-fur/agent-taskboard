"""End-to-end integration tests for Iteration 7 (`atb new --from-issue` -> `atb pr` Closes #N)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import cli, issues, sheet as sheet_mod


class Iteration7IssueCliTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> None:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _run_cli(self, repo: Path, *argv: str) -> tuple[int, str, str]:
        prev = os.getcwd()
        buf_out, buf_err = io.StringIO(), io.StringIO()
        os.chdir(repo)
        try:
            with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                code = cli.main(list(argv))
        finally:
            os.chdir(prev)
        return code, buf_out.getvalue(), buf_err.getvalue()

    def test_new_from_issue_flows_into_sheet_and_pr_closes_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self._git(repo, "init", "-q", "-b", "main")
            self._git(repo, "config", "user.name", "tester")
            self._git(repo, "config", "user.email", "tester@example.com")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / ".taskboard" / "tasks").mkdir(parents=True)
            (repo / ".taskboard" / "config.toml").write_text(
                'target = "main"\n'
                'worktree_root = "../wts"\n'
                'test = "python3 -c \'pass\'"\n',
                encoding="utf-8",
            )
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "base")

            fake_issue_json = json.dumps(
                {
                    "number": 42,
                    "title": "Fix OAuth refresh race",
                    "body": "Tokens occasionally expire during concurrent refresh.\n\n- [ ] Add single-flight mutex\n- [ ] Add regression test\n",
                    "labels": [{"name": "bug"}, {"name": "auth"}],
                    "url": "https://github.com/acme/demo/issues/42",
                    "state": "OPEN",
                }
            )

            def _fake_gh(argv: list[str], *, cwd: Path | None = None):
                self.assertIn("42", argv)
                return 0, fake_issue_json, ""

            with mock.patch.object(issues, "run_gh", side_effect=_fake_gh):
                rc, out, err = self._run_cli(
                    repo,
                    "new",
                    "--from-issue",
                    "#42",
                    "--agent",
                    "claude",
                    "--allow",
                    "src/**",
                    "--json",
                )
            self.assertEqual(rc, 0, err)
            created = json.loads(out)
            self.assertEqual(created["id"], "T001")
            self.assertEqual(created["title"], "#42 Fix OAuth refresh race")
            self.assertEqual(created["issue"], "#42")
            self.assertEqual(created["issue_url"], "https://github.com/acme/demo/issues/42")

            sheet = sheet_mod.parse((repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))
            self.assertEqual(sheet.extra.get("issue"), "#42")
            self.assertEqual(sheet.extra.get("issue_url"), "https://github.com/acme/demo/issues/42")
            self.assertIn("Add single-flight mutex", sheet.body)
            self.assertIn("Add regression test", sheet.body)

            # Start, commit, check, and generate PR markdown -> auto-includes Closes #42
            rc, _, err = self._run_cli(repo, "start", "T001")
            self.assertEqual(rc, 0, err)
            wt = base / "wts" / "T001"
            (wt / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            self._git(wt, "add", "-A")
            self._git(wt, "commit", "-qm", "fix oauth race")
            rc, _, err = self._run_cli(repo, "check", "T001", "--test")
            self.assertEqual(rc, 0, err)

            rc, pr_out, pr_err = self._run_cli(repo, "pr", "T001", "--json")
            self.assertEqual(rc, 0, pr_err)
            pr_payload = json.loads(pr_out)
            self.assertEqual(pr_payload["closes"], "#42")
            self.assertIn("Closes #42", pr_payload["markdown"])


if __name__ == "__main__":
    unittest.main()
