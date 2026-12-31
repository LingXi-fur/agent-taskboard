"""Unit tests for the read-only GitHub Issue bridge and PR auto-close links.

All tests mock :func:`agent_taskboard.issues.run_gh` (or ``subprocess.run``)
in-process — ``gh`` is never executed and no network calls are made.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import config, issues, pr, sheet as sheet_mod
from agent_taskboard.errors import AtbError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class ParseIssueRefTests(unittest.TestCase):
    def test_valid_references(self) -> None:
        cases = [
            ("42", ("42", None)),
            ("#42", ("42", None)),
            ("  #123  ", ("123", None)),
            ("1", ("1", None)),
            ("owner/repo#42", ("42", "owner/repo")),
            ("LingXi-fur/agent_taskboard.v2#7", ("7", "LingXi-fur/agent_taskboard.v2")),
            ("org/.github#9", ("9", "org/.github")),
            ("https://github.com/owner/repo/issues/42", ("42", "owner/repo")),
            ("https://github.com/owner/repo/issues/42/", ("42", "owner/repo")),
            ("https://github.com/owner/repo/issues/42?tab=comments&x=1", ("42", "owner/repo")),
            ("https://github.com/owner/repo/issues/42#issuecomment-12345", ("42", "owner/repo")),
            ("https://github.com/owner/repo/issues/42/?foo=bar#top", ("42", "owner/repo")),
            ("https://GITHUB.COM/Owner_1/Repo-2.0/issues/88", ("88", "Owner_1/Repo-2.0")),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(issues.parse_issue_ref(raw), expected)

    def test_invalid_and_injection_inputs_raise_atb_error(self) -> None:
        bad_inputs = [
            "",
            "   ",
            "0",
            "#0",
            "-1",
            "#-42",
            "042",
            "#042",
            "abc",
            "#abc",
            "##42",
            "42a",
            "owner/repo#",
            "owner/repo#0",
            "owner/repo#abc",
            "owner#42",
            "a/b/c#42",
            "-owner/repo#42",
            "../repo#42",
            "owner/..#42",
            "./repo#42",
            "owner/.#42",
            "owner/repo#42; rm -rf /",
            "owner/repo#42;id",
            "42 && echo pwn",
            "42\n--help",
            "--help",
            "-R",
            "https://github.com/owner/repo/pull/42",
            "https://gitlab.com/owner/repo/issues/42",
            "http://github.com/owner/repo/issues/42",
            "https://user@github.com/owner/repo/issues/42",
            "https://github.com:443/owner/repo/issues/42",
            "https://github.com/owner/repo/issues/42/comments",
            "https://github.com/owner/repo/issues/42//",
            "https://github.com/owner/repo/issues/0",
            "https://github.com/owner/repo/issues/42;foo=bar",
            "https://github.com/-owner/repo/issues/42",
            "https://github.com/../repo/issues/42",
            "٤٢",
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(AtbError):
                    issues.parse_issue_ref(raw)

        with self.assertRaises(AtbError):
            issues.parse_issue_ref(42)  # type: ignore[arg-type]


class FetchIssueTests(unittest.TestCase):
    def test_run_gh_missing_binary_raises_helpful_atb_error(self) -> None:
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("gh")):
            with self.assertRaises(AtbError) as ctx:
                issues.run_gh(["issue", "view", "42"])
        self.assertIn("gh", str(ctx.exception))
        self.assertIn("cli.github.com", str(ctx.exception))

    def test_run_gh_passes_cwd_and_args(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["gh", "issue", "view", "42"],
            returncode=0,
            stdout="{}",
            stderr="",
        )
        with mock.patch("subprocess.run", return_value=fake_proc) as mock_run:
            rc, out, err = issues.run_gh(["issue", "view", "42"], cwd=Path("/tmp"))
        self.assertEqual((rc, out, err), (0, "{}", ""))
        mock_run.assert_called_once()
        call_args, call_kwargs = mock_run.call_args
        self.assertEqual(call_args[0], ["gh", "issue", "view", "42"])
        self.assertEqual(call_kwargs["cwd"], str(Path("/tmp")))
        self.assertIs(call_kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(call_kwargs["timeout"], 20)

    def test_run_gh_custom_timeout_and_timeout_expired_raises_atb_error(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["gh", "issue", "view", "42"],
            returncode=0,
            stdout="{}",
            stderr="",
        )
        with mock.patch("subprocess.run", return_value=fake_proc) as mock_run:
            issues.run_gh(["issue", "view", "42"], timeout=7)
        self.assertEqual(mock_run.call_args.kwargs["timeout"], 7)
        self.assertIs(mock_run.call_args.kwargs["stdin"], subprocess.DEVNULL)

        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["gh", "issue", "view", "42"], timeout=5),
        ):
            with self.assertRaises(AtbError) as ctx:
                issues.run_gh(["issue", "view", "42"], timeout=5)
        self.assertEqual(str(ctx.exception), "gh command timed out after 5s")

        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["gh", "issue", "view", "42"], timeout=20),
        ):
            with self.assertRaises(AtbError) as ctx2:
                issues.fetch_issue("#42")
        self.assertEqual(str(ctx2.exception), "gh command timed out after 20s")

    def test_fetch_issue_local_repo_normalizes_payload_and_labels(self) -> None:
        recorded: list[tuple[list[str], Path | None]] = []
        raw_payload = {
            "number": 42,
            "title": "  Fix crash on empty input  ",
            "body": "Steps to reproduce\n- [ ] Add guard\n",
            "labels": [
                {"id": "L1", "name": "bug"},
                {"id": "L2", "name": "cli"},
                {"id": "L3", "name": "bug"},
                {"id": "L4", "name": "  "},
            ],
            "url": "https://github.com/org/demo/issues/42",
            "state": "OPEN",
        }

        def fake_gh(args: list[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
            recorded.append((list(args), cwd))
            return 0, json.dumps(raw_payload), ""

        with mock.patch.object(issues, "run_gh", side_effect=fake_gh):
            result = issues.fetch_issue("#42")

        self.assertEqual(
            recorded,
            [(["issue", "view", "42", "--json", "number,title,body,labels,url,state"], None)],
        )
        self.assertEqual(
            result,
            {
                "number": 42,
                "ref": "#42",
                "title": "Fix crash on empty input",
                "body": "Steps to reproduce\n- [ ] Add guard\n",
                "labels": ["bug", "cli"],
                "url": "https://github.com/org/demo/issues/42",
                "state": "OPEN",
                "repo": None,
            },
        )

    def test_fetch_issue_with_repo_slug_url_override_and_string_labels(self) -> None:
        recorded: list[tuple[list[str], Path | None]] = []

        def fake_gh(args: list[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
            recorded.append((list(args), cwd))
            return 0, json.dumps({
                "number": 7,
                "title": "Support issue bridge",
                "body": None,
                "labels": ["enhancement", "good first issue"],
                "url": "https://github.com/other/repo/issues/7",
                "state": "OPEN",
            }), ""

        demo_cwd = Path("/tmp/work")
        with mock.patch.object(issues, "run_gh", side_effect=fake_gh):
            # Explicit repo override wins over ref repo
            res = issues.fetch_issue(
                "https://github.com/orig/repo/issues/7?x=1",
                repo="other/repo",
                cwd=demo_cwd,
            )

        self.assertEqual(
            recorded,
            [(
                ["issue", "view", "7", "--json", "number,title,body,labels,url,state", "-R", "other/repo"],
                demo_cwd,
            )],
        )
        self.assertEqual(res["number"], 7)
        self.assertEqual(res["ref"], "other/repo#7")
        self.assertEqual(res["repo"], "other/repo")
        self.assertEqual(res["body"], "")
        self.assertEqual(res["labels"], ["enhancement", "good first issue"])

    def test_fetch_issue_rejects_invalid_repo_override_before_calling_gh(self) -> None:
        with mock.patch.object(issues, "run_gh") as mock_gh:
            with self.assertRaises(AtbError):
                issues.fetch_issue("42", repo="-bad/repo")
            with self.assertRaises(AtbError):
                issues.fetch_issue("42", repo="not-a-slug")
            mock_gh.assert_not_called()

    def test_fetch_issue_error_conditions(self) -> None:
        # Missing gh via FileNotFoundError
        with mock.patch.object(issues, "run_gh", side_effect=FileNotFoundError("gh")):
            with self.assertRaises(AtbError) as ctx:
                issues.fetch_issue("42")
        self.assertIn("gh CLI not found", str(ctx.exception))

        # Auth error (exit 4 / stderr marker) mentions gh auth login
        with mock.patch.object(
            issues,
            "run_gh",
            return_value=(4, "", "To get started with GitHub CLI, please run: gh auth login\n"),
        ):
            with self.assertRaises(AtbError) as ctx:
                issues.fetch_issue("42")
        self.assertIn("gh auth login", str(ctx.exception))

        # Auth error via HTTP 401
        with mock.patch.object(
            issues,
            "run_gh",
            return_value=(1, "", "HTTP 401: Bad credentials\n"),
        ):
            with self.assertRaises(AtbError) as ctx:
                issues.fetch_issue("owner/repo#42")
        self.assertIn("gh auth login", str(ctx.exception))

        # Generic non-zero exit code
        with mock.patch.object(
            issues,
            "run_gh",
            return_value=(1, "", "GraphQL: Could not resolve to an Issue with the number of 999.\n"),
        ):
            with self.assertRaises(AtbError) as ctx:
                issues.fetch_issue("owner/repo#999")
        self.assertIn("exit 1", str(ctx.exception))
        self.assertIn("999", str(ctx.exception))

        # Not in git repo
        with mock.patch.object(
            issues,
            "run_gh",
            return_value=(1, "", "failed to run git: fatal: not a git repository\n"),
        ):
            with self.assertRaises(AtbError) as ctx:
                issues.fetch_issue("42")
        self.assertIn("--repo", str(ctx.exception))

        # Invalid JSON / empty output / non-dict JSON
        for bad_out in ("", "not-json", "[]"):
            with self.subTest(bad_out=bad_out):
                with mock.patch.object(issues, "run_gh", return_value=(0, bad_out, "")):
                    with self.assertRaises(AtbError) as ctx:
                        issues.fetch_issue("42")
                self.assertIn("JSON", str(ctx.exception))


class ExtractAcceptanceAndRenderTests(unittest.TestCase):
    def test_extract_acceptance_items_dedups_trims_skips_fences_and_caps_at_12(self) -> None:
        lines = [
            "Intro paragraph",
            "- [ ]   First item   ",
            "* [ ] Second item",
            "- [ ] First item",  # duplicate
            "+ [ ] Third item",
            "  - [ ] Indented fourth",
            "- [x] Already completed",
            "- [X] Also completed",
            "- [ ]    ",  # empty
            "```markdown",
            "- [ ] Inside fenced code block",
            "```",
            "~~~",
            "* [ ] Inside tilde fence",
            "~~~",
        ]
        # Add 12 more distinct items so total unchecked outside fences is 16
        for i in range(5, 17):
            lines.append(f"- [ ] Item {i}")

        body = "\r\n".join(lines)
        extracted = issues.extract_acceptance_items(body)

        self.assertEqual(len(extracted), 12)
        self.assertEqual(
            extracted[:4],
            ["First item", "Second item", "Third item", "Indented fourth"],
        )
        self.assertEqual(extracted[-1], "Item 12")
        self.assertNotIn("Already completed", extracted)
        self.assertNotIn("Inside fenced code block", extracted)
        self.assertNotIn("Inside tilde fence", extracted)

    def test_extract_acceptance_items_empty_body(self) -> None:
        self.assertEqual(issues.extract_acceptance_items(""), [])

    def test_render_issue_body_en_and_zh_with_items(self) -> None:
        issue = {
            "number": 42,
            "ref": "owner/repo#42",
            "title": "Add GitHub issue bridge",
            "body": (
                "\n\n"
                "We should import issues directly.\n\n\n\n"
                "Checklist:\n"
                "- [ ] Parse issue refs\n"
                "* [ ] Render task sheet body\n\n\n"
            ),
            "labels": ["enhancement", "cli"],
            "url": "https://github.com/owner/repo/issues/42",
            "state": "OPEN",
            "repo": "owner/repo",
        }

        en = issues.render_issue_body(issue, lang="en")
        self.assertTrue(en.startswith("## Context\n"))
        self.assertIn("Source issue: https://github.com/owner/repo/issues/42", en)
        self.assertIn("Labels: enhancement, cli", en)
        self.assertIn("We should import issues directly.", en)
        self.assertNotIn("\n\n\n", en)
        self.assertIn("## Acceptance\n\n- [ ] Parse issue refs\n- [ ] Render task sheet body\n", en)

        zh = issues.render_issue_body(issue, lang="zh")
        self.assertTrue(zh.startswith("## 背景\n"))
        self.assertIn("来源 Issue：https://github.com/owner/repo/issues/42", zh)
        self.assertIn("标签：enhancement, cli", zh)
        self.assertIn("## 验收\n\n- [ ] Parse issue refs\n- [ ] Render task sheet body\n", zh)

    def test_render_issue_body_default_acceptance_and_truncation(self) -> None:
        long_body = "Line of context.\n\n" + ("a" * 2500)
        issue = {
            "number": 42,
            "ref": "#42",
            "title": "Huge issue",
            "body": long_body,
            "labels": [],
            "url": "https://github.com/org/repo/issues/42",
            "state": "OPEN",
            "repo": None,
        }

        en = issues.render_issue_body(issue, lang="en")
        self.assertNotIn("Labels:", en)
        self.assertIn("Source issue: https://github.com/org/repo/issues/42", en)
        self.assertIn("…", en)
        self.assertLess(len(en), 2300)
        self.assertIn("## Acceptance\n\n- [ ] Resolve #42 and pass test suite\n", en)

        zh = issues.render_issue_body(issue, lang="zh")
        self.assertNotIn("标签：", zh)
        self.assertIn("## 验收\n\n- [ ] 解决 #42 并通过测试\n", zh)

    def test_render_issue_body_closes_open_fence_on_truncation(self) -> None:
        long_code = "```python\n" + ("x = 1\n" * 600) + "```\n"
        issue = {
            "number": 9,
            "ref": "#9",
            "title": "Long code sample",
            "body": long_code,
            "labels": [],
            "url": "https://github.com/org/repo/issues/9",
            "state": "OPEN",
            "repo": None,
        }
        rendered = issues.render_issue_body(issue, lang="en")
        # Opening and closing triple-backtick fences stay balanced
        self.assertEqual(rendered.count("```") % 2, 0)


class PrClosesIntegrationTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, base: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return proc.stdout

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

    def _make_started_task(
        self,
        base: Path,
        *,
        task_id: str = "T001",
        extra: dict | None = None,
    ) -> tuple[Path, config.Config, sheet_mod.Sheet]:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.invalid")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../wts"\n'
            'test = "python3 -c \'print(1)\'"\n',
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "initial commit")

        s = sheet_mod.Sheet(
            id=task_id,
            title="Fix linked issue",
            agent="claude",
            status="todo",
            allow=["src/**"],
            body="\n## Context\n\nLinked to a GitHub issue.\n\n## Acceptance\n\n- [x] Fix bug\n",
            extra=dict(extra or {}),
        )
        sheet_path = repo / ".taskboard" / "tasks" / f"{task_id}.md"
        sheet_path.write_text(sheet_mod.dump(s), encoding="utf-8")
        self._git(repo, base, "add", ".taskboard")
        self._git(repo, base, "commit", "-qm", f"add {task_id}")

        start_proc = self._atb(repo, base, "start", task_id)
        self.assertEqual(start_proc.returncode, 0, start_proc.stderr)

        wt = base / "wts" / task_id
        (wt / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
        self._git(wt, base, "add", "src/app.py")
        self._git(wt, base, "commit", "-qm", "fix bug")

        check_proc = self._atb(repo, base, "check", task_id, "--test")
        self.assertEqual(check_proc.returncode, 0, check_proc.stderr + check_proc.stdout)

        cfg = config.load_config(repo)
        reloaded = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
        return repo, cfg, reloaded

    def test_build_pr_emits_closes_for_issue_extra_en_and_zh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, sheet = self._make_started_task(
                Path(tmp),
                extra={
                    "issue": "#42",
                    "issue_url": "https://github.com/owner/repo/issues/42",
                },
            )
            data_en = pr.build_pr(repo, cfg, sheet, lang="en")
            self.assertEqual(data_en["closes"], "#42")
            self.assertIn("\n\nCloses #42\n\n<!-- Generated by agent-taskboard (atb pr T001) -->\n", data_en["markdown"])

            data_zh = pr.build_pr(repo, cfg, sheet, lang="zh")
            self.assertEqual(data_zh["closes"], "#42")
            self.assertIn("\n\nCloses #42\n\n<!-- Generated by agent-taskboard (atb pr T001) -->\n", data_zh["markdown"])

    def test_build_pr_emits_cross_repo_closes_from_issue_and_issue_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, sheet = self._make_started_task(
                Path(tmp),
                extra={"issue": "owner/repo#42"},
            )
            data = pr.build_pr(repo, cfg, sheet, lang="en")
            self.assertEqual(data["closes"], "owner/repo#42")
            self.assertIn("\n\nCloses owner/repo#42\n\n", data["markdown"])

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, sheet = self._make_started_task(
                Path(tmp),
                extra={"issue_url": "https://github.com/owner/repo/issues/99"},
            )
            data = pr.build_pr(repo, cfg, sheet, lang="en")
            self.assertEqual(data["closes"], "owner/repo#99")
            self.assertIn("\n\nCloses owner/repo#99\n\n", data["markdown"])

    def test_build_pr_closes_none_when_unlinked_or_invalid_extra(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, sheet = self._make_started_task(Path(tmp), extra={})
            data = pr.build_pr(repo, cfg, sheet, lang="en")
            self.assertIsNone(data["closes"])
            self.assertNotIn("Closes ", data["markdown"])

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, sheet = self._make_started_task(
                Path(tmp),
                extra={"issue": "not-an-issue"},
            )
            data = pr.build_pr(repo, cfg, sheet, lang="en")
            self.assertIsNone(data["closes"])
            self.assertNotIn("Closes ", data["markdown"])


if __name__ == "__main__":
    unittest.main()
