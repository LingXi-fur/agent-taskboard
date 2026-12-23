"""Tests for read-only evidence-backed PR generator (``agent_taskboard.pr``)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import config, notes, pr, sheet as sheet_mod
from agent_taskboard.errors import AtbError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class PrGeneratorTests(unittest.TestCase):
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

    def _make_repo(self, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.invalid")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        (repo / "secrets").mkdir()
        (repo / "secrets" / "key.txt").write_text("original\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../wts"\n'
            'test = "python3 -c \'print(123)\'"\n',
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "initial commit")
        return repo

    def _write_sheet(self, repo: Path, task_sheet: sheet_mod.Sheet) -> Path:
        path = repo / ".taskboard" / "tasks" / f"{task_sheet.id}.md"
        path.write_text(sheet_mod.dump(task_sheet), encoding="utf-8")
        return path

    def _read_sheet(self, repo: Path, task_id: str) -> sheet_mod.Sheet:
        path = repo / ".taskboard" / "tasks" / f"{task_id}.md"
        return sheet_mod.parse(path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------ #
    # Summary extraction & rework stripping
    # ------------------------------------------------------------------ #

    def test_extract_summary_strips_rework_and_acceptance_sections(self):
        body = (
            "\n\n"
            "## 背景\n\n"
            "构建只读 PR 描述生成器。\n\n"
            "## Framework Choices\n\n"
            "Keep stdlib only.\n\n"
            "```markdown\n"
            "## Rework\n"
            "Fenced example must survive.\n"
            "```\n\n"
            "## 返工\n\n"
            "- [2026-12-23T10:00:00Z] 内部返工意见，绝不能出现在 PR 中。\n\n"
            "### 返工细节\n\n"
            "请把调试日志删掉。\n\n"
            "## Rework\n\n"
            "- [2026-12-23T11:00:00Z] Secret English rework chatter.\n\n"
            "## Implementation Details\n\n"
            "Reuses checks, notes, and report helpers.\n\n"
            "## 验收\n\n"
            "- [x] 单测通过\n"
            "- [ ] 文档更新\n\n"
            "做完运行 `atb report T001`，按骨架填写回报。\n\n"
            "## Acceptance Criteria\n\n"
            "- [x] Read-only guarantee\n\n\n"
        )
        cleaned = pr._extract_summary_markdown(body)

        self.assertFalse(cleaned.startswith("\n"))
        self.assertFalse(cleaned.endswith("\n"))
        self.assertNotIn("\n\n\n", cleaned)

        # Surviving sections
        self.assertIn("## 背景", cleaned)
        self.assertIn("构建只读 PR 描述生成器。", cleaned)
        self.assertIn("## Framework Choices", cleaned)
        self.assertIn("Fenced example must survive.", cleaned)
        self.assertIn("## Implementation Details", cleaned)
        self.assertIn("Reuses checks, notes, and report helpers.", cleaned)

        # Stripped internal / acceptance sections
        self.assertNotIn("## 返工", cleaned)
        self.assertNotIn("内部返工意见", cleaned)
        self.assertNotIn("返工细节", cleaned)
        self.assertNotIn("请把调试日志删掉", cleaned)
        self.assertNotIn("Secret English rework chatter", cleaned)
        self.assertNotIn("## 验收", cleaned)
        self.assertNotIn("单测通过", cleaned)
        self.assertNotIn("atb report T001", cleaned)
        self.assertNotIn("## Acceptance Criteria", cleaned)
        self.assertNotIn("Read-only guarantee", cleaned)

    # ------------------------------------------------------------------ #
    # Ready task (English + Chinese + include_notes=False + read-only)
    # ------------------------------------------------------------------ #

    def test_ready_task_pr_en_and_zh(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            body = (
                "\n"
                "## Context\n\n"
                "Add read-only evidence-backed PR generation.\n\n"
                "## Acceptance\n\n"
                "- [x] Generates structured diffstat\n"
                "- [ ] Verified by human reviewer\n"
            )
            s = sheet_mod.Sheet(
                id="T001",
                title="Add 'atb pr' generator",
                agent="claude",
                status="todo",
                allow=["src/**"],
                deny=["secrets/**"],
                body=body,
            )
            self._write_sheet(repo, s)
            self._git(repo, base, "add", ".taskboard")
            self._git(repo, base, "commit", "-qm", "add T001 sheet")

            start_proc = self._atb(repo, base, "start", "T001")
            self.assertEqual(start_proc.returncode, 0, start_proc.stderr)

            wt = base / "wts" / "T001"
            (wt / "src" / "app.py").write_text("x = 10\ny = 2\nz = 3\n", encoding="utf-8")
            self._git(wt, base, "add", "src/app.py")
            self._git(wt, base, "commit", "-qm", "update app values")

            (wt / "src" / "helper.py").write_text("def ok():\n    return True\n", encoding="utf-8")
            self._git(wt, base, "add", "src/helper.py")
            self._git(wt, base, "commit", "-qm", "add helper module")

            check_proc = self._atb(repo, base, "check", "T001", "--test")
            self.assertEqual(check_proc.returncode, 0, check_proc.stderr + check_proc.stdout)

            notes.append_note(repo, "T001", "Started PR generator work", by="claude")
            notes.append_note(repo, "T001", "Tests passing, ready for review", by="claude")

            cfg = config.load_config(repo)
            sheet = self._read_sheet(repo, "T001")
            sheet_before = (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8")
            wt_status_before = self._git(wt, base, "status", "--porcelain")

            # English PR
            data_en = pr.build_pr(repo, cfg, sheet, lang="en")
            # Must be cleanly JSON-serializable
            roundtrip = json.loads(json.dumps(data_en, ensure_ascii=False))
            self.assertEqual(roundtrip["id"], "T001")

            self.assertTrue(data_en["ready"])
            self.assertEqual(data_en["blockers"], [])
            self.assertEqual(data_en["pr_title"], "T001: Add 'atb pr' generator")
            self.assertEqual(data_en["target"], "main")
            self.assertEqual(
                shlex.split(data_en["gh_command"]),
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    "main",
                    "--head",
                    sheet.branch,
                    "--title",
                    "T001: Add 'atb pr' generator",
                    "--body-file",
                    "-",
                ],
            )
            self.assertEqual(len(data_en["commits"]), 2)
            subjects = [c["subject"] for c in data_en["commits"]]
            self.assertIn("update app values", subjects)
            self.assertIn("add helper module", subjects)

            self.assertEqual(data_en["diffstat"]["totals"]["files"], 2)
            self.assertEqual(data_en["diffstat"]["totals"]["insertions"], 4)
            self.assertEqual(data_en["diffstat"]["totals"]["deletions"], 1)
            self.assertTrue(data_en["scope"]["ok"])
            self.assertEqual(data_en["scope"]["denied"], [])
            self.assertEqual(data_en["scope"]["outside"], [])
            self.assertEqual(data_en["scope"]["uncommitted"], [])
            self.assertTrue(data_en["test"]["ok"])
            self.assertEqual(data_en["test"]["last_run"]["exit_code"], 0)
            self.assertEqual(data_en["target_conflicts"], [])
            self.assertTrue(data_en["merge"]["clean"])
            self.assertEqual(
                data_en["acceptance"],
                [
                    {"text": "Generates structured diffstat", "checked": True},
                    {"text": "Verified by human reviewer", "checked": False},
                ],
            )
            self.assertEqual(len(data_en["notes"]), 2)

            md_en = data_en["markdown"]
            self.assertNotIn("> [!WARNING]", md_en)
            self.assertTrue(md_en.startswith("## Summary"))
            self.assertIn("Add read-only evidence-backed PR generation.", md_en)
            self.assertIn("update app values", md_en)
            self.assertIn("add helper module", md_en)
            self.assertIn("## Changes", md_en)
            self.assertIn("2 file(s), +4 / -1", md_en)
            self.assertIn("<details><summary>Changed files (2)</summary>", md_en)
            self.assertIn("`src/app.py`", md_en)
            self.assertIn("`src/helper.py`", md_en)
            self.assertIn("## Verification", md_en)
            self.assertIn("| Scope | ✅ Pass |", md_en)
            self.assertIn("| Tests | ✅ Pass |", md_en)
            self.assertIn("exit `0`", md_en)
            self.assertIn("| Merge Check | ✅ Clean |", md_en)
            self.assertIn("| Working Tree | ✅ Clean |", md_en)
            self.assertIn("## Acceptance Checklist", md_en)
            self.assertIn("- [x] Generates structured diffstat", md_en)
            self.assertIn("- [ ] Verified by human reviewer", md_en)
            self.assertIn("<details><summary>Progress Notes (2)</summary>", md_en)
            self.assertIn("Started PR generator work", md_en)
            self.assertIn("Tests passing, ready for review", md_en)
            self.assertTrue(
                md_en.rstrip().endswith("<!-- Generated by agent-taskboard (atb pr T001) -->")
            )

            # Chinese PR
            data_zh = pr.build_pr(repo, cfg, sheet, lang="zh")
            md_zh = data_zh["markdown"]
            self.assertTrue(data_zh["ready"])
            self.assertNotIn("> [!WARNING]", md_zh)
            self.assertTrue(md_zh.startswith("## 变更摘要"))
            self.assertIn("## 变更明细", md_zh)
            self.assertIn("共 2 个文件，+4 / -1", md_zh)
            self.assertIn("<details><summary>变更文件列表 (2)</summary>", md_zh)
            self.assertIn("## 验证证据", md_zh)
            self.assertIn("| 范围检查 | ✅ 通过 |", md_zh)
            self.assertIn("| 测试结果 | ✅ 通过 |", md_zh)
            self.assertIn("| 合并预检 | ✅ 无冲突 |", md_zh)
            self.assertIn("| 工作区状态 | ✅ 干净 |", md_zh)
            self.assertIn("## 验收清单", md_zh)
            self.assertIn("<details><summary>进度备注 (2)</summary>", md_zh)
            self.assertTrue(
                md_zh.rstrip().endswith("<!-- Generated by agent-taskboard (atb pr T001) -->")
            )

            # include_notes=False omits notes section
            data_no_notes = pr.build_pr(repo, cfg, sheet, include_notes=False, lang="en")
            self.assertEqual(data_no_notes["notes"], [])
            self.assertNotIn("Progress Notes", data_no_notes["markdown"])
            self.assertNotIn("Started PR generator work", data_no_notes["markdown"])

            # Strictly read-only: sheet & worktree untouched
            self.assertEqual(
                (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"),
                sheet_before,
            )
            self.assertEqual(self._git(wt, base, "status", "--porcelain"), wt_status_before)

    # ------------------------------------------------------------------ #
    # Rework stripping end-to-end (both ## 返工 and ## Rework)
    # ------------------------------------------------------------------ #

    def test_rework_notes_never_leak_into_pr_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            body = (
                "\n"
                "## 背景\n\n"
                "对外展示的正常任务背景。\n\n"
                "## 验收\n\n"
                "- [x] 公共验收项\n\n"
                "## Rework\n\n"
                "- [2026-12-23T09:00:00Z] INTERNAL_ENGLISH_REWORK_LEAK\n"
                "- [ ] INTERNAL_REWORK_CHECKBOX\n"
            )
            body = sheet_mod.append_rework_note(
                body, "INTERNAL_CHINESE_REWORK_LEAK 请悄悄修一下", "2026-12-23T10:00:00Z"
            )
            s = sheet_mod.Sheet(
                id="T002",
                title="Rework stripping check",
                agent="codex",
                status="todo",
                allow=["src/**"],
                body=body,
            )
            self._write_sheet(repo, s)
            self._git(repo, base, "add", ".taskboard")
            self._git(repo, base, "commit", "-qm", "add T002")

            self.assertEqual(self._atb(repo, base, "start", "T002").returncode, 0)
            wt = base / "wts" / "T002"
            (wt / "src" / "app.py").write_text("x = 2\ny = 2\n", encoding="utf-8")
            self._git(wt, base, "add", "src/app.py")
            self._git(wt, base, "commit", "-qm", "apply fix")
            self.assertEqual(self._atb(repo, base, "check", "T002", "--test").returncode, 0)

            cfg = config.load_config(repo)
            sheet = self._read_sheet(repo, "T002")
            payload = pr.build_pr(repo, cfg, sheet, lang="en")
            md = payload["markdown"]

            self.assertIn("对外展示的正常任务背景。", md)
            self.assertIn("- [x] 公共验收项", md)
            self.assertNotIn("## 返工", md)
            self.assertNotIn("## Rework", md)
            self.assertNotIn("INTERNAL_ENGLISH_REWORK_LEAK", md)
            self.assertNotIn("INTERNAL_CHINESE_REWORK_LEAK", md)
            self.assertNotIn("INTERNAL_REWORK_CHECKBOX", md)
            self.assertEqual(
                payload["acceptance"], [{"text": "公共验收项", "checked": True}]
            )

    # ------------------------------------------------------------------ #
    # Unready / blocked task (denied + uncommitted + missing test run)
    # ------------------------------------------------------------------ #

    def test_blocked_task_warning_callout_and_blockers(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            s = sheet_mod.Sheet(
                id="T003",
                title="Blocked task",
                agent="claude",
                status="todo",
                allow=["src/**"],
                deny=["secrets/**"],
                body="\n## Summary\n\nTouches a denied file and leaves WIP.\n",
            )
            self._write_sheet(repo, s)
            self._git(repo, base, "add", ".taskboard")
            self._git(repo, base, "commit", "-qm", "add T003")

            self.assertEqual(self._atb(repo, base, "start", "T003").returncode, 0)
            wt = base / "wts" / "T003"
            # Commit a denied file
            (wt / "secrets" / "key.txt").write_text("leaked\n", encoding="utf-8")
            self._git(wt, base, "add", "secrets/key.txt")
            self._git(wt, base, "commit", "-qm", "touch denied file")
            # Leave an uncommitted file in worktree
            (wt / "src" / "wip.py").write_text("# wip\n", encoding="utf-8")
            # Deliberately DO NOT run `atb check T003 --test`

            cfg = config.load_config(repo)
            sheet = self._read_sheet(repo, "T003")
            data = pr.build_pr(repo, cfg, sheet, lang="en")

            self.assertFalse(data["ready"])
            codes = {b["code"] for b in data["blockers"]}
            self.assertIn("scope_violation", codes)
            self.assertIn("uncommitted", codes)
            self.assertIn("test_not_passed", codes)

            self.assertFalse(data["scope"]["ok"])
            self.assertIn("secrets/key.txt", data["scope"]["denied"])
            self.assertIn("src/wip.py", data["scope"]["uncommitted"])
            self.assertFalse(data["test"]["ok"])
            self.assertIsNone(data["test"]["last_run"])

            md = data["markdown"]
            self.assertTrue(md.startswith("> [!WARNING]\n"))
            self.assertIn("`scope_violation`", md)
            self.assertIn("`uncommitted`", md)
            self.assertIn("`test_not_passed`", md)
            self.assertIn("| Scope | ❌ Fail |", md)
            self.assertIn("| Tests | ⚠️ Not recorded |", md)
            self.assertIn("| Working Tree | ⚠️ Dirty |", md)
            self.assertIn("1 uncommitted file(s)", md)

            # Chinese warning callout also emitted cleanly
            data_zh = pr.build_pr(repo, cfg, sheet, lang="zh")
            self.assertFalse(data_zh["ready"])
            self.assertTrue(data_zh["markdown"].startswith("> [!WARNING]\n"))
            self.assertIn("| 范围检查 | ❌ 越界 |", data_zh["markdown"])
            self.assertIn("| 测试结果 | ⚠️ 未记录 |", data_zh["markdown"])
            self.assertIn("| 工作区状态 | ⚠️ 有未提交 |", data_zh["markdown"])

    # ------------------------------------------------------------------ #
    # Real merge conflict against target + failed test run
    # ------------------------------------------------------------------ #

    def test_merge_conflict_and_failed_test_blockers(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            s = sheet_mod.Sheet(
                id="T004",
                title="Conflicting change",
                agent="claude",
                status="todo",
                allow=["src/**"],
                test="python3 -c 'import sys; sys.exit(1)'",
                body="\n## Context\n\nModifies src/app.py.\n",
            )
            self._write_sheet(repo, s)
            self._git(repo, base, "add", ".taskboard")
            self._git(repo, base, "commit", "-qm", "add T004")

            self.assertEqual(self._atb(repo, base, "start", "T004").returncode, 0)
            wt = base / "wts" / "T004"
            (wt / "src" / "app.py").write_text("x = 100\ny = 2\n", encoding="utf-8")
            self._git(wt, base, "add", "src/app.py")
            self._git(wt, base, "commit", "-qm", "task sets x=100")

            # Advance main with a conflicting edit on the same line
            (repo / "src" / "app.py").write_text("x = 999\ny = 2\n", encoding="utf-8")
            self._git(repo, base, "add", "src/app.py")
            self._git(repo, base, "commit", "-qm", "main sets x=999")

            # Record a failed test run
            check_proc = self._atb(repo, base, "check", "T004", "--test")
            self.assertNotEqual(check_proc.returncode, 0)

            cfg = config.load_config(repo)
            sheet = self._read_sheet(repo, "T004")
            data = pr.build_pr(repo, cfg, sheet, lang="en")

            self.assertFalse(data["ready"])
            codes = {b["code"] for b in data["blockers"]}
            self.assertIn("merge_conflict", codes)
            self.assertIn("test_not_passed", codes)
            self.assertEqual(data["target_conflicts"], ["src/app.py"])
            self.assertFalse(data["merge"]["clean"])
            self.assertFalse(data["test"]["ok"])
            self.assertEqual(data["test"]["last_run"]["exit_code"], 1)

            md = data["markdown"]
            self.assertTrue(md.startswith("> [!WARNING]\n"))
            self.assertIn("`merge_conflict`", md)
            self.assertIn("| Tests | ❌ Fail |", md)
            self.assertIn("exit `1`", md)
            self.assertIn("| Merge Check | ❌ Conflict |", md)
            self.assertIn("`src/app.py`", md)

    # ------------------------------------------------------------------ #
    # Unstarted task & missing branch errors
    # ------------------------------------------------------------------ #

    def test_unstarted_task_and_missing_branch_raise_atb_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            cfg = config.load_config(repo)

            unstarted = sheet_mod.Sheet(
                id="T010",
                title="Not started yet",
                agent="claude",
                status="todo",
            )
            with self.assertRaises(AtbError):
                pr.build_pr(repo, cfg, unstarted)

            missing_base = sheet_mod.Sheet(
                id="T011",
                title="Missing base",
                agent="claude",
                status="doing",
                branch="claude/nonexistent",
                base="",
            )
            with self.assertRaises(AtbError):
                pr.build_pr(repo, cfg, missing_base)

            ghost_branch = sheet_mod.Sheet(
                id="T012",
                title="Deleted branch",
                agent="claude",
                status="doing",
                branch="claude/deleted-branch",
                base="main",
            )
            with self.assertRaises(AtbError):
                pr.build_pr(repo, cfg, ghost_branch)

    def test_render_pr_markdown_handles_renames_binary_and_table_escaping(self):
        data = {
            "id": "T020",
            "title": "Edge case rendering",
            "target": "main",
            "base_ref": "main",
            "branch": "claude/edge",
            "ready": True,
            "blockers": [],
            "summary": "",
            "commits": [],
            "diffstat": {
                "files": [
                    {
                        "path": "src/new_name.py",
                        "old_path": "src/old_name.py",
                        "insertions": 5,
                        "deletions": 2,
                        "binary": False,
                    },
                    {
                        "path": "assets/icon.png",
                        "insertions": None,
                        "deletions": None,
                        "binary": True,
                    },
                ],
                "totals": {"files": 2, "insertions": 5, "deletions": 2},
            },
            "scope": {
                "ok": True,
                "committed": ["src/new_name.py", "assets/icon.png"],
                "uncommitted": [],
                "denied": [],
                "outside": [],
                "allow": [],
                "deny": [],
            },
            "test": {
                "ok": True,
                "result": "ok",
                "last_run": {
                    "command": "pytest -k 'a | b' && echo `ok`",
                    "exit_code": 0,
                    "duration": 1.25,
                    "timestamp": "2026-12-23T15:00:00+00:00",
                },
            },
            "merge": {"target": "main", "clean": True, "conflicts": [], "error": None},
            "target_conflicts": [],
            "acceptance": [],
            "notes": [],
        }
        md = pr.render_pr_markdown(data, lang="en")
        self.assertIn("`src/old_name.py` → `src/new_name.py`", md)
        self.assertIn("`assets/icon.png` (binary)", md)
        self.assertIn(r"a \| b", md)
        self.assertNotIn("## Acceptance Checklist", md)
        self.assertNotIn("Progress Notes", md)
        self.assertIn("No commits ahead of `main` yet.", md)


if __name__ == "__main__":
    unittest.main()
