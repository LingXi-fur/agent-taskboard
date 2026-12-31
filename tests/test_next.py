"""Tests for ``atb next`` (triage view: awaiting review, in progress, dispatchable)."""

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

from agent_taskboard import cli, config, gitops, next_cmd
from agent_taskboard import sheet as sheet_mod

FIXED_NOW = 1_800_000_000.0


class NextCommandTests(unittest.TestCase):
    def _env(self, base: Path, *, commit_ts: int | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        if commit_ts is not None:
            stamp = f"{commit_ts} +0000"
            env["GIT_AUTHOR_DATE"] = stamp
            env["GIT_COMMITTER_DATE"] = stamp
        return env

    def _git(
        self, cwd: Path, *args: str, base: Path | None = None, commit_ts: int | None = None
    ) -> str:
        root = base or cwd
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(root, commit_ts=commit_ts),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return proc.stdout

    def _init_repo(self, base: Path) -> tuple[Path, str]:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main", base=base)
        self._git(repo, "config", "user.name", "tester", base=base)
        self._git(repo, "config", "user.email", "tester@example.invalid", base=base)
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("base\n", encoding="utf-8")
        (repo / "secret.txt").write_text("no-touch\n", encoding="utf-8")
        self._git(repo, "add", "-A", base=base)
        self._git(
            repo, "commit", "-qm", "initial",
            base=base, commit_ts=int(FIXED_NOW) - 100_000,
        )
        base_sha = self._git(repo, "rev-parse", "HEAD", base=base).strip()
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\nworktree_root = "../wts"\n',
            encoding="utf-8",
        )
        return repo, base_sha

    def _write_sheet(self, repo: Path, sheet: sheet_mod.Sheet) -> Path:
        path = repo / ".taskboard" / "tasks" / f"{sheet.id}.md"
        path.write_text(sheet_mod.dump(sheet), encoding="utf-8")
        return path

    def _add_worktree_task(
        self,
        base: Path,
        repo: Path,
        base_sha: str,
        *,
        task_id: str,
        title: str,
        agent: str = "opencode",
        status: str = "doing",
        allow: list[str] | None = None,
        deny: list[str] | None = None,
        commits: list[tuple[str, str, int]] | None = None,
        dirty_files: dict[str, str] | None = None,
        wt_mtime: float | None = None,
    ) -> Path:
        branch = f"{agent}/{task_id.lower()}"
        wt = base / "wts" / task_id
        self._git(repo, "worktree", "add", "-q", "-b", branch, str(wt), "main", base=base)
        for rel, content, ts in commits or []:
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self._git(wt, "add", rel, base=base)
            self._git(wt, "commit", "-qm", f"change {rel}", base=base, commit_ts=ts)
        for rel, content in (dirty_files or {}).items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            if wt_mtime is not None:
                os.utime(target, (wt_mtime, wt_mtime))
        if wt_mtime is not None:
            os.utime(wt / ".git", (wt_mtime, wt_mtime))
        sheet = sheet_mod.Sheet(
            id=task_id,
            title=title,
            agent=agent,
            status=status,
            base=base_sha,
            branch=branch,
            allow=list(allow) if allow is not None else ["src/**"],
            deny=list(deny) if deny is not None else ["secret.txt"],
            body="\n## 验收\n\n- [ ] ok\n",
        )
        self._write_sheet(repo, sheet)
        return wt

    def _run_cli(self, repo: Path, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        prev = os.getcwd()
        os.chdir(repo)
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main([*argv, "--lang", "zh"])
        finally:
            os.chdir(prev)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_three_sections_classification_and_violations(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, base_sha = self._init_repo(base)

            # Done & dropped tasks: must not appear in any section.
            self._write_sheet(repo, sheet_mod.Sheet(
                id="T001", title="Finished base", agent="opencode", status="done",
            ))
            self._write_sheet(repo, sheet_mod.Sheet(
                id="T002", title="Dropped idea", agent="gemini", status="dropped",
            ))

            # Doing + 1 clean commit -> awaiting review (0 violations).
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T003", title="Clean doing task with a long title for truncation",
                agent="opencode", status="doing",
                commits=[("src/a.py", "a\n", int(FIXED_NOW) - 3600)],
            )
            # Review + 2 clean commits, one touching denied file -> awaiting review (1 violation).
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T004", title="Review with violation",
                agent="gemini", status="review",
                commits=[
                    ("src/b.py", "b\n", int(FIXED_NOW) - 7200),
                    ("secret.txt", "oops\n", int(FIXED_NOW) - 7000),
                ],
            )
            # Doing + 0 commits -> in progress.
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T005", title="Just started",
                agent="opencode", status="doing",
                wt_mtime=FIXED_NOW - 1800,
            )
            # Todo with satisfied dependency -> dispatchable.
            self._write_sheet(repo, sheet_mod.Sheet(
                id="T006", title="Ready todo", agent="claude", status="todo",
                depends=["T001"],
            ))

            cfg = config.load_config(repo)
            sheets = cli._load_tasks(repo)
            payload = next_cmd.collect_next(repo, cfg, sheets, now=FIXED_NOW)

            self.assertEqual([i["id"] for i in payload["awaiting_review"]], ["T004", "T003"])
            self.assertEqual(payload["awaiting_review"][0]["commits"], 2)
            self.assertEqual(payload["awaiting_review"][0]["violations"], 1)
            self.assertEqual(payload["awaiting_review"][1]["commits"], 1)
            self.assertEqual(payload["awaiting_review"][1]["violations"], 0)

            self.assertEqual([i["id"] for i in payload["in_progress"]], ["T005"])
            self.assertEqual(payload["in_progress"][0]["commits"], 0)
            self.assertEqual(payload["in_progress"][0]["dirty"], 0)
            self.assertEqual(payload["in_progress"][0]["idle"], "30m")

            self.assertEqual([i["id"] for i in payload["dispatchable"]], ["T006"])
            self.assertEqual(payload["agent_doing"], {"opencode": 2, "claude": 0, "gemini": 0})

            text = next_cmd.render_next(payload)
            self.assertIn("待审：", text)
            self.assertIn("在做：", text)
            self.assertIn("可派：", text)
            self.assertIn("2 提交", text)
            self.assertIn("1 违规", text)
            self.assertIn("空闲 30m", text)
            self.assertIn("opencode: 2 在做", text)
            self.assertIn("claude: 0 在做", text)
            self.assertIn("…", text)  # long title truncated
            self.assertNotIn("T001", text)
            self.assertNotIn("T002", text)

    def test_unfinished_depends_not_dispatchable(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._init_repo(base)

            self._write_sheet(repo, sheet_mod.Sheet(id="T001", title="Done", agent="opencode", status="done"))
            self._write_sheet(repo, sheet_mod.Sheet(id="T002", title="Doing", agent="opencode", status="doing"))
            self._write_sheet(repo, sheet_mod.Sheet(id="T003", title="Todo", agent="opencode", status="todo"))
            self._write_sheet(repo, sheet_mod.Sheet(id="T004", title="Dropped", agent="opencode", status="dropped"))
            self._write_sheet(repo, sheet_mod.Sheet(id="T005", title="Review", agent="opencode", status="review"))

            # Dispatchable: depends empty or all done.
            self._write_sheet(repo, sheet_mod.Sheet(id="T010", title="Deps done", agent="opencode", status="todo", depends=["T001"]))
            # Blocked by doing / todo / dropped / review / nonexistent.
            self._write_sheet(repo, sheet_mod.Sheet(id="T011", title="Deps doing", agent="opencode", status="todo", depends=["T001", "T002"]))
            self._write_sheet(repo, sheet_mod.Sheet(id="T012", title="Deps todo", agent="opencode", status="todo", depends=["T003"]))
            self._write_sheet(repo, sheet_mod.Sheet(id="T013", title="Deps dropped", agent="opencode", status="todo", depends=["T004"]))
            self._write_sheet(repo, sheet_mod.Sheet(id="T014", title="Deps review", agent="opencode", status="todo", depends=["T005"]))
            self._write_sheet(repo, sheet_mod.Sheet(id="T015", title="Deps missing", agent="opencode", status="todo", depends=["T999"]))

            cfg = config.load_config(repo)
            sheets = cli._load_tasks(repo)
            payload = next_cmd.collect_next(repo, cfg, sheets, now=FIXED_NOW)

            self.assertEqual([i["id"] for i in payload["dispatchable"]], ["T003", "T010"])

    def test_dirty_worktree_classified_as_in_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, base_sha = self._init_repo(base)

            # doing with commit + dirty untracked file -> in progress, NOT awaiting review.
            wt_doing = self._add_worktree_task(
                base, repo, base_sha,
                task_id="T001", title="Doing with dirty", agent="opencode", status="doing",
                commits=[("src/a.py", "a\n", int(FIXED_NOW) - 600)],
                dirty_files={"src/wip.py": "wip\n"},
                wt_mtime=FIXED_NOW - 120,
            )
            # review with commit + dirty file -> in progress, NOT awaiting review.
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T002", title="Review with dirty", agent="gemini", status="review",
                commits=[("src/b.py", "b\n", int(FIXED_NOW) - 600)],
                dirty_files={"src/edit.py": "edit\n"},
                wt_mtime=FIXED_NOW - 60,
            )
            # rework with dirty file -> in progress.
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T003", title="Rework with dirty", agent="claude", status="rework",
                commits=[("src/c.py", "c\n", int(FIXED_NOW) - 600)],
                dirty_files={"src/fix.py": "fix\n"},
                wt_mtime=FIXED_NOW - 300,
            )

            cfg = config.load_config(repo)
            sheets = cli._load_tasks(repo)
            payload = next_cmd.collect_next(repo, cfg, sheets, now=FIXED_NOW)

            self.assertEqual(payload["awaiting_review"], [])
            self.assertEqual([i["id"] for i in payload["in_progress"]], ["T003", "T001", "T002"])
            self.assertTrue(all(i["dirty"] == 1 for i in payload["in_progress"]))

            # Clean T001's worktree -> T001 moves into awaiting_review.
            (wt_doing / "src" / "wip.py").unlink()
            payload2 = next_cmd.collect_next(repo, cfg, sheets, now=FIXED_NOW)
            self.assertEqual([i["id"] for i in payload2["awaiting_review"]], ["T001"])
            self.assertEqual([i["id"] for i in payload2["in_progress"]], ["T003", "T002"])

    def test_sorting_across_all_three_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, base_sha = self._init_repo(base)

            # Awaiting review: oldest last commit must come first.
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T001", title="Middle wait", agent="opencode", status="doing",
                commits=[("src/1.py", "1\n", int(FIXED_NOW) - 7200)],
            )
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T002", title="Newest commit", agent="opencode", status="doing",
                commits=[("src/2.py", "2\n", int(FIXED_NOW) - 300)],
            )
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T003", title="Oldest commit", agent="gemini", status="review",
                commits=[("src/3.py", "3\n", int(FIXED_NOW) - 90_000)],
            )

            # In progress: longest idle first.
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T004", title="Short idle", agent="opencode", status="doing",
                wt_mtime=FIXED_NOW - 30,
            )
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T005", title="Long idle", agent="gemini", status="doing",
                wt_mtime=FIXED_NOW - 10_800,
            )

            # Dispatchable: sorted by task ID (natural order).
            for tid in ("T012", "T009", "T010"):
                self._write_sheet(repo, sheet_mod.Sheet(
                    id=tid, title=f"Todo {tid}", agent="opencode", status="todo",
                ))

            cfg = config.load_config(repo)
            sheets = cli._load_tasks(repo)
            payload = next_cmd.collect_next(repo, cfg, sheets, now=FIXED_NOW)

            self.assertEqual([i["id"] for i in payload["awaiting_review"]], ["T003", "T001", "T002"])
            self.assertEqual([i["wait"] for i in payload["awaiting_review"]], ["1d", "2h", "5m"])
            self.assertEqual([i["id"] for i in payload["in_progress"]], ["T005", "T004"])
            self.assertEqual([i["id"] for i in payload["dispatchable"]], ["T009", "T010", "T012"])

    def test_agent_filter_keeps_cross_agent_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, base_sha = self._init_repo(base)

            self._write_sheet(repo, sheet_mod.Sheet(
                id="T001", title="Gemini done dep", agent="gemini", status="done",
            ))
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T002", title="OpenCode review", agent="opencode", status="doing",
                commits=[("src/a.py", "a\n", int(FIXED_NOW) - 1000)],
            )
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T003", title="Gemini review", agent="gemini", status="doing",
                commits=[("src/b.py", "b\n", int(FIXED_NOW) - 2000)],
            )
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T004", title="OpenCode doing", agent="opencode", status="doing",
                wt_mtime=FIXED_NOW - 100,
            )
            self._write_sheet(repo, sheet_mod.Sheet(
                id="T005", title="OpenCode todo", agent="opencode", status="todo",
                depends=["T001"],
            ))
            self._write_sheet(repo, sheet_mod.Sheet(
                id="T006", title="Gemini todo", agent="gemini", status="todo",
            ))

            code, out, err = self._run_cli(repo, ["next", "--agent", "opencode", "--json"])
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual(data["agent"], "opencode")
            self.assertEqual([i["id"] for i in data["awaiting_review"]], ["T002"])
            self.assertEqual([i["id"] for i in data["in_progress"]], ["T004"])
            self.assertEqual([i["id"] for i in data["dispatchable"]], ["T005"])
            self.assertEqual(data["agent_doing"], {"opencode": 2})

            code_empty, out_empty, err_empty = self._run_cli(repo, ["next", "--agent", "nobody"])
            self.assertEqual(code_empty, 0, err_empty)
            self.assertEqual(out_empty.count("  无"), 3)

    def test_json_structure_via_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, base_sha = self._init_repo(base)

            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T001", title="Ready for review", agent="opencode", status="doing",
                commits=[("src/a.py", "a\n", int(FIXED_NOW) - 500)],
            )
            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T002", title="Working", agent="gemini", status="doing",
                dirty_files={"src/x.py": "x\n"},
                wt_mtime=FIXED_NOW - 45,
            )
            self._write_sheet(repo, sheet_mod.Sheet(
                id="T003", title="Queued", agent="claude", status="todo",
            ))

            with mock.patch("agent_taskboard.next_cmd.time.time", return_value=FIXED_NOW):
                code, out, err = self._run_cli(repo, ["next", "--json"])
            self.assertEqual(code, 0, err)
            data = json.loads(out)

            self.assertEqual(
                set(data.keys()),
                {"agent", "awaiting_review", "in_progress", "dispatchable", "agent_doing", "counts"},
            )
            self.assertIsNone(data["agent"])
            self.assertEqual(
                data["counts"],
                {"awaiting_review": 1, "in_progress": 1, "dispatchable": 1},
            )
            self.assertEqual(
                set(data["awaiting_review"][0].keys()),
                {"id", "status", "agent", "title", "branch", "commits", "last_commit_at", "wait_seconds", "wait", "violations"},
            )
            self.assertEqual(
                set(data["in_progress"][0].keys()),
                {"id", "status", "agent", "title", "branch", "commits", "dirty", "idle_seconds", "idle"},
            )
            self.assertEqual(
                set(data["dispatchable"][0].keys()),
                {"id", "status", "agent", "title", "depends"},
            )
            self.assertEqual(data["agent_doing"], {"gemini": 1, "opencode": 1, "claude": 0})

    def test_empty_sections_display_wu(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._init_repo(base)

            code, out, err = self._run_cli(repo, ["next"])
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "待审：\n  无\n\n在做：\n  无\n\n可派：\n  无")

    def test_section_capped_at_ten_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._init_repo(base)

            for i in range(1, 13):
                self._write_sheet(repo, sheet_mod.Sheet(
                    id=f"T{i:03d}", title=f"Todo task {i}", agent="opencode", status="todo",
                ))

            code, out, err = self._run_cli(repo, ["next"])
            self.assertEqual(code, 0, err)
            self.assertIn("可派（共 12 项，仅显示前 10 项）：", out)
            self.assertIn("T001", out)
            self.assertIn("T010", out)
            self.assertNotIn("T011", out)
            self.assertNotIn("T012", out)

            code_j, out_j, _ = self._run_cli(repo, ["next", "--json"])
            self.assertEqual(code_j, 0)
            data = json.loads(out_j)
            self.assertEqual(len(data["dispatchable"]), 12)
            self.assertEqual(data["counts"]["dispatchable"], 12)

    def test_done_tasks_skip_git_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, base_sha = self._init_repo(base)

            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T001", title="Active review", agent="opencode", status="doing",
                commits=[("src/a.py", "a\n", int(FIXED_NOW) - 600)],
            )
            cfg = config.load_config(repo)

            def count_git_calls() -> int:
                orig = gitops._run
                calls = 0

                def wrapped(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    return orig(*args, **kwargs)

                gitops._run = wrapped
                try:
                    next_cmd.collect_next(repo, cfg, cli._load_tasks(repo), now=FIXED_NOW)
                finally:
                    gitops._run = orig
                return calls

            baseline = count_git_calls()
            self.assertGreater(baseline, 0)

            # Add 25 done tasks and 10 todo tasks: git call count must not increase.
            for i in range(2, 27):
                self._write_sheet(repo, sheet_mod.Sheet(
                    id=f"T{i:03d}", title=f"Done {i}", agent="opencode", status="done",
                    base=base_sha, branch=f"opencode/old-{i}",
                ))
            for i in range(27, 37):
                self._write_sheet(repo, sheet_mod.Sheet(
                    id=f"T{i:03d}", title=f"Todo {i}", agent="gemini", status="todo",
                    depends=["T002"],
                ))

            with_history = count_git_calls()
            self.assertEqual(with_history, baseline)

            # When filtering to an agent with only todo/done tasks: zero git calls.
            orig = gitops._run
            calls = 0

            def wrapped(*args, **kwargs):
                nonlocal calls
                calls += 1
                return orig(*args, **kwargs)

            gitops._run = wrapped
            try:
                next_cmd.collect_next(
                    repo, cfg, cli._load_tasks(repo), agent="gemini", now=FIXED_NOW
                )
            finally:
                gitops._run = orig
            self.assertEqual(calls, 0)

    def test_idle_matches_status_algorithm(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, base_sha = self._init_repo(base)

            self._add_worktree_task(
                base, repo, base_sha,
                task_id="T001", title="Idle match", agent="opencode", status="doing",
                dirty_files={"src/wip.py": "wip\n"},
                wt_mtime=FIXED_NOW - 4200,
            )
            cfg = config.load_config(repo)
            sheets = cli._load_tasks(repo)

            with mock.patch("agent_taskboard.cli.time.time", return_value=FIXED_NOW):
                status_row = cli._task_board_row(sheets[0], cfg, repo)
            payload = next_cmd.collect_next(repo, cfg, sheets, now=FIXED_NOW)

            self.assertEqual(
                payload["in_progress"][0]["idle_seconds"],
                status_row["idle_seconds"],
            )

    def test_uninitialized_repo_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "plain"
            repo.mkdir()
            self._git(repo, "init", "-q", "-b", "main", base=base)

            code, _out, err = self._run_cli(repo, ["next"])
            self.assertNotEqual(code, 0)
            self.assertIn("atb init", err)

            code_j, _out_j, err_j = self._run_cli(repo, ["next", "--json"])
            self.assertNotEqual(code_j, 0)
            self.assertIn("error", json.loads(err_j))


if __name__ == "__main__":
    unittest.main()
