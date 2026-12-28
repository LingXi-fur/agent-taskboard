"""Integration tests for task evidence, merge safety and linked checkouts."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_taskboard import checks, cli, config, gitops
from agent_taskboard.errors import AtbError, CheckError
from agent_taskboard.sheet import Sheet, dump

SRC = Path(__file__).resolve().parents[1] / "src"
PYTHON = f'"{Path(sys.executable).as_posix()}"'
WRITE_HOME = f'{PYTHON} -c "from pathlib import Path; (Path.home() / \'leak\').touch()"'


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        env = mock.patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "HOME": str(self.base), "USERPROFILE": str(self.base),
            "PYTHONPATH": str(SRC),
        })
        env.start()
        self.addCleanup(env.stop)
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.name", "tester")
        self.git(self.repo, "config", "user.email", "test@example.invalid")
        self.commit_file(self.repo, "src/app.py", "base")
        self.board = self.repo / ".taskboard"
        (self.board / "tasks").mkdir(parents=True)
        (self.board / "config.toml").write_text('worktree_root = "../tasks"\n', encoding="utf-8")
        self.cfg = config.load_config(self.repo)

    def git(self, cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=True,
        ).stdout.strip()

    def commit_file(self, cwd, name, text):
        path = cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
        self.git(cwd, "add", name)
        self.git(cwd, "commit", "-qm", text)
        return self.git(cwd, "rev-parse", "HEAD")

    def atb(self, *args, cwd=None, code=0):
        proc = subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=cwd or self.repo, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        self.assertEqual(proc.returncode, code, (args, proc.stdout, proc.stderr))
        return proc

    def start(self, tid="T001", test=f"{PYTHON} -c pass"):
        sheet = Sheet(
            id=tid, title=f"Task {tid}", agent="agent", status="todo",
            allow=["src/**"], test=test, body="\n## 验收\n\n- [ ] check\n",
        )
        (self.board / "tasks" / f"{tid}.md").write_text(dump(sheet), encoding="utf-8")
        self.atb("start", tid)
        return self.base / "tasks" / tid

    def evidence(self, tid="T001"):
        return checks.evaluate_test_evidence(self.repo, self.cfg, cli._load_task(self.repo, tid))

    def record(self, **fields):
        runs = self.board / "runs"
        runs.mkdir(exist_ok=True)
        with (runs / "T001.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"exit_code": 0, **fields}) + "\n")

    def assert_blocked(self, state):
        before = self.git(self.repo, "rev-parse", "main")
        step = "atb check T001 --test"
        for cmd in ("review", "pr"):
            data = json.loads(self.atb(cmd, "T001", "--json", "--lang", "en").stdout)
            self.assertFalse(data["ready"])
            self.assertEqual(data["test"]["state"], state)
            self.assertFalse(data["test"]["passed"])
            self.assertNotIn("record", data["test"])
            blocker = next(b for b in data["blockers"] if b["code"] == "test_not_passed")
            self.assertEqual(blocker["next_step"], step)
            self.assertIn(step, blocker["message"])
            self.assertIn(step, self.atb(cmd, "T001").stdout)
        row = json.loads(self.atb("status", "--json").stdout)["tasks"][0]
        self.assertFalse(row["ready"])
        self.assertIn(step, str(row["blockers"]))
        for flags in ((), ("--merge",)):
            self.assertIn(step, self.atb("done", "T001", *flags, code=1).stderr)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), before)
        self.assertEqual(cli._load_task(self.repo, "T001").status, "review")

    def test_new_commit_invalidates_pass_until_retested(self):
        wt = self.start()
        self.assertEqual(self.evidence()["state"], "missing")
        old = self.commit_file(wt, "src/app.py", "tested")
        self.atb("check", "T001", "--test")
        evidence = self.evidence()
        self.assertTrue(evidence["passed"])
        self.assertIsNone(evidence["next_step"])
        self.assertEqual(evidence["tested_head"], old)
        self.assertTrue(evidence["record"]["passed"])
        for key in ("dirty", "isolated", "home_writes"):
            self.assertIs(evidence["record"][key], False)
        new = self.commit_file(wt, "src/app.py", "untested")
        evidence = self.evidence()
        self.assertTrue(evidence["stale"])
        self.assertEqual(evidence["current_head"], new)
        self.assertEqual(evidence["commits_since"], 1)
        for token in (old[:7], new[:7], "1 commit"):
            self.assertIn(token, evidence["reason"])
        self.assert_blocked("stale")
        self.atb("check", "T001", "--test")
        self.assertTrue(json.loads(self.atb("pr", "T001", "--json").stdout)["ready"])
        self.atb("done", "T001", "--merge")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD^2"), new)

    def test_required_home_isolation_needs_explicit_true_even_on_matching_head(self):
        wt = self.start()
        head = self.git(wt, "rev-parse", "HEAD")
        self.cfg.isolate_home = True
        for fields in ({}, {"isolated": False}, {"isolated": 1}, {"isolated": "true"}):
            with self.subTest(fields=fields):
                self.record(head_sha=head, **fields)
                evidence = self.evidence()
                self.assertEqual(evidence["state"], "stale")
                self.assertFalse(evidence["passed"])
                self.assertEqual(evidence["reason"], "tests ran without HOME isolation")
        self.atb("check", "T001", "--test", "--isolate-home")
        evidence = self.evidence()
        self.assertIs(evidence["record"]["isolated"], True)
        self.assertTrue(evidence["passed"])

    def test_explicit_invalid_head_never_uses_fresh_legacy_timestamp(self):
        self.start()
        stamp = datetime.now(timezone.utc).isoformat()
        self.record(timestamp=stamp)
        self.assertTrue(self.evidence()["passed"])
        with mock.patch.object(gitops, "commit_time", side_effect=AssertionError):
            for head in (None, "", False, 123, [], {}, "abc1234", "x" * 40):
                with self.subTest(head=head):
                    self.record(timestamp=stamp, head_sha=head)
                    evidence = self.evidence()
                    self.assertEqual(evidence["state"], "stale")
                    self.assertEqual(evidence["reason"], "invalid tested HEAD")

    def test_home_write_blocks_successful_exit(self):
        wt = self.start(test=WRITE_HOME)
        self.commit_file(wt, "src/app.py", "change")
        self.atb("check", "T001", "--test", "--isolate-home", code=1)
        evidence = self.evidence()
        self.assertEqual(evidence["state"], "failed")
        self.assertTrue(evidence["home_writes"])
        self.assertIn("HOME", evidence["reason"])
        record = evidence["record"]
        self.assertEqual(record["exit_code"], 0)
        self.assertTrue(record["isolated"])
        self.assertFalse(record["passed"])
        self.assertIn("leak", record["home_files"])
        self.assert_blocked("failed")

    def test_batch_enforces_isolation_per_task(self):
        self.start(test=WRITE_HOME)
        self.start("T002")
        data = json.loads(self.atb("check", "--all", "--test", "--isolate-home",
                                   "--json", code=1).stdout)
        self.assertFalse(data["ok"])
        bad, good = data["tasks"]
        self.assertFalse(bad["ok"])
        self.assertTrue(bad["home_writes"])
        self.assertTrue(bad["test"]["home_writes"])
        self.assertEqual(bad["test"]["exit_code"], 0)
        self.assertTrue(good["ok"])
        self.assertFalse((self.base / "leak").exists())
        self.assertEqual(self.evidence()["state"], "failed")
        self.assertTrue(self.evidence("T002")["record"]["isolated"])
        self.assertTrue(self.evidence("T002")["passed"])

    def test_dirty_run_stays_stale_after_cleanup(self):
        wt = self.start()
        edit = wt / "src/local.py"
        edit.touch()
        self.atb("check", "T001", "--test")
        edit.unlink()
        evidence = self.evidence()
        self.assertTrue(evidence["record"]["dirty"])
        self.assertTrue(evidence["stale"])
        self.assertEqual(evidence["tested_head"], evidence["current_head"])

    def test_failure_precedes_staleness_and_legacy_grace_is_bounded(self):
        wt = self.start()
        tip = gitops.commit_time("HEAD", cwd=wt)
        for seconds, state in ((-1, "passed"), (0, "passed"), (2, "passed"), (3, "stale")):
            with self.subTest(age=seconds):
                stamp = datetime.fromtimestamp(tip - seconds, timezone.utc).isoformat()
                self.record(timestamp=stamp)
                self.assertEqual(self.evidence()["state"], state)
        for fields in ({"passed": False}, {"exit_code": 1}, {"home_writes": ["leak"]}):
            with self.subTest(fields=fields):
                self.record(head_sha="a" * 40, **fields)
                self.assertEqual(self.evidence()["state"], "failed")

    def test_recheck_immediately_before_merge_rejects_late_failure(self):
        wt = self.start()
        head = self.commit_file(wt, "src/app.py", "work")
        self.atb("check", "T001", "--test")
        self.atb("review", "T001")
        original = cli._done_readiness

        def late_failure(*args, **kwargs):
            decision = original(*args, **kwargs)
            self.assertFalse(decision[0])
            self.record(head_sha=head, passed=False)
            return decision

        with mock.patch.object(config, "find_repo_root", return_value=self.repo), \
             mock.patch.object(cli, "_done_readiness", side_effect=late_failure), \
             mock.patch.object(gitops, "merge_no_ff") as merge:
            with self.assertRaisesRegex(CheckError, "atb check T001 --test"):
                cli.cmd_done(cli.build_parser().parse_args(["done", "T001", "--merge"]))
            merge.assert_not_called()

    def test_conflicts_file_vs_directory_pending_then_committed(self):
        left = self.start()
        right = self.start("T002")
        self.commit_file(left, "src/foo", "file")
        directory = right / "src/foo"
        directory.mkdir()
        (directory / "bar.py").touch()
        pending = json.loads(self.atb("conflicts", "--json").stdout)
        self.assertEqual(pending["pending"], [{"a": "T001", "b": "T002", "files": ["src/foo"]}])
        self.assertFalse(pending["mergeable"])
        self.commit_file(right, "src/foo/bar.py", "nested")
        data = json.loads(self.atb("conflicts", "--json", code=1).stdout)
        self.assertEqual(len(data["conflicts"]), 1)
        self.assertIn("src/foo", " ".join(data["conflicts"][0]["files"]))
        self.assertFalse(data["pending"])
        self.assertFalse(data["mergeable"])

    def test_linked_checkout_uses_main_board_but_tests_in_task(self):
        wt = self.start(test=f'{PYTHON} -c "from pathlib import Path; print(Path.cwd().name)"')
        self.assertFalse((wt / ".taskboard").exists())
        self.commit_file(wt, "src/app.py", "task")
        cwd = wt / "src"
        self.atb("check", "T001", "--test", cwd=cwd)
        self.assertEqual(self.evidence()["record"]["output"].strip(), "T001")
        self.atb("note", "T001", "progress", cwd=cwd)
        self.assertIn("progress", self.atb("note", "T001").stdout)
        self.atb("sync", "T001", cwd=cwd)
        self.atb("diff", "T001", "--json", cwd=cwd)
        for cmd in ("review", "pr"):
            data = json.loads(self.atb(cmd, "T001", "--json", cwd=cwd).stdout)
            self.assertTrue(data["ready"], data["blockers"])
        self.assertTrue(json.loads(self.atb("status", "--json", cwd=cwd).stdout)["tasks"][0]["ready"])
        self.assertFalse((wt / ".taskboard").exists())

    def test_sync_rejects_unexpected_branch_in_all_modes(self):
        wt = self.start()
        before = self.git(wt, "rev-parse", "HEAD")
        self.git(wt, "switch", "-c", "unrelated")
        self.commit_file(self.repo, "src/app.py", "advance")
        for flags in (("T001",), ("T001", "--merge", "--json"), ("--all", "--json")):
            proc = self.atb("sync", *flags, code=1 if "--all" in flags else 2)
            self.assertIn("unrelated", proc.stderr + proc.stdout)
            self.assertEqual(self.git(wt, "rev-parse", "HEAD"), before)

    def test_sync_preserves_in_progress_operations_and_detached_head(self):
        wt = self.start()
        git_dir = Path(self.git(wt, "rev-parse", "--absolute-git-dir"))
        for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply"):
            marker = git_dir / name
            if name == "MERGE_HEAD":
                marker.touch()
            else:
                marker.mkdir()
            self.assertIn("in progress", self.atb("sync", "T001", code=2).stderr)
            self.assertTrue(marker.exists())
            if marker.is_file():
                marker.unlink()
            else:
                marker.rmdir()
        self.git(wt, "switch", "--detach")
        self.assertIn("detached HEAD", self.atb("sync", "T001", code=2).stderr)

    def test_task_header_must_match_filename(self):
        self.start()
        sheet = cli._load_task(self.repo, "T001")
        sheet.id = "T002"
        (self.board / "tasks/T001.md").write_text(dump(sheet), encoding="utf-8")
        with self.assertRaisesRegex(AtbError, "id mismatch"):
            cli._load_task(self.repo, "T001")
        self.atb("review", "T001", code=2)
        self.assertFalse((self.board / "tasks/T002.md").exists())


class TimeoutTests(unittest.TestCase):
    def test_timeout_stops_workers_holding_the_output_pipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "worker.py").write_text(
                "import time, signal\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "print('started', flush=True)\n"
                "time.sleep(6)\n"
                "print('survived', flush=True)\n", encoding="utf-8",
            )
            command = f'{PYTHON} -c "import sys, subprocess; subprocess.run([sys.executable, \'worker.py\'])"'
            result = cli._run_test(command, root, timeout=2)
            self.assertEqual(result["exit_code"], -1)
            self.assertIn("started", result["output"])
            self.assertIn("timeout", result["output"])
            self.assertNotIn("survived", result["output"])
            self.assertLess(result["duration"], 5, result)
