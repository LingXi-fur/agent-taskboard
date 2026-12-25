"""Tests for multi-repo workspace loading, discovery, TOML rendering, and cross-repo summary."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_taskboard import sheet as sheet_mod, workspace
from agent_taskboard.errors import ConfigError


class WorkspaceTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        return env

    def _git(self, cwd: Path, base: Path, *args: str, date_iso: str | None = None) -> str:
        env = self._env(base)
        if date_iso:
            env["GIT_AUTHOR_DATE"] = date_iso
            env["GIT_COMMITTER_DATE"] = date_iso
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return proc.stdout.strip()

    def _make_repo(self, parent: Path, name: str, base: Path) -> Path:
        repo = parent / name
        repo.mkdir(parents=True, exist_ok=True)
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "src" / "secret.py").write_text("k = 'a'\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        test_command = f'"{Path(sys.executable).as_posix()}" -c pass'
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../{repo}-tasks"\n'
            f"test = {json.dumps(test_command)}\n",
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "init")
        return repo

    def test_render_workspace_toml_roundtrip_and_resolve_repo_security(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_a = self._make_repo(base, "alpha", base)
            repo_b = self._make_repo(base, "beta", base)

            rendered = workspace.render_workspace_toml([("alpha", repo_a), ("beta", repo_b)])
            ws_file = base / "workspace.toml"
            ws_file.write_text(rendered, encoding="utf-8")

            loaded = workspace.load_workspace(ws_file)
            self.assertEqual([r.name for r in loaded], ["alpha", "beta"])
            self.assertTrue(all(r.available for r in loaded))

            self.assertEqual(workspace.resolve_repo(loaded, "beta").name, "beta")
            self.assertEqual(workspace.resolve_repo(loaded, None).name, "alpha")
            self.assertIsNone(workspace.resolve_repo(loaded, "../etc/passwd"))
            self.assertIsNone(workspace.resolve_repo(loaded, str(repo_a)))

            with self.assertRaises(ConfigError):
                workspace.render_workspace_toml([])
            with self.assertRaises(ConfigError):
                workspace.render_workspace_toml([("dup", repo_a), ("dup", repo_b)])

    def test_discover_repos_deduplicates_and_skips_worktrees_and_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            g1 = base / "org1"
            g2 = base / "org2"
            r1 = self._make_repo(g1, "service", base)
            r2 = self._make_repo(g2, "service", base)
            # Non-atb dir & ignored node_modules dir
            (base / "plain-dir").mkdir()
            ignored = base / "node_modules" / "fake" / ".taskboard"
            ignored.mkdir(parents=True)
            (ignored / "config.toml").write_text('target = "main"\n', encoding="utf-8")
            # Linked worktree must NOT be discovered as an independent repo
            wt = g1 / "service-tasks" / "T001"
            wt.parent.mkdir(parents=True, exist_ok=True)
            self._git(r1, base, "worktree", "add", "-q", "-b", "claude/t001", str(wt), "HEAD")

            found = workspace.discover_repos([base], max_depth=2)
            names = [name for name, _p in found]
            paths = {p.resolve() for _n, p in found}
            self.assertEqual(names, ["service", "service-2"])
            self.assertEqual(paths, {r1.resolve(), r2.resolve()})

    def test_review_blocked_when_commit_supersedes_passing_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base, "alpha", base)
            repos = [workspace.WorkspaceRepo(name="alpha", path=repo, available=True)]
            task = sheet_mod.Sheet(
                id="T001", title="Review", agent="claude", status="review",
                base=self._git(repo, base, "rev-parse", "HEAD"),
                branch="claude/t1", allow=["src/app.py"],
            )
            wt = base / "alpha-tasks" / task.id
            self._git(repo, base, "worktree", "add", "-q", "-b", task.branch, str(wt), task.base)
            board = repo / ".taskboard"
            (board / "tasks" / "T001.md").write_text(sheet_mod.dump(task), encoding="utf-8")
            (board / "runs").mkdir()
            run = board / "runs" / "T001.jsonl"
            record = {"exit_code": 0, "passed": True, "timestamp": "2026-11-20T11:30:00Z"}
            run.write_text(json.dumps(record) + "\n", encoding="utf-8")
            (wt / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            self._git(wt, base, "commit", "-qam", "untested", date_iso="2026-11-20T12:00:00Z")

            summary = workspace.collect_workspace_summary(repos)
            self.assertEqual(summary["totals"]["ready"], 0)
            self.assertEqual(summary["totals"]["blocked"], 1)
            self.assertEqual(
                [(a["task"], a["kind"], a["detail"]) for a in summary["attention"]],
                [("T001", "blocked", "test_not_passed")],
            )

            record["timestamp"] = "2026-11-20T12:01:00Z"
            run.write_text(json.dumps(record) + "\n", encoding="utf-8")
            self.assertEqual(workspace.collect_workspace_summary(repos)["totals"]["ready"], 1)

    def test_collect_workspace_summary_priority_and_unavailable_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_a = self._make_repo(base, "repo-a", base)
            repo_b = self._make_repo(base, "repo-b", base)
            base_a = self._git(repo_a, base, "rev-parse", "HEAD")
            base_b = self._git(repo_b, base, "rev-parse", "HEAD")
            now = datetime.now(timezone.utc)

            # repo-a: T001 (review & ready), T002 (dropped)
            wt_a1 = base / "repo-a-tasks" / "T001"
            self._git(repo_a, base, "worktree", "add", "-q", "-b", "claude/t1", str(wt_a1), base_a)
            (wt_a1 / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            self._git(wt_a1, base, "add", "-A")
            self._git(wt_a1, base, "commit", "-qm", "feat: ready change")
            (repo_a / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(sheet_mod.Sheet(
                    id="T001", title="Ready task", agent="claude", status="review",
                    base=base_a, branch="claude/t1", allow=["src/app.py"],
                )),
                encoding="utf-8",
            )
            (repo_a / ".taskboard" / "tasks" / "T002.md").write_text(
                sheet_mod.dump(sheet_mod.Sheet(
                    id="T002", title="Dropped task", agent="codex", status="dropped",
                )),
                encoding="utf-8",
            )
            (repo_a / ".taskboard" / "runs").mkdir(parents=True, exist_ok=True)
            (repo_a / ".taskboard" / "runs" / "T001.jsonl").write_text(
                json.dumps({"timestamp": now.isoformat(), "exit_code": 0, "duration": 0.1}) + "\n",
                encoding="utf-8",
            )

            # repo-b: T001 (review & blocked scope violation + conflicts with T002), T002 (doing & stale + conflict)
            wt_b1 = base / "repo-b-tasks" / "T001"
            wt_b2 = base / "repo-b-tasks" / "T002"
            self._git(repo_b, base, "worktree", "add", "-q", "-b", "codex/b1", str(wt_b1), base_b)
            self._git(repo_b, base, "worktree", "add", "-q", "-b", "gemini/b2", str(wt_b2), base_b)
            (wt_b1 / "src" / "app.py").write_text("x = 10\n", encoding="utf-8")
            (wt_b1 / "src" / "secret.py").write_text("k = 'leak'\n", encoding="utf-8")
            self._git(wt_b1, base, "add", "-A")
            self._git(wt_b1, base, "commit", "-qm", "b1 edit")

            old_iso = (now - timedelta(hours=6)).isoformat().replace("+00:00", "Z")
            (wt_b2 / "src" / "app.py").write_text("x = 20\n", encoding="utf-8")
            self._git(wt_b2, base, "add", "-A")
            self._git(wt_b2, base, "commit", "-qm", "b2 conflicting stale edit", date_iso=old_iso)
            old_ts = (now - timedelta(hours=6)).timestamp()
            os.utime(wt_b2 / "src" / "app.py", (old_ts, old_ts))
            os.utime(wt_b2 / ".git", (old_ts, old_ts))

            (repo_b / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(sheet_mod.Sheet(
                    id="T001", title="Blocked task", agent="codex", status="review",
                    base=base_b, branch="codex/b1", allow=["src/app.py"], deny=["src/secret.py"],
                )),
                encoding="utf-8",
            )
            (repo_b / ".taskboard" / "tasks" / "T002.md").write_text(
                sheet_mod.dump(sheet_mod.Sheet(
                    id="T002", title="Stale conflicting task", agent="gemini", status="doing",
                    base=base_b, branch="gemini/b2", allow=["src/app.py"],
                )),
                encoding="utf-8",
            )

            repos = [
                workspace.WorkspaceRepo(name="repo-a", path=repo_a, available=True),
                workspace.WorkspaceRepo(name="repo-b", path=repo_b, available=True),
                workspace.WorkspaceRepo(name="missing", path=base / "nope", available=False, error="directory not found"),
            ]
            summary = workspace.collect_workspace_summary(repos, active_name="repo-a")
            self.assertTrue(summary["enabled"])
            self.assertEqual(summary["totals"]["repos"], 3)
            self.assertEqual(summary["totals"]["available"], 2)
            self.assertEqual(summary["totals"]["ready"], 1)
            self.assertEqual(summary["totals"]["blocked"], 1)
            self.assertEqual(summary["totals"]["stale"], 1)
            self.assertGreaterEqual(summary["totals"]["conflicts"], 1)

            kinds = [item["kind"] for item in summary["attention"]]
            # Priority ordering: conflict -> stale -> blocked -> ready
            self.assertEqual(kinds, sorted(kinds, key=lambda k: {"conflict": 0, "stale": 1, "blocked": 2, "ready": 3}[k]))
            self.assertEqual(kinds[0], "conflict")
            self.assertIn("stale", kinds)
            self.assertIn("blocked", kinds)
            self.assertIn("ready", kinds)


if __name__ == "__main__":
    unittest.main()
