"""Tests for ``atb watch`` (status change, new commit, new sheet, timeout)."""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agent_taskboard import cli, sheet as sheet_mod, watch as watch_mod
from agent_taskboard.cli import _watch_changes
from agent_taskboard.errors import AtbError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class WatchTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["ATB_LANG"] = "zh"  # Event wording is asserted in Chinese.
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=str(cwd), env=self._env(cwd),
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )

    def _atb(self, repo: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo), env=self._env(repo), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def _setup(self, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "user.email", "t@t")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("line1\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "base")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'worktree_root = "../wts"\n', encoding="utf-8"
        )
        return repo

    def _write_sheet(self, repo: Path, tid: str, title: str) -> None:
        sheet = sheet_mod.Sheet(
            id=tid, title=title, agent="opencode", status="todo",
            allow=["src/**"], body="\n## 验收\n\n- [ ] item\n",
        )
        (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8"
        )

    def _watch(self, repo: Path, args: list[str], mutate, *, delay: float = 1.5):
        """Start ``atb watch``, apply ``mutate`` after ``delay``, then wait."""
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_taskboard", "watch", *args],
            cwd=str(repo), env=self._env(repo),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        try:
            time.sleep(delay)  # let the baseline snapshot settle
            mutate()
            out, err = proc.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            self.fail(f"watch did not exit in time: {out!r} {err!r}")
        return proc.returncode, out, err

    def _args(self) -> list[str]:
        return ["--interval", "0.2", "--timeout", "6"]

    def test_detects_status_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)

            rc, out, err = self._watch(
                repo, self._args(),
                lambda: self._atb(repo, "rework", "T001", "--note", "x"),
            )
            self.assertEqual(rc, 0, out + err)
            self.assertIn("T001 doing → rework", out)

    def test_detects_new_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"

            def mutate():
                (wt / "src" / "app.py").write_text("changed\n", encoding="utf-8")
                self._git(wt, "add", "-A")
                self._git(wt, "commit", "-qm", "work")

            rc, out, err = self._watch(repo, self._args(), mutate)
            self.assertEqual(rc, 0, out + err)
            self.assertIn("T001 新提交 1 个", out)

    def test_detects_new_task_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")

            rc, out, err = self._watch(
                repo, self._args(),
                lambda: self._write_sheet(repo, "T002", "Another"),
            )
            self.assertEqual(rc, 0, out + err)
            self.assertIn("T002 新增任务", out)

    def test_timeout_returns_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            self._write_sheet(repo, "T001", "Task")

            result = self._atb(repo, "watch", "--interval", "0.1", "--timeout", "1")
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("无变化", result.stdout)

    def test_timeout_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            import json

            repo = self._setup(Path(tmp))
            self._write_sheet(repo, "T001", "Task")

            result = self._atb(
                repo, "watch", "--interval", "0.1", "--timeout", "1", "--json"
            )
            self.assertEqual(result.returncode, 3, result.stdout)
            data = json.loads(result.stdout)
            self.assertFalse(data["changed"])
            self.assertTrue(data["timeout"])

    # ------------------------------------------------------------------ #
    # stall / activity / robustness
    # ------------------------------------------------------------------ #

    def _age_base_commit(self, repo: Path, epoch: float) -> None:
        stamp = f"@{int(epoch)}"
        env = self._env(repo)
        env["GIT_AUTHOR_DATE"] = stamp
        env["GIT_COMMITTER_DATE"] = stamp
        subprocess.run(
            ["git", "commit", "--amend", "--allow-empty", "--no-edit"],
            cwd=str(repo), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )

    def _branch_of(self, repo: Path, tid: str) -> str:
        return sheet_mod.parse(
            (repo / ".taskboard" / "tasks" / f"{tid}.md").read_text(encoding="utf-8")
        ).branch

    def test_stall_crosses_threshold(self):
        # Deterministic unit test: idle goes from below to above the threshold.
        prev = {"T001": {"status": "doing", "tip": "a" * 40, "dirty": 0, "idle": 100}}
        cur = {"T001": {"status": "doing", "tip": "a" * 40, "dirty": 0, "idle": 200}}
        reported: set[str] = set()
        changes = _watch_changes(
            prev, cur, ROOT, stall_seconds=120, activity=False,
            reported_stall=reported,
        )
        kinds = [c["kind"] for c in changes]
        self.assertEqual(kinds, ["stall"])
        self.assertEqual(changes[0]["id"], "T001")
        # a task is reported at most once per run
        again = _watch_changes(
            cur, cur, ROOT, stall_seconds=120, activity=False,
            reported_stall=reported,
        )
        self.assertEqual(again, [])

    def test_stall_immediate_and_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._age_base_commit(repo, time.time() - 7200)  # base commit 2h old
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            old = time.time() - 7200  # worktree also created 2h ago
            os.utime(base / "wts" / "T001" / ".git", (old, old))

            started = time.monotonic()
            result = self._atb(
                repo, "watch", "--interval", "0.2", "--timeout", "6", "--stall", "30"
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("无活动", result.stdout)
            self.assertEqual(result.stdout.count("无活动"), 1)
            self.assertIn("已 2h 无活动（阈值 30 分钟", result.stdout)
            self.assertLess(elapsed, 4, "already-stalled tasks should report immediately")

    def test_stall_crossing_e2e(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._age_base_commit(repo, time.time() - 1)
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)

            result = self._atb(
                repo, "watch", "--interval", "0.1", "--timeout", "8",
                "--stall", str(4 / 60),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("无活动", result.stdout)

    def test_activity_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"

            rc, out, err = self._watch(
                repo, self._args() + ["--activity"],
                lambda: (wt / "src" / "new.py").write_text("x\n", encoding="utf-8"),
            )
            self.assertEqual(rc, 0, out + err)
            self.assertIn("T001 未提交改动 0 → 1", out)

    def test_sheet_error_after_three_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")

            def mutate():
                (repo / ".taskboard" / "tasks" / "T002.md").write_text(
                    "+++\nthis is not valid toml\n+++\n\nbody\n", encoding="utf-8"
                )

            rc, out, err = self._watch(repo, self._args(), mutate)
            self.assertEqual(rc, 0, out + err)
            self.assertIn("T002 任务单无法解析", out)

    def test_briefly_unparsable_sheet_is_not_reported_as_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")
            sheet = repo / ".taskboard" / "tasks" / "T001.md"
            good = sheet.read_text(encoding="utf-8")

            def mutate():
                sheet.write_text("+++\nhalf written\n", encoding="utf-8")
                time.sleep(0.5)  # a couple of rounds, fewer than three
                sheet.write_text(good, encoding="utf-8")

            # 0.5s of breakage spans at most two 0.4s rounds, never three.
            rc, out, err = self._watch(
                repo, ["--interval", "0.4", "--timeout", "3"], mutate
            )
            self.assertEqual(rc, 3, out + err)
            self.assertNotIn("新增任务", out)
            self.assertNotIn("无法解析", out)

    def test_branch_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            branch = self._branch_of(repo, "T001")

            def mutate():
                self._git(repo, "worktree", "remove", str(base / "wts" / "T001"))
                self._git(repo, "branch", "-D", branch)

            rc, out, err = self._watch(repo, self._args(), mutate)
            self.assertEqual(rc, 0, out + err)
            self.assertIn("T001 分支已删除", out)

    def test_branch_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            (repo / "src" / "second.py").write_text("2\n", encoding="utf-8")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "second")
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"

            def mutate():
                self._git(wt, "reset", "--hard", "HEAD~1")
                (wt / "src" / "rewritten.py").write_text("r\n", encoding="utf-8")
                self._git(wt, "add", "-A")
                self._git(wt, "commit", "-qm", "rewritten")

            rc, out, err = self._watch(repo, self._args(), mutate)
            self.assertEqual(rc, 0, out + err)
            self.assertIn("分支被改写", out)
            self.assertNotIn("新提交 0 个", out)

    def test_json_structured_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)

            rc, out, err = self._watch(
                repo, self._args() + ["--json"],
                lambda: self._atb(repo, "rework", "T001", "--note", "x"),
            )
            self.assertEqual(rc, 0, out + err)
            data = json.loads(out)
            self.assertTrue(data["changed"])
            self.assertFalse(data["timeout"])
            for change in data["changes"]:
                self.assertEqual(
                    set(change), {"id", "kind", "from", "to", "text"}
                )
            kinds = {c["kind"] for c in data["changes"]}
            self.assertIn("status", kinds)


class WatchNotifyTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=str(cwd), env=self._env(cwd),
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )
        return proc.stdout.strip()

    def _atb(self, repo: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo), env=self._env(repo), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def _setup(self, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "user.email", "t@t")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("line1\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "base")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'worktree_root = "../wts"\n', encoding="utf-8"
        )
        return repo

    def _write_sheet(self, repo: Path, tid: str, title: str) -> None:
        sheet = sheet_mod.Sheet(
            id=tid, title=title, agent="opencode", status="todo",
            allow=["src/**"], body="\n## 验收\n\n- [ ] item\n",
        )
        (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8"
        )

    def _commit_in_wt(self, wt: Path, filename: str, content: str, message: str) -> str:
        (wt / "src" / filename).write_text(content, encoding="utf-8")
        self._git(wt, "add", "-A")
        self._git(wt, "commit", "-qm", message)
        return self._git(wt, "rev-parse", "HEAD")

    def test_ready_triggered_once_per_commit_when_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Implement feature")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"

            tip0 = self._git(wt, "rev-parse", "HEAD")
            tip1 = self._commit_in_wt(wt, "app.py", "v1\n", "feat: first step\n\nbody line")

            reported_ready: set[tuple[str, str]] = set()
            pending_ready: dict[str, str] = {}
            prev = {"T001": {"status": "doing", "title": "Implement feature", "tip": tip0, "dirty": 0, "idle": 5}}
            cur = {"T001": {"status": "doing", "title": "Implement feature", "tip": tip1, "dirty": 0, "idle": 1}}

            changes = _watch_changes(
                prev, cur, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            ready = [c for c in changes if c["kind"] == "ready"]
            self.assertEqual(len(ready), 1)
            self.assertEqual(set(ready[0]), {"id", "kind", "from", "to", "text"})
            self.assertEqual(ready[0]["to"], tip1)
            self.assertIn("T001 可审", ready[0]["text"])
            self.assertIn("feat: first step", ready[0]["text"])

            # Same commit must not trigger ready again (even if re-checked or dirty toggles).
            again = _watch_changes(
                cur, cur, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            self.assertEqual([c for c in again if c["kind"] == "ready"], [])

            replayed = _watch_changes(
                prev, cur, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            self.assertEqual([c for c in replayed if c["kind"] == "ready"], [])

            # A subsequent new commit on rework status triggers ready once more.
            tip2 = self._commit_in_wt(wt, "app.py", "v2\n", "fix: address review")
            cur2 = {"T001": {"status": "rework", "title": "Implement feature", "tip": tip2, "dirty": 0, "idle": 1}}
            changes2 = _watch_changes(
                cur, cur2, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            ready2 = [c for c in changes2 if c["kind"] == "ready"]
            self.assertEqual(len(ready2), 1)
            self.assertEqual(ready2[0]["to"], tip2)

            # Non-doing/rework status (e.g. review) must NOT trigger ready.
            tip3 = self._commit_in_wt(wt, "app.py", "v3\n", "chore: extra")
            cur3 = {"T001": {"status": "review", "title": "Implement feature", "tip": tip3, "dirty": 0, "idle": 1}}
            changes3 = _watch_changes(
                cur2, cur3, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            self.assertEqual([c for c in changes3 if c["kind"] == "ready"], [])

    def test_ready_not_triggered_when_dirty(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T001", "Task")
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"

            tip0 = self._git(wt, "rev-parse", "HEAD")
            tip1 = self._commit_in_wt(wt, "app.py", "v1\n", "wip commit")

            reported_ready: set[tuple[str, str]] = set()
            pending_ready: dict[str, str] = {}
            prev = {"T001": {"status": "doing", "title": "Task", "tip": tip0, "dirty": 1, "idle": 5}}
            cur_dirty = {"T001": {"status": "doing", "title": "Task", "tip": tip1, "dirty": 1, "idle": 1}}

            changes = _watch_changes(
                prev, cur_dirty, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            self.assertEqual([c["kind"] for c in changes], ["commits"])

            # Missing worktree (dirty=None) also must not trigger ready.
            cur_none = {"T001": {"status": "doing", "title": "Task", "tip": tip1, "dirty": None, "idle": None}}
            changes_none = _watch_changes(
                cur_dirty, cur_none, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            self.assertEqual([c for c in changes_none if c["kind"] == "ready"], [])

            # Once cleaned, ready fires once for tip1, and never again for tip1.
            cur_clean = {"T001": {"status": "doing", "title": "Task", "tip": tip1, "dirty": 0, "idle": 1}}
            changes_clean = _watch_changes(
                cur_dirty, cur_clean, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            self.assertEqual([c["kind"] for c in changes_clean], ["ready"])

            changes_again = _watch_changes(
                cur_dirty, cur_clean, repo, stall_seconds=None, activity=False,
                reported_stall=set(), reported_ready=reported_ready, pending_ready=pending_ready,
            )
            self.assertEqual([c for c in changes_again if c["kind"] == "ready"], [])

    def test_notify_on_parsing_and_filtering(self):
        self.assertEqual(watch_mod.parse_notify_on(None), {"ready"})
        self.assertEqual(watch_mod.parse_notify_on("ready,stall"), {"ready", "stall"})
        self.assertEqual(watch_mod.parse_notify_on(" activity , STALL "), {"activity", "stall"})
        with self.assertRaises(AtbError):
            watch_mod.parse_notify_on("")
        with self.assertRaises(AtbError):
            watch_mod.parse_notify_on("ready,unknown")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            self._write_sheet(repo, "T055", "Add notify support")
            self.assertEqual(self._atb(repo, "start", "T055").returncode, 0)
            wt = base / "wts" / "T055"
            tip1 = self._commit_in_wt(wt, "app.py", "done\n", "feat: ship watch notify\n\nextra")

            snapshot = {
                "T055": {"status": "doing", "title": "Add notify support", "tip": tip1, "dirty": 0, "idle": 0},
            }
            changes = [
                {"id": "T055", "kind": "commits", "from": "0" * 40, "to": tip1, "text": "T055 新提交 1 个"},
                {"id": "T055", "kind": "ready", "from": "0" * 40, "to": tip1, "text": "T055 可审"},
                {"id": "T055", "kind": "stall", "from": None, "to": 1800, "text": "T055 已 30m 无活动"},
                {"id": "T055", "kind": "activity", "from": 0, "to": 1, "text": "T055 未提交改动 0 → 1"},
                {"id": "T055", "kind": "status", "from": "doing", "to": "review", "text": "T055 doing → review"},
            ]

            # Default: only ready
            sent_default: list[list[str]] = []
            count = watch_mod.notify_changes(
                changes, snapshot=snapshot, repo_root=repo,
                notify_on=None, platform="darwin",
                runner=lambda cmd: (sent_default.append(cmd), True)[1],
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(sent_default), 1)
            self.assertEqual(sent_default[0][-2], "atb · T055 可审")
            self.assertEqual(sent_default[0][-1], "Add notify support\nfeat: ship watch notify")

            # Filter: stall + activity only
            sent_filtered: list[list[str]] = []
            count2 = watch_mod.notify_changes(
                changes, snapshot=snapshot, repo_root=repo,
                notify_on={"stall", "activity"}, platform="darwin",
                runner=lambda cmd: (sent_filtered.append(cmd), True)[1],
            )
            self.assertEqual(count2, 2)
            self.assertEqual(
                [cmd[-2] for cmd in sent_filtered],
                ["atb · T055 停滞", "atb · T055 改动"],
            )

    def test_platform_branches(self):
        # macOS (darwin)
        mac_calls: list[list[str]] = []
        ok_mac = watch_mod.send_notification(
            "atb · T055 可审", "Title\nCommit",
            platform="darwin",
            runner=lambda cmd: (mac_calls.append(cmd), True)[1],
        )
        self.assertTrue(ok_mac)
        self.assertEqual(len(mac_calls), 1)
        self.assertEqual(mac_calls[0][0], "osascript")
        self.assertEqual(mac_calls[0][1], "-e")
        self.assertIn("display notification", mac_calls[0][2])
        self.assertEqual(mac_calls[0][3:], ["--", "atb · T055 可审", "Title\nCommit"])

        # Linux with notify-send available
        linux_calls: list[list[str]] = []
        ok_linux = watch_mod.send_notification(
            "atb · T055 可审", "Title\nCommit",
            platform="linux",
            which=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
            runner=lambda cmd: (linux_calls.append(cmd), True)[1],
        )
        self.assertTrue(ok_linux)
        self.assertEqual(linux_calls, [["notify-send", "--", "atb · T055 可审", "Title\nCommit"]])

        # Linux without notify-send -> skip silently
        linux_missing_calls: list[list[str]] = []
        ok_missing = watch_mod.send_notification(
            "atb · T055 可审", "Title\nCommit",
            platform="linux",
            which=lambda _name: None,
            runner=lambda cmd: (linux_missing_calls.append(cmd), True)[1],
        )
        self.assertFalse(ok_missing)
        self.assertEqual(linux_missing_calls, [])

        # Windows -> print only, no subprocess
        win_calls: list[list[str]] = []
        ok_win = watch_mod.send_notification(
            "atb · T055 可审", "Title\nCommit",
            platform="win32",
            runner=lambda cmd: (win_calls.append(cmd), True)[1],
        )
        self.assertFalse(ok_win)
        self.assertEqual(win_calls, [])

    def test_osascript_argument_safety_with_quotes_and_backslashes(self):
        tricky_title = (
            '-e Fix \'single\' "double" \\slash\\ '
            '" & do shell script "echo pwned" & "$(id)`uname`\x00'
        )
        tricky_commit = 'feat: handle \'a\', "b", and C:\\path\\to\\file'
        change = {"id": "T059", "kind": "ready", "from": "a" * 40, "to": "b" * 40, "text": "T059 可审"}
        ntitle, nbody = watch_mod.format_notification(
            change, task_title=tricky_title, commit_first_line=tricky_commit
        )
        cmd = watch_mod.build_notify_command(ntitle, nbody, platform="darwin")
        assert cmd is not None

        # Script is completely static; user text is NEVER interpolated into -e script.
        self.assertEqual(cmd[0], "osascript")
        self.assertEqual(cmd[1], "-e")
        script_arg = cmd[2]
        self.assertIn("on run argv", script_arg)
        self.assertIn("display notification (item 2 of argv) with title (item 1 of argv)", script_arg)
        self.assertNotIn("do shell script", script_arg)
        self.assertNotIn("single", script_arg)
        self.assertNotIn("double", script_arg)
        self.assertNotIn("C:\\path", script_arg)

        # "--" terminates osascript option parsing before untrusted argv entries.
        self.assertEqual(cmd[3], "--")
        self.assertEqual(cmd[4], "atb · T059 可审")
        self.assertNotIn("\x00", cmd[5])
        self.assertIn("'single'", cmd[5])
        self.assertIn('"double"', cmd[5])
        self.assertIn("\\slash\\", cmd[5])
        self.assertIn(tricky_commit, cmd[5])

    @mock.patch.dict(os.environ, ATB_LANG="zh")
    def test_cmd_watch_notify_cli_wiring_mocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._setup(base)
            tricky_title = 'Task with \'single\' "double" \\slash'
            self._write_sheet(repo, "T001", tricky_title)
            self.assertEqual(self._atb(repo, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"

            # Make task appear already stalled so watch exits immediately on stall.
            old = time.time() - 7200
            env = self._env(repo)
            env["GIT_AUTHOR_DATE"] = f"@{int(old)}"
            env["GIT_COMMITTER_DATE"] = f"@{int(old)}"
            subprocess.run(
                ["git", "commit", "--amend", "--allow-empty", "--no-edit"],
                cwd=str(wt), env=env, capture_output=True, text=True, check=True,
            )
            os.utime(wt / ".git", (old, old))

            prev_cwd = os.getcwd()
            try:
                os.chdir(repo)

                # 1. Invalid --notify-on fails fast without popping notifications.
                err_buf = io.StringIO()
                with mock.patch("agent_taskboard.watch.run_notify_command") as mock_run:
                    with redirect_stderr(err_buf):
                        rc = cli.main(["watch", "--notify", "--notify-on", "bogus"])
                self.assertNotEqual(rc, 0)
                mock_run.assert_not_called()

                # 2. --notify with default --notify-on=ready skips stall notification.
                out_buf = io.StringIO()
                with mock.patch("agent_taskboard.watch.run_notify_command") as mock_run:
                    with redirect_stdout(out_buf):
                        rc = cli.main(["watch", "--stall", "30", "--notify", "--timeout", "2"])
                self.assertEqual(rc, 0, out_buf.getvalue())
                self.assertIn("无活动", out_buf.getvalue())
                mock_run.assert_not_called()

                # 3. --notify --notify-on stall invokes centralized runner (mocked).
                captured: list[list[str]] = []
                out_buf2 = io.StringIO()
                with mock.patch("agent_taskboard.watch.sys.platform", "darwin"):
                    with mock.patch(
                        "agent_taskboard.watch.run_notify_command",
                        side_effect=lambda cmd: (captured.append(cmd), True)[1],
                    ):
                        with redirect_stdout(out_buf2):
                            rc = cli.main([
                                "watch", "--stall", "30", "--notify",
                                "--notify-on", "stall", "--timeout", "2",
                            ])
                self.assertEqual(rc, 0, out_buf2.getvalue())
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0][0], "osascript")
                self.assertEqual(captured[0][4], "atb · T001 停滞")
                self.assertIn(tricky_title, captured[0][5])

                # 4. New clean commit triggers ready + notification with --notify --json.
                captured_ready: list[list[str]] = []
                out_buf3 = io.StringIO()
                original_scan = cli._watch_scan
                scan_calls = {"n": 0}

                def fake_scan(repo_root, cfg, *, use_snapshot=True):
                    scan_calls["n"] += 1
                    if scan_calls["n"] == 2:
                        self._commit_in_wt(wt, "app.py", "updated\n", "feat: ready commit")
                    return original_scan(repo_root, cfg, use_snapshot=use_snapshot)

                with mock.patch("agent_taskboard.watch.sys.platform", "darwin"):
                    with mock.patch(
                        "agent_taskboard.watch.run_notify_command",
                        side_effect=lambda cmd: (captured_ready.append(cmd), True)[1],
                    ):
                        with mock.patch("agent_taskboard.cli._watch_scan", side_effect=fake_scan):
                            with mock.patch("agent_taskboard.cli.time.sleep", return_value=None):
                                with redirect_stdout(out_buf3):
                                    rc = cli.main(["watch", "--notify", "--json", "--timeout", "5"])
                self.assertEqual(rc, 0, out_buf3.getvalue())
                payload = json.loads(out_buf3.getvalue())
                self.assertTrue(payload["changed"])
                kinds = [c["kind"] for c in payload["changes"]]
                self.assertIn("ready", kinds)
                for change in payload["changes"]:
                    self.assertEqual(set(change), {"id", "kind", "from", "to", "text"})
                self.assertEqual(len(captured_ready), 1)
                self.assertEqual(captured_ready[0][4], "atb · T001 可审")
                self.assertEqual(
                    captured_ready[0][5],
                    f"{tricky_title}\nfeat: ready commit",
                )
            finally:
                os.chdir(prev_cwd)

    def test_run_notify_command_silent_degradation(self):
        # Missing binary (e.g. osascript/notify-send absent) degrades silently.
        with mock.patch(
            "agent_taskboard.watch.subprocess.run",
            side_effect=FileNotFoundError("osascript"),
        ) as m_run:
            self.assertFalse(watch_mod.run_notify_command(["osascript", "-e", "x"]))
        self.assertIs(m_run.call_args.kwargs["shell"], False)

        # Subprocess timeout degrades silently.
        with mock.patch(
            "agent_taskboard.watch.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["notify-send"], 5),
        ):
            self.assertFalse(watch_mod.run_notify_command(["notify-send", "--", "a", "b"]))

        # Non-zero exit code returns False without raising.
        with mock.patch(
            "agent_taskboard.watch.subprocess.run",
            return_value=subprocess.CompletedProcess(["osascript"], 1),
        ):
            self.assertFalse(watch_mod.run_notify_command(["osascript", "-e", "x"]))

    def test_watch_module_stays_lazy_on_build_parser(self):
        proc = subprocess.run(
            [
                sys.executable, "-c",
                "from agent_taskboard import cli; "
                "cli.build_parser(); "
                "assert isinstance(cli.watch, cli._LazyModule), type(cli.watch)",
            ],
            env=self._env(ROOT),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_notify_on_all_and_new_events(self):
        self.assertEqual(watch_mod.DEFAULT_NOTIFY_ON, "ready")
        for event in ("ready", "review", "stall", "test_fail", "activity"):
            self.assertIn(event, watch_mod.NOTIFY_EVENTS)

        self.assertEqual(watch_mod.parse_notify_on("all"), set(watch_mod.NOTIFY_EVENTS))
        self.assertEqual(watch_mod.parse_notify_on(" ALL "), set(watch_mod.NOTIFY_EVENTS))
        self.assertEqual(watch_mod.parse_notify_on("ready,all"), set(watch_mod.NOTIFY_EVENTS))
        self.assertEqual(
            watch_mod.parse_notify_on("review,test_fail"),
            {"review", "test_fail"},
        )
        with self.assertRaises(AtbError):
            watch_mod.parse_notify_on("all,bogus")

    def test_format_notification_review_and_test_fail_zh_and_en(self):
        review_change = {
            "id": "T080",
            "kind": "review",
            "from": "doing",
            "to": "review",
            "text": "T080 doing → review",
        }
        title_zh, body_zh = watch_mod.format_notification(
            review_change, task_title="Ship templates"
        )
        self.assertEqual(title_zh, "atb · T080 待审")
        self.assertEqual(body_zh, "Ship templates\nT080 doing → review")

        title_en, body_en = watch_mod.format_notification(
            review_change, task_title="Ship templates", lang="en"
        )
        self.assertEqual(title_en, "atb · T080 in review")
        self.assertEqual(body_en, "Ship templates\nT080 doing → review")

        # Empty detail falls back to clean localized default.
        _, body_zh_fallback = watch_mod.format_notification({"id": "T080", "kind": "review"})
        _, body_en_fallback = watch_mod.format_notification(
            {"id": "T080", "kind": "review"}, lang="en"
        )
        self.assertIn("review", body_zh_fallback)
        self.assertEqual(body_en_fallback, "Moved to review")

        fail_change = {
            "id": "T081",
            "kind": "test_fail",
            "from": "pass",
            "to": "fail",
            "text": "pytest exited with code 1",
        }
        fail_title_zh, fail_body_zh = watch_mod.format_notification(
            fail_change, task_title="Fix parser"
        )
        self.assertEqual(fail_title_zh, "atb · T081 测试失败")
        self.assertEqual(fail_body_zh, "Fix parser\npytest exited with code 1")

        fail_title_en, fail_body_en = watch_mod.format_notification(
            fail_change, task_title="Fix parser", lang="en"
        )
        self.assertEqual(fail_title_en, "atb · T081 test failed")
        self.assertEqual(fail_body_en, "Fix parser\npytest exited with code 1")

        _, fail_body_en_fallback = watch_mod.format_notification(
            {"id": "T081", "kind": "test_fail"}, lang="en"
        )
        self.assertEqual(fail_body_en_fallback, "Latest test run failed")

    def test_format_notification_en_all_kinds_and_notify_changes_all(self):
        cases = [
            (
                {"id": "T090", "kind": "ready", "text": "T090 可审"},
                {"task_title": "Add API", "commit_first_line": "feat: add endpoint"},
                "atb · T090 ready for review",
                "Add API\nfeat: add endpoint",
            ),
            (
                {"id": "T090", "kind": "stall", "text": "idle 45m"},
                {"task_title": "Add API"},
                "atb · T090 stalled",
                "Add API\nidle 45m",
            ),
            (
                {"id": "T090", "kind": "activity", "text": "2 dirty files"},
                {"task_title": "Add API"},
                "atb · T090 activity",
                "Add API\n2 dirty files",
            ),
            (
                {"id": "T090", "kind": "commits", "text": "1 new commit"},
                {"task_title": "Add API"},
                "atb · T090 update",
                "Add API\n1 new commit",
            ),
            (
                {"id": "", "kind": "other", "text": "board refreshed"},
                {},
                "atb",
                "board refreshed",
            ),
        ]
        for change, kwargs, expected_title, expected_body in cases:
            title, body = watch_mod.format_notification(change, lang="en", **kwargs)
            self.assertEqual(title, expected_title)
            self.assertEqual(body, expected_body)

        snapshot = {"T090": {"title": "Add API"}}
        changes = [
            {"id": "T090", "kind": "commits", "from": "a", "to": "b", "text": "1 commit"},
            {"id": "T090", "kind": "ready", "from": "a", "to": "b", "text": "ready"},
            {"id": "T090", "kind": "review", "from": "doing", "to": "review", "text": "doing → review"},
            {"id": "T090", "kind": "stall", "from": None, "to": 1800, "text": "idle 30m"},
            {"id": "T090", "kind": "test_fail", "from": "pass", "to": "fail", "text": "exit 1"},
            {"id": "T090", "kind": "activity", "from": 0, "to": 2, "text": "0 → 2"},
        ]
        sent: list[list[str]] = []
        count = watch_mod.notify_changes(
            changes,
            snapshot=snapshot,
            notify_on=watch_mod.parse_notify_on("all"),
            lang="en",
            platform="darwin",
            runner=lambda cmd: (sent.append(cmd), True)[1],
        )
        self.assertEqual(count, 5)
        self.assertEqual(
            [cmd[-2] for cmd in sent],
            [
                "atb · T090 ready for review",
                "atb · T090 in review",
                "atb · T090 stalled",
                "atb · T090 test failed",
                "atb · T090 activity",
            ],
        )


if __name__ == "__main__":
    unittest.main()
