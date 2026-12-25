"""Invariants for low-cost live reads. No wall-time performance thresholds."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from agent_taskboard import checks, cli, config, live, serve, sheet


class SharedReadTests(unittest.TestCase):
    def test_same_work_shared_only_while_pending_and_error_does_not_poison_next_read(self):
        group = live.ConcurrentReads()
        entered = threading.Event()
        linked = threading.Event()
        release = threading.Event()

        class Joinable(Future):
            def result(self, timeout=None):
                linked.set()
                return super().result(timeout=5)

        def first():
            entered.set()
            release.wait(5)
            raise ValueError("unavailable")

        with patch.object(live, "Future", Joinable), ThreadPoolExecutor(max_workers=2) as pool:
            try:
                leader = pool.submit(group.run, ("alpha", "sessions"), first)
                self.assertTrue(entered.wait(5))
                follower = pool.submit(group.run, ("alpha", "sessions"), lambda: "duplicate")
                self.assertTrue(linked.wait(5))
                self.assertEqual(group.run(("beta", "sessions"), lambda: "beta"), "beta")
            finally:
                release.set()
            for f in (leader, follower):
                with self.assertRaises(ValueError):
                    f.result(5)
        self.assertEqual(group.run(("alpha", "sessions"), lambda: "fresh"), "fresh")

    def test_identical_probes_back_off_and_change_restores_fast_polling(self):
        root = Path("repo")
        cache = live.LiveSummaries(ttl=1, max_ttl=4)
        clock = Mock()
        count = 0
        version = "one"

        def collect():
            nonlocal count
            count += 1
            return {"tip": version}

        # Complete each short worker deterministically. No sleeps or global
        # changes to the monotonic clock used by threading itself.
        workers = []
        spawn = threading.Thread

        def launch(**kw):
            workers.append(spawn(**kw))
            return workers[-1]

        def sample(now, expected):
            clock.monotonic.return_value = now
            cache.get(root, "git", (), collect)
            workers[-1].join(timeout=5)
            self.assertFalse(workers[-1].is_alive())
            self.assertEqual(count, expected)

        with patch.object(live, "time", clock), patch.object(live.threading, "Thread", launch):
            sample(0, 1)
            sample(1, 2)
            sample(2, 2)
            sample(3, 3)
            sample(6, 3)
            sample(7, 4)
            version = "two"
            sample(10, 4)
            sample(11, 5)
            self.assertEqual(cache.revision(root), 2)
            sample(12, 6)

    def test_sheet_cache_isolated_and_invalidated_on_replace_delete_and_recreate(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            files = live.BoardFiles(root, poll=1)
            task = root / ".taskboard/tasks/T001.md"
            task.parent.mkdir(parents=True)
            task.write_text(sheet.dump(sheet.Sheet(id="T001", title="A", status="todo")), encoding="utf-8")
            stamp = task.stat()
            read = Mock(wraps=serve._sheets)
            files.sheets(read)[0].allow.append("leak")
            self.assertEqual(files.sheets(read)[0].allow, [])
            self.assertEqual(read.call_count, 1)
            new = task.with_suffix(".tmp")
            new.write_text(task.read_text(encoding="utf-8").replace('"A"', '"B"'), encoding="utf-8")
            os.utime(new, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            new.replace(task)
            self.assertEqual(files.sheets(read)[0].title, "B")
            task.unlink()
            self.assertEqual(files.sheets(read), [])
            task.write_text(sheet.dump(sheet.Sheet(id="T002", title="Wrong id", status="todo")), encoding="utf-8")
            self.assertEqual(files.sheets(read), [])

    def test_one_sample_across_tabs_and_no_reuse_after_privacy_change(self):
        with tempfile.TemporaryDirectory() as path, patch.object(live, "time") as clock:
            root = Path(path)
            files = live.BoardFiles(root, poll=1)
            notes = root / ".taskboard/notes"
            notes.mkdir(parents=True)
            encode = Mock(return_value=b"private")
            clock.monotonic.return_value = 1
            original = files.sample(notes, encode)
            for _ in range(5):
                self.assertEqual(files.sample(notes, encode), original)
            encode.assert_called_once()
            (notes / "T001.jsonl").write_bytes(b"new")
            clock.monotonic.return_value = 2
            changed = files.sample(notes, encode)
            self.assertNotEqual(changed[0], original[0])
            self.assertEqual(encode.call_count, 2)
            self.assertEqual(files.sample(None, lambda: b"safe")[1], b"safe")
            runs = root / ".taskboard/runs"
            runs.mkdir()
            (runs / "T001.jsonl").write_bytes(b"receipt")
            clock.monotonic.return_value = 3
            before, wire = files.sample(None, lambda: self.fail("test receipt re-encoded sheet"))
            self.assertEqual(wire, b"safe")
            self.assertTrue(before[-1])

    def test_single_task_pairs_and_drift_match_full_scan(self):
        cfg = config.Config()
        tasks = [
            sheet.Sheet(id=f"T00{i}", title="a", status="doing", branch=f"test-{i}", base="base")
            for i in range(1, 5)
        ]
        changes = {t.id: (["app.py"], ["work.py"]) for t in tasks}
        with (
            patch.object(checks.gitops, "merge_tree_conflicts", return_value=["app.py"]) as probe,
            patch.object(checks.gitops, "rev_parse", return_value="tip"),
            patch.object(checks.gitops, "changed_files", return_value=["app.py"]) as diff,
        ):
            whole = checks.compute_conflicts(tasks, cfg, Path("."), changes=changes)
            self.assertEqual(probe.call_count, 6)
            self.assertEqual(diff.call_count, 1)
            for t in tasks:
                probe.reset_mock()
                result = checks.compute_conflicts(tasks, cfg, Path("."), changes=changes, focus=t.id)
                self.assertEqual(probe.call_count, 3)
                self.assertEqual(cli._conflicts_for(t.id, result), cli._conflicts_for(t.id, whole))
                self.assertEqual(cli._pending_for(t.id, result), cli._pending_for(t.id, whole))

    def test_serve_flag_is_opt_in_and_explicitly_for_boards(self):
        parser = cli.build_parser()
        self.assertFalse(parser.parse_args(["serve"]).low_resource)
        self.assertTrue(parser.parse_args(["serve", "--low-resource"]).low_resource)
        args = parser.parse_args(["serve", "--observe", "--low-resource"])
        with self.assertRaisesRegex(serve.AtbError, "requires a task board"):
            cli.cmd_serve(args)


if __name__ == "__main__":
    unittest.main()
