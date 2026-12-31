"""Tests for ``atb review --peer`` (self-contained multi-task cross-review sheet)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import peer_review, sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _hash_task_sheets(repo: Path) -> dict[str, str]:
    tasks_dir = repo / ".taskboard" / "tasks"
    hashes: dict[str, str] = {}
    for path in sorted(tasks_dir.glob("*.md")):
        hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


class PeerReviewExtractTests(unittest.TestCase):
    def test_extract_ignores_empty_checkboxes_and_fenced_headings(self):
        body = (
            "\n## 背景\n\n"
            "```markdown\n"
            "## 验收\n"
            "- [ ] fake item inside code fence\n"
            "```\n\n"
            "## 验收\n\n"
            "- [ ] \n"
            "- [x]   \n"
        )
        focus = peer_review.extract_review_focus(body)
        self.assertEqual(focus, {"acceptance": [], "rules": []})

    def test_extract_folds_nested_bullets_and_skips_code_blocks(self):
        body = (
            "\n## 规则\n\n"
            "- 只改 `src/` 和 `tests/`。\n"
            "- 不改 CHANGELOG。\n\n"
            "## 验收\n\n"
            "- [ ] 测试覆盖：\n"
            "  - 多任务打包；\n"
            "  - 冲突标出；\n"
            "- [ ] 两个时区跑测试：\n"
            "  ```bash\n"
            "  TZ=UTC python3 -m unittest\n"
            "  ```\n"
        )
        focus = peer_review.extract_review_focus(body)
        self.assertEqual(len(focus["rules"]), 2)
        self.assertEqual(focus["rules"][0], "只改 `src/` 和 `tests/`。")
        self.assertEqual(len(focus["acceptance"]), 2)
        self.assertEqual(focus["acceptance"][0], "测试覆盖：多任务打包；冲突标出")
        self.assertEqual(focus["acceptance"][1], "两个时区跑测试")

    def test_extract_english_sections(self):
        body = (
            "\n## Rules\n\n"
            "- Read-only git operations.\n\n"
            "## Acceptance\n\n"
            "- [ ] All tests pass\n"
            "- [ ] Zero regressions\n"
        )
        focus = peer_review.extract_review_focus(body)
        self.assertEqual(focus["rules"], ["Read-only git operations."])
        self.assertEqual(focus["acceptance"], ["All tests pass", "Zero regressions"])

    def test_extract_ignores_template_report_footer(self):
        self.assertEqual(
            peer_review.extract_review_focus(sheet_mod.TEMPLATE_BODY),
            {"acceptance": [], "rules": []},
        )
        filled = sheet_mod.TEMPLATE_BODY.replace("- [ ] \n", "- [ ] real item\n", 1)
        self.assertEqual(
            peer_review.extract_review_focus(filled),
            {"acceptance": ["real item"], "rules": []},
        )

    def test_peer_review_module_stays_lazy_on_build_parser(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [
                sys.executable, "-c",
                "from agent_taskboard import cli; "
                "cli.build_parser(); "
                "assert isinstance(cli.peer_review, cli._LazyModule), type(cli.peer_review)",
            ],
            env=env,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class PeerReviewCliTests(unittest.TestCase):
    def _env(self, home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["ATB_LANG"] = "zh"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        if extra:
            env.update(extra)
        return env

    def _git(
        self, cwd: Path, *args: str, env_extra: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(cwd, env_extra),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _atb(self, repo: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo),
            env=self._env(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _setup(self, base: Path, *, with_walkthrough: bool = True) -> Path:
        repo = base / "proj"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "tester")
        self._git(repo, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("line1 = 'base'\nline2 = 'ok'\n", encoding="utf-8")
        if with_walkthrough:
            (repo / "examples").mkdir()
            (repo / "examples" / "walkthrough.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "init")
        self.assertEqual(self._atb(repo, "init").returncode, 0)
        self._git(repo, "add", ".taskboard")
        self._git(repo, "commit", "-qm", "init atb")
        return repo

    def _create_and_start(
        self,
        repo: Path,
        title: str,
        *,
        agent: str = "gemini",
        body: str | None = None,
        allow: tuple[str, ...] = ("src/**",),
    ) -> tuple[str, Path, str]:
        cmd = ["new", title, "--agent", agent, "--json"]
        for pattern in allow:
            cmd.extend(["--allow", pattern])
        res = self._atb(repo, *cmd)
        self.assertEqual(res.returncode, 0, res.stderr)
        tid = json.loads(res.stdout)["id"]
        sheet_path = repo / ".taskboard" / "tasks" / f"{tid}.md"
        if body is not None:
            parsed = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
            parsed.body = body
            sheet_path.write_text(sheet_mod.dump(parsed), encoding="utf-8")
        self._git(repo, "add", str(sheet_path))
        self._git(repo, "commit", "-qm", f"add {tid}")

        start_res = self._atb(repo, "start", tid, "--json")
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        start_data = json.loads(start_res.stdout)
        return tid, Path(start_data["worktree"]), start_data["branch"]

    def test_bundle_multiple_tasks_with_spec_result_out_and_readonly_sheets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)

            t1, wt1, br1 = self._create_and_start(
                repo,
                "Feature alpha",
                agent="gemini",
                body=(
                    "\n## 规则\n\n"
                    "- 只改 `src/alpha.py`。\n\n"
                    "## 验收\n\n"
                    "- [ ] alpha 输出正确\n"
                    "- [ ] 不改旧接口\n"
                ),
            )
            (wt1 / "src" / "alpha.py").write_text("a = 1\n", encoding="utf-8")
            self._git(wt1, "add", "src/alpha.py")
            self._git(
                wt1,
                "commit",
                "-qm",
                "add alpha 1",
                env_extra={"GIT_AUTHOR_DATE": "2026-12-10T08:00:00Z", "GIT_COMMITTER_DATE": "2026-12-10T08:00:00Z"},
            )
            (wt1 / "src" / "alpha.py").write_text("a = 2\n", encoding="utf-8")
            self._git(wt1, "add", "src/alpha.py")
            self._git(
                wt1,
                "commit",
                "-qm",
                "add alpha 2",
                env_extra={"GIT_AUTHOR_DATE": "2026-12-10T09:30:00Z", "GIT_COMMITTER_DATE": "2026-12-10T09:30:00Z"},
            )

            t2, wt2, br2 = self._create_and_start(
                repo,
                "Feature beta",
                agent="opencode",
                body="\n## 验收\n\n- [ ] beta 单元测试通过\n",
            )
            (wt2 / "src" / "beta.py").write_text("b = 1\n", encoding="utf-8")
            self._git(wt2, "add", "src/beta.py")
            self._git(
                wt2,
                "commit",
                "-qm",
                "add beta",
                env_extra={"GIT_AUTHOR_DATE": "2026-12-10T10:15:00Z", "GIT_COMMITTER_DATE": "2026-12-10T10:15:00Z"},
            )

            before_hashes = _hash_task_sheets(repo)
            spec_path = str(base / "REVIEW_rules.md")
            result_path = str(base / "conclusions" / "R7.md")
            out_path = base / "REVIEW_R7.md"

            res = self._atb(
                repo,
                "review",
                "--peer",
                t1,
                t2,
                "--spec",
                spec_path,
                "--result",
                result_path,
                "--out",
                str(out_path),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("review written to", res.stdout)
            text = out_path.read_text(encoding="utf-8")

            # Self-contained header
            self.assertIn(str(repo.resolve()), text)
            self.assertIn("`main`", text)
            self.assertIn("不要 push、不要合并、不加 co-author 行", text)
            for tz in ("UTC", "Asia/Shanghai"):
                self.assertIn(f"$env:TZ='{tz}'" if os.name == "nt" else f"TZ={tz}", text)
            self.assertEqual("bash examples/walkthrough.sh" in text, os.name != "nt")
            self.assertIn(f"先读 `{spec_path}`，严格照做", text)
            self.assertIn(f"结论写到 `{result_path}`", text)

            # Both tasks bundled with metadata and extracted focus
            self.assertIn(f"**{t1}**", text)
            self.assertIn("Feature alpha", text)
            self.assertIn("`gemini`", text)
            self.assertIn(br1, text)
            self.assertIn(str(wt1), text)
            self.assertIn(str(repo.resolve() / ".taskboard" / "tasks" / f"{t1}.md"), text)
            self.assertIn("领先 2 个提交", text)
            self.assertIn("无冲突", text)
            self.assertIn("alpha 输出正确；不改旧接口", text)
            self.assertIn("只改 `src/alpha.py`", text)

            self.assertIn(f"**{t2}**", text)
            self.assertIn("Feature beta", text)
            self.assertIn("`opencode`", text)
            self.assertIn(br2, text)
            self.assertIn(str(wt2), text)
            self.assertIn("领先 1 个提交", text)
            self.assertIn("beta 单元测试通过", text)

            # Commit timestamp formatted YYYY-MM-DD HH:MM
            self.assertRegex(text, r"最后提交：\d{4}-\d{2}-\d{2} \d{2}:\d{2}")

            # All task sheet files are completely unchanged
            self.assertEqual(_hash_task_sheets(repo), before_hashes)

    def test_conflicting_branch_is_flagged_and_git_stays_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)

            t1, wt1, _br1 = self._create_and_start(
                repo,
                "Conflicting change",
                body="\n## 验收\n\n- [ ] 冲突可检出\n",
            )
            (wt1 / "src" / "app.py").write_text("line1 = 'branch'\nline2 = 'ok'\n", encoding="utf-8")
            self._git(wt1, "add", "src/app.py")
            self._git(wt1, "commit", "-qm", "branch edits app")

            # Advance main with a conflicting edit on the same line
            (repo / "src" / "app.py").write_text("line1 = 'main'\nline2 = 'ok'\n", encoding="utf-8")
            self._git(repo, "add", "src/app.py")
            self._git(repo, "commit", "-qm", "main edits app")

            before_hashes = _hash_task_sheets(repo)
            zh_res = self._atb(repo, "review", "--peer", t1, "--lang", "zh")
            self.assertEqual(zh_res.returncode, 0, zh_res.stderr)
            self.assertIn("有冲突（src/app.py）", zh_res.stdout)
            self.assertIn("落后主线 1 个", zh_res.stdout)

            en_res = self._atb(repo, "review", "--peer", t1, "--lang", "en")
            self.assertEqual(en_res.returncode, 0, en_res.stderr)
            self.assertIn("CONFLICT (src/app.py)", en_res.stdout)
            self.assertIn("1 behind", en_res.stdout)

            # Worktree and main repo remain completely clean; sheets unchanged
            self.assertEqual(self._git(wt1, "status", "--porcelain").stdout, "")
            self.assertEqual(_hash_task_sheets(repo), before_hashes)

    def test_missing_acceptance_falls_back_to_see_original_sheet_without_fabrication(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)

            # T001: body with only background (no acceptance, no rules)
            t1, wt1, _ = self._create_and_start(
                repo,
                "No sections task",
                body="\n## 背景\n\n这里只有背景描述，没有验收也没有规则。\n",
            )
            (wt1 / "src" / "f1.py").write_text("x = 1\n", encoding="utf-8")
            self._git(wt1, "add", "src/f1.py")
            self._git(wt1, "commit", "-qm", "f1")

            # T002: default template body with empty "- [ ] " checkboxes
            t2, wt2, _ = self._create_and_start(repo, "Empty template task", body=None)
            (wt2 / "src" / "f2.py").write_text("y = 2\n", encoding="utf-8")
            self._git(wt2, "add", "src/f2.py")
            self._git(wt2, "commit", "-qm", "f2")

            # T003: has rules, but no acceptance
            t3, wt3, _ = self._create_and_start(
                repo,
                "Rules only task",
                body="\n## 规则\n\n- 不改公开 API。\n",
            )
            (wt3 / "src" / "f3.py").write_text("z = 3\n", encoding="utf-8")
            self._git(wt3, "add", "src/f3.py")
            self._git(wt3, "commit", "-qm", "f3")

            before_hashes = _hash_task_sheets(repo)
            zh_res = self._atb(repo, "review", "--peer", t1, t2, t3, "--lang", "zh")
            self.assertEqual(zh_res.returncode, 0, zh_res.stderr)
            out = zh_res.stdout

            self.assertNotIn("这里只有背景描述", out)
            self.assertEqual(out.count("见原任务单"), 3, out)
            self.assertIn("验收：见原任务单", out)
            self.assertIn("规则：不改公开 API", out)

            en_res = self._atb(repo, "review", "--peer", t1, t2, "--lang", "en")
            self.assertEqual(en_res.returncode, 0, en_res.stderr)
            self.assertIsNone(re.search(r"[\u4e00-\u9fff]", en_res.stdout), en_res.stdout)
            self.assertEqual(en_res.stdout.count("See original task sheet"), 2, en_res.stdout)

            self.assertEqual(_hash_task_sheets(repo), before_hashes)

    def test_all_review_selects_only_committed_clean_reviewable_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)

            # T001: doing + committed + clean -> included
            t1, wt1, _ = self._create_and_start(
                repo, "Ready doing task", body="\n## 验收\n\n- [ ] check 1\n"
            )
            (wt1 / "src" / "t1.py").write_text("1\n", encoding="utf-8")
            self._git(wt1, "add", "src/t1.py")
            self._git(wt1, "commit", "-qm", "t1 commit")

            # T002: review + committed + clean -> included
            t2, wt2, _ = self._create_and_start(
                repo, "Ready review task", body="\n## 验收\n\n- [ ] check 2\n"
            )
            (wt2 / "src" / "t2.py").write_text("2\n", encoding="utf-8")
            self._git(wt2, "add", "src/t2.py")
            self._git(wt2, "commit", "-qm", "t2 commit")
            t2_path = repo / ".taskboard" / "tasks" / f"{t2}.md"
            t2_sheet = sheet_mod.parse(t2_path.read_text(encoding="utf-8"))
            t2_sheet.status = "review"
            t2_path.write_text(sheet_mod.dump(t2_sheet), encoding="utf-8")

            # T003: doing + no commits -> excluded
            t3, _wt3, _ = self._create_and_start(repo, "No commit task")

            # T004: doing + committed + dirty worktree -> excluded
            t4, wt4, _ = self._create_and_start(repo, "Dirty worktree task")
            (wt4 / "src" / "t4.py").write_text("4\n", encoding="utf-8")
            self._git(wt4, "add", "src/t4.py")
            self._git(wt4, "commit", "-qm", "t4 commit")
            (wt4 / "src" / "wip.py").write_text("wip\n", encoding="utf-8")

            # T005: rework + committed + clean -> excluded
            t5, wt5, _ = self._create_and_start(repo, "Rework task")
            (wt5 / "src" / "t5.py").write_text("5\n", encoding="utf-8")
            self._git(wt5, "add", "src/t5.py")
            self._git(wt5, "commit", "-qm", "t5 commit")
            self.assertEqual(
                self._atb(repo, "rework", t5, "--note", "fix edge case").returncode, 0
            )

            # T006: todo -> excluded
            res_t6 = self._atb(repo, "new", "Todo task", "--agent", "gemini", "--json")
            self.assertEqual(res_t6.returncode, 0, res_t6.stderr)
            t6 = json.loads(res_t6.stdout)["id"]

            before_hashes = _hash_task_sheets(repo)
            res = self._atb(repo, "review", "--peer", "--all-review")
            self.assertEqual(res.returncode, 0, res.stderr)
            out = res.stdout

            self.assertIn(f"**{t1}**", out)
            self.assertIn(f"**{t2}**", out)
            for excluded in (t3, t4, t5, t6):
                self.assertNotIn(f"**{excluded}**", out)

            # Strictly read-only: every task sheet hash matches before
            self.assertEqual(_hash_task_sheets(repo), before_hashes)

    def test_all_review_empty_when_nothing_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base, with_walkthrough=False)
            self._create_and_start(repo, "Not committed yet")

            zh_res = self._atb(repo, "review", "--peer", "--all-review", "--lang", "zh")
            self.assertEqual(zh_res.returncode, 0, zh_res.stderr)
            self.assertIn("无待审任务", zh_res.stdout)

            en_res = self._atb(repo, "review", "--peer", "--all-review", "--lang", "en")
            self.assertEqual(en_res.returncode, 0, en_res.stderr)
            self.assertIn("(none)", en_res.stdout)
            self.assertIsNone(re.search(r"[\u4e00-\u9fff]", en_res.stdout), en_res.stdout)

    def test_single_task_review_behavior_unchanged_and_arg_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)

            t1, wt1, _ = self._create_and_start(
                repo, "Single review task", body="\n## 验收\n\n- [ ] single check\n"
            )
            (wt1 / "src" / "app.py").write_text("line1 = 'updated'\nline2 = 'ok'\n", encoding="utf-8")
            self._git(wt1, "add", "src/app.py")
            self._git(wt1, "commit", "-qm", "update app")

            # Legacy single-task review still flips doing -> review and renders single sheet
            res = self._atb(repo, "review", t1)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(f"# 审查：{t1}", res.stdout)
            self.assertIn("## 验收清单", res.stdout)
            sheet_after = sheet_mod.parse(
                (repo / ".taskboard" / "tasks" / f"{t1}.md").read_text(encoding="utf-8")
            )
            self.assertEqual(sheet_after.status, "review")

            # Legacy --json still works
            res_json = self._atb(repo, "review", t1, "--json")
            self.assertEqual(res_json.returncode, 0, res_json.stderr)
            payload = json.loads(res_json.stdout)
            self.assertEqual(payload["id"], t1)
            self.assertIn("ready", payload)
            self.assertIn("blockers", payload)

            # Validation errors exit 2 with friendly message
            for bad_args in (
                ("review",),
                ("review", t1, "T002"),
                ("review", t1, "--spec", "rules.md"),
                ("review", t1, "--all-review"),
                ("review", "--peer"),
                ("review", "--peer", t1, "--all-review"),
                ("review", "--peer", t1, "--json"),
            ):
                bad = self._atb(repo, *bad_args)
                self.assertEqual(bad.returncode, 2, f"args={bad_args}: {bad.stdout} {bad.stderr}")
                if "--json" in bad_args:
                    self.assertIn("error", json.loads(bad.stderr))
                else:
                    self.assertIn("atb: error:", bad.stderr)
                self.assertNotIn("Traceback", bad.stderr)

    def test_english_peer_review_has_no_chinese(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)

            t1, wt1, _ = self._create_and_start(
                repo,
                "English feature",
                agent="claude",
                body="\n## Rules\n\n- Keep git read-only.\n\n## Acceptance\n\n- [ ] Unit tests pass\n",
            )
            (wt1 / "src" / "en.py").write_text("ok = True\n", encoding="utf-8")
            self._git(wt1, "add", "src/en.py")
            self._git(wt1, "commit", "-qm", "english feature")

            res = self._atb(
                repo,
                "review",
                "--peer",
                t1,
                "--spec",
                "/tmp/review_spec.md",
                "--result",
                "/tmp/review_out.md",
                "--lang",
                "en",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIsNone(re.search(r"[\u4e00-\u9fff]", res.stdout), res.stdout)
            self.assertIn("Read `/tmp/review_spec.md` first and follow it strictly.", res.stdout)
            self.assertIn("Write conclusions to `/tmp/review_out.md`.", res.stdout)
            self.assertIn("Acceptance: Unit tests pass", res.stdout)
            self.assertIn("Rules: Keep git read-only", res.stdout)


if __name__ == "__main__":
    unittest.main()
