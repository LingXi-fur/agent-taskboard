"""Scale and performance verification for archiving, status, top TUI, and multi-repo workspaces."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_taskboard import cli, config, top_tui, workspace  # noqa: E402
from agent_taskboard import sheet as sheet_mod  # noqa: E402


class PerfArchiveAndTopTests(unittest.TestCase):
    EMPTY_HOMES = (
        "ATB_ANTIGRAVITY_DIR",
        "ATB_CLAUDE_HOME",
        "ATB_CLINE_HOME",
        "ATB_CODEX_HOME",
        "ATB_CURSOR_HOME",
        "ATB_GEMINI_HOME",
        "ATB_OPENCODE_HOME",
        "ATB_WINDSURF_HOME",
    )

    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["XDG_CONFIG_HOME"] = str(base / ".config")
        env["ATB_CACHE_DIR"] = str(base / "cache")
        env["ATB_NO_CACHE"] = "1"
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        empty = base / "empty-sessions"
        empty.mkdir(parents=True, exist_ok=True)
        for key in self.EMPTY_HOMES:
            env[key] = str(empty)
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
        return proc.stdout.strip()

    def _atb_cli(self, repo: Path, base: Path, *args: str) -> subprocess.CompletedProcess:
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

    def _init_repo(self, parent: Path, name: str, base: Path) -> tuple[Path, str]:
        repo = parent / name
        repo.mkdir(parents=True, exist_ok=True)
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            f'worktree_root = "../wts-{name}"\n'
            'test = "python3 -c \'pass\'"\n',
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "base")
        base_sha = self._git(repo, base, "rev-parse", "HEAD")
        return repo, base_sha

    def _setup_scaled_repo(self, base: Path, name: str = "scaled") -> Path:
        """Create a git repo with 80 archived sheets (T001..T080) and 20 tasks (T081..T100)."""
        repo, base_sha = self._init_repo(base, name, base)
        arch_dir = repo / ".taskboard" / "archive"
        tasks_dir = repo / ".taskboard" / "tasks"
        arch_dir.mkdir(parents=True, exist_ok=True)

        origin = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        # 80 archived task sheets: T001..T080 (mix of done and dropped)
        for i in range(1, 81):
            tid = f"T{i:03d}"
            status = "dropped" if i % 8 == 0 else "done"
            s = sheet_mod.Sheet(
                id=tid,
                title=f"Archived task {i}",
                agent="claude" if i % 2 == 0 else "codex",
                status=status,
                created=origin + timedelta(days=i),
                body="\n## 验收\n\n- [x] done\n",
            )
            (arch_dir / f"{tid}.md").write_text(sheet_mod.dump(s), encoding="utf-8")

        # 20 non-archived task sheets in .taskboard/tasks/: T081..T100
        # - T081..T085 (5): doing with real git branches, worktrees, and commits
        # - T086..T092 (7): todo
        # - T093..T100 (8): done
        wts_root = base / f"wts-{name}"
        wts_root.mkdir(parents=True, exist_ok=True)

        for i in range(81, 86):
            tid = f"T{i:03d}"
            branch = f"claude/t{i:03d}"
            wt = wts_root / tid
            self._git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), base_sha)
            (wt / "src" / f"mod_{i}.py").write_text(f"x = {i}\n", encoding="utf-8")
            self._git(wt, base, "add", "-A")
            self._git(wt, base, "commit", "-qm", f"work {tid}")
            s = sheet_mod.Sheet(
                id=tid,
                title=f"Doing task {i}",
                agent="claude",
                status="doing",
                base=base_sha,
                branch=branch,
                allow=["src/**"],
                created=origin + timedelta(days=i),
                body="\n## 验收\n\n- [ ] finish\n",
            )
            (tasks_dir / f"{tid}.md").write_text(sheet_mod.dump(s), encoding="utf-8")

        for i in range(86, 93):
            tid = f"T{i:03d}"
            s = sheet_mod.Sheet(
                id=tid,
                title=f"Todo task {i}",
                agent="gemini",
                status="todo",
                allow=["src/**"],
                created=origin + timedelta(days=i),
                body="\n## 验收\n\n- [ ] finish\n",
            )
            (tasks_dir / f"{tid}.md").write_text(sheet_mod.dump(s), encoding="utf-8")

        for i in range(93, 101):
            tid = f"T{i:03d}"
            s = sheet_mod.Sheet(
                id=tid,
                title=f"Done task {i}",
                agent="opencode",
                status="done",
                created=origin + timedelta(days=i),
                body="\n## 验收\n\n- [x] finish\n",
            )
            (tasks_dir / f"{tid}.md").write_text(sheet_mod.dump(s), encoding="utf-8")

        return repo

    def test_next_id_never_collides_with_archived_sheets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup_scaled_repo(base)
            tasks_dir = repo / ".taskboard" / "tasks"

            self.assertEqual(sheet_mod.next_id(tasks_dir, "T"), "T101")

            # Even if all 20 active/finished sheets are removed, archived T001..T080
            # must still prevent ID reuse.
            for path in list(tasks_dir.glob("*.md")):
                path.unlink()
            self.assertEqual(sheet_mod.next_id(tasks_dir, "T"), "T081")

    def test_status_json_sees_only_20_non_archived_tasks_and_is_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup_scaled_repo(base)

            started = time.monotonic()
            proc = self._atb_cli(repo, base, "status", "--json")
            elapsed = time.monotonic() - started

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertLess(
                elapsed,
                5.0,
                f"atb status --json took {elapsed:.2f}s (expected < 5.0s)",
            )

            payload = json.loads(proc.stdout)
            ids = [row["id"] for row in payload["tasks"]]
            expected_ids = [f"T{i:03d}" for i in range(81, 101)]
            self.assertEqual(len(ids), 20)
            self.assertEqual(ids, expected_ids)
            archived_ids = {f"T{i:03d}" for i in range(1, 81)}
            self.assertTrue(archived_ids.isdisjoint(ids))

            summary = payload["summary"]
            self.assertEqual(summary["doing"], 5)
            self.assertEqual(summary["todo"], 7)
            self.assertEqual(summary["done"], 8)
            self.assertEqual(summary["review"], 0)
            self.assertEqual(summary["rework"], 0)
            self.assertEqual(summary["dropped"], 0)

            # Verify in-process that sheet parsing never touches .taskboard/archive/
            real_parse = cli.parse
            parsed_ids: list[str] = []

            def counting_parse(text: str):
                parsed = real_parse(text)
                parsed_ids.append(parsed.id)
                return parsed

            previous = os.getcwd()
            env = self._env(base)
            with mock.patch.dict(os.environ, env):
                os.chdir(repo)
                try:
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.object(cli, "parse", side_effect=counting_parse),
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                    ):
                        rc = cli.main(["status", "--json"])
                finally:
                    os.chdir(previous)
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(len(parsed_ids), 20)
            self.assertEqual(parsed_ids, expected_ids)

    def test_top_once_no_color_renders_cleanly_and_ignores_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup_scaled_repo(base)

            started = time.monotonic()
            proc = self._atb_cli(repo, base, "top", "--once", "--no-color")
            elapsed = time.monotonic() - started

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertLess(
                elapsed,
                5.0,
                f"atb top --once --no-color took {elapsed:.2f}s (expected < 5.0s)",
            )
            out = proc.stdout
            self.assertNotIn("\033[", out)
            self.assertIn("todo:7 doing:5 review:0 rework:0 done:8", out)
            self.assertIn("T081", out)
            self.assertNotIn("Archived task", out)
            for archived_id in ("T001", "T040", "T080"):
                self.assertNotIn(archived_id, out)

            # Verify collect_snapshot never parses archived sheets either
            real_parse = cli.parse
            parsed_ids: list[str] = []

            def counting_parse(text: str):
                parsed = real_parse(text)
                parsed_ids.append(parsed.id)
                return parsed

            with mock.patch.dict(os.environ, self._env(base)):
                cfg = config.load_config(repo)
                with mock.patch.object(cli, "parse", side_effect=counting_parse):
                    snap = top_tui.collect_snapshot(repo, cfg, lang="en")
            self.assertEqual(len(parsed_ids), 20)
            self.assertEqual(parsed_ids, [f"T{i:03d}" for i in range(81, 101)])
            self.assertEqual(len(snap["tasks"]), 20)
            self.assertEqual(sum(snap["summary"].values()), 20)

    def test_archive_list_json_reports_80_archived_sheets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup_scaled_repo(base)

            proc = self._atb_cli(repo, base, "archive", "--list", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)

            self.assertEqual(payload["count"], 80)
            self.assertEqual(len(payload["archived"]), 80)
            self.assertEqual(
                [item["id"] for item in payload["archived"]],
                [f"T{i:03d}" for i in range(1, 81)],
            )
            expected_arch_dir = (repo / ".taskboard" / "archive").resolve()
            for item in payload["archived"]:
                self.assertIn(item["status"], ("done", "dropped"))
                self.assertTrue(item["created"].endswith("Z"))
                self.assertEqual(Path(item["path"]).resolve().parent, expected_arch_dir)

    def test_workspace_collect_summary_across_five_repos(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            projects = base / "projects"
            projects.mkdir()
            now_iso = datetime.now(timezone.utc).isoformat()
            old_created = datetime(2025, 2, 1, 12, 0, 0, tzinfo=timezone.utc)

            def add_archived(repo: Path, count: int) -> None:
                arch_dir = repo / ".taskboard" / "archive"
                arch_dir.mkdir(parents=True, exist_ok=True)
                for idx in range(1, count + 1):
                    tid = f"A{idx:03d}"
                    (arch_dir / f"{tid}.md").write_text(
                        sheet_mod.dump(
                            sheet_mod.Sheet(
                                id=tid,
                                title=f"Archived {idx}",
                                agent="claude",
                                status="done",
                                created=old_created + timedelta(days=idx),
                            )
                        ),
                        encoding="utf-8",
                    )

            def add_worktree_task(
                repo: Path,
                repo_name: str,
                base_sha: str,
                tid: str,
                *,
                status: str,
                branch: str,
                rel_file: str,
                content: str,
                agent: str = "claude",
                passed_test: bool = False,
            ) -> None:
                wt = projects / f"wts-{repo_name}" / tid
                wt.parent.mkdir(parents=True, exist_ok=True)
                self._git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), base_sha)
                target_file = wt / rel_file
                target_file.parent.mkdir(parents=True, exist_ok=True)
                target_file.write_text(content, encoding="utf-8")
                self._git(wt, base, "add", "-A")
                self._git(wt, base, "commit", "-qm", f"{tid} change")
                (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
                    sheet_mod.dump(
                        sheet_mod.Sheet(
                            id=tid,
                            title=f"{repo_name} {tid}",
                            agent=agent,
                            status=status,
                            base=base_sha,
                            branch=branch,
                            allow=["src/**"],
                        )
                    ),
                    encoding="utf-8",
                )
                if passed_test:
                    runs_dir = repo / ".taskboard" / "runs"
                    runs_dir.mkdir(parents=True, exist_ok=True)
                    head_sha = self._git(wt, base, "rev-parse", "HEAD")
                    (runs_dir / f"{tid}.jsonl").write_text(
                        json.dumps({
                            "timestamp": now_iso,
                            "head_sha": head_sha,
                            "dirty": False,
                            "exit_code": 0,
                            "duration": 0.05,
                        }) + "\n",
                        encoding="utf-8",
                    )

            def add_plain_tasks(repo: Path, prefix: int, count: int, status: str) -> None:
                for offset in range(count):
                    tid = f"T{prefix + offset:03d}"
                    (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
                        sheet_mod.dump(
                            sheet_mod.Sheet(
                                id=tid,
                                title=f"{status} {tid}",
                                agent="gemini",
                                status=status,
                            )
                        ),
                        encoding="utf-8",
                    )

            # repo-1: 1 review (ready), 2 doing, 3 todo, 4 done (+ 10 archived)
            r1, b1 = self._init_repo(projects, "repo-1", base)
            add_archived(r1, 10)
            add_worktree_task(
                r1, "repo-1", b1, "T001", status="review", branch="claude/r1-t1",
                rel_file="src/r1_1.py", content="a = 1\n", passed_test=True,
            )
            add_worktree_task(
                r1, "repo-1", b1, "T002", status="doing", branch="claude/r1-t2",
                rel_file="src/r1_2.py", content="b = 2\n",
            )
            add_worktree_task(
                r1, "repo-1", b1, "T003", status="doing", branch="claude/r1-t3",
                rel_file="src/r1_3.py", content="c = 3\n",
            )
            add_plain_tasks(r1, 4, 3, "todo")
            add_plain_tasks(r1, 7, 4, "done")

            # repo-2: 1 review (blocked: no test), 1 doing, 2 todo, 2 done (+ 10 archived)
            r2, b2 = self._init_repo(projects, "repo-2", base)
            add_archived(r2, 10)
            add_worktree_task(
                r2, "repo-2", b2, "T001", status="review", branch="codex/r2-t1",
                rel_file="src/r2_1.py", content="a = 1\n", agent="codex", passed_test=False,
            )
            add_worktree_task(
                r2, "repo-2", b2, "T002", status="doing", branch="codex/r2-t2",
                rel_file="src/r2_2.py", content="b = 2\n", agent="codex",
            )
            add_plain_tasks(r2, 3, 2, "todo")
            add_plain_tasks(r2, 5, 2, "done")

            # repo-3: 2 doing (conflicting on src/app.py), 1 todo, 1 done (+ 5 archived)
            r3, b3 = self._init_repo(projects, "repo-3", base)
            add_archived(r3, 5)
            add_worktree_task(
                r3, "repo-3", b3, "T001", status="doing", branch="claude/r3-t1",
                rel_file="src/app.py", content="value = 100\n",
            )
            add_worktree_task(
                r3, "repo-3", b3, "T002", status="doing", branch="gemini/r3-t2",
                rel_file="src/app.py", content="value = 200\n", agent="gemini",
            )
            add_plain_tasks(r3, 3, 1, "todo")
            add_plain_tasks(r3, 4, 1, "done")

            # repo-4: 0 active, 4 todo, 6 done (+ 15 archived)
            r4, _b4 = self._init_repo(projects, "repo-4", base)
            add_archived(r4, 15)
            add_plain_tasks(r4, 1, 4, "todo")
            add_plain_tasks(r4, 5, 6, "done")

            # repo-5: 1 review (ready), 1 rework, 2 todo, 3 done (+ 5 archived)
            r5, b5 = self._init_repo(projects, "repo-5", base)
            add_archived(r5, 5)
            add_worktree_task(
                r5, "repo-5", b5, "T001", status="review", branch="claude/r5-t1",
                rel_file="src/r5_1.py", content="a = 1\n", passed_test=True,
            )
            add_worktree_task(
                r5, "repo-5", b5, "T002", status="rework", branch="claude/r5-t2",
                rel_file="src/r5_2.py", content="b = 2\n",
            )
            add_plain_tasks(r5, 3, 2, "todo")
            add_plain_tasks(r5, 5, 3, "done")

            repos = [
                workspace.WorkspaceRepo(name=f"repo-{idx}", path=path, available=True)
                for idx, path in enumerate((r1, r2, r3, r4, r5), start=1)
            ]

            with mock.patch.dict(os.environ, self._env(base)):
                started = time.monotonic()
                summary = workspace.collect_workspace_summary(repos, active_name="repo-1")
                elapsed = time.monotonic() - started

            max_seconds = 12.0 if os.name == "nt" else 5.0
            self.assertLess(
                elapsed,
                max_seconds,
                f"collect_workspace_summary across 5 repos took {elapsed:.2f}s (expected < {max_seconds:.1f}s)",
            )
            self.assertTrue(summary["enabled"])
            self.assertEqual(summary["active"], "repo-1")

            totals = summary["totals"]
            self.assertEqual(totals["repos"], 5)
            self.assertEqual(totals["available"], 5)
            self.assertEqual(totals["active"], 9)
            self.assertEqual(totals["review"], 3)
            self.assertEqual(totals["ready"], 2)
            self.assertEqual(totals["blocked"], 1)
            self.assertEqual(totals["stale"], 0)
            self.assertEqual(totals["conflicts"], 1)
            # 10 + 6 + 4 + 10 + 7 = 37 non-archived tasks (45 archived sheets ignored)
            self.assertEqual(totals["total"], 37)

            by_name = {entry["name"]: entry for entry in summary["repos"]}
            self.assertEqual(by_name["repo-1"]["total"], 10)
            self.assertEqual(by_name["repo-1"]["ready"], 1)
            self.assertEqual(by_name["repo-2"]["total"], 6)
            self.assertEqual(by_name["repo-2"]["blocked"], 1)
            self.assertEqual(by_name["repo-3"]["total"], 4)
            self.assertEqual(by_name["repo-3"]["conflicts"], 1)
            self.assertEqual(by_name["repo-4"]["total"], 10)
            self.assertEqual(by_name["repo-4"]["active"], 0)
            self.assertEqual(by_name["repo-5"]["total"], 7)
            self.assertEqual(by_name["repo-5"]["rework"], 1)
            self.assertEqual(by_name["repo-5"]["ready"], 1)

            kinds = [item["kind"] for item in summary["attention"]]
            self.assertEqual(kinds, ["conflict", "blocked", "ready", "ready"])

            gen_dt = datetime.fromisoformat(summary["generated_at"])
            self.assertEqual(gen_dt.utcoffset(), timedelta(0))


if __name__ == "__main__":
    unittest.main()
