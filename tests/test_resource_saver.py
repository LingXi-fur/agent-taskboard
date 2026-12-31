"""Invariants for low-cost live reads. No wall-time performance thresholds."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from agent_taskboard import checks, cli, config, live, notes, records, runner, serve, sheet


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

    def test_overlapping_console_reads_share_git_but_not_pre_save_or_private_data(self):
        entered, joined, release = (threading.Event() for _ in range(3))

        class Joined(Future):
            def result(self, timeout=None):
                joined.set()
                return super().result(timeout=5)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            note_dir = root / ".taskboard/notes"
            note_dir.mkdir(parents=True)
            file = note_dir / "T001.jsonl"
            file.write_text('{"text":"first"}\n', encoding="utf-8")
            server = Mock(files={root: live.BoardFiles(root, 1)}, reads=live.ConcurrentReads(),
                          redact=False, read_only=False)
            server.running_tasks.return_value = []
            server.stream_probes.revision.return_value = 0
            server.summaries.revision.return_value = 0
            handler = Mock(server=server)
            handler._resolve_repo.return_value = (root, "alpha")
            handler._context.return_value = root, config.Config(), [], "alpha"

            def collect(*args, note_dir, **kwargs):
                note = serve._note_preview(note_dir, "T001")
                if not entered.is_set():
                    entered.set()
                    self.assertTrue(release.wait(5))
                return {"tasks": [], "note": note}

            def read():
                return serve._RequestHandler._live_tasks(handler, {"activity": ["paused"]})

            with (
                patch.object(live, "Future", Joined),
                patch.object(notes, "storage_root", return_value=root),
                patch.object(serve, "_payload_tasks", side_effect=collect) as git,
                patch.object(serve, "_other_worktree_count", return_value=0),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                try:
                    leader = pool.submit(read)
                    self.assertTrue(entered.wait(5))
                    follower = pool.submit(read)
                    self.assertTrue(joined.wait(5))
                    file.write_text('{"text":"after save"}\n', encoding="utf-8")
                    self.assertEqual(read()["note"]["text"], "after save")
                    server.redact = True
                    self.assertIsNone(read()["note"])
                finally:
                    release.set()
                self.assertEqual(leader.result(5)["note"]["text"], "first")
                self.assertEqual(follower.result(5), leader.result(5))
                self.assertEqual(git.call_count, 3)

    def test_probe_reuses_registered_heads_and_tracks_unchecked_branches(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = config.Config(repo_root=root, target="main", worktree_root="worktrees")
            active = [sheet.Sheet("T001", "live", "review", branch="work")]
            (root / "worktrees/T001").mkdir(parents=True)
            worktrees = [{"branch": "main", "head": "1"}, {"branch": "work", "head": "2"}]
            refs = {"main": {"tip": "1"}, "work": {"tip": "2"}}

            def probe():
                return serve._worktree_checksum(root, cfg, active)

            with (
                patch.object(serve.gitops, "worktree_list", return_value=worktrees) as listing,
                patch.object(serve.gitops, "branch_snapshot", return_value=refs) as scan,
                patch.object(serve.gitops, "uncommitted_entries", return_value=[]) as dirty,
            ):
                first = probe()
                self.assertEqual(first, probe())
                worktrees[1]["head"] = "3"
                self.assertNotEqual(first, probe())
                self.assertEqual(listing.call_count, 3)
                self.assertEqual(dirty.call_count, 3)
                scan.assert_not_called()
                worktrees.pop()
                before = probe()
                refs["work"]["tip"] = "4"
                self.assertNotEqual(before, probe())
                worktrees.clear()
                before = probe()
                refs["main"]["tip"] = "5"
                self.assertNotEqual(before, probe())
                self.assertEqual(scan.call_count, 4)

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

    def test_new_subscriber_resamples_after_a_save_inside_the_shared_window(self):
        with tempfile.TemporaryDirectory() as path, patch.object(live, "time") as clock:
            root = Path(path)
            notes_dir = root / ".taskboard/notes"
            notes_dir.mkdir(parents=True)
            note = notes_dir / "T001.jsonl"
            files = live.BoardFiles(root, poll=1)
            encode = Mock(side_effect=note.read_bytes)
            clock.monotonic.return_value = 5
            note.write_bytes(b"first")
            self.assertEqual(files.sample(notes_dir, encode)[1], b"first")
            # No clock tick. A new reader still sees the newer edit and
            # updates the bytes shared by existing readers.
            note.write_bytes(b"just saved")
            self.assertEqual(files.sample(notes_dir, encode, fresh=True)[1], b"just saved")
            self.assertEqual(files.sample(notes_dir, encode)[1], b"just saved")
            self.assertEqual(files.sample(notes_dir, encode, fresh=True)[1], b"just saved")
            self.assertEqual(encode.call_count, 2)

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


class BoundedRecordTests(unittest.TestCase):
    def test_only_suffix_is_read_and_utf8_characters_and_newlines_survive(self):
        class CountedBytes(io.BytesIO):
            count = 0

            def read(self, n=-1):
                if n < 0:
                    raise AssertionError("unbounded read")
                self.count += n
                return super().read(n)

        content = ("中😀\r\né\rfinal\n" * 4096).encode("utf-8")
        with patch.object(records, "local_record", return_value=True):
            for limit in (1, 5, 63, 8192):
                log = CountedBytes(content)
                with patch.object(Path, "open", return_value=log):
                    tail = records.log_tail(Path("test"), limit)
                expected = content.decode().replace("\r\n", "\n").replace("\r", "\n")
                self.assertEqual(tail, expected[-limit:])
                self.assertLessEqual(log.count, 4 * (limit + 1))
            stream = CountedBytes(b'{"unused":1}\n' * 4096 + b'{"exit_code":0}\n')
            with patch.object(records, "_open_record", return_value=stream):
                self.assertEqual(checks.last_test_result(Path("."), "T001"), "ok")
            self.assertEqual(stream.count, 8192)

    def test_receipt_boundary_blank_lines_and_malformed_last_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".taskboard/runs/T001.jsonl"
            path.parent.mkdir(parents=True)
            first = b'{"exit_code":0}\n'
            for size in (1, 8175, 8192, 17429):
                obj = {"exit_code": 1, "message": "😀" * size}
                final = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                path.write_bytes(first + final + b"\r\n" + b" \r\n" * 3000)
                self.assertEqual(checks.last_test_record(root, "T001"), obj)
                self.assertEqual(checks.last_test_result(root, "T001"), "fail")
            for bad in (b"\xff", b"[1]", b"null", b'{"exit_code":'):
                path.write_bytes(first + bad)
                self.assertIsNone(checks.last_test_result(root, "T001"))
            path.write_bytes(b"\n \t\r\n")
            self.assertIsNone(checks.last_test_record(root, "T001"))

    def test_agent_log_and_metadata_keep_only_requested_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = runner.agent_runs_dir(root)
            runs.mkdir(parents=True)
            (runs / "T001-agent.jsonl").write_bytes(b'{"exit_code":1}\n{"exit_code":0}\n')
            (runs / "T001-agent.log").write_bytes(b"abc\xff\r\n" + "验证✅".encode())
            data = runner.read_last_run_log(root, "T001", max_chars=5)
            self.assertEqual(data["log_tail"], "�\n验证✅")
            self.assertEqual(data["last_run"]["exit_code"], 0)
            self.assertEqual(runner.read_last_run_log(root, "T001", max_chars=0)["log_tail"], "")

    def test_preview_matches_history_despite_late_notes_and_timestamp_ties(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ".taskboard/notes"
            folder.mkdir(parents=True)
            path = folder / "T001.jsonl"
            path.write_text(
                '{"text":"old","timestamp":"2"}\n'
                'not JSON\n{"text":"new","timestamp":"2"}\n'
                '{"text":"older","timestamp":"1"}\n', encoding="utf-8",
            )
            self.assertEqual(notes.latest_note(path), notes.read_notes_file(path)[-1])
            self.assertEqual(serve._note_preview(folder, "T001")["text"], "new")


if __name__ == "__main__":
    unittest.main()
