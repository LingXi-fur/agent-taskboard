"""Tests for ``atb done --reviewed`` and peer-review verdict file parsing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import review_verdict
from agent_taskboard import sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
R7_FIXTURE = FIXTURES / "review_verdict_r7.md"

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
            "timestamp": "2026-12-13T00:00:00+00:00",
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
