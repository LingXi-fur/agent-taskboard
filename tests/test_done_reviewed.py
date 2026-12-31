"""Tests for ``atb done --reviewed`` and peer-review verdict file parsing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_taskboard import review_verdict
from agent_taskboard import sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
R7_FIXTURE = FIXTURES / "review_verdict_r7.md"
R14_FIXTURE = FIXTURES / "review_verdict_r14.md"

BASE_CONTENT = "line1\nline2\nline3\n"


class VerdictParserTests(unittest.TestCase):
    """Unit tests for :mod:`agent_taskboard.review_verdict`."""

    def test_r7_fixture_parses_all_tasks(self):
        text = R7_FIXTURE.read_text(encoding="utf-8")

        expected = {
            "T052": ("已小修可合并", True, "f10fb0f"),
            "T054": ("已小修可合并", True, "20be473"),
            "T056": ("可合并", True, "63d8741"),
            "T058": ("可合并", True, "3f33153"),
        }
        for tid, (verdict_value, mergeable, post_commit) in expected.items():
            with self.subTest(task_id=tid):
                res = review_verdict.parse_verdict(text, tid)
                self.assertTrue(res.found)
                self.assertEqual(res.mergeable, mergeable)
                self.assertEqual(res.verdict_value, verdict_value)
                self.assertEqual(res.post_commit, post_commit)
                self.assertIn(tid, res.heading_line)
                self.assertIn("结论", res.verdict_line)

        missing = review_verdict.parse_verdict(text, "T099")
        self.assertFalse(missing.found)
        self.assertFalse(missing.mergeable)

    def test_r7_fixture_does_not_match_doc_title_or_prefix_collision(self):
        text = R7_FIXTURE.read_text(encoding="utf-8")
        # T05 must not match T052/T054/T056/T058, and doc title mentioning T052 must not capture it
        self.assertFalse(review_verdict.parse_verdict(text, "T05").found)
        self.assertFalse(review_verdict.parse_verdict(text, "T0520").found)
        res = review_verdict.parse_verdict(text, "T052")
        self.assertTrue(res.heading_line.startswith("## T052"))

    def test_plain_header_and_no_post_commit(self):
        text = (
            "T010：第一项任务\n"
            "- 结论：可合并\n"
            "\n"
            "T011：第二项任务\n"
            "- 结论：需返工（缺少边界测试）\n"
        )
        r10 = review_verdict.parse_verdict(text, "T010")
        self.assertTrue(r10.found)
        self.assertTrue(r10.mergeable)
        self.assertIsNone(r10.post_commit)
        self.assertEqual(
            review_verdict.format_reviewed_ref("reviews/R8.md", r10.post_commit),
            "reviews/R8.md",
        )

        r11 = review_verdict.parse_verdict(text, "T011")
        self.assertTrue(r11.found)
        self.assertFalse(r11.mergeable)
        self.assertEqual(r11.verdict_line, "- 结论：需返工（缺少边界测试）")

    def test_verdict_mergeable_rules_zh_and_en(self):
        positives = [
            "可合并",
            "已小修可合并",
            "审查通过，可合并",
            "**已小修可合并**",
            "mergeable",
            "Mergeable (minor fixes applied)",
            "ready and mergeable",
        ]
        negatives = [
            "",
            "需返工",
            "需返工（有冲突）",
            "可合并，但需返工",
            "不可合并",
            "暂不可合并",
            "不建议合并",
            "待定",
            "not mergeable",
            "unmergeable",
            "non-mergeable",
            "mergeable, needs rework",
            "needs rework",
            "rework required",
        ]
        for value in positives:
            with self.subTest(positive=value):
                self.assertTrue(review_verdict.is_verdict_mergeable(value))
        for value in negatives:
            with self.subTest(negative=value):
                self.assertFalse(review_verdict.is_verdict_mergeable(value))

    def test_fenced_code_blocks_are_ignored(self):
        text = (
            "## T001：正常任务\n"
            "```markdown\n"
            "## T002：示例中的假标题\n"
            "- **结论**：可合并\n"
            "```\n"
            "- **结论**：需返工\n"
        )
        r1 = review_verdict.parse_verdict(text, "T001")
        self.assertTrue(r1.found)
        self.assertFalse(r1.mergeable)
        self.assertEqual(r1.verdict_value, "需返工")

        r2 = review_verdict.parse_verdict(text, "T002")
        self.assertFalse(r2.found)

    def test_english_verdict_and_post_review_commit(self):
        text = (
            "## T020: Add export filter\n"
            "- **Post-review commit**: `a1b2c3d4`\n"
            "- **Verdict:** Mergeable after small fix\n"
        )
        res = review_verdict.parse_verdict(text, "T020")
        self.assertTrue(res.found)
        self.assertTrue(res.mergeable)
        self.assertEqual(res.post_commit, "a1b2c3d4")
        self.assertEqual(
            review_verdict.format_reviewed_ref("verdicts/r9.md", res.post_commit),
            "verdicts/r9.md#a1b2c3d4",
        )

    def test_post_commit_ignores_non_hex_identifier_suffix(self):
        text = (
            "## T021：边界测试\n"
            "- **分支**：`agent/b`（审后提交 abcdef123xyz）\n"
            "- **结论**：可合并\n"
        )
        res = review_verdict.parse_verdict(text, "T021")
        self.assertTrue(res.found)
        self.assertTrue(res.mergeable)
        self.assertIsNone(res.post_commit)

    def test_multi_task_file_isolates_verdicts_and_missing_verdict_line(self):
        text = (
            "# 审查结论 R13\n\n"
            "## T063：任务一\n"
            "- **结论**：已小修可合并\n"
            "- 审后提交 `1234abc`\n\n"
            "## T064：任务二\n"
            "- **结论**：需返工\n"
            "- 审后提交 `9876def`\n\n"
            "## T065：无结论行\n"
            "- 仅写了验收项，漏写结论\n"
        )
        r63 = review_verdict.parse_verdict(text, "T063")
        self.assertTrue(r63.found and r63.mergeable)
        self.assertEqual(r63.post_commit, "1234abc")

        r64 = review_verdict.parse_verdict(text, "T064")
        self.assertTrue(r64.found)
        self.assertFalse(r64.mergeable)
        self.assertEqual(r64.post_commit, "9876def")

        r65 = review_verdict.parse_verdict(text, "T065")
        self.assertTrue(r65.found)
        self.assertFalse(r65.mergeable)
        self.assertEqual(r65.verdict_line, "")

    def test_parse_verdict_file_rejects_invalid_utf8_and_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bad_utf8 = base / "gbk.md"
            bad_utf8.write_bytes(b"## T001\n\xff\xfe\x80\x81\n")
            with self.assertRaises(review_verdict.AtbError) as ctx:
                review_verdict.parse_verdict_file(bad_utf8, "T001")
            self.assertIn("UTF-8", str(ctx.exception))

            with self.assertRaises(review_verdict.AtbError) as ctx_dir:
                review_verdict.parse_verdict_file(base, "T001")
            self.assertIn("not a file", str(ctx_dir.exception))

    def test_r14_single_task_title_only_fixture_passes(self):
        text = R14_FIXTURE.read_text(encoding="utf-8")

        res = review_verdict.parse_verdict(text, "T065")
        self.assertTrue(res.found)
        self.assertTrue(res.mergeable)
        self.assertEqual(res.verdict_line, "结论：可合并")
        self.assertEqual(res.verdict_value, "可合并")
        self.assertEqual(res.post_commit, "cd5920d")
        self.assertTrue(res.heading_line.startswith("# 审查结论 R14"))
        self.assertIn("T065", res.heading_line)

        # Prior task referenced in the body and prefix/suffix collisions must not match
        for other in ("T064", "T06", "T0650", "T099"):
            with self.subTest(other=other):
                other_res = review_verdict.parse_verdict(text, other)
                self.assertFalse(other_res.found)
                self.assertFalse(other_res.mergeable)

    def test_single_task_title_only_rework_missing_verdict_and_non_task_subheadings(self):
        rework_text = (
            "# 审查结论 R14：atb T065 serve --redact\n\n"
            "分支：`gemini/t065`（审后提交 `a1b2c3d`）\n"
            "结论：需返工（缺少边界测试）\n"
        )
        rework = review_verdict.parse_verdict(rework_text, "T065")
        self.assertTrue(rework.found)
        self.assertFalse(rework.mergeable)
        self.assertEqual(rework.verdict_line, "结论：需返工（缺少边界测试）")
        self.assertEqual(rework.post_commit, "a1b2c3d")

        missing_line_text = (
            "# 审查结论 R14：atb T065 serve --redact\n\n"
            "仅写了验收项，漏写结论行。\n"
        )
        missing = review_verdict.parse_verdict(missing_line_text, "T065")
        self.assertTrue(missing.found)
        self.assertFalse(missing.mergeable)
        self.assertEqual(missing.verdict_line, "")
        self.assertIn("T065", missing.heading_line)

        subheadings_text = (
            "# Review Verdict R14: T065 redact sessions\n\n"
            "## Checks\n"
            "- Post-review commit: `deadbeef`\n\n"
            "## Summary\n"
            "Verdict: Mergeable\n"
        )
        en_res = review_verdict.parse_verdict(subheadings_text, "t065")
        self.assertTrue(en_res.found)
        self.assertTrue(en_res.mergeable)
        self.assertEqual(en_res.post_commit, "deadbeef")

    def test_multi_task_level1_heading_without_sections_is_rejected(self):
        cases = [
            (
                "single h1 listing two tasks",
                "# 审查结论 R13：atb T063、T064\n\n结论：可合并\n",
                ("T063", "T064"),
            ),
            (
                "leading task id in h1 with second task",
                "# T063 / T064：两项任务\n\n结论：可合并\n",
                ("T063", "T064"),
            ),
            (
                "two h1 headings naming different tasks without task sections",
                "# 审查结论：atb T063\n结论：可合并\n\n# 审查结论：atb T064\n结论：需返工\n",
                ("T063", "T064"),
            ),
        ]
        for label, text, tids in cases:
            for tid in tids:
                with self.subTest(case=label, task_id=tid):
                    with self.assertRaises(review_verdict.CheckError) as ctx:
                        review_verdict.parse_verdict(text, tid)
                    msg = str(ctx.exception)
                    self.assertIn("请按任务分段", msg)
                    self.assertIn("T063", msg)
                    self.assertIn("T064", msg)
            with self.subTest(case=label, task_id="T099"):
                self.assertFalse(review_verdict.parse_verdict(text, "T099").found)

    def test_single_task_fallback_respects_existing_task_sections_and_fences(self):
        # Presence of another task's section heading disables single-task fallback
        has_other_section = (
            "# 审查结论 R14：atb T065\n\n"
            "## T066：另一项任务\n"
            "- 结论：可合并\n"
        )
        self.assertFalse(review_verdict.parse_verdict(has_other_section, "T065").found)
        r66 = review_verdict.parse_verdict(has_other_section, "T066")
        self.assertTrue(r66.found and r66.mergeable)

        # Multi-task file that already uses ## sections keeps original behavior
        partial_sections = (
            "# 审查结论 R13：atb T063、T064\n\n"
            "## T063：任务一\n"
            "- 结论：可合并\n"
        )
        self.assertTrue(review_verdict.parse_verdict(partial_sections, "T063").mergeable)
        self.assertFalse(review_verdict.parse_verdict(partial_sections, "T064").found)

        # Fenced fake headings must not trigger multi-task rejection or section detection
        fenced_text = (
            "# 审查结论 R14：atb T065\n\n"
            "```markdown\n"
            "# 审查结论：T066\n"
            "## T067：假分段\n"
            "```\n\n"
            "结论：可合并\n"
        )
        r65 = review_verdict.parse_verdict(fenced_text, "T065")
        self.assertTrue(r65.found and r65.mergeable)

        # Body mention without any heading must not match
        no_heading = "T065 审查完了\n结论：可合并\n"
        self.assertFalse(review_verdict.parse_verdict(no_heading, "T065").found)

    def test_r10_numbered_multi_task_format_and_passing_mention_counterexamples(self):
        # R10-style multi-task numbered sections with bare verdict lines and an
        # embedded fenced review sheet listing multiple task ids
        r10_style = (
            "# 审查结论 R10（重审：atb T059、T060、T061、T062）\n\n"
            "## 1. T059 `watch --notify`\n"
            "分支：`gemini/t059`（审前提交 `52e8668` → 审后提交 `77dee94`）\n"
            "结论：已小修可合并\n\n"
            "## 2. T060 `board --html`\n"
            "分支：`opencode/t060`（审前提交 `396f816` → 审后提交 `4e25f0f`）\n"
            "结论：需返工\n"
            "```markdown\n"
            "# 【项目：demo】互审单：T059、T060、T065\n"
            "结论：可合并\n"
            "```\n"
        )
        r59 = review_verdict.parse_verdict(r10_style, "T059")
        self.assertTrue(r59.found and r59.mergeable)
        self.assertEqual(r59.post_commit, "77dee94")
        r60 = review_verdict.parse_verdict(r10_style, "T060")
        self.assertTrue(r60.found and not r60.mergeable)
        self.assertEqual(r60.post_commit, "4e25f0f")
        self.assertFalse(review_verdict.parse_verdict(r10_style, "T065").found)

        # Comma / ideographic-comma task list headings must count as task sections
        for heading in ("## T066、T067：其他任务", "## T066, T067: other tasks"):
            with self.subTest(heading=heading):
                text = f"# 审查结论 R15：atb T065\n\n{heading}\n结论：可合并\n"
                res = review_verdict.parse_verdict(text, "T065")
                self.assertFalse(res.found)
                self.assertFalse(res.mergeable)

        # Non-leading other-task subheading must not lend its verdict/hash to H1 task
        other_sub = (
            "# 审查结论 R15：atb T065\n\n"
            "## 审查 T066\n"
            "分支：`gemini/t066`（审后提交 `deadbeef`）\n"
            "结论：可合并\n"
        )
        r65_sub = review_verdict.parse_verdict(other_sub, "T065")
        self.assertFalse(r65_sub.mergeable)
        self.assertEqual(r65_sub.verdict_line, "")
        self.assertIsNone(r65_sub.post_commit)

        # Passing mention of T065 inside T066's section must be rejected for T065
        passing_mention = (
            "# 审查结论 R15\n\n"
            "## T066：某任务\n"
            "- 不削弱 T065 防护\n"
            "- 结论：可合并\n"
        )
        self.assertFalse(review_verdict.parse_verdict(passing_mention, "T065").found)
        self.assertTrue(review_verdict.parse_verdict(passing_mention, "T066").mergeable)

        # Single-task H1 with its own top-level verdict followed by a reference
        # subheading mentioning a prior task remains mergeable for the H1 task
        ref_sub = (
            "# 审查结论 R14：atb T065\n\n"
            "结论：可合并\n\n"
            "## 验收项（对照 T064 防护）\n"
            "- 全部通过\n"
        )
        r65_ok = review_verdict.parse_verdict(ref_sub, "T065")
        self.assertTrue(r65_ok.found and r65_ok.mergeable)
        self.assertFalse(review_verdict.parse_verdict(ref_sub, "T064").found)


class DoneReviewedCliTests(unittest.TestCase):
    """End-to-end tests for ``atb done --merge --reviewed`` in temp repos."""

    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str, check: bool = True):
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=check,
        )

    def _atb(self, repo: Path, *args: str):
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo),
            env=self._env(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _setup(self, base: Path, *, config: str = 'worktree_root = "../wts"\n') -> Path:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "user.email", "t@t")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text(BASE_CONTENT, encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "base")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(config, encoding="utf-8")
        return repo

    def _write_sheet(
        self,
        repo: Path,
        tid: str = "T001",
        *,
        test: str = "python3 -c 'pass'",
        deny=(),
    ) -> None:
        sheet = sheet_mod.Sheet(
            id=tid,
            title=f"Peer reviewed task {tid}",
            agent="gemini",
            status="todo",
            allow=["src/**"],
            deny=list(deny),
            test=test,
            body="\n## 背景\n\n## 要做的事\n\n## 验收\n\n- [ ] item\n",
        )
        (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8"
        )

    def _write_run(self, repo: Path, exit_code: int, tid: str = "T001") -> None:
        runs = repo / ".taskboard" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "exit_code": exit_code,
            "duration": 0.1,
            "command": "python3 -c 'pass'",
            "output": "",
        }
        with (runs / f"{tid}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _start_and_commit(
        self,
        base: Path,
        repo: Path,
        tid: str = "T001",
        *,
        content: str | None = None,
        run_exit_code: int | None = 0,
    ) -> Path:
        self.assertEqual(self._atb(repo, "start", tid).returncode, 0)
        wt = base / "wts" / tid
        if content is None:
            content = f"line1\nline2\n{tid}\n"
        (wt / "src" / "app.py").write_text(content, encoding="utf-8")
        self._git(wt, "add", "-A")
        self._git(wt, "commit", "-qm", "agent work")
        if run_exit_code is not None:
            self._write_run(repo, run_exit_code, tid=tid)
        return wt

    def _head(self, repo: Path) -> str:
        return self._git(repo, "rev-parse", "HEAD").stdout.strip()

    def _read_sheet(self, repo: Path, tid: str = "T001") -> sheet_mod.Sheet:
        return sheet_mod.parse(
            (repo / ".taskboard" / "tasks" / f"{tid}.md").read_text(encoding="utf-8")
        )

    # ------------------------------------------------------------------ #
    # Required acceptance scenarios
    # ------------------------------------------------------------------ #

    def test_verdict_mergeable_succeeds_from_doing_without_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001")
            self._start_and_commit(base, repo, "T001")
            self.assertEqual(self._read_sheet(repo, "T001").status, "doing")

            verdict_file = base / "verdict.md"
            verdict_file.write_text(
                "# 审查结论\n\n## T001：简单任务\n\n- **结论**：可合并\n",
                encoding="utf-8",
            )
            before = self._head(repo)

            result = self._atb(
                repo, "done", "T001", "--merge", "--reviewed", str(verdict_file)
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("merged", result.stdout)
            self.assertNotEqual(self._head(repo), before)
            sheet = self._read_sheet(repo, "T001")
            self.assertEqual(sheet.status, "done")
            self.assertEqual(sheet.reviewed, str(verdict_file))

    def test_verdict_minor_fixes_mergeable_records_post_review_commit_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T052")
            self._start_and_commit(base, repo, "T052")

            # Use the R7-format fixture directly (relative path to test relative recording)
            verdict_copy = base / "R7.md"
            verdict_copy.write_text(
                R7_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8"
            )
            rel_verdict = "../R7.md"
            before = self._head(repo)

            result = self._atb(
                repo, "done", "T052", "--merge", "--clean", "--reviewed", rel_verdict
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotEqual(self._head(repo), before)
            sheet = self._read_sheet(repo, "T052")
            self.assertEqual(sheet.status, "done")
            self.assertEqual(sheet.reviewed, f"{rel_verdict}#f10fb0f")
            self.assertFalse((base / "wts" / "T052").exists())

    def test_verdict_needs_rework_rejected_and_prints_verdict_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001")
            self._start_and_commit(base, repo, "T001")
            before = self._head(repo)

            verdict_line = "- **结论**：需返工（缺少边界用例）"
            verdict_file = base / "verdict.md"
            verdict_file.write_text(
                f"# 审查结论\n\n## T001：任务\n\n{verdict_line}\n",
                encoding="utf-8",
            )

            result = self._atb(
                repo, "done", "T001", "--merge", "--reviewed", str(verdict_file)
            )
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn(verdict_line, result.stderr)
            self.assertEqual(self._head(repo), before)
            sheet = self._read_sheet(repo, "T001")
            self.assertEqual(sheet.status, "doing")
            self.assertEqual(sheet.reviewed, "")

    def test_verdict_missing_task_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T099")
            self._start_and_commit(base, repo, "T099")
            before = self._head(repo)

            result = self._atb(
                repo, "done", "T099", "--merge", "--reviewed", str(R7_FIXTURE)
            )
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("T099", result.stderr)
            self.assertEqual(self._head(repo), before)
            sheet = self._read_sheet(repo, "T099")
            self.assertEqual(sheet.status, "doing")
            self.assertEqual(sheet.reviewed, "")

    def test_verdict_mergeable_but_conflict_rejected_and_main_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T056")
            self._start_and_commit(
                base, repo, "T056", content="line1\nT056\nline3\n"
            )
            # Advance main on the same line to create a real merge conflict
            (repo / "src" / "app.py").write_text(
                "line1\nMAIN\nline3\n", encoding="utf-8"
            )
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "main conflicting edit")
            before = self._head(repo)

            result = self._atb(
                repo, "done", "T056", "--merge", "--reviewed", str(R7_FIXTURE)
            )
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("[merge_conflict]", result.stderr)
            self.assertEqual(self._head(repo), before)
            self.assertEqual(
                (repo / "src" / "app.py").read_text(encoding="utf-8"),
                "line1\nMAIN\nline3\n",
            )
            sheet = self._read_sheet(repo, "T056")
            self.assertEqual(sheet.status, "doing")
            self.assertEqual(sheet.reviewed, "")

    def test_reviewed_and_force_together_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T052")
            self._start_and_commit(base, repo, "T052")
            before = self._head(repo)

            result = self._atb(
                repo,
                "done",
                "T052",
                "--merge",
                "--force",
                "--reviewed",
                str(R7_FIXTURE),
            )
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("--reviewed", result.stderr)
            self.assertIn("--force", result.stderr)
            self.assertEqual(self._head(repo), before)
            self.assertEqual(self._read_sheet(repo, "T052").status, "doing")

    # ------------------------------------------------------------------ #
    # Additional safety & blocker coverage
    # ------------------------------------------------------------------ #

    def test_verdict_mergeable_still_enforces_scope_uncommitted_and_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(
                base,
                config='worktree_root = "../wts"\nrequire_ready_for_done = false\n',
            )
            (repo / "src" / "core.py").write_text("v1\n", encoding="utf-8")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "add core")
            self._write_sheet(repo, "T056", deny=("src/core.py",))
            wt = self._start_and_commit(base, repo, "T056", run_exit_code=None)
            # Introduce scope violation + uncommitted change + no test run
            (wt / "src" / "core.py").write_text("v2\n", encoding="utf-8")
            self._git(wt, "add", "-A")
            self._git(wt, "commit", "-qm", "touch denied")
            (wt / "src" / "app.py").write_text("dirty\n", encoding="utf-8")
            before = self._head(repo)

            result = self._atb(
                repo, "done", "T056", "--merge", "--reviewed", str(R7_FIXTURE)
            )
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("[scope_violation]", result.stderr)
            self.assertIn("[uncommitted]", result.stderr)
            self.assertIn("[test_not_passed]", result.stderr)
            self.assertEqual(self._head(repo), before)
            self.assertEqual(self._read_sheet(repo, "T056").status, "doing")

    def test_verdict_allows_review_status_and_rejects_rework_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T058")
            self._start_and_commit(base, repo, "T058")
            self.assertEqual(self._atb(repo, "review", "T058").returncode, 0)
            self.assertEqual(self._read_sheet(repo, "T058").status, "review")

            ok = self._atb(
                repo, "done", "T058", "--merge", "--reviewed", str(R7_FIXTURE)
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            sheet = self._read_sheet(repo, "T058")
            self.assertEqual(sheet.status, "done")
            self.assertEqual(sheet.reviewed, f"{R7_FIXTURE}#3f33153")

            # Rework status must be rejected even with a mergeable verdict
            self._write_sheet(repo, "T056")
            self._start_and_commit(base, repo, "T056")
            self.assertEqual(
                self._atb(repo, "rework", "T056", "--note", "fix it").returncode, 0
            )
            bad = self._atb(
                repo, "done", "T056", "--merge", "--reviewed", str(R7_FIXTURE)
            )
            self.assertEqual(bad.returncode, 2, bad.stdout)
            self.assertEqual(self._read_sheet(repo, "T056").status, "rework")

    def test_verdict_file_not_found_returns_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001")
            self._start_and_commit(base, repo, "T001")

            result = self._atb(
                repo,
                "done",
                "T001",
                "--merge",
                "--reviewed",
                str(base / "does-not-exist.md"),
            )
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("not found", result.stderr)

    def test_verdict_file_invalid_utf8_returns_clean_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001")
            self._start_and_commit(base, repo, "T001")
            before = self._head(repo)

            bad_file = base / "bad-encoding.md"
            bad_file.write_bytes(b"## T001\n- \xbd\xe1\xc2\xdb\xa3\xba\xbf\xc9\xba\xcf\xb2\xa2\n")

            result = self._atb(
                repo, "done", "T001", "--merge", "--reviewed", str(bad_file)
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("UTF-8", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(self._head(repo), before)
            self.assertEqual(self._read_sheet(repo, "T001").status, "doing")

    def test_done_reviewed_accepts_r14_single_task_title_only_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T065")
            self._start_and_commit(base, repo, "T065")

            verdict_copy = base / "R14.md"
            verdict_copy.write_text(
                R14_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8"
            )
            before = self._head(repo)

            result = self._atb(
                repo, "done", "T065", "--merge", "--reviewed", str(verdict_copy)
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("merged", result.stdout)
            self.assertNotEqual(self._head(repo), before)
            sheet = self._read_sheet(repo, "T065")
            self.assertEqual(sheet.status, "done")
            self.assertEqual(sheet.reviewed, f"{verdict_copy}#cd5920d")

    def test_done_reviewed_rejects_multi_task_h1_without_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T065")
            self._start_and_commit(base, repo, "T065")
            before = self._head(repo)

            verdict_file = base / "multi_unsplit.md"
            verdict_file.write_text(
                "# 审查结论 R15：atb T065、T066\n\n结论：可合并\n",
                encoding="utf-8",
            )

            result = self._atb(
                repo, "done", "T065", "--merge", "--reviewed", str(verdict_file)
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("请按任务分段", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(self._head(repo), before)
            sheet = self._read_sheet(repo, "T065")
            self.assertEqual(sheet.status, "doing")
            self.assertEqual(sheet.reviewed, "")

    def test_done_reviewed_single_task_title_only_rework_and_missing_verdict_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T065")
            self._start_and_commit(base, repo, "T065")
            before = self._head(repo)

            rework_file = base / "r14_rework.md"
            rework_file.write_text(
                "# 审查结论 R14：atb T065 改动\n\n结论：需返工\n",
                encoding="utf-8",
            )
            rework_res = self._atb(
                repo, "done", "T065", "--merge", "--reviewed", str(rework_file)
            )
            self.assertEqual(rework_res.returncode, 1, rework_res.stdout)
            self.assertIn("结论：需返工", rework_res.stderr)
            self.assertEqual(self._head(repo), before)
            self.assertEqual(self._read_sheet(repo, "T065").status, "doing")

            no_verdict_file = base / "r14_no_verdict.md"
            no_verdict_file.write_text(
                "# 审查结论 R14：atb T065 改动\n\n验收项全部通过。\n",
                encoding="utf-8",
            )
            missing_res = self._atb(
                repo, "done", "T065", "--merge", "--reviewed", str(no_verdict_file)
            )
            self.assertEqual(missing_res.returncode, 1, missing_res.stdout)
            self.assertIn("no verdict line", missing_res.stderr)
            self.assertEqual(self._head(repo), before)
            self.assertEqual(self._read_sheet(repo, "T065").status, "doing")

    def test_done_reviewed_rejects_verdict_belonging_to_other_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T065")
            self._start_and_commit(base, repo, "T065")
            before = self._head(repo)

            for name, content in (
                (
                    "other_body_mention.md",
                    "# 审查结论 R15：atb T066\n\n- 不放松 T065 防护\n结论：可合并\n",
                ),
                (
                    "other_comma_section.md",
                    "# 审查结论 R15：atb T065\n\n## T066、T067：其他任务\n结论：可合并\n",
                ),
                (
                    "other_titled_subsection.md",
                    "# 审查结论 R15：atb T065\n\n## 审查 T066\n结论：可合并\n",
                ),
            ):
                with self.subTest(case=name):
                    verdict_file = base / name
                    verdict_file.write_text(content, encoding="utf-8")
                    res = self._atb(
                        repo, "done", "T065", "--merge", "--reviewed", str(verdict_file)
                    )
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertEqual(self._head(repo), before)
                    self.assertEqual(self._read_sheet(repo, "T065").status, "doing")
                    self.assertEqual(self._read_sheet(repo, "T065").reviewed, "")

    def test_done_help_mentions_reviewed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            result = self._atb(repo, "done", "--help")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--reviewed", result.stdout)

    def test_review_verdict_module_is_lazy_loaded_in_cli(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import agent_taskboard.cli as c; "
                "c.build_parser(); "
                "assert 'agent_taskboard.review_verdict' not in sys.modules",
            ],
            env={**os.environ, "PYTHONPATH": str(SRC)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
