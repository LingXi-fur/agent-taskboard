"""End-to-end CLI tests in a real (temporary) git repository."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import report as report_mod
from agent_taskboard import sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class CliTests(unittest.TestCase):
    def _env(self, tmp: str) -> dict[str, str]:
        env = os.environ.copy()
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


if __name__ == "__main__":
    unittest.main()
