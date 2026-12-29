"""End-to-end CLI tests in a real (temporary) git repository."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_taskboard import report as report_mod
from agent_taskboard import sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class CliTests(unittest.TestCase):
    def _env(self, tmp: str) -> dict[str, str]:
        env = os.environ.copy()
        env["ATB_LANG"] = "zh"  # The template and report assertions below use Chinese.
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = tmp
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, tmp: Path, *argv: str) -> None:
        subprocess.run(
            ["git", *argv],
            cwd=str(tmp),
            env=self._env(str(tmp)),
            check=True,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    def _atb(self, tmp: Path, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *argv],
            cwd=str(tmp),
            env=self._env(str(tmp)),
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    def test_init_new_list_show_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._git(tmp, "init", "-q")

            # init
            result = self._atb(tmp, "init")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((tmp / ".taskboard" / "config.toml").exists())
            self.assertTrue((tmp / ".taskboard" / "tasks").is_dir())

            # init is idempotent and does not overwrite
            result = self._atb(tmp, "init")
            self.assertEqual(result.returncode, 0, result.stderr)

            # new with a missing dependency -> exit code 2
            result = self._atb(
                tmp, "new", "第一个任务", "--agent", "opencode",
                "--allow", "src/**", "--deny", "DESIGN.md", "--depends", "T000",
            )
            self.assertEqual(result.returncode, 2, result.stdout)

            # new (valid)
            result = self._atb(
                tmp, "new", "第一个任务", "--agent", "opencode",
                "--allow", "src/**", "--deny", "DESIGN.md",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.strip().endswith("T001.md"))

            # the generated sheet round-trips and carries the flags
            path = Path(result.stdout.strip())
            self.assertTrue(path.exists())
            from agent_taskboard.sheet import dump, parse
            sheet = parse(path.read_text(encoding="utf-8"))
            self.assertEqual(sheet.id, "T001")
            self.assertEqual(sheet.allow, ["src/**"])
            self.assertEqual(sheet.deny, ["DESIGN.md"])
            self.assertEqual(sheet.status, "todo")
            self.assertEqual(parse(dump(sheet)), sheet)

            # list
            result = self._atb(tmp, "list")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("T001", result.stdout)
            self.assertIn("第一个任务", result.stdout)

            # list --json
            result = self._atb(tmp, "list", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data[0]["id"], "T001")
            self.assertEqual(data[0]["title"], "第一个任务")

            # show
            result = self._atb(tmp, "show", "T001")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("第一个任务", result.stdout)
            self.assertIn("## 验收", result.stdout)

            # show --json
            result = self._atb(tmp, "show", "T001", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["id"], "T001")
            self.assertEqual(data["allow"], ["src/**"])
            self.assertIn("body", data)

    def test_new_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._git(tmp, "init", "-q")
            self._atb(tmp, "init")
            result = self._atb(
                tmp, "new", "标题A", "--agent", "claude", "--json"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["id"], "T001")
            self.assertEqual(data["title"], "标题A")
            self.assertTrue(data["path"].endswith("T001.md"))

    def _report_repo(self, tmp: Path, body: str) -> tuple[Path, str, Path]:
        self._git(tmp, "init", "-q", "-b", "main")
        self._git(tmp, "config", "user.name", "t")
        self._git(tmp, "config", "user.email", "t@t")
        (tmp / "README.md").write_text("base\n", encoding="utf-8")
        self._git(tmp, "add", "-A")
        self._git(tmp, "commit", "-qm", "base")
        self.assertEqual(self._atb(tmp, "init").returncode, 0)
        created = self._atb(
            tmp, "new", "Report task", "--agent", "opencode",
            "--allow", "src/**", "--json")
        self.assertEqual(created.returncode, 0, created.stderr)
        task_id = json.loads(created.stdout)["id"]
        path = tmp / ".taskboard" / "tasks" / f"{task_id}.md"
        sheet = sheet_mod.parse(path.read_text(encoding="utf-8"))
        sheet.body = body
        path.write_text(sheet_mod.dump(sheet), encoding="utf-8")
        self._git(tmp, "add", ".taskboard")
        self._git(tmp, "commit", "-qm", "sheet")
        started = self._atb(tmp, "start", task_id, "--json")
        self.assertEqual(started.returncode, 0, started.stderr)
        worktree = Path(json.loads(started.stdout)["worktree"])
        return tmp, task_id, worktree

    def test_report_extracts_checkboxes_and_acceptance_sections(self):
        body = (
            "\n## 背景\n\nx\n\n"
            "## 验收\n\n- [ ] first item\n- [x] second item\n"
            "```bash\n# comment inside fence\n- not an item\n- [ ] also not an item\n```\n"
            "- after fence\n"
            "\n## 验收（通用）\n\n1. third item\n- outer\n  - nested\n"
            "\n## Other\n\n- not acceptance\n"
        )
        self.assertEqual(
            report_mod.extract_acceptance(body),
            ["first item", "second item", "after fence", "third item", "outer", "nested"],
        )
        self.assertEqual(report_mod.extract_acceptance("\n## 背景\n\nno list\n"), [])

    def test_report_skeleton_uses_check_scope_and_never_claims_missing_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp, task_id, worktree = self._report_repo(
                Path(tmp),
                "\n## 验收\n\n- [ ] item A\n- [ ] item B\n",
            )
            (worktree / "outside.txt").write_text("x\n", encoding="utf-8")

            result = self._atb(tmp, "report", task_id, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["id"], task_id)
            self.assertEqual([item for item in data["acceptance"]],
                             ["item A", "item B"])
            self.assertIsNone(data["test"])
            self.assertFalse(data["scope"]["ok"])
            self.assertIn("outside.txt", data["scope"]["outside"])
            self.assertNotIn("outside.txt", data["scope"]["denied"])
            self.assertEqual(data["commits"], [])
            self.assertEqual(data["diffstat"],
                             {"files": 0, "insertions": 0, "deletions": 0})

            markdown = self._atb(tmp, "report", task_id)
            self.assertEqual(markdown.returncode, 0, markdown.stderr)
            self.assertIn("未运行", markdown.stdout)
            self.assertIn("allow 外：outside.txt", markdown.stdout)
            self.assertNotIn("通过（exit", markdown.stdout)

    def test_report_reads_last_test_record_and_output_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp, task_id, _worktree = self._report_repo(
                Path(tmp), "\n## 验收\n\n- [ ] only item\n")
            runs = tmp / ".taskboard" / "runs"
            runs.mkdir(parents=True)
            (runs / f"{task_id}.jsonl").write_text(
                json.dumps({
                    "timestamp": "2026-12-10T00:00:00+00:00",
                    "head_sha": subprocess.check_output(
                        ["git", "rev-parse", "HEAD"], cwd=_worktree, text=True).strip(),
                    "exit_code": 0,
                    "duration": 1.2,
                    "command": "python3 -m unittest",
                    "output": "OK",
                }) + "\n",
                encoding="utf-8",
            )
            data = json.loads(
                self._atb(tmp, "report", task_id, "--json").stdout)
            self.assertEqual(data["test"]["command"], "python3 -m unittest")
            self.assertEqual(data["test"]["exit_code"], 0)
            markdown = self._atb(tmp, "report", task_id).stdout
            self.assertIn("通过（exit 0）", markdown)
            self.assertIn("2026-12-10T00:00:00+00:00", markdown)

            out = tmp / "nested" / "out" / "report.md"
            written = self._atb(
                tmp, "report", task_id, "--output", str(out))
            self.assertEqual(written.returncode, 0, written.stderr)
            self.assertIn(f"report written to {out}", written.stdout)
            self.assertTrue(out.exists())
            self.assertIn(f"# {task_id} 回报", out.read_text(encoding="utf-8"))

    def test_report_without_acceptance_items_prints_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp, task_id, _worktree = self._report_repo(
                Path(tmp), "\n## 背景\n\nno checklist here\n")
            markdown = self._atb(tmp, "report", task_id).stdout
            self.assertIn("未从任务单提取到验收项", markdown)
            self.assertNotIn("结果：____", markdown)

    def test_new_template_mentions_report(self):
        self.assertIn("atb report <ID>", sheet_mod.TEMPLATE_BODY)

    def test_show_missing_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._git(tmp, "init", "-q")
            self._atb(tmp, "init")
            result = self._atb(tmp, "show", "T999")
            self.assertEqual(result.returncode, 2)




class NewLikeTests(unittest.TestCase):
    """T054: atb new --like inherits a sheet template."""

    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["ATB_LANG"] = "zh"  # The template and report assertions below use Chinese.
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=str(cwd), env=self._env(cwd),
            check=True, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )

    def _atb(self, cwd: Path, *args: str):
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cwd), env=self._env(cwd), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    def _repo(self, tmp: Path) -> Path:
        tmp.mkdir(parents=True, exist_ok=True)
        self._git(tmp, "init", "-q", "-b", "main")
        self._git(tmp, "config", "user.name", "t")
        self._git(tmp, "config", "user.email", "t@t")
        (tmp / "README.md").write_text("base\n", encoding="utf-8")
        self._git(tmp, "add", "-A")
        self._git(tmp, "commit", "-qm", "base")
        self.assertEqual(self._atb(tmp, "init").returncode, 0)
        return tmp

    def _template(self, repo: Path, *, body: str, test: str = "") -> str:
        created = self._atb(
            repo, "new", "Template", "--agent", "gemini",
            "--allow", "src/**", "--deny", "secret/**",
            "--body", body, "--json")
        self.assertEqual(created.returncode, 0, created.stderr)
        task_id = json.loads(created.stdout)["id"]
        path = repo / ".taskboard" / "tasks" / f"{task_id}.md"
        sheet = sheet_mod.parse(path.read_text(encoding="utf-8"))
        sheet.test = test
        sheet.status = "doing"
        sheet.base = "abc123"
        sheet.branch = "gemini/template"
        sheet.depends = ["T000"]
        sheet.created = datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        path.write_text(sheet_mod.dump(sheet), encoding="utf-8")
        self._git(repo, "add", ".taskboard")
        self._git(repo, "commit", "-qm", "template")
        return task_id

    def _sheet(self, payload: dict) -> object:
        return sheet_mod.parse(payload["sheet"])

    def test_inherits_fields_and_replaces_preamble_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            template = self._template(
                repo,
                body=("Intro T001 and T0010 stay; T001 too.\n"
                      "## 背景\n\ntemplate background\n"),
                test="python3 -c 'pass'",
            )
            result = self._atb(
                repo, "new", "Derived", "--like", template,
                "--dry-run", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["like"], template)
            self.assertEqual(payload["id"], "T002")
            sheet = self._sheet(payload)
            self.assertEqual(sheet.agent, "gemini")
            self.assertEqual(sheet.allow, ["src/**"])
            self.assertEqual(sheet.deny, ["secret/**"])
            self.assertEqual(sheet.test, "python3 -c 'pass'")
            self.assertEqual(sheet.status, "todo")
            self.assertEqual(sheet.base, "")
            self.assertEqual(sheet.branch, "")
            self.assertEqual(sheet.depends, [])
            self.assertNotEqual(
                sheet.created,
                datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
            )
            self.assertIn("Intro T002 and T0010 stay; T002 too.", sheet.body)
            self.assertNotIn("template background", sheet.body)
            self.assertIn("## 背景", sheet.body)

    def test_explicit_overrides_and_add_globs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            template = self._template(
                repo, body="Intro T001\n## 背景\n\nold\n")
            result = self._atb(
                repo, "new", "Derived", "--like", template,
                "--agent", "claude", "--allow", "a/**",
                "--add-allow", "b/**", "--deny", "d/**",
                "--add-deny", "e/**", "--body", "## 背景\n\ncustom\n",
                "--dry-run", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            sheet = self._sheet(json.loads(result.stdout))
            self.assertEqual(sheet.agent, "claude")
            self.assertEqual(sheet.allow, ["a/**", "b/**"])
            self.assertEqual(sheet.deny, ["d/**", "e/**"])
            self.assertIn("custom", sheet.body)
            self.assertIn("Intro T002", sheet.body)

    def test_add_allow_and_add_deny_append_to_inherited_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            template = self._template(
                repo, body="Intro T001\n## 背景\n\nold\n")
            result = self._atb(
                repo, "new", "Derived", "--like", template,
                "--add-allow", "docs/**", "--add-deny", "tmp/**",
                "--depends", template, "--dry-run", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            sheet = self._sheet(json.loads(result.stdout))
            self.assertEqual(sheet.allow, ["src/**", "docs/**"])
            self.assertEqual(sheet.deny, ["secret/**", "tmp/**"])
            self.assertEqual(sheet.depends, [template])

    def test_body_without_heading_is_all_preamble(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            template = self._template(
                repo, body="All preamble for T001\n")
            result = self._atb(
                repo, "new", "Derived", "--like", template,
                "--dry-run", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            sheet = self._sheet(json.loads(result.stdout))
            self.assertIn("All preamble for T002", sheet.body)
            self.assertIn("## 验收", sheet.body)

    def test_missing_template_fails_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            result = self._atb(
                repo, "new", "Derived", "--like", "T999", "--json")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("T999", result.stderr)
            self.assertFalse((repo / ".taskboard" / "tasks" / "T001.md").exists())

    def test_dry_run_writes_nothing_and_does_not_consume_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            template = self._template(
                repo, body="Intro T001\n## 背景\n\nold\n")
            first = self._atb(
                repo, "new", "Derived", "--like", template, "--dry-run", "--json")
            second = self._atb(
                repo, "new", "Derived", "--like", template, "--dry-run", "--json")
            self.assertEqual(json.loads(first.stdout)["id"], "T002")
            self.assertEqual(json.loads(second.stdout)["id"], "T002")
            self.assertFalse((repo / ".taskboard" / "tasks" / "T002.md").exists())

            real = self._atb(repo, "new", "Derived", "--like", template, "--json")
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertEqual(json.loads(real.stdout)["id"], "T002")
            self.assertEqual(json.loads(real.stdout)["like"], template)
            self.assertTrue((repo / ".taskboard" / "tasks" / "T002.md").exists())

    def test_dry_run_without_like_prints_complete_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            result = self._atb(
                repo, "new", "Plain", "--agent", "gemini", "--dry-run")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('id = "T001"', result.stdout)
            self.assertIn("## 验收", result.stdout)
            self.assertFalse((repo / ".taskboard" / "tasks" / "T001.md").exists())

    def test_agent_required_without_like(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            result = self._atb(repo, "new", "Plain")
            self.assertEqual(result.returncode, 2)
            self.assertIn("--agent", result.stderr)


if __name__ == "__main__":
    unittest.main()
