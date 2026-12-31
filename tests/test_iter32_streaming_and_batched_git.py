"""Git protocol, output parity and process budgets for history and board readers."""

from __future__ import annotations

import argparse
import gc
import io
import json
import os
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
import warnings
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_taskboard import checks, cli, config, doctor, gitops, history, peer_review, pr, sheet, standup, workspace


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=True, encoding="utf-8",
    ).stdout.strip()


def commit(root, message):
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)


def git_commands(spawn):
    return [call.args[0][1:] for call in spawn.call_args_list if call.args[0][0] == "git"]


class TempRepo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.root = Path(tmp).resolve() / "test repo"
        cls.root.mkdir()
        env = gitops.worktree_env()
        env.update(
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, HOME=tmp,
            GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="t@example.invalid",
        )
        cls.enterClassContext(patch.dict(os.environ, env, clear=True))
        git(cls.root, "init", "-q", "-b", "main")
        git(cls.root, "config", "core.autocrlf", "false")
        cls.enterClassContext(warnings.catch_warnings())
        warnings.simplefilter("error", ResourceWarning)

    def setUp(self):
        errors = []
        self.enterContext(patch.object(sys, "unraisablehook", lambda exc: errors.append(repr(exc.exc_value))))

        def assert_no_unraisable():
            gc.collect()
            self.assertEqual(errors, [])

        self.addCleanup(assert_no_unraisable)


class GitStreams(TempRepo):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        root = cls.root
        (root / "old file").write_bytes(b"renamed\n")
        (root / "gone").write_bytes(b"remove\nme\n")
        commit(root, "initial")
        cls.base = git(root, "rev-parse", "HEAD")
        (root / "old file").rename(root / "新 [name] #.txt")
        (root / "gone").unlink()
        (root / "empty").write_bytes(b"")
        (root / "binary").write_bytes(b"\x00\xff\r\n" * 50000)
        (root / "added").write_bytes(b"one\ntwo\n")
        commit(root, "mixed changes")

    def test_batch_drains_skipped_objects_and_deduplicates(self):
        name = "HEAD:新 [name] #.txt"
        specs = [name, "HEAD:missing with spaces", "HEAD", "HEAD^{tree}", "HEAD:binary",
                 "HEAD:added", name, "HEAD:empty", "-bad", "HEAD:a\nb"]
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            result = gitops.cat_file_batch(iter(specs), self.root, max_bytes=8)
        self.assertEqual(git_commands(spawn), [["cat-file", "--batch"]])
        self.assertEqual(list(result), list(dict.fromkeys(specs)))
        self.assertEqual(result, {
            **dict.fromkeys(specs), name: b"renamed\n", "HEAD:added": b"one\ntwo\n", "HEAD:empty": b"",
        })
        self.assertEqual(gitops.cat_file_batch(["HEAD:binary"], self.root)["HEAD:binary"],
                         b"\x00\xff\r\n" * 50000)
        self.assertEqual(gitops.cat_file_batch(["HEAD:added", "HEAD:empty"], self.root, max_bytes=-1),
                         {"HEAD:added": None, "HEAD:empty": b""})

    def test_invalid_specs_and_broken_repo(self):
        invalid = ["", "-p", None, 3, *("x" + chr(n) for n in [*range(32), 127] if n != 9)]
        with patch.object(subprocess, "Popen") as spawn:
            self.assertEqual(gitops.cat_file_batch(invalid), dict.fromkeys(invalid))
            spawn.assert_not_called()
        for cwd in (self.root.parent, self.root / "absent"):
            self.assertEqual(gitops.cat_file_batch(["HEAD:x", "HEAD:y"], cwd),
                             {"HEAD:x": None, "HEAD:y": None})

    def test_short_reads_and_aborted_streams_close_pipes(self):
        class ShortReads(io.BytesIO):
            def read(self, size):
                return super().read(min(2, size))

        header = b"a" * 64 + b" blob 3\r\n"
        for tail in (b"", header + b"x", header + b"abc", header + b"abc!", BrokenPipeError()):
            with self.subTest(tail=tail):
                proc = MagicMock()
                proc.__enter__.return_value = proc
                proc.stdin = MagicMock()
                if isinstance(tail, Exception):
                    proc.stdin.flush.side_effect = [None, tail]
                    proc.stdin.close.side_effect = tail
                    tail = b""
                proc.stdout = ShortReads(header + b"abc\n" + tail)
                with patch.object(subprocess, "Popen", return_value=proc):
                    data = gitops.cat_file_batch(["a", "a", "-x", "b", "c"])
                self.assertEqual(data, {"a": b"abc", "-x": None, "b": None, "c": None})
                self.assertEqual([c.args[0] for c in proc.stdin.write.call_args_list], [b"a\n", b"b\n"])
                proc.stdin.close.assert_called_once()
                self.assertTrue(proc.stdout.closed)
                proc.kill.assert_called_once()
                proc.wait.assert_called_once()

    def test_tab_surrogate_and_prefix_keep_stream_in_sync(self):
        # Keep TAB out of both the filesystem and Git for Windows' index validation.
        oid = git(self.root, "rev-parse", "HEAD:added")
        tree = subprocess.run(
            ["git", "mktree", "-z"], cwd=self.root, check=True, capture_output=True,
            input=f"100644 blob {oid}\ta\tb\0".encode("utf-8"),
        ).stdout.decode("ascii").strip()
        revision = git(self.root, "commit-tree", tree, "-m", "tab path")
        tab = f"{revision}:a\tb"
        specs = [tab, "HEAD:\ud800", "HEAD:binary", tab]
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            self.assertEqual(list(gitops.iter_cat_file_batch(
                specs, self.root, max_bytes=8, prefix_on_oversize=3,
            )), [(tab, b"one\ntwo\n"), (specs[1], None), ("HEAD:binary", b"\0\xff\r"),
                 (tab, b"one\ntwo\n")])
        self.assertEqual(git_commands(spawn), [["cat-file", "--batch"]])

    def test_bad_headers_and_skipped_object_trailers_abort_before_next_request(self):
        oid = b"a" * 40
        good = oid + b" blob 0\n\n"
        for bad in (b"bad\n", b"wrong missing\n", oid + b" other 0\n\n",
                    *(oid + b" " + kind + b" 1\nx!" for kind in (b"blob", b"commit", b"tree", b"tag"))):
            for prefix in (0, 1):
                with self.subTest(bad=bad, prefix=prefix):
                    proc = MagicMock()
                    proc.__enter__.return_value = proc
                    proc.stdout = io.BytesIO(bad + good)
                    with patch.object(subprocess, "Popen", return_value=proc):
                        stream = gitops.iter_cat_file_batch(["a", "b"], max_bytes=0, prefix_on_oversize=prefix)
                        self.assertEqual(next(stream), ("a", None))
                        proc.kill.assert_called_once()
                        proc.wait.assert_called_once()
                        self.assertEqual(list(stream), [("b", None)])
                    proc.stdin.write.assert_called_once_with(b"a\n")
                    self.assertTrue(proc.stdout.closed)

        proc = MagicMock()
        proc.__enter__.return_value = proc
        proc.stdout = io.BytesIO(b"x y missing\nb ambiguous\nc excluded\n" + good)
        with patch.object(subprocess, "Popen", return_value=proc):
            self.assertEqual(gitops.cat_file_batch(["x y", "b", "c", "d"]),
                             {"x y": None, "b": None, "c": None, "d": b""})

    def test_batch_is_lazy_and_reaps_on_early_close(self):
        def requests():
            yield "a"
            self.fail("prefetched another object")

        proc = MagicMock()
        proc.__enter__.return_value = proc
        proc.stdout = io.BytesIO(b"a" * 40 + b" blob 1\nx\n")
        with patch.object(subprocess, "Popen", return_value=proc):
            stream = gitops.iter_cat_file_batch(requests())
            self.assertEqual(next(stream), ("a", b"x"))
            stream.close()
        proc.kill.assert_called_once()
        proc.wait.assert_called_once()
        self.assertTrue(proc.stdout.closed)

    def test_frontmatter_obeys_fences_limit_and_batch_framing(self):
        def frame(blob):
            return b"a" * 40 + b" blob %d\n" % len(blob) + blob + b"\n"

        valid = b"+++\r\n#x\r\n+++\r\n"
        blobs = [b"\xef\xbb\xbf" + valid + b"body\xff", b"+++\n+++",
                 b"+++\n+++\r", b"+++\r\r\n+++\n", b"+++\n+++\r\r\n",
                 b"+++\n#123456\n+++\n", b"+++\n+++BAD\n", valid]
        specs = [str(i) for i in range(len(blobs))]
        for chunk in (1, 2, 7, 65536):
            proc = MagicMock()
            proc.__enter__.return_value = proc
            proc.stdout = io.BytesIO(b"".join(map(frame, blobs)))
            with patch.object(subprocess, "Popen", return_value=proc) as spawn, patch.object(gitops, "_CHUNK", chunk):
                result = gitops.iter_cat_file_frontmatter(specs, max_header_bytes=len(valid))
                self.assertEqual([raw for _, raw in result],
                                 [valid, b"+++\n+++", b"+++\n+++\r", None, None, None, None, valid])
                self.assertEqual(git_commands(spawn), [["cat-file", "--batch"]])
        for blob in (valid + b"body", b"invalid"):
            proc = MagicMock()
            proc.__enter__.return_value = proc
            proc.stdout = io.BytesIO(frame(blob)[:-1] + b"!" + frame(valid))
            with patch.object(subprocess, "Popen", return_value=proc):
                self.assertEqual(list(gitops.iter_cat_file_frontmatter(["a", "b"])), [("a", None), ("b", None)])
            proc.stdin.write.assert_called_once_with(b"a\n")
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()

    def test_reject_truncated_or_malformed_numstat(self):
        for raw, reason in ((b"1\t2\ttrunc", "truncated"), (b"x\t2\tfile\0", "malformed"),
                            (b"-1\t2\ta\0", "malformed"), (b"1_0\t2\tb\0", "malformed"),
                            (b"1\t+2\tc\0", "malformed"), (b"1\t 2\td\0", "malformed"),
                            (b"1\t2\t\0\0b\0", "malformed"), (b"1\t2\t\0a\0\0", "malformed"),
                            (b"1\tx\tfile\0", "malformed"), (b"1\t2\t\0old\0new", "truncated")):
            proc = MagicMock()
            proc.__enter__.return_value = proc
            proc.stdout = io.BytesIO(raw)
            proc.wait.return_value = 0
            with self.subTest(raw=raw), patch.object(subprocess, "Popen", return_value=proc):
                with self.assertRaisesRegex(gitops.GitError, reason + " git diff --numstat output"):
                    gitops.structured_diffstat(self.base, "HEAD", self.root)
            self.assertTrue(proc.stdout.closed)
            proc.wait.assert_called_once()

    def test_exact_branch_names_and_verified_case_alias(self):
        raw = b"bad\xff\t" + self.base.encode("ascii") + b"\nmain\t" + self.base.encode("ascii") + b"\nx\t123\n"
        for answer in (self.base, "invalid"):
            with patch.object(gitops, "_run", side_effect=[
                subprocess.CompletedProcess([], 0, raw),
                subprocess.CompletedProcess([], 0, f"{answer} refs/heads/MAIN\n"),
            ]) as run:
                tips = gitops.local_branch_oids(["x", "main", "MAIN", "main ", "-bad", "", "a\tb"], self.root)
            self.assertEqual(tips, {"x": None, "main": self.base, "MAIN": self.base if answer == self.base else None,
                                    "main ": None, "-bad": None, "": None, "a\tb": None})
            self.assertEqual(run.call_count, 2)
            self.assertTrue(run.call_args_list[0].kwargs["raw"])
            self.assertEqual(run.call_args.args[0], ["show-ref", "--verify", "--", "refs/heads/MAIN"])
        with patch.object(gitops, "_run", side_effect=OSError("offline")):
            self.assertIsNone(gitops.local_branch_oids(["main"], self.root)["main"])

    def test_literal_detached_branch_needs_one_symbolic_ref(self):
        wt = self.root.parent / "literal"
        git(self.root, "worktree", "add", "-qb", "(detached)", str(wt), "main")
        with patch.object(gitops, "current_branch", wraps=gitops.current_branch) as current:
            self.assertEqual(gitops.uncommitted_entries_and_branch(self.root)[1], "main")
            current.assert_not_called()
            _, branch, oid = gitops.uncommitted_entries_and_branch(wt)
            self.assertEqual((branch, oid), ("(detached)", git(wt, "rev-parse", "HEAD")))
            current.assert_called_once_with(cwd=wt)

    def test_case_variants_require_a_git_verified_oid(self):
        other = git(self.root, "rev-parse", "HEAD")
        raw = f"Main\t{other}\nmain\t{self.base}\n".encode("utf-8")
        for answer, expected in ((self.base, ("main", self.base)), (other, ("Main", other)), ("a" * 40, None)):
            with patch.object(gitops, "_run", side_effect=[
                subprocess.CompletedProcess([], 0, raw),
                subprocess.CompletedProcess([], 0, f"{answer} refs/heads/MAIN\n"),
            ]):
                self.assertEqual(gitops.local_branch_refs(["main", "MAIN"], self.root),
                                 {"main": ("main", self.base), "MAIN": expected})

    def test_local_target_is_a_literal_branch_only(self):
        tip = git(self.root, "rev-parse", "HEAD")
        branches = {"main": {"tip": tip}}
        with patch.object(gitops, "_run") as run:
            for name in ("main", "refs/heads/main"):
                self.assertEqual(checks.resolve_snapshot_local_branch(name, branches, self.root), ("main", tip))
            for name in ("", "-x", "refs/heads/-x", "bad\x85", "no-such-branch", "main~1"):
                self.assertIsNone(checks.resolve_snapshot_local_branch(name, branches, self.root))
            run.assert_not_called()
        with patch.object(gitops, "_run", wraps=gitops._run) as run:
            self.assertEqual(gitops.resolve_local_branch("main", self.root), tip)
            run.assert_called_once_with(["show-ref", "--verify", "--hash", "--", "refs/heads/main"],
                                        cwd=self.root, check=False)
        with patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as refs:
            self.assertEqual(gitops.resolve_local_branch("refs/heads/main", self.root), tip)
            refs.assert_called_once_with(("main", "refs/heads/main"), self.root)
        self.assertIsNone(gitops.resolve_local_branch("refs/heads/main", self.root, allow_full_ref=False))
        with patch.object(gitops, "_run") as run:
            for name in (None, 123, "", "-x", "refs/heads/", "refs/heads/-x", "a\0b", "a\nb", "a\x7f", "a\x85"):
                self.assertIsNone(gitops.resolve_local_branch(name, self.root))
            run.assert_not_called()
        for name in ("main~1", "refs/heads/main^0", "HEAD", tip):
            self.assertIsNone(gitops.resolve_local_branch(name, self.root))
        with patch.object(gitops, "_run", return_value=subprocess.CompletedProcess([], 0, tip + "\nextra\n")):
            self.assertIsNone(gitops.resolve_local_branch("main", self.root))

    def test_same_oid_packed_and_loose_case_alias_is_ambiguous(self):
        git(self.root, "branch", "Task-5", self.base)
        git(self.root, "pack-refs", "--all")
        git(self.root, "update-ref", "refs/heads/task-5", self.base)
        names = ["Task-5", "task-5", "TASK-5"]
        expected = {"Task-5": ("Task-5", self.base), "task-5": ("task-5", self.base), "TASK-5": None}
        self.assertEqual(gitops.local_branch_refs(names, self.root), expected)
        # Exercise successful alias verification even on case-sensitive filesystems.
        original = gitops._run

        def verified(args, **kwargs):
            if args[0] == "show-ref":
                return subprocess.CompletedProcess(args, 0, f"{self.base} refs/heads/TASK-5\n")
            return original(args, **kwargs)

        with patch.object(gitops, "_run", side_effect=verified):
            self.assertEqual(gitops.local_branch_refs(names, self.root), expected)

    def test_numstat_wrappers_preserve_renames_binary_and_totals(self):
        with patch.object(gitops, "_CHUNK", 2):
            data = gitops.structured_diffstat(self.base, "HEAD", self.root)
        rows = {item["path"]: item for item in data["files"]}
        self.assertEqual(data["totals"], {"files": 5, "insertions": 2, "deletions": 2})
        self.assertEqual(rows["新 [name] #.txt"], {
            "path": "新 [name] #.txt", "old_path": "old file",
            "insertions": 0, "deletions": 0, "binary": False,
        })
        self.assertEqual(rows["binary"], {
            "path": "binary", "insertions": None, "deletions": None, "binary": True,
        })
        self.assertEqual(rows["added"]["insertions"], 2)
        self.assertEqual(rows["gone"]["deletions"], 2)
        for wrapper in (cli._structured_diffstat, pr._structured_diffstat):
            self.assertEqual(wrapper(self.base, "main", self.root), data)
            with self.assertRaisesRegex(gitops.GitError, "git diff --numstat failed"):
                wrapper("no-such-ref", "main", self.root)

    def test_numstat_preserves_control_bytes_even_on_windows(self):
        proc = MagicMock()
        proc.wait.return_value = 0
        proc.__enter__.return_value = proc
        proc.stdout = io.BytesIO(b"1\t2\tx\ry\n\xff\0")
        with patch.object(subprocess, "Popen", return_value=proc):
            data = gitops.structured_diffstat(self.base, "HEAD", self.root)
        self.assertEqual(data["files"][0]["path"], "x\ry\n\ufffd")
        self.assertTrue(proc.stdout.closed)
        proc.wait.assert_called_once()

    def test_stopping_log_reader_and_rejecting_failed_diff(self):
        proc = MagicMock(stdin=None)
        proc.__enter__.return_value = proc
        proc.stdout = io.StringIO("first\nsecond\n")
        with patch.object(subprocess, "Popen", return_value=proc):
            lines = gitops.log_lines([], self.root)
            self.assertEqual(next(lines), "first")
            lines.close()
        self.assertTrue(proc.stdout.closed)
        proc.kill.assert_called_once()
        proc.wait.assert_called_once()

        proc.stdout = io.BytesIO(b"1\t0\tpartial\0")
        proc.wait.return_value = 1
        with patch.object(subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(gitops.GitError, "git diff --numstat failed"):
                gitops.structured_diffstat(self.base, "HEAD", self.root)
        self.assertTrue(proc.stdout.closed)


class TaskHistory(TempRepo):
    def test_failed_logs_discard_partial_events(self):
        def failed_fields(*args):
            yield from ("__COMMIT__\nfull\tshort\t1", "\nfile")
            raise gitops.GitError("partial log")

        def failed_log(*args):
            yield from ("__COMMIT__", "full\tshort\t1", "file", "full\tshort\t1\ta b\tMerge worker")
            raise gitops.GitError("partial log")

        with (
            patch.object(gitops, "log_fields", failed_fields),
            patch.object(gitops, "log_lines", failed_log),
            patch.object(gitops, "local_branch_refs", return_value={"main": ("main", "a")}),
        ):
            self.assertEqual(history._status_events(self.root, "T001"), ([], 0, None, None))
            cfg = config.Config(repo_root=self.root)
            self.assertEqual(history._merge_events(self.root, cfg, "T001", "worker"), [])

    def test_commit_blocks(self):
        raw = ("__COMMIT__\n\na\tb\t1\n\n x \nignored\n__COMMIT__\ninvalid\ny\n"
               "__COMMIT__\nd\te\tbad\nz\n__COMMIT__\npartial\n__COMMIT__\nf\tg\t2\nw")
        expected = [("a", "b", 1, "x"), ("f", "g", 2, "w")]
        self.assertEqual(history._parse_commit_list(raw), expected)
        self.assertEqual(list(history._iter_commit_list(iter(raw.splitlines()))), expected)

    def test_marker_is_a_whole_line_even_at_eof(self):
        raw = "__COMMIT__\r\na\tb\t1\r\nfile__COMMIT__\r\n__COMMIT__\nd\te\t2\n__COMMIT__"
        expected = [("a", "b", 1, "file__COMMIT__")]
        self.assertEqual(history._parse_commit_list(raw), expected)
        self.assertEqual(list(history._iter_commit_list(io.StringIO(raw))), expected)

    def test_history_peak_memory_does_not_scale_with_blob_count(self):
        task = sheet.Sheet(id="T020", title="large", status="doing")
        path = self.root / ".taskboard" / "tasks" / "T020.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = b"x" * (256 * 1024)
        peaks = []
        for i in range(24):
            path.write_bytes(sheet.dump(task).encode("utf-8") + body + str(i).encode("ascii"))
            commit(self.root, f"large {i}")
            if i in (2, 23):
                tracemalloc.start()
                try:
                    self.assertEqual(history._status_events(self.root, task.id), ([], 0, None, "doing"))
                    peaks.append(tracemalloc.get_traced_memory()[1])
                finally:
                    tracemalloc.stop()
        self.assertLess(peaks[1], peaks[0] + 512 * 1024, peaks)
        self.assertLess(peaks[1], 2 * 1024 * 1024, peaks)

    def test_unavailable_latest_blob_does_not_reuse_exact_64k_revision(self):
        task = sheet.Sheet(id="T024", title="exact", status="doing", branch="worker")
        raw = sheet.dump(task).encode("utf-8").ljust(64 * 1024, b"x")
        fields = ["__COMMIT__\nnew\tnew\t2", "\nfile", "__COMMIT__\nold\told\t1", "\nfile"]

        def unavailable(specs, **kwargs):
            for spec in specs:
                yield spec, None if spec == "new:file" else raw

        with (patch.object(gitops, "log_fields", return_value=iter(fields)),
              patch.object(gitops, "iter_cat_file_frontmatter", unavailable)):
            self.assertEqual(history._status_events(self.root, task.id), ([], 1, "worker", None))

    def test_large_sheet_and_corrupt_latest_commit(self):
        cfg = config.Config(repo_root=self.root)
        task = sheet.Sheet(id="T021", title="large", status="review", branch="large-task")
        path = self.root / ".taskboard" / "tasks" / "T021.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        sibling = path.with_name("T023.md")
        sibling.write_text(sheet.dump(replace(task, id="T023", status="todo")), encoding="utf-8")
        commit(self.root, "similar sheet")
        path.write_text(sheet.dump(task), encoding="utf-8")
        commit(self.root, "review")
        task.status = "done"
        path.write_bytes(sheet.dump(task).encode("utf-8") + b"x" * (4 * 1024 * 1024))
        commit(self.root, "large body")
        tip = git(self.root, "rev-parse", "--short", "HEAD")
        data = history.collect_task_history(self.root, cfg, task)
        self.assertEqual(data["parse_errors"], 0)
        self.assertEqual([(e["commit"], e["to"]) for e in data["events"]], [(tip, "done")])

        task.status = "doing"
        for bad in (b"broken", b"+++\n# " + b"x" * (4 * 1024 * 1024) + b"\n+++\n"):
            path.write_bytes(bad)
            commit(self.root, "broken header")
        path.write_text(sheet.dump(task), encoding="utf-8")
        data = history.collect_task_history(self.root, cfg, task)
        self.assertEqual(data["parse_errors"], 2)
        self.assertEqual([e["commit"] for e in data["events"]], [tip])
        self.assertIsNone(history._status_events(self.root, task.id)[-1])

    def test_full_target_ref_and_false_target_tag(self):
        cfg = config.Config(repo_root=self.root, target="refs/heads/main")
        git(self.root, "commit", "--allow-empty", "-qm", "Merge temporary-branch")
        git(self.root, "tag", "refs/heads/false-target")
        self.assertEqual(len(history._merge_events(self.root, cfg, "T022", "temporary-branch")), 1)
        self.assertEqual(history._merge_events(
            self.root, replace(cfg, target="false-target"), "T022", "temporary-branch"), [])
        with patch.object(gitops, "local_branch_refs", side_effect=OSError("offline")):
            self.assertEqual(history._merge_events(self.root, cfg, "T022", "temporary-branch"), [])

    def test_constant_process_count_and_deleted_branch(self):
        root = self.root
        cfg = config.Config(repo_root=root)
        path = root / ".taskboard" / "tasks" / "T001.md"
        path.parent.mkdir(parents=True)
        task = sheet.Sheet(id="T001", title="历史", status="todo")
        counts = []
        for i in range(1, 13):
            task.status = "todo" if i == 1 else "doing" if i < 9 else "review"
            task.branch = "worker" if 2 <= i < 12 else ""
            task.body = f"\nRevision {i}\n"
            path.write_text("broken" if i == 6 else sheet.dump(task), encoding="utf-8")
            commit(root, f"revision {i}")
            if i == 12:
                git(root, "checkout", "-qb", "worker")
                git(root, "commit", "--allow-empty", "-qm", "feature")
                git(root, "checkout", "-q", "main")
                git(root, "merge", "--no-ff", "-qm", "Merge worker", "worker")
                git(root, "branch", "-d", "worker")
            if i in (3, 12):
                with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
                    data = history.collect_task_history(root, cfg, task)
                commands = git_commands(spawn)
                counts.append(len(commands))
                self.assertEqual([c[0] for c in commands], ["log", "cat-file", "for-each-ref", "log"])
                self.assertEqual(commands[1][1], "--batch")
                self.assertEqual(commands[2][-1], "refs/heads")
        self.assertEqual(counts, [4, 4])
        self.assertEqual(data["parse_errors"], 1)
        self.assertEqual(data["branch"], "worker")
        self.assertEqual([(e["from"], e["to"]) for e in data["events"] if e["kind"] == "status"],
                         [("todo", "doing"), ("doing", "review")])
        self.assertEqual([e["branch"] for e in data["events"] if e["kind"] == "merge"], ["worker"])
        self.assertEqual(history._merge_events(root, replace(cfg, target="missing"), task.id, None), [])


class HistoryRegressions(TempRepo):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "core.autocrlf", "false")
        self.path = self.root / ".taskboard" / "tasks" / "T001.md"
        self.path.parent.mkdir(parents=True)
        (self.path.parent.parent / "config.toml").write_text('target = "main"\n', encoding="utf-8")

    def revision(self, status, *, task_id="T001", branch="", extra="", body="", path=None):
        task = sheet.Sheet(id=task_id, title="history", status=status, branch=branch, body=body)
        raw = sheet.dump(task).replace("+++\n", "+++\n" + extra, 1)
        (path or self.path).write_bytes(raw.encode("utf-8"))
        commit(self.root, status)
        return task

    def assert_history(self, task, states, errors=0, branch=""):
        data = history.collect_task_history(self.root, config.Config(repo_root=self.root), task)
        self.assertEqual((data["parse_errors"], data["branch"]), (errors, branch))
        self.assertEqual([(e["from"], e["to"]) for e in data["events"]], list(zip(states, states[1:])))
        self.assertNotIn("uncommitted", [e["commit"] for e in data["events"]])

    def test_full_target_history_rejects_collisions_and_finds_literal_only_merge(self):
        cfg = config.Config(repo_root=self.root, target="refs/heads/main")
        task = self.revision("review", branch="refs/heads/worker")
        git(self.root, "branch", "worker")
        git(self.root, "switch", "-qc", task.branch)
        git(self.root, "commit", "--allow-empty", "-qm", "feature")
        tip = git(self.root, "rev-parse", "HEAD")
        git(self.root, "switch", "-q", "main")
        # The subject identifies the task for target_merges. Only the literal
        # second parent identifies it for _merge_events.
        git(self.root, "merge", "--no-ff", "-qm", "Integrate (T001)", tip)
        merge = git(self.root, "rev-parse", "HEAD")
        git(self.root, "branch", cfg.target, "HEAD")
        with patch.object(gitops, "log_lines", wraps=gitops.log_lines) as log:
            self.assertEqual(history._merge_events(self.root, cfg, task.id, task.branch), [])
            self.assertEqual(history.target_merges(self.root, cfg, [task]), {})
            log.assert_not_called()

        git(self.root, "branch", "-m", "main", "original")
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            data = history.collect_task_history(self.root, cfg, task)
        commands = git_commands(spawn)
        self.assertEqual([c[0] for c in commands], ["log", "cat-file", "for-each-ref", "log"])
        self.assertIn(merge, commands[-1])
        event, = [e for e in data["events"] if e["kind"] == "merge"]
        self.assertEqual(event["commit"], git(self.root, "rev-parse", "--short", merge))
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            self.assertEqual(history.target_merges(self.root, cfg, [task])[task.id][0], merge)
        self.assertEqual([c[0] for c in git_commands(spawn)], ["for-each-ref", "log"])

    def test_long_valid_header_with_oversized_body(self):
        self.revision("todo")
        self.revision("doing")
        self.revision("review", extra="#" + "x" * (71 * 1024) + "\n", body="x" * 4_300_000)
        self.assert_history(self.revision("done"), ["todo", "doing", "review", "done"])

    def test_complete_header_one_byte_above_four_mib_and_explicit_cap(self):
        states = ["todo", "doing", "review", "rework", "done"]
        for status in states[:2]:
            self.revision(status)
        limit = 4 * 1024 * 1024
        for status, size in zip(states[2:], (72_000, limit, limit + 1)):
            task = sheet.Sheet(id="T001", title="history", status=status)
            base = sheet.dump(task).encode("utf-8")
            header = base[:4] + b"#" + b"x" * (size - len(base) - 2) + b"\n" + base[4:]
            self.assertEqual(len(header), size)
            self.path.write_bytes(header + b"x" * 4_250_000)
            commit(self.root, status)
        self.assert_history(task, states)
        specs = [f"{rev}:.taskboard/tasks/T001.md" for rev in ("HEAD", "HEAD~1", "HEAD~2")]
        capped = gitops.iter_cat_file_frontmatter(specs, self.root, max_header_bytes=limit)
        self.assertEqual([len(raw) if raw else None for _, raw in capped], [None, limit, 72_000])
        self.assertEqual(list(gitops.iter_cat_file_frontmatter(specs[:1], self.root)), [(specs[0], header)])

    def test_non_utf8_header_rejected_but_body_is_opaque(self):
        self.revision("todo")
        task = sheet.Sheet(id="T001", title="history", status="doing", branch="origin")
        self.path.write_bytes(sheet.dump(task).encode("utf-8") + b"\xff")
        commit(self.root, "binary body")
        bad = sheet.dump(replace(task, status="done", branch="bogus")).encode("utf-8")
        self.path.write_bytes(bad.replace(b"history", b"hist\xffry"))
        commit(self.root, "binary header")
        self.path.write_text(sheet.dump(task), encoding="utf-8")
        self.assert_history(replace(task, branch=""), ["todo", "doing"], errors=1, branch="origin")
        self.assertIsNone(history._status_events(self.root, task.id)[-1])

    def test_wrong_id_in_confirmed_pre_rename_path(self):
        source = self.path.with_name("source.md")
        self.revision("todo", path=source, branch="origin")
        self.revision("review", path=source, task_id="T002", branch="bogus")
        self.revision("doing", path=source)
        source.rename(self.path)
        self.revision("review")
        self.assert_history(self.revision("done"), ["todo", "doing", "review", "done"], errors=1, branch="origin")

    def test_literal_utf8_path_with_both_quote_path_settings(self):
        source = self.path.with_name("历史.md")
        self.revision("todo", path=source, branch="origin")
        self.revision("doing", path=source)
        source.rename(self.path)
        self.revision("review")
        task = self.revision("done")
        for setting in ("true", "false"):
            git(self.root, "config", "core.quotePath", setting)
            with self.subTest(setting=setting), patch.object(gitops, "_CHUNK", 7):
                self.assert_history(task, ["todo", "doing", "review", "done"], branch="origin")
        fields = ["__COMMIT__\nfull\tshort\t1", "\n 历史.md "]
        self.assertEqual(list(history._status_paths(fields)), [("full", "short", 1, " 历史.md ")])

    def test_truncated_prefix_is_not_a_closing_fence(self):
        self.revision("doing")
        task = self.revision("review")
        raw = sheet.dump(replace(task, status="done", branch="bogus")).removesuffix("+++\n")
        prefix = (raw.encode("utf-8") + b"#").ljust(65536 - 4, b"x") + b"\n+++"
        self.assertEqual(len(prefix), 65536)
        self.path.write_bytes(prefix + b"BAD\n" + b"x" * (4 * 1024 * 1024))
        commit(self.root, "broken fence")
        self.path.write_text(sheet.dump(task), encoding="utf-8")
        self.assert_history(task, ["doing", "review"], errors=1)

    def test_wrong_id_at_same_path_skips_only_that_revision(self):
        self.revision("todo")
        self.revision("doing", branch="worker")
        self.revision("review", task_id="T002", branch="bogus")
        task = self.revision("done")
        self.assert_history(task, ["todo", "doing", "done"], errors=1, branch="worker")
        self.revision("review", task_id="T002")
        self.path.write_text(sheet.dump(replace(task, status="doing")), encoding="utf-8")
        self.assert_history(replace(task, status="doing"), ["todo", "doing", "done"], errors=2, branch="worker")

    def test_follow_stops_at_renamed_other_task(self):
        source = self.path.with_name("T002.md")
        body = "shared text\n" * 100
        self.revision("doing", task_id="T002", branch="other", path=source, body=body)
        source.rename(self.path)
        self.revision("todo", body=body)
        task = self.revision("review", body=body)
        paths = git(self.root, "log", "--follow", "--name-only", "--format=", "--", ".taskboard/tasks/T001.md")
        self.assertIn(".taskboard/tasks/T002.md", paths.splitlines())
        self.assert_history(task, ["todo", "review"])

    def test_follow_stops_at_copied_other_task(self):
        source = self.path.with_name("T002.md")
        body = "shared text\n" * 100
        self.revision("doing", task_id="T002", branch="other", path=source, body=body)
        self.revision("todo", body=body)
        task = self.revision("review", body=body)
        self.assertTrue(source.exists())
        self.assert_history(task, ["todo", "review"])

    def test_log_survives_integer_limit_and_deep_toml(self):
        self.revision("todo")
        self.revision("review", extra="bad = " + "9" * 4500 + "\n")
        self.revision("doing")
        self.revision("review", extra="bad = " + "[" * 550 + "0" + "]" * 550 + "\n")
        self.revision("done")
        output = io.StringIO()
        with patch.object(config, "find_board_root", return_value=self.root), redirect_stdout(output):
            self.assertEqual(cli.main(["log", "T001", "--json"]), 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["parse_errors"], 2)
        self.assertEqual([(e["from"], e["to"]) for e in data["events"]], [("todo", "doing"), ("doing", "done")])


class BoardReaders(TempRepo):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        root = cls.root
        for name in ("main.txt", "pair.txt"):
            (root / name).write_bytes(b"base\n")
        commit(root, "base")
        cls.base = git(root, "rev-parse", "HEAD")
        board = root / ".taskboard"
        (board / "tasks").mkdir(parents=True)
        (board / "config.toml").write_text(
            'worktree_root = "../tasks"\ntest = ""\nsessions = false\n', encoding="utf-8",
        )
        cls.cfg = config.load_config(root)
        for n, paths in enumerate([("main.txt", "pair.txt"), ("pair.txt",), ("ok.txt",), ()], 1):
            task = sheet.Sheet(
                id=f"T{n:03d}", branch=f"task-{n}", agent="codex", title=f"任务 {n}",
                base=cls.base, status="review" if n <= 3 else "doing", allow=["*.txt"],
            )
            wt = checks.resolve_worktree(cls.cfg, task)
            git(root, "worktree", "add", "-qb", task.branch, str(wt), "main")
            for name in paths:
                (wt / name).write_bytes(f"task {n}\n".encode("utf-8"))
            if paths:
                commit(wt, task.title)
            if n == 1:
                git(wt, "checkout", "-qb", "wrong")
            elif n == 2:
                git(wt, "checkout", "-q", "--detach")
            (board / "tasks" / f"{task.id}.md").write_text(sheet.dump(task), encoding="utf-8")
        (root / "main.txt").write_bytes(b"target\n")
        commit(root, "move target")
        cls.sheets = cli._load_tasks(root)
        cls.branches = cli._branch_snapshot(cls.cfg, root, ahead_behind=True)
        cls.target = cls.branches["main"]["tip"]
        cls.has_counts = "ahead" in cls.branches["task-4"]
        cls.target_pairs = sorted((cls.target, cls.branches[s.branch]["tip"]) for s in cls.sheets[:3])

        with patch.object(gitops, "merge_tree_conflicts", wraps=gitops.merge_tree_conflicts) as single:
            gitops.merge_tree_pairs(cls.target_pairs, root)
            cls.has_stdin = not single.called

    def assert_shared_checks(self, compute, pairs, current_branch):
        current_branch.assert_called_once_with(cwd=checks.resolve_worktree(self.cfg, self.sheets[1]))
        compute.assert_called_once()
        kwargs = compute.call_args.kwargs
        self.assertEqual(kwargs["target_tip"], self.target)
        self.assertEqual(kwargs["branches"], self.branches)
        self.assertEqual(kwargs["changes"], {
            "T001": (["main.txt", "pair.txt"], []), "T002": (["pair.txt"], []),
            "T003": (["ok.txt"], []), "T004": ([], []),
        })
        self.assertEqual(pairs.call_count, 2)  # target reviews, then active task pairs
        self.assertEqual(pairs.call_args_list[0].args[0], self.target_pairs)
        self.assertEqual(len(pairs.call_args_list[1].args[0]), 6)

    def test_live_rows_match_single_probes(self):
        expected = [cli._task_board_row(s, self.cfg, self.root, lang="en") for s in self.sheets]
        with (
            patch.object(gitops, "current_branch", wraps=gitops.current_branch) as current,
            patch.object(gitops, "merge_tree_pairs", wraps=gitops.merge_tree_pairs) as pairs,
            patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as compute,
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn,
        ):
            rows, conflicts = cli._build_board_rows(self.sheets, self.cfg, self.root, lang="en", live=True)
        self.assert_shared_checks(compute, pairs, current)
        self.assertEqual([r["ready"] for r in rows], [False, False, True, None])
        self.assertEqual([r["blockers"] for r in rows], [r["blockers"] for r in expected])
        self.assertIn("wrong", str(rows[0]["blockers"]))
        self.assertIn("main.txt", str(rows[0]["blockers"]))
        self.assertIn("detached HEAD", str(rows[1]["blockers"]))
        self.assertEqual(conflicts["conflicts"], [{"a": "T001", "b": "T002", "files": ["pair.txt"]}])
        self.assertEqual(conflicts["drift"], [{"task": "T001", "files": ["main.txt"]}])
        commands = git_commands(spawn)
        self.assertEqual(sum(c[0] == "rev-parse" for c in commands), 1, commands)
        self.assertFalse(any(c[0] == "show-ref" for c in commands))
        self.assertEqual(sum(c[0] == "for-each-ref" for c in commands), 2 if self.has_counts else 3)
        self.assertEqual(sum("status" in c for c in commands), 4)
        if self.has_counts:
            self.assertEqual(sum(c[0] == "diff" for c in commands), 4)  # three tips and drift
        self.assertEqual(sum("--stdin" in c for c in commands), 2)
        self.assertEqual(sum(c[0] == "merge-tree" for c in commands), 2 if self.has_stdin else 11)

    def test_board_reuses_conflicts_and_renders_html(self):
        out = self.root.parent / "board.html"
        args = argparse.Namespace(lang="en", stall=10, html=out)
        with (
            patch.object(config, "find_board_root", return_value=self.root),
            patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as compute,
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.cmd_board(args), 0)
        compute.assert_called_once()
        self.assertEqual(len(compute.call_args.kwargs["changes"]), 4)
        commands = git_commands(spawn)
        budget = (16 if self.has_counts else 32) + (0 if self.has_stdin else 9)
        self.assertLessEqual(len(commands), budget, commands)
        self.assertEqual(sum("status" in c for c in commands), 4)
        self.assertEqual(sum(c[0] == "for-each-ref" for c in commands), 2 if self.has_counts else 3)
        html = out.read_text(encoding="utf-8")
        for part in ('class="ready-ok"', 'class="ready-bad"', "pair.txt", "main.txt", "doctor_fail"):
            self.assertIn(part, html)

    def test_status_retries_only_missing_target_probes(self):
        original = gitops.merge_tree_pairs

        def fail_target_batch(pairs, root):
            if pairs == self.target_pairs:
                raise gitops.GitError("batch unavailable")
            return original(pairs, root)

        out = io.StringIO()
        with (
            patch.object(config, "find_board_root", return_value=self.root),
            patch.object(gitops, "merge_tree_pairs", side_effect=fail_target_batch),
            patch.object(gitops, "merge_tree_conflicts", wraps=gitops.merge_tree_conflicts) as single,
            redirect_stdout(out),
        ):
            self.assertEqual(cli.cmd_status(argparse.Namespace(json=True, lang="en")), 0)
        self.assertEqual([c.args for c in single.call_args_list if c.args[0] == self.target], self.target_pairs)
        rows = json.loads(out.getvalue())["tasks"]
        self.assertEqual([r["ready"] for r in rows], [False, False, True, None])
        self.assertIn("main.txt", str(rows[0]["blockers"]))

    def test_board_no_active_and_one_doing(self):
        with patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as compute:
            rows, conflicts = cli._build_board_rows([], self.cfg, self.root, need_conflicts=True)
            self.assertEqual(rows, [])
            self.assertEqual(conflicts, dict(conflicts=[], mergeable=[], pending=[], drift=[], errors=[]))
            compute.assert_not_called()
            cli._build_board_rows(self.sheets[-1:], self.cfg, self.root, need_conflicts=True)
            compute.assert_called_once()

    def test_no_review_needs_no_extra_target_resolution(self):
        tasks = self.sheets[-1:]
        with (patch.object(gitops, "resolve_target_commit", wraps=gitops.resolve_target_commit) as resolve,
              patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as verify):
            cli._build_board_rows(tasks, self.cfg, self.root)
            self.assertEqual(resolve.call_count, 1)  # Initial ahead/behind snapshot only.
            resolve.reset_mock()
            with patch.object(workspace, "_load_repo_sheets", return_value=tasks):
                result = workspace.collect_workspace_summary([workspace.WorkspaceRepo("repo", self.root, True)])
            self.assertEqual(result["repos"][0]["doing"], 1)
            self.assertEqual(resolve.call_count, 1)
            verify.assert_not_called()

    def test_workspace_summary_uses_one_snapshot(self):
        with (
            patch.object(gitops, "current_branch", wraps=gitops.current_branch) as current,
            patch.object(gitops, "merge_tree_pairs", wraps=gitops.merge_tree_pairs) as pairs,
            patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as compute,
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn,
        ):
            result = workspace.collect_workspace_summary([workspace.WorkspaceRepo("repo", self.root, True)])
        self.assert_shared_checks(compute, pairs, current)
        self.assertEqual([result["totals"][key] for key in ("active", "review", "ready", "blocked", "conflicts")],
                         [4, 3, 1, 2, 2])
        commands = git_commands(spawn)
        self.assertEqual(sum(c[0] == "rev-parse" for c in commands), 1, commands)
        self.assertFalse(any(c[0] == "show-ref" for c in commands))
        self.assertEqual(sum(c[0] == "for-each-ref" for c in commands), 2 if self.has_counts else 3)
        self.assertEqual(sum("status" in c for c in commands), 4)
        if self.has_counts:
            self.assertEqual(sum(c[0] == "diff" for c in commands), 4)

    def test_peer_batch_and_single_fallback_have_identical_text(self):
        tasks = self.sheets[:3]
        for lang, clean, conflict in (("en", "clean", "CONFLICT (main.txt)"), ("zh", "无冲突", "有冲突（main.txt）")):
            with patch.object(gitops, "merge_tree_pairs", wraps=gitops.merge_tree_pairs) as pairs:
                text = peer_review.build_peer_review(tasks, self.cfg, self.root, lang=lang)
            pairs.assert_called_once_with(self.target_pairs, self.root)
            self.assertIn(clean, text)
            self.assertIn(conflict, text)
            with patch.object(gitops, "merge_tree_pairs", side_effect=gitops.GitError("unsupported")):
                self.assertEqual(peer_review.build_peer_review(tasks, self.cfg, self.root, lang=lang), text)

    def test_verdict_errors_are_not_clean_or_retried(self):
        task = self.sheets[2]
        kwargs = dict(branches=self.branches, target_merge_verdict=gitops.GitError("probe failed"))
        with patch.object(gitops, "merge_tree_conflicts") as single:
            row = cli._task_board_row(task, self.cfg, self.root, **kwargs)
            peer = peer_review.collect_task_entry(task, self.cfg, self.root, **kwargs)
            single.assert_not_called()
        self.assertFalse(row["ready"])
        self.assertIn("probe failed", str(row["blockers"]))
        self.assertEqual(peer["conflict_error"], "probe failed")

    def test_zero_ahead_requires_matching_target_and_live_git_directory(self):
        task = self.sheets[-1]
        entry = dict(self.branches[task.branch], ahead=0, behind=1, target_tip=self.base)
        branches = {**self.branches, task.branch: entry}
        with patch.object(gitops, "changed_files", wraps=gitops.changed_files) as diff:
            cli._task_board_row(task, self.cfg, self.root, branches)
            diff.assert_called_once_with(self.target, entry["tip"], cwd=self.root)
        nested = replace(self.sheets[2], extra={"worktree": ".taskboard/tasks"})
        with patch.object(gitops, "uncommitted_entries_and_branch") as status:
            row = cli._task_board_row(nested, self.cfg, self.root, branches)
            self.assertTrue(row["missing"])
            status.assert_not_called()

    def test_oserror_batch_and_single_probes_never_retry_or_claim_clean(self):
        for pairs in (self.target_pairs, self.target_pairs[:1]):
            with patch.object(gitops, "_run", side_effect=OSError("no descriptors")) as run:
                verdicts = gitops.merge_tree_pairs(pairs, self.root)
            self.assertEqual(list(verdicts), pairs)
            self.assertTrue(all(isinstance(v, gitops.GitError) for v in verdicts.values()))
            run.assert_called_once()

        task = self.sheets[2]
        with (patch.object(gitops, "merge_tree_pairs", side_effect=OSError("no descriptors")),
              patch.object(gitops, "merge_tree_conflicts", side_effect=OSError("unexpected retry")) as single):
            rows, conflicts = cli._build_board_rows(self.sheets, self.cfg, self.root, lang="en")
            self.assertFalse(rows[2]["ready"])
            self.assertIn("no descriptors", str(rows[2]["blockers"]))
            self.assertEqual(len(conflicts["errors"]), 6)
            self.assertFalse(conflicts["mergeable"])
            text = peer_review.build_peer_review([task], self.cfg, self.root, lang="en")
            self.assertIn("no descriptors", text)
            totals = workspace.collect_workspace_summary([workspace.WorkspaceRepo("repo", self.root, True)])["totals"]
            self.assertEqual((totals["ready"], totals["blocked"]), (0, 3))
            single.assert_not_called()

        with patch.object(gitops, "merge_tree_conflicts", side_effect=OSError("offline")):
            self.assertFalse(cli._task_board_row(task, self.cfg, self.root, self.branches)["ready"])
            peer = peer_review.collect_task_entry(task, self.cfg, self.root, branches=self.branches)
            self.assertEqual(peer["conflict_error"], "offline")
            payload = pr.build_pr(self.root, self.cfg, task)
            self.assertFalse(payload["ready"])
            self.assertFalse(payload["merge"]["clean"])
            self.assertEqual(payload["merge"]["error"], "offline")
            changes = {s.id: (["same"], []) for s in self.sheets[:2]}
            result = checks.compute_conflicts(self.sheets[:2], self.cfg, self.root, changes=changes)
            self.assertEqual(result["errors"], [{"tasks": ["T001", "T002"], "message": "offline"}])

    def test_independent_legacy_git_capabilities(self):
        original = gitops._run
        for no_counts, no_stdin in ((True, False), (False, True), (True, True)):
            def legacy(args, *rest, **kwargs):
                if no_counts and args[0] == "for-each-ref" and "ahead-behind:" in args[1]:
                    raise gitops.GitError("unsupported ahead-behind")
                if no_stdin and args[0] == "merge-tree" and "--stdin" in args:
                    return subprocess.CompletedProcess(args, 129, "", "unknown option")
                return original(args, *rest, **kwargs)

            with self.subTest(counts=no_counts, stdin=no_stdin), patch.object(gitops, "_run", side_effect=legacy) as run:
                rows, conflicts = cli._build_board_rows(self.sheets, self.cfg, self.root)
                self.assertEqual([r["ready"] for r in rows], [False, False, True, None])
                self.assertEqual(conflicts["conflicts"], [{"a": "T001", "b": "T002", "files": ["pair.txt"]}])
                commands = [c.args[0] for c in run.call_args_list]
                self.assertEqual(sum(c[0] == "for-each-ref" for c in commands),
                                 3 if no_counts or not self.has_counts else 2)
                self.assertEqual(sum(c[0] == "merge-tree" and "--stdin" not in c for c in commands),
                                 9 if no_stdin or not self.has_stdin else 0)

    def test_stale_branch_snapshot_blocks_board_and_workspace(self):
        task = self.sheets[2]
        stale = {**self.branches, task.branch: dict(self.branches[task.branch], tip=self.base)}
        row = cli._task_board_row(task, self.cfg, self.root, stale, target_merge_verdict=[])
        self.assertFalse(row["ready"])
        self.assertIn("worktree HEAD differs", str(row["blockers"]))
        with patch.object(workspace, "_branch_snapshot", return_value=stale):
            totals = workspace.collect_workspace_summary([workspace.WorkspaceRepo("repo", self.root, True)])["totals"]
        self.assertEqual((totals["ready"], totals["blocked"]), (0, 3))

    @contextmanager
    def advancing_main(self, probe, *, twice=False):
        original = getattr(gitops, probe)
        tips = []

        def advance(*args, **kwargs):
            if probe == "merge_tree_pairs" and (not args[0] or args[0][0][0] != (tips[-1] if tips else self.target)):
                return original(*args, **kwargs)  # Ignore task-vs-task comparisons.
            if not tips or (twice and len(tips) == 1):
                path = "unrelated.txt" if twice and not tips else "ok.txt"
                (self.root / path).write_bytes(f"main {len(tips)}\n".encode("utf-8"))
                commit(self.root, "advance main")
                tips.append(git(self.root, "rev-parse", "main"))
            return original(*args, **kwargs)

        try:
            with patch.object(gitops, probe, side_effect=advance):
                yield tips
        finally:
            git(self.root, "switch", "-qC", "main", self.target)

    @contextmanager
    def advancing_task(self, module, probe, *, twice=False):
        """Advance a disposable review checkout after the reader has pinned its inputs."""
        task = replace(self.sheets[2], id="T081", branch="worker")
        wt = checks.resolve_worktree(self.cfg, task)
        git(self.root, "worktree", "add", "-qb", task.branch, str(wt), "task-3")
        original = getattr(module, probe)
        paths = ["ok.txt", "main.txt"] if twice else ["main.txt"]
        timestamp = int(self.branches["task-3"]["committer_time"]) + 600

        def advance(*args, **kwargs):
            result = original(*args, **kwargs)
            if paths and (probe != "stale_fields" or args[0].id == task.id):
                (wt / paths.pop(0)).write_bytes(b"worker change\n")
                with patch.dict(os.environ, GIT_COMMITTER_DATE=f"@{timestamp} +0000"):
                    commit(wt, "advance worker")
            return result

        try:
            with patch.object(module, probe, side_effect=advance):
                yield task, timestamp
            self.assertEqual(paths, [])
            self.assertEqual(git(self.root, "rev-parse", "refs/heads/main"), self.target)
        finally:
            git(self.root, "worktree", "remove", str(wt))
            git(self.root, "branch", "-D", task.branch)

    def test_review_task_advances_after_checkout(self):
        repo = workspace.WorkspaceRepo("repo", self.root, True)
        for twice in (False, True):
            with self.subTest(board=True, twice=twice), self.advancing_task(
                cli.stale, "stale_fields", twice=twice,
            ) as (task, _):
                tasks = [task, self.sheets[2]]
                with patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as verify:
                    rows, info = cli._build_board_rows(tasks, self.cfg, self.root, lang="en")
                self.assertEqual([row["ready"] for row in rows], [False, True])
                self.assertEqual([c.args[0] for c in verify.call_args_list], [["main", "worker", "task-3"]] * 2)
                if twice:
                    self.assertIn("doctor_fail", str(rows[0]["blockers"]))
                    self.assertIn({"tasks": [task.id], "message": rows[0]["target_merge_error"]}, info["errors"])
                    self.assertFalse(any(info[k] for k in ("drift", "conflicts", "mergeable", "pending")))
                else:
                    self.assertIn("main.txt", str(rows[0]["blockers"]))
                    self.assertEqual(info["drift"], [{"task": task.id, "files": ["main.txt"]}])
                    self.assertEqual((rows[0]["ahead"], rows[0]["changed_files"]), (2, 2))
            with self.subTest(workspace=True, twice=twice), self.advancing_task(
                workspace.stale, "stale_fields", twice=twice,
            ) as (task, _):
                with (patch.object(workspace, "_load_repo_sheets", return_value=[task, self.sheets[2]]),
                      patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as verify):
                    result = workspace.collect_workspace_summary([repo])
                totals = result["totals"]
                self.assertEqual((totals["ready"], totals["blocked"]), (1, 1))
                self.assertEqual([c.args[0] for c in verify.call_args_list], [["main", "worker", "task-3"]] * 2)
                self.assertIn((task.id, "blocked", "doctor_fail" if twice else "merge_conflict"),
                              [(a["task"], a["kind"], a["detail"]) for a in result["attention"]])
                self.assertEqual(totals["conflicts"], 0 if twice else 1)
                if twice:
                    self.assertTrue(totals["conflicts_incomplete"])
                    self.assertTrue(result["repos"][0]["target_merge_error"])
                    self.assertIn("conflict_error", [a["kind"] for a in result["attention"]])

    def test_peer_refreshes_task_metadata_and_conflict_after_snapshot(self):
        for twice in (False, True):
            with self.subTest(twice=twice), self.advancing_task(
                peer_review, "_read_branches", twice=twice,
            ) as (task, timestamp):
                with patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as verify:
                    text = peer_review.build_peer_review(
                        [task], self.cfg, self.root, lang="en", rows_by_id={task.id: {"ahead": 99, "behind": 88}},
                    )
                self.assertNotIn("clean", text)
                self.assertIn("unable to check" if twice else "CONFLICT (main.txt)", text)
                self.assertIn("2 commit(s) ahead (1 behind)", text)
                self.assertIn(peer_review._format_commit_time(timestamp), text)
                self.assertEqual([c.args[0] for c in verify.call_args_list], [["main", "worker"]] * 2)

    def test_peer_deleted_task_cannot_keep_clean_verdict(self):
        task = replace(self.sheets[2], branch="vanishing")
        git(self.root, "branch", task.branch, "task-3")
        read = peer_review._read_branches

        def remove_after_read(*args):
            branches = read(*args)
            if task.branch in branches:
                git(self.root, "branch", "-D", task.branch)
            return branches

        with patch.object(peer_review, "_read_branches", side_effect=remove_after_read) as snapshots:
            text = peer_review.build_peer_review([task], self.cfg, self.root, lang="en")
        self.assertIn("unable to check (branch missing)", text)
        self.assertNotIn("clean", text)
        self.assertEqual(snapshots.call_count, 2)

    def test_pr_continuous_task_movement_invalidates_merge(self):
        with self.advancing_task(gitops, "merge_tree_conflicts", twice=True) as (task, _):
            payload = pr.build_pr(self.root, self.cfg, task)
            self.assertIs(payload["ready"], False)
            self.assertIs(payload["merge"]["clean"], False)
            self.assertEqual(payload["merge"]["error"], "branch or target moved while building PR")
            self.assertEqual(payload["target_conflicts"], [])

    def test_main_advances_before_pr_merge_with_and_without_checkout(self):
        task = self.sheets[2]
        for item in (task, replace(task, extra={"worktree": "absent"})):
            with self.subTest(extra=item.extra), self.advancing_main("merge_tree_conflicts") as tips:
                with (patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as refs,
                      patch.object(pr.report, "_commits", wraps=pr.report._commits) as commits):
                    payload = pr.build_pr(self.root, self.cfg, item)
                self.assertEqual([c.args[0] for c in refs.call_args_list], [[task.branch, "main"]] * 3)
                self.assertEqual([c.kwargs["base_rev"] for c in commits.call_args_list], [self.target, *tips])
                self.assertFalse(payload["ready"])
                self.assertEqual(payload["target_conflicts"], ["ok.txt"])
        with self.advancing_main("merge_tree_conflicts", twice=True) as tips:
            payload = pr.build_pr(self.root, self.cfg, task)
            self.assertEqual(len(tips), 2)
            self.assertFalse(payload["ready"])
            self.assertIn("branch or target moved while building PR", str(payload["blockers"]))
            self.assertEqual(payload["target_conflicts"], [])
            self.assertFalse(payload["merge"]["clean"])
            self.assertEqual(payload["merge"]["error"], "branch or target moved while building PR")

    def test_pr_rechecks_task_branch_even_without_checkout(self):
        task = replace(self.sheets[2], branch="no-checkout", id="T090")
        git(self.root, "branch", task.branch, "task-3")
        self.addCleanup(git, self.root, "branch", "-D", task.branch)
        original = gitops.merge_tree_conflicts

        def move_branch(*args, **kwargs):
            git(self.root, "branch", "-f", task.branch, "task-1")
            return original(*args, **kwargs)

        with patch.object(gitops, "merge_tree_conflicts", side_effect=move_branch) as merge:
            payload = pr.build_pr(self.root, self.cfg, task)
        self.assertEqual([c.args[1] for c in merge.call_args_list],
                         [self.branches[name]["tip"] for name in ("task-3", "task-1")])
        self.assertFalse(payload["ready"])
        self.assertEqual(payload["target_conflicts"], ["main.txt"])

    def test_main_advances_before_board_and_workspace_merges(self):
        repo = workspace.WorkspaceRepo("repo", self.root, True)
        with self.advancing_main("merge_tree_pairs") as tips:
            rows, info = cli._build_board_rows(self.sheets, self.cfg, self.root, lang="en")
            self.assertEqual(len(tips), 1)
            self.assertFalse(rows[2]["ready"])
            self.assertIn("ok.txt", str(rows[2]["blockers"]))
            self.assertIn({"task": "T003", "files": ["ok.txt"]}, info["drift"])
        with self.advancing_main("merge_tree_pairs"):
            result = workspace.collect_workspace_summary([repo])
            self.assertEqual((result["totals"]["ready"], result["totals"]["blocked"]), (0, 3))
            self.assertIn(("T003", "blocked", "merge_conflict"),
                          [(a["task"], a["kind"], a["detail"]) for a in result["attention"]])
        with self.advancing_main("merge_tree_conflicts"):
            row = cli._task_board_row(self.sheets[2], self.cfg, self.root, self.branches)
            self.assertFalse(row["ready"])
            self.assertIn("doctor_fail", str(row["blockers"]))

    def test_unstable_or_disappearing_review_target_fails_closed(self):
        repo = workspace.WorkspaceRepo("repo", self.root, True)
        tasks = {s.branch: (s.branch, self.branches[s.branch]["tip"]) for s in self.sheets[:3]}
        for target in (None, ("main", self.base), ("Main", self.target)):
            answers = [{**tasks, "main": target}] * 2
            with patch.object(gitops, "local_branch_refs", side_effect=answers) as resolve:
                rows, _ = cli._build_board_rows(self.sheets, self.cfg, self.root)
                self.assertEqual(resolve.call_count, len(answers))
                self.assertFalse(rows[2]["ready"])
                self.assertIn("doctor_fail", str(rows[2]["blockers"]))
            with patch.object(gitops, "local_branch_refs", side_effect=answers) as resolve:
                result = workspace.collect_workspace_summary([repo])
                self.assertEqual(resolve.call_count, len(answers))
                self.assertEqual((result["totals"]["ready"], result["totals"]["blocked"]), (0, 3))
                self.assertIn(("T003", "blocked", "doctor_fail"),
                              [(a["task"], a["kind"], a["detail"]) for a in result["attention"]])

    @contextmanager
    def tag_shadow(self, oid, probe, *, initially_missing):
        original = getattr(gitops, probe)
        ref = "refs/heads/main"
        deleted = False

        def remove():
            nonlocal deleted
            git(self.root, "update-ref", "-d", ref, self.target)
            deleted = True

        def during_merge(*args, **kwargs):
            if not deleted:
                remove()
            return original(*args, **kwargs)

        if oid:
            git(self.root, "tag", "main", oid)
        try:
            if initially_missing:
                remove()
            with patch.object(gitops, probe, side_effect=during_merge):
                yield
            self.assertTrue(deleted)
            self.assertIsNone(gitops.resolve_local_branch("main", self.root))
            if oid:
                self.assertEqual(git(self.root, "rev-parse", "refs/tags/main"), oid)
        finally:
            git(self.root, "update-ref", ref, self.target)
            if oid:
                git(self.root, "tag", "-d", "main")

    def test_tag_cannot_replace_local_target_for_any_review_reader(self):
        task = self.sheets[2]
        repo = workspace.WorkspaceRepo("repo", self.root, True)
        for oid, initial in ((self.target, False), (self.base, False), (self.target, True), (None, False)):
            for reader in ("pr", "board", "workspace", "peer"):
                probe = "merge_tree_conflicts" if reader == "pr" else "merge_tree_pairs"
                with self.subTest(reader=reader, oid=oid, initial=initial), self.tag_shadow(
                    oid, probe, initially_missing=initial,
                ):
                    if reader == "pr":
                        payload = pr.build_pr(self.root, self.cfg, task)
                        self.assertIs(payload["ready"], False)
                        self.assertTrue(payload["merge"]["error"])
                    elif reader == "board":
                        rows, info = cli._build_board_rows([task], self.cfg, self.root)
                        self.assertIs(rows[0]["ready"], False)
                        self.assertIs(rows[0]["missing"], False)
                        self.assertIn("doctor_fail", str(rows[0]["blockers"]))
                        self.assertTrue(rows[0]["target_merge_error"])
                        self.assertTrue(info["errors"])
                    elif reader == "workspace":
                        result = workspace.collect_workspace_summary([repo])
                        self.assertEqual((result["totals"]["ready"], result["totals"]["blocked"]), (0, 3))
                        self.assertTrue(result["repos"][0]["target_merge_error"])
                    else:
                        text = peer_review.build_peer_review([task], self.cfg, self.root, lang="en")
                        self.assertIn("unable to check", text)
                        self.assertNotIn("clean", text)
                        self.assertNotIn("commit(s) ahead", text)

    def test_peer_rechecks_after_snapshot_and_retries_only_once(self):
        task = self.sheets[2]
        for twice in (False, True):
            with (self.subTest(twice=twice), self.advancing_main("merge_tree_pairs", twice=twice) as tips,
                  patch.object(checks, "snapshot_target_merges", wraps=checks.snapshot_target_merges) as merges,
                  patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as resolve):
                text = peer_review.build_peer_review([task], self.cfg, self.root, lang="en")
                self.assertEqual((merges.call_count, resolve.call_count), (2, 2))
                self.assertEqual(merges.call_args.args[1]["main"]["tip"], tips[0])
                self.assertEqual([c.args[0] for c in resolve.call_args_list], [["main", task.branch]] * 2)
                self.assertNotIn("clean", text)
                self.assertIn("unable to check" if twice else "CONFLICT (ok.txt)", text)

    def test_continuous_movement_invalidates_board_and_workspace_drift(self):
        with self.advancing_main("merge_tree_pairs", twice=True) as tips:
            rows, info = cli._build_board_rows(self.sheets, self.cfg, self.root)
            self.assertEqual(len(tips), 2)
            for row in rows[:3]:
                self.assertIs(row["ready"], False)
                self.assertIn("moved", row["target_merge_error"])
                self.assertIn({"tasks": [row["id"]], "message": row["target_merge_error"]}, info["errors"])
            self.assertEqual(info["drift"], [])
            self.assertEqual(len(info["conflicts"]), 1)
        with self.advancing_main("merge_tree_pairs", twice=True) as tips:
            result = workspace.collect_workspace_summary([workspace.WorkspaceRepo("repo", self.root, True)])
            self.assertEqual(len(tips), 2)
            totals = result["totals"]
            self.assertEqual((totals["ready"], totals["blocked"], totals["conflicts"]), (0, 3, 1))
            self.assertTrue(totals["conflicts_incomplete"])
            self.assertIn("moved", result["repos"][0]["target_merge_error"])
            self.assertIn("conflict_error", [a["kind"] for a in result["attention"]])
            self.assertIn("target conflicts unverified", workspace.render_workspace_status(result))

    def test_case_alias_target_across_review_readers(self):
        task = self.sheets[2]
        repo = workspace.WorkspaceRepo("repo", self.root, True)
        original = gitops._run

        def verified(args, *rest, **kwargs):
            # Simulate a successful loose-ref lookup even on case-sensitive CI.
            if args == ["show-ref", "--verify", "--", "refs/heads/MAIN"]:
                return subprocess.CompletedProcess(args, 0, f"{self.target} refs/heads/MAIN\n")
            return original(args, *rest, **kwargs)

        def check_readers(target, ready):
            cfg = replace(self.cfg, target=target)
            with (patch.object(config, "load_config", return_value=cfg),
                  patch.object(workspace, "_load_repo_sheets", return_value=[task]),
                  patch.object(gitops, "changed_files", wraps=gitops.changed_files) as diff):
                rows, _ = cli._build_board_rows([task], cfg, self.root)
                summary = workspace.collect_workspace_summary([repo])
            self.assertIs(rows[0]["ready"], ready)
            self.assertEqual((summary["totals"]["ready"], summary["totals"]["blocked"]), (ready, not ready))
            if ready:
                pinned = (self.target, self.branches[task.branch]["tip"])
                self.assertEqual([c.args for c in diff.call_args_list].count(pinned), 2)
            self.assertIs(pr.build_pr(self.root, cfg, task)["ready"], ready)
            text = peer_review.build_peer_review([task], cfg, self.root, lang="en")
            self.assertEqual("clean" in text, ready)
            self.assertEqual("unable to check" in text, not ready)

        check_readers("refs/heads/main", True)
        git(self.root, "pack-refs", "--all")
        check_readers("MAIN", False)
        with patch.object(gitops, "_run", side_effect=verified):
            check_readers("MAIN", True)
            git(self.root, "update-ref", "refs/heads/Main", self.target)
            try:
                check_readers("MAIN", False)
            finally:
                git(self.root, "update-ref", "-d", "refs/heads/Main")

    def test_pr_compares_git_verified_case_alias_to_checkout(self):
        task = replace(self.sheets[2], branch="TASK-3")
        oid = self.branches["task-3"]["tip"]
        original = gitops._run

        def loose_alias(args, *rest, **kwargs):
            if args == ["show-ref", "--verify", "--", "refs/heads/TASK-3"]:
                return subprocess.CompletedProcess(args, 0, f"{oid} refs/heads/TASK-3\n")
            return original(args, *rest, **kwargs)

        with patch.object(gitops, "_run", side_effect=loose_alias):
            self.assertEqual(gitops.local_branch_refs([task.branch], self.root), {"TASK-3": ("task-3", oid)})
            self.assertTrue(pr.build_pr(self.root, self.cfg, task)["ready"])
        git(self.root, "branch", "other-same-tip", "task-3")
        self.addCleanup(git, self.root, "branch", "-D", "other-same-tip")
        payload = pr.build_pr(self.root, self.cfg, replace(task, branch="other-same-tip"))
        self.assertFalse(payload["ready"])
        self.assertIn("worktree is on", str(payload["blockers"]))
        git(self.root, "pack-refs", "--all")
        self.assertIsNone(gitops.local_branch_refs([task.branch], self.root)[task.branch])
        with self.assertRaisesRegex(pr.AtbError, "does not exist"):
            pr.build_pr(self.root, self.cfg, task)

    def test_checkout_environment_isolated_including_nonreview_and_conflict_retry(self):
        task = self.sheets[3]
        dirty = checks.resolve_worktree(self.cfg, task) / "ok.txt"
        dirty.write_bytes(b"dirty")
        self.addCleanup(dirty.unlink)
        with patch.dict(os.environ, GIT_DIR=str(self.root / ".git"), GIT_WORK_TREE=str(self.root)):
            rows, info = cli._build_board_rows(self.sheets, self.cfg, self.root)
            self.assertEqual(rows[3]["dirty"], 1)
            self.assertEqual(info["pending"], [{"a": "T003", "b": "T004", "files": ["ok.txt"]}])
            with patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as compute:
                workspace.collect_workspace_summary([workspace.WorkspaceRepo("repo", self.root, True)])
                self.assertEqual(compute.call_args.kwargs["changes"][task.id], ([], ["ok.txt"]))
            nested = replace(task, status="rework", extra={"worktree": ".taskboard/tasks"})
            with patch.object(gitops, "uncommitted_entries") as status:
                rows, info = cli._build_board_rows([nested], self.cfg, self.root, need_conflicts=True)
                self.assertTrue(rows[0]["missing"])
                self.assertIn("no Git worktree", info["errors"][0]["message"])
                status.assert_not_called()

    def test_pr_rejects_revision_expressions_and_tag_shadowing(self):
        git(self.root, "tag", "refs/heads/phantom")
        names = ["task-3~1", "task-3^0", "phantom", "refs/tags/refs/heads/phantom"]
        self.assertEqual(gitops.local_branch_oids(names, self.root), dict.fromkeys(names))
        for branch in names:
            with self.subTest(branch=branch), self.assertRaisesRegex(pr.AtbError, "does not exist"):
                pr.build_pr(self.root, self.cfg, replace(self.sheets[2], branch=branch))
        payload = pr.build_pr(self.root, replace(self.cfg, target="phantom"), self.sheets[2])
        self.assertFalse(payload["ready"])
        self.assertEqual(payload["base_ref"], self.base)

    def test_pr_refreshes_once_and_pins_every_revision(self):
        task = replace(self.sheets[2], branch="moving", id="T099")
        wt = checks.resolve_worktree(self.cfg, task)
        git(self.root, "worktree", "add", "-qb", task.branch, str(wt), "task-3")
        self.addCleanup(git, self.root, "branch", "-D", task.branch)
        self.addCleanup(git, self.root, "worktree", "remove", str(wt))
        original = gitops.local_branch_refs
        first = self.branches["task-3"]["tip"]

        def move_once(names, cwd, **kwargs):
            tips = original(names, cwd, **kwargs)
            if tips[task.branch][1] == first:
                (wt / "outside.py").write_bytes(b"new")
                (wt / "main.txt").write_bytes(b"conflict")
                commit(wt, "new work")
            return tips

        with (patch.object(gitops, "local_branch_refs", side_effect=move_once) as snapshot,
              patch.object(pr.report, "_commits", wraps=pr.report._commits) as commits,
              patch.object(checks, "evaluate_test_evidence", wraps=checks.evaluate_test_evidence) as evidence,
              patch.object(gitops, "merge_tree_conflicts", wraps=gitops.merge_tree_conflicts) as merge):
            payload = pr.build_pr(self.root, self.cfg, task)
        final = git(wt, "rev-parse", "HEAD")
        self.assertEqual(snapshot.call_count, 3)
        self.assertEqual([c.kwargs for c in commits.call_args_list],
                         [dict(base_rev=self.target, head_rev=oid) for oid in (first, final)])
        self.assertEqual([c.kwargs["current_head"] for c in evidence.call_args_list], [first, final])
        self.assertEqual([(c.args, c.kwargs) for c in merge.call_args_list],
                         [((self.target, oid), {"cwd": self.root}) for oid in (first, final)])
        self.assertEqual([c["subject"] for c in payload["commits"]], ["new work", task.title])
        self.assertEqual(payload["scope"]["outside"], ["outside.py"])
        self.assertEqual(payload["scope"]["committed"], ["main.txt", "ok.txt", "outside.py"])
        self.assertEqual(payload["diffstat"]["totals"]["files"], 3)
        self.assertEqual(payload["target_conflicts"], ["main.txt"])
        self.assertFalse(payload["ready"])

        refs = {task.branch: (task.branch, first), "main": ("main", self.target)}
        with patch.object(gitops, "local_branch_refs", return_value=refs) as stale:
            payload = pr.build_pr(self.root, self.cfg, task)
        self.assertEqual(stale.call_count, 3)
        self.assertEqual([c["subject"] for c in payload["commits"]], [task.title])
        self.assertIn("worktree HEAD differs", str(payload["blockers"]))
        self.assertIn("branch or target moved while building PR", str(payload["blockers"]))
        self.assertFalse(payload["ready"])

    def test_pr_pinned_inputs_and_missing_target(self):
        task = self.sheets[2]
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            payload = pr.build_pr(self.root, self.cfg, task)
        commands = git_commands(spawn)
        self.assertLessEqual(sum(c[0] == "show-ref" for c in commands), 1)
        self.assertEqual(sum(c[0] == "for-each-ref" for c in commands), 2)
        self.assertEqual(payload["base_ref"], "main")
        self.assertEqual(payload["diffstat"], cli._structured_diffstat("main", task.branch, self.root))
        self.assertEqual(payload["scope"], {
            "ok": True, "committed": ["ok.txt"], "uncommitted": [], "denied": [],
            "outside": [], "allow": ["*.txt"], "deny": [],
        })
        self.assertTrue(payload["ready"])
        self.assertEqual(payload["blockers"], [])
        missing = pr.build_pr(self.root, replace(self.cfg, target="gone"), task)
        self.assertEqual(missing["base_ref"], self.base)
        self.assertEqual(missing["diffstat"], payload["diffstat"])
        self.assertIn("git merge-tree gone ", missing["merge"]["error"])
        self.assertFalse(missing["ready"])

    def test_export_exact_utf8_and_incremental_writes(self):
        args = argparse.Namespace(json=True, since=None, max_days=7, no_cache=True)
        payload = {"tasks": [{"title": s.title} for s in self.sheets]}
        out = io.StringIO()
        with (
            patch.object(config, "find_board_root", return_value=self.root),
            patch.object(cli.export, "build_export", return_value=payload),
            patch.object(out, "write", wraps=out.write) as write,
            redirect_stdout(out),
        ):
            self.assertEqual(cli.cmd_export(args), 0)
            self.assertGreater(write.call_count, 2)
        expected = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        self.assertEqual(out.getvalue().encode("utf-8"), expected.encode("utf-8"))


class ReviewRepo(TempRepo):
    ref_format = None

    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "repo"
        self.root.mkdir()
        if self.ref_format:
            self.enterContext(patch.dict(os.environ, GIT_DEFAULT_REF_FORMAT=self.ref_format))
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "core.autocrlf", "false")
        board = self.root / ".taskboard"
        board.mkdir()
        (board / "config.toml").write_text(
            'worktree_root = "../tasks"\ntest = ""\nsessions = false\n', encoding="utf-8",
        )
        self.cfg = config.load_config(self.root)
        (self.root / "a.txt").write_bytes(b"base\n")
        commit(self.root, "base")
        self.task = sheet.Sheet(id="T001", title="review", status="review", branch="worker",
                                base=git(self.root, "rev-parse", "HEAD"), allow=["*.txt"])
        self.wt = checks.resolve_worktree(self.cfg, self.task)
        git(self.root, "worktree", "add", "-qb", "worker", str(self.wt))
        (self.wt / "b.txt").write_bytes(b"worker\n")
        commit(self.wt, "clean worker")
        (self.root / "a.txt").write_bytes(b"main\n")
        commit(self.root, "advance main")

    def board(self):
        return cli._build_board_rows([self.task], self.cfg, self.root, lang="en")[0][0]

    def summary(self):
        repo = workspace.WorkspaceRepo("repo", self.root, True)
        with (patch.object(workspace, "_load_repo_sheets", return_value=[self.task]),
              patch.object(config, "load_config", return_value=self.cfg)):
            totals = workspace.collect_workspace_summary([repo])["totals"]
        return totals["ready"], totals["blocked"], totals["conflicts"]

    @contextmanager
    def change_during(self, module, method, change):
        original = getattr(module, method)
        saved = self.wt.with_name("saved")
        marker = self.wt / ".git"

        def mutate(*args, **kwargs):
            if probe.call_count == 1:
                if change == "switch":
                    git(self.wt, "switch", "-q", "sibling")
                elif change == "detach":
                    git(self.wt, "switch", "-q", "--detach")
                elif change == "pointer":
                    marker.rename(saved)
                else:
                    self.wt.rename(saved)
                    self.wt.mkdir()
                    if change == "foreign":
                        git(self.wt, "init", "-q", "-b", "other")
            return original(*args, **kwargs)

        try:
            with patch.object(module, method, side_effect=mutate) as probe:
                yield probe
            self.assertTrue(probe.called)
            if change == "switch":
                self.assertEqual(git(self.wt, "symbolic-ref", "HEAD"), "refs/heads/sibling")
                self.assertEqual(git(self.wt, "rev-parse", "HEAD"), git(self.wt, "rev-parse", "worker"))
        finally:
            if change in ("switch", "detach"):
                git(self.wt, "switch", "-q", "worker")
            elif change == "pointer" and saved.exists():
                saved.rename(marker)
            elif saved.exists():
                with tempfile.TemporaryDirectory(dir=self.wt.parent) as tmp:
                    self.wt.rename(Path(tmp) / "replacement")
                    saved.rename(self.wt)

    def save_task(self):
        path = self.root / ".taskboard" / "tasks" / "T001.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(sheet.dump(self.task), encoding="utf-8")

    def review(self):
        out = io.StringIO()
        with patch.object(config, "find_board_root", return_value=self.root), redirect_stdout(out):
            self.assertEqual(cli.main(["review", self.task.id, "--json"]), 0)
        return json.loads(out.getvalue())

    def done(self):
        return cli._done_readiness(self.task, self.cfg, self.root)[0]

    def digest(self, *others):
        return standup.collect_standup(self.root, self.cfg, [self.task, *others])


class FilesOwnership(ReviewRepo):
    ref_format = "files"

    def test_local_identity_pins_both_directories_even_with_identical_metadata(self):
        with patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected Git probe")):
            initial = checks.checkout_identity(self.wt, self.root)
            self.assertEqual(initial.head_branch, "worker")
            self.assertTrue(checks.checkout_still_matches(self.wt, self.root, "worker", initial))
            self.assertFalse(checks.checkout_still_matches(
                self.wt, self.root, "worker", initial, worktrees={"worker": None},
            ))
            self.assertFalse(checks.checkout_still_matches(
                self.wt, self.root, "worker", initial, worktrees={"worker": self.root},
            ))
            for path, files in ((self.wt, [".git"]), (initial.gitdir, ["HEAD", "gitdir", "commondir"])):
                with self.subTest(path=path):
                    before = checks.checkout_identity(self.wt, self.root)
                    saved = path.with_name("original")
                    path.rename(saved)
                    path.mkdir()
                    for name in files:
                        (path / name).write_bytes((saved / name).read_bytes())
                    self.assertEqual(checks.checkout_identity(self.wt, self.root).head_branch, "worker")
                    if path.stat().st_ino:
                        self.assertFalse(checks.checkout_still_matches(self.wt, self.root, "worker", before))

    def test_head_record_bounds_and_reftable_ownership(self):
        initial = checks.checkout_identity(self.wt, self.root)
        head = initial.gitdir / "HEAD"
        head.write_bytes(b"ref: refs/heads/worker\r\n")
        self.assertTrue(checks.checkout_still_matches(self.wt, self.root, "worker", initial))
        for bad in (b"ref: refs/heads/worker\nextra", b"ref: refs/heads/" + b"x" * 4096, b"\xff"):
            head.write_bytes(bad)
            self.assertIsNone(checks.checkout_identity(self.wt, self.root))
        (initial.gitdir / "reftable").mkdir(exist_ok=True)
        head.write_bytes(b"ref: refs/heads/.invalid\n")
        table = checks.checkout_identity(self.wt, self.root)
        self.assertIsNone(table.head_branch)
        with patch.object(gitops, "current_branch", return_value="worker") as branch:
            self.assertFalse(checks.checkout_still_matches(self.wt, self.root, "worker", table, worktrees={}))
            self.assertTrue(checks.checkout_still_matches(
                self.wt, self.root, "worker", table, worktrees={"worker": self.wt},
            ))
            branch.assert_not_called()
            self.assertTrue(checks.checkout_still_matches(self.wt, self.root, "worker", table))
            branch.assert_called_once_with(cwd=self.wt)

    def test_unsupported_worktreepath_uses_local_head_and_skips_missing_checkout(self):
        run = gitops._run
        probes = []
        git(self.wt, "branch", "sibling")

        def legacy(args, **kwargs):
            if args[0] == "for-each-ref" and "%(worktreepath)" in args[1]:
                probes.append(args)
                raise gitops.GitError("unknown field name: worktreepath")
            return run(args, **kwargs)

        with patch.object(gitops, "_run", side_effect=legacy):
            self.assertIs(self.board()["ready"], True)
            self.assertEqual(self.summary(), (1, 0, 0))
            self.assertTrue(pr.build_pr(self.root, self.cfg, self.task)["ready"])
            self.assertEqual(len(probes), 3)
            with self.change_during(cli.stale, "stale_fields", "switch"):
                self.assertIs(self.board()["ready"], False)
            with self.change_during(cli.stale, "stale_fields", "switch"):
                self.assertEqual(self.summary(), (0, 1, 0))
            probes.clear()
            git(self.root, "worktree", "remove", str(self.wt))
            self.assertIs(self.board()["ready"], False)
            self.assertEqual(self.summary(), (0, 1, 0))
            self.assertEqual(probes, [])

    def test_loose_and_packed_oids_are_local_and_strict(self):
        common = checks.checkout_identity(self.wt, self.root).common
        oid = git(self.wt, "rev-parse", "HEAD")
        git(self.root, "pack-refs", "--all")
        path = common / "refs" / "heads" / "worker"
        path.parent.mkdir(parents=True, exist_ok=True)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected Git probe")):
            self.assertEqual(checks.local_ref_oid(common, "worker"), oid)
            path.write_bytes(b"a" * 64 + b"\r\n")
            self.assertEqual(checks.local_ref_oid(common, "worker"), "a" * 64)
            for name in ("../heads/worker", "a..b", "/worker", "x\0y", "worker\n", "x\\worker"):
                self.assertIsNone(checks.local_ref_oid(common, name))
            for bad in (b"f" * 41, b"z" * 40, b"ref: refs/heads/main", b"f" * 40 + b"\nextra"):
                path.write_bytes(bad)
                self.assertIsNone(checks.local_ref_oid(common, "worker"))

    def test_alias_requires_one_git_verified_owner(self):
        self.task.branch = "WORKER"
        self.save_task()
        original = gitops._run
        tip = git(self.wt, "rev-parse", "HEAD")

        def verified(args, **kwargs):
            if args[0] == "show-ref" and args[-1] == "refs/heads/WORKER":
                return subprocess.CompletedProcess(args, 0, f"{tip} refs/heads/WORKER\n")
            return original(args, **kwargs)

        with patch.object(gitops, "_run", side_effect=verified):
            self.assertTrue(self.board()["ready"])
            self.assertEqual(self.summary(), (1, 0, 0))
            self.assertTrue(pr.build_pr(self.root, self.cfg, self.task)["ready"])
            self.assertTrue(self.review()["ready"])
            self.assertFalse(self.done())
            git(self.root, "pack-refs", "--all")
            git(self.root, "update-ref", "refs/heads/Worker", tip)
            self.assertFalse(self.review()["ready"])
            self.assertIn("doctor_fail", [b["code"] for b in self.done()])


class ReftableOwnership(ReviewRepo):
    ref_format = "reftable"

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            try:
                git(tmp, "init", "-q", "--ref-format=reftable")
            except subprocess.CalledProcessError as exc:
                if "unknown option" in exc.stderr or "unknown ref storage" in exc.stderr:
                    raise unittest.SkipTest("Git lacks reftable support") from exc
                raise
        super().setUpClass()

    def test_ownership_requires_positive_evidence(self):
        self.save_task()
        initial = checks.checkout_identity(self.wt, self.root)
        self.assertIsNone(initial.head_branch)
        self.assertFalse(checks.checkout_still_matches(self.wt, self.root, "worker", initial, allow_git=False))
        original = gitops._run

        def missing(args, **kwargs):
            if args[0] == "for-each-ref" and "worktreepath" in args[1]:
                raise gitops.GitError("unknown field name: worktreepath")
            if args[0] == "rev-parse" and "--symbolic-full-name" in args:
                return subprocess.CompletedProcess(args, 0, "")
            return original(args, **kwargs)

        for reader in (self.board, self.review, self.done, self.digest, self.summary,
                       lambda: pr.build_pr(self.root, self.cfg, self.task)):
            def ready():
                result = reader()
                if reader == self.done:
                    return not result
                if reader == self.summary:
                    return bool(result[0])
                return bool(result["ready"])

            with self.subTest(reader=reader.__name__):
                self.assertTrue(ready())
                with patch.object(gitops, "_run", side_effect=missing):
                    self.assertFalse(ready())


class ReadinessRaces(ReviewRepo):
    def setUp(self):
        super().setUp()
        self.save_task()

    def test_missing_checkout_returns_during_readiness(self):
        (self.wt / "outside.py").write_bytes(b"outside\n")
        self.assert_restored_checkout_blocked("scope_violation")

    def test_missing_checkout_replaced_by_same_branch_and_tip(self):
        self.wt.rename(self.wt.with_name("original"))
        git(self.root, "clone", "-q", "-b", "worker", str(self.root), str(self.wt))
        self.assert_restored_checkout_blocked("doctor_fail")

    def assert_restored_checkout_blocked(self, code):
        saved = self.wt.with_name("saved")

        def build_pr():
            return pr.build_pr(self.root, self.cfg, self.task)

        for reader in (self.review, self.done, build_pr):
            self.wt.rename(saved)
            module, method = (gitops, "merge_tree_conflicts") if reader == build_pr else (doctor, "run_doctor")
            original = getattr(module, method)

            def restore(*args, **kwargs):
                if saved.exists():
                    saved.rename(self.wt)
                return original(*args, **kwargs)

            with (self.subTest(reader=reader.__name__), patch.object(module, method, side_effect=restore),
                  patch.object(gitops, "uncommitted_entries_and_branch",
                               wraps=gitops.uncommitted_entries_and_branch) as status):
                result = reader()
                blockers = result if reader == self.done else result["blockers"]
                self.assertIn(code, [b["code"] for b in blockers])
                self.assertEqual([c.args[0] for c in status.call_args_list], [self.wt])

    def test_pr_stably_absent_or_flapping_checkout(self):
        saved = self.wt.with_name("saved")
        self.wt.rename(saved)
        self.assertTrue(pr.build_pr(self.root, self.cfg, self.task)["ready"])

        def toggle(*args, **kwargs):
            if saved.exists():
                saved.rename(self.wt)
            else:
                self.wt.rename(saved)
            return []

        with patch.object(gitops, "merge_tree_conflicts", side_effect=toggle) as probe:
            result = pr.build_pr(self.root, self.cfg, self.task)
        self.assertEqual(probe.call_count, 2)
        self.assertFalse(result["ready"])
        self.assertIn("worktree changed", str(result["blockers"]))

    def test_target_moves_before_merge(self):
        original = gitops.merge_tree_conflicts
        for reader in (self.review, self.done):
            old = git(self.root, "rev-parse", "main")
            task = git(self.wt, "rev-parse", "HEAD")

            def advance(*args, **kwargs):
                if probe.call_count == 1:
                    (self.root / "b.txt").write_bytes(b"conflict\n")
                    commit(self.root, "conflicting target")
                return original(*args, **kwargs)

            with self.subTest(reader=reader.__name__), patch.object(gitops, "merge_tree_conflicts", side_effect=advance) as probe:
                result = reader()
                if reader == self.review:
                    self.assertFalse(result["ready"])
                    result = result["blockers"]
                self.assertIn("merge_conflict", [b["code"] for b in result])
                self.assertIn("b.txt", str(result))
                self.assertEqual([c.args for c in probe.call_args_list],
                                 [(old, task), (git(self.root, "rev-parse", "main"), task)])
            git(self.root, "revert", "--no-edit", "HEAD")

    def test_continued_motion_discards_merge_verdict(self):
        def advance(*args, **kwargs):
            git(self.root, "commit", "--allow-empty", "-qm", "advance")
            return ["stale.txt"]

        with patch.object(gitops, "merge_tree_conflicts", side_effect=advance) as probe:
            info = cli._review_info_with_target(self.task, self.cfg, self.root)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(info["target_conflicts"], [])
        self.assertEqual(info["target_merge_error"], "branch or target moved during readiness check")
        self.assertTrue(info["doctor_fails"])

    def test_new_commit_invalidates_scope_and_test_evidence(self):
        original = gitops.merge_tree_conflicts
        for reader in (self.review, self.done, self.digest):
            first = git(self.wt, "rev-parse", "HEAD")

            def advance(*args, **kwargs):
                if probe.call_count == 1:
                    (self.wt / "outside.py").write_bytes(b"outside\n")
                    commit(self.wt, "outside scope")
                return original(*args, **kwargs)

            # Force Standup's individual merge probe after the scope diff.
            with (self.subTest(reader=reader.__name__),
                  patch.object(gitops, "merge_tree_pairs", return_value={}),
                  patch.object(gitops, "merge_tree_conflicts", side_effect=advance) as probe,
                  patch.object(checks, "evaluate_test_evidence", wraps=checks.evaluate_test_evidence) as evidence):
                result = reader()
                final = git(self.wt, "rev-parse", "HEAD")
                self.assertNotEqual(first, final)
                if reader == self.digest:
                    self.assertFalse(result["ready"])
                    self.assertEqual(result["blocked"][0]["blockers"], ["doctor_fail"])
                else:
                    if reader == self.review:
                        self.assertFalse(result["ready"])
                        self.assertEqual(result["scope"]["outside"], ["outside.py"])
                        self.assertIn("outside.py", str(result["diffstat"]))
                        result = result["blockers"]
                    self.assertIn("scope_violation", [b["code"] for b in result])
                    self.assertEqual([c.args[1] for c in probe.call_args_list], [first, final])
                    self.assertEqual([c.kwargs["current_head"] for c in evidence.call_args_list], [first, final])
                    self.assertTrue(all(c.kwargs["head_resolved"] for c in evidence.call_args_list))
            git(self.wt, "revert", "--no-edit", "HEAD")

    def test_standup_rechecks_first_owner_after_second_status(self):
        second = replace(self.task, id="T002", branch="second")
        other = checks.resolve_worktree(self.cfg, second)
        git(self.root, "worktree", "add", "-qb", second.branch, str(other))
        git(self.wt, "branch", "sibling")
        self.assertEqual([r["id"] for r in self.digest(second)["ready"]], ["T001", "T002"])
        original = gitops.uncommitted_entries_and_branch

        def switch(path):
            if path == other:
                git(self.wt, "switch", "-q", "sibling")
            return original(path)

        with patch.object(gitops, "uncommitted_entries_and_branch", side_effect=switch):
            result = self.digest(second)
        self.assertEqual([r["id"] for r in result["ready"]], ["T002"])
        self.assertEqual([(r["id"], r["blockers"]) for r in result["blocked"]], [("T001", ["doctor_fail"])])
        self.assertEqual([result["summary"][k] for k in ("ready", "blocked", "total_active")], [1, 1, 2])

    def test_standup_renamed_branch_does_not_block_sibling(self):
        second = replace(self.task, id="T002", branch="second")
        other = checks.resolve_worktree(self.cfg, second)
        git(self.root, "worktree", "add", "-qb", second.branch, str(other))
        original = gitops.uncommitted_entries_and_branch

        def rename(path):
            if path == other:
                git(self.wt, "branch", "-m", "renamed")
            return original(path)

        with patch.object(gitops, "uncommitted_entries_and_branch", side_effect=rename):
            result = self.digest(second)
        self.assertEqual([r["id"] for r in result["ready"]], ["T002"])
        self.assertEqual([(r["id"], r["blockers"]) for r in result["blocked"]], [("T001", ["doctor_fail"])])

    def test_standup_rechecks_full_target_ambiguity(self):
        self.cfg = replace(self.cfg, target="refs/heads/main")
        original = gitops.merge_tree_pairs

        def collide(*args, **kwargs):
            if probe.call_count == 1:
                git(self.root, "branch", self.cfg.target, "HEAD")
            return original(*args, **kwargs)

        with patch.object(gitops, "merge_tree_pairs", side_effect=collide) as probe:
            result = self.digest()
        self.assertEqual(result["ready"], [])
        self.assertEqual([r["id"] for r in result["blocked"]], ["T001"])

    def test_standup_safe_target_budgets(self):
        try:
            gitops.branch_snapshot("main", self.root, ahead_behind=True)
        except gitops.GitError:
            self.skipTest("Git lacks ahead-behind support")
        git(self.root, "branch", "release+v1", "HEAD")
        for target in ("main", "release+v1", "refs/heads/main"):
            self.cfg = replace(self.cfg, target=target)
            with self.subTest(target=target), patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
                result = self.digest()
                self.assertEqual([(r["ahead"], r["behind"]) for r in result["ready"]], [(1, 1)])
                commands = git_commands(spawn)
                self.assertEqual(len(commands), 6, commands)
                self.assertFalse(any(c[0] == "symbolic-ref" for c in commands), commands)
        git(self.root, "branch", "refs/heads/main", "HEAD")
        snapshot = gitops.branch_snapshot("refs/heads/main", self.root, ahead_behind=True, count_local_target=True)
        self.assertIn("main", snapshot)
        self.assertIn("refs/heads/main", snapshot)
        for entry in snapshot.values():
            self.assertTrue(entry.keys().isdisjoint({"ahead", "behind", "target_tip"}))

    def test_standup_rechecks_target_after_conflicts(self):
        compute = checks.compute_conflicts

        def advance(*args, **kwargs):
            result = compute(*args, **kwargs)
            git(self.root, "commit", "--allow-empty", "-qm", "advance")
            return result

        with patch.object(checks, "compute_conflicts", side_effect=advance):
            result = self.digest()
        self.assertEqual(result["ready"], [])
        self.assertEqual(result["blocked"][0]["blockers"], ["doctor_fail"])

    @unittest.skipIf(os.name == "nt", "Windows does not support LF in filenames")
    def test_newline_path_across_all_readers(self):
        new = self.wt.with_name("line\nbreak")
        git(self.root, "worktree", "move", str(self.wt), str(new))
        self.task.extra["worktree"] = str(new)
        self.save_task()
        self.assertTrue(self.board()["ready"])
        self.assertEqual(self.summary(), (1, 0, 0))
        self.assertTrue(pr.build_pr(self.root, self.cfg, self.task)["ready"])
        self.assertTrue(self.digest()["ready"])
        self.assertTrue(self.review()["ready"])
        self.assertFalse(self.done())

    def test_process_budgets_with_saved_task(self):
        table = checks.checkout_identity(self.wt, self.root).head_branch is None
        try:
            gitops.branch_snapshot("main", self.root, ahead_behind=True)
        except gitops.GitError:
            legacy = True
        else:
            legacy = False
        for reader, budget in ((self.digest, 6), (self.review, 27), (self.done, 26)):
            with self.subTest(reader=reader.__name__), patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
                result = reader()
                self.assertTrue(not result if reader == self.done else result["ready"])
                commands = git_commands(spawn)
                self.assertFalse(any(c[0] == "symbolic-ref" for c in commands), commands)
                if reader == self.digest:
                    self.assertEqual(sum(c[0] == "for-each-ref" for c in commands), 2 if legacy else 1)
                    self.assertEqual(sum("--symbolic-full-name" in c for c in commands), int(table))
                    budget += 3 if legacy else 0
                self.assertLessEqual(len(commands), budget, commands)


class ReviewSnapshotRegressions(ReviewRepo):
    def restored_checkout(self, reader):
        git(self.root, "worktree", "remove", str(self.wt))
        snapshot, stale_fields = checks.snapshot_target_merges, cli.stale.stale_fields

        def restore(*args, **kwargs):
            result = snapshot(*args, **kwargs)
            if not self.wt.exists():
                git(self.root, "worktree", "add", "-q", str(self.wt), "worker")
            return result

        def advance(*args, **kwargs):
            result = stale_fields(*args, **kwargs)
            if not (self.root / "b.txt").exists():
                (self.root / "b.txt").write_bytes(b"target\n")
                commit(self.root, "conflict after checkout")
            return result

        with (patch.object(checks, "snapshot_target_merges", side_effect=restore),
              patch.object(cli.stale, "stale_fields", side_effect=advance),
              patch.object(gitops, "local_branch_refs", wraps=gitops.local_branch_refs) as verify):
            result = reader()
        self.assertEqual([c.args[0] for c in verify.call_args_list], [["main", "worker"]] * 2)
        return result

    def test_board_restored_after_snapshot(self):
        row = self.restored_checkout(self.board)
        self.assertIs(row["ready"], False)
        self.assertIn("b.txt", str(row["blockers"]))

    def test_workspace_restored_after_snapshot(self):
        self.assertEqual(self.restored_checkout(self.summary), (0, 1, 1))

    def test_switch_to_sibling_after_checkout_with_unchanged_tips(self):
        git(self.wt, "branch", "sibling")
        original = cli.stale.stale_fields

        def switch(*args, **kwargs):
            result = original(*args, **kwargs)
            if stale.call_count == 1:
                git(self.wt, "switch", "-q", "sibling")
            return result

        for reader in (self.board, self.summary):
            git(self.wt, "switch", "-q", "worker")
            self.assertTrue(self.board()["ready"])
            with (self.subTest(reader=reader.__name__),
                  patch.object(cli.stale, "stale_fields", side_effect=switch) as stale,
                  patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn):
                result = reader()
                self.assertEqual(git(self.wt, "symbolic-ref", "HEAD"), "refs/heads/sibling")
                self.assertEqual(git(self.wt, "rev-parse", "HEAD"), git(self.wt, "rev-parse", "worker"))
                if reader == self.board:
                    self.assertIs(result["ready"], False)
                    self.assertIn("doctor_fail", [b["code"] for b in result["blockers"]])
                else:
                    self.assertEqual(result, (0, 1, 0))
                self.assertEqual(stale.call_count, 2)
                probes = [c[1] for c in git_commands(spawn)
                          if c[0] == "for-each-ref" and "%(worktreepath)" in c[1]]
                self.assertEqual(len(probes), 2)
                fields = "%(refname:lstrip=2)%09%(objectname)%09%(worktreepath)"
                self.assertTrue(all(fields in fmt for fmt in probes))

    def test_reused_checkout_path_or_lost_pointer_blocks_board_and_workspace(self):
        for change in ("empty", "foreign", "pointer"):
            for reader in (self.board, self.summary):
                with self.subTest(change=change, reader=reader.__name__):
                    self.assertTrue(self.board()["ready"])
                    with self.change_during(cli.stale, "stale_fields", change):
                        result = reader()
                    if reader == self.board:
                        self.assertIs(result["ready"], False)
                    else:
                        self.assertEqual(result, (0, 1, 0))

    def test_checkout_changes_block_other_readiness_readers(self):
        path = self.root / ".taskboard" / "tasks" / "T001.md"
        path.parent.mkdir()
        path.write_text(sheet.dump(self.task), encoding="utf-8")
        git(self.wt, "branch", "sibling")
        self.assertTrue(pr.build_pr(self.root, self.cfg, self.task)["ready"])
        self.assertTrue(standup.collect_standup(self.root, self.cfg, [self.task])["ready"])
        self.assertTrue(json.loads(cli._build_review_json(self.task, self.cfg, self.root))["ready"])
        self.assertEqual(cli._done_readiness(self.task, self.cfg, self.root)[0], [])
        for change in ("switch", "detach", "empty", "foreign", "pointer"):
            for reader in ("pr", "standup", "review", "done"):
                method = "changed_files" if reader == "standup" else "merge_tree_conflicts"
                with self.subTest(reader=reader, change=change), self.change_during(gitops, method, change) as probe:
                    if reader == "pr":
                        payload = pr.build_pr(self.root, self.cfg, self.task)
                        self.assertIs(payload["ready"], False)
                        self.assertEqual(probe.call_count, 2)
                        self.assertFalse(payload["merge"]["clean"])
                        self.assertIsNotNone(payload["merge"]["error"])
                        self.assertEqual(payload["target_conflicts"], [])
                        blockers = payload["blockers"]
                    elif reader == "standup":
                        digest = standup.collect_standup(self.root, self.cfg, [self.task])
                        self.assertEqual(digest["ready"], [])
                        self.assertIn("doctor_fail", digest["blocked"][0]["blockers"])
                        continue
                    elif reader == "review":
                        out = io.StringIO()
                        with patch.object(config, "find_board_root", return_value=self.root), redirect_stdout(out):
                            self.assertEqual(cli.main(["review", self.task.id, "--json"]), 0)
                        payload = json.loads(out.getvalue())
                        self.assertIs(payload["ready"], False)
                        blockers = payload["blockers"]
                    else:
                        blockers, _ = cli._done_readiness(self.task, self.cfg, self.root)
                    self.assertIn("doctor_fail", [b["code"] for b in blockers])
                    if reader in ("review", "done"):
                        self.assertIn("worktree changed during readiness check", str(blockers))

    def test_worktree_ownership_requires_positive_directory_identity(self):
        branches = gitops.branch_snapshot(cwd=self.root)
        snapshot = checks.snapshot_target_merges(
            self.cfg, branches, self.root, [self.task], live_reviews_only=True,
        )
        for path, moved in ((self.wt, set()), (self.root, {"worker"}), (self.root / "gone", {"worker"})):
            with self.subTest(path=path):
                reviewed = {self.task.id: ("worker", path, checks.checkout_identity(path, self.root))}
                self.assertEqual(snapshot.changed_refs("main", self.root, reviewed=reviewed), (False, moved))

    def test_incomplete_live_review_retries_once_then_blocks(self):
        snapshot = checks.snapshot_target_merges
        for field in ("task_refs", "merges"):
            def incomplete(*args, **kwargs):
                result = snapshot(*args, **kwargs)
                getattr(result, field).clear()
                return result

            with self.subTest(field=field), patch.object(checks, "snapshot_target_merges", side_effect=incomplete) as read:
                row = self.board()
                self.assertEqual(read.call_count, 2)
                self.assertIs(row["ready"], False)
                self.assertIn("doctor_fail", str(row["blockers"]))
                read.reset_mock()
                self.assertEqual(self.summary(), (0, 1, 0))
                self.assertEqual(read.call_count, 2)

    def test_literal_ref_shaped_task_across_readers(self):
        self.task.branch = "refs/heads/worker"
        git(self.wt, "switch", "-qc", self.task.branch)
        (self.wt / "a.txt").write_bytes(b"worker\n")
        (self.wt / "outside.py").write_bytes(b"outside\n")
        commit(self.wt, "conflicting worker")
        self.assertEqual(git(self.wt, "symbolic-ref", "HEAD"), "refs/heads/refs/heads/worker")
        row = self.board()
        self.assertIs(row["ready"], False)
        self.assertEqual((row["violations"], row["ahead"]), (1, 2))
        self.assertIn("merge_conflict", [b["code"] for b in row["blockers"]])
        self.assertIn("a.txt", str(row["blockers"]))
        self.assertEqual(self.summary(), (0, 1, 1))
        text = peer_review.build_peer_review([self.task], self.cfg, self.root, lang="en")
        self.assertIn("2 commit(s) ahead (1 behind)", text)
        self.assertIn("CONFLICT (a.txt)", text)
        self.assertNotIn("clean", text)
        payload = pr.build_pr(self.root, self.cfg, self.task)
        self.assertIs(payload["ready"], False)
        self.assertEqual(payload["scope"]["outside"], ["outside.py"])
        self.assertEqual(payload["target_conflicts"], ["a.txt"])
        self.assertEqual(len(payload["commits"]), 2)

    def assert_ambiguous_target_blocked(self):
        self.assertIsNone(gitops.resolve_local_branch(self.cfg.target, self.root))
        with self.assertRaisesRegex(gitops.GitError, "ambiguous target branch 'refs/heads/main'"):
            checks.snapshot_target_tip(self.cfg.target, gitops.branch_snapshot(cwd=self.root), self.root)
        self.assertIs(self.board()["ready"], False)
        self.assertEqual(self.summary(), (0, 1, 0))
        self.assertIs(pr.build_pr(self.root, self.cfg, self.task)["ready"], False)
        text = peer_review.build_peer_review([self.task], self.cfg, self.root, lang="en")
        self.assertIn("unable to check", text)
        with patch.object(gitops, "merge_tree_conflicts", wraps=gitops.merge_tree_conflicts) as probe:
            for fallback in (False, True):
                with self.subTest(fallback=fallback), patch.object(
                    cli, "_branch_snapshot", wraps=cli._branch_snapshot,
                    side_effect=gitops.GitError("unavailable") if fallback else None,
                ):
                    digest = standup.collect_standup(self.root, self.cfg, [self.task])
                    self.assertEqual(digest["ready"], [])
                    self.assertEqual(digest["blocked"][0]["blockers"], ["git_error"])
            message = f"ambiguous target branch {self.cfg.target!r}"
            with self.subTest(reader="review --json"):
                out = io.StringIO()
                with (patch.object(config, "find_board_root", return_value=self.root),
                      patch.object(config, "load_config", return_value=self.cfg), redirect_stdout(out)):
                    self.assertEqual(cli.main(["review", self.task.id, "--json"]), 0)
                payload = json.loads(out.getvalue())
                self.assertIs(payload["ready"], False)
                self.assertIn(message, str(payload["blockers"]))
            with self.subTest(reader="done"):
                blockers, _ = cli._done_readiness(self.task, self.cfg, self.root)
                self.assertIn(message, str(blockers))
            probe.assert_not_called()

    def test_ambiguous_full_target_across_readers(self):
        self.cfg = replace(self.cfg, target="refs/heads/main")
        path = self.root / ".taskboard" / "tasks" / "T001.md"
        path.parent.mkdir()
        path.write_text(sheet.dump(self.task), encoding="utf-8")
        git(self.root, "switch", "-qc", self.cfg.target)
        with self.subTest(equal_tips=True):
            self.assert_ambiguous_target_blocked()
        (self.root / "b.txt").write_bytes(b"target\n")
        git(self.root, "add", "b.txt")
        git(self.root, "commit", "-qm", "conflicting literal target")
        git(self.root, "switch", "-q", "main")
        with self.subTest(equal_tips=False):
            self.assert_ambiguous_target_blocked()

    def test_literal_only_target(self):
        self.cfg = replace(self.cfg, target="refs/heads/main")
        git(self.root, "branch", self.cfg.target, "HEAD")
        git(self.root, "branch", "-m", "main", "original")
        self.assertIs(self.board()["ready"], True)
        self.assertIs(pr.build_pr(self.root, self.cfg, self.task)["ready"], True)
        self.assertTrue(standup.collect_standup(self.root, self.cfg, [self.task])["ready"])
        self.assertTrue(json.loads(cli._build_review_json(self.task, self.cfg, self.root))["ready"])
        self.assertEqual(cli._done_readiness(self.task, self.cfg, self.root)[0], [])

    def test_checkout_requires_canonical_name_even_when_oid_matches(self):
        branches = cli._branch_snapshot(self.cfg, self.root, ahead_behind=True)
        branches["worker"]["canonical_branch"] = "other"
        row = cli._task_board_row(self.task, self.cfg, self.root, branches, target_merge_verdict=[])
        self.assertIs(row["ready"], False)
        self.assertIn("instead of 'other'", str(row["blockers"]))

    def test_peer_discards_old_board_counts_even_without_retry(self):
        row = cli._build_board_rows([self.task], self.cfg, self.root, for_peer_review=True)[0][0]
        self.assertEqual((row["ahead"], row["behind"]), (1, 1))
        (self.wt / "a.txt").write_bytes(b"worker\n")
        timestamp = int(git(self.wt, "log", "-1", "--format=%ct")) + 600
        with patch.dict(os.environ, GIT_COMMITTER_DATE=f"@{timestamp} +0000"):
            commit(self.wt, "conflicting worker")
        for counts in (True, False):
            branches = cli._branch_snapshot(self.cfg, self.root, ahead_behind=counts)
            with self.subTest(counts=counts), patch.object(peer_review, "_read_branches") as refresh:
                text = peer_review.build_peer_review(
                    [self.task], self.cfg, self.root, lang="en", branches=branches, rows_by_id={self.task.id: row},
                )
                refresh.assert_not_called()
                self.assertIn("2 commit(s) ahead (1 behind)", text)
                self.assertIn(peer_review._format_commit_time(timestamp), text)
                self.assertIn("CONFLICT (a.txt)", text)

    def test_peer_only_reuses_verified_legacy_counts(self):
        row = cli._build_board_rows([self.task], self.cfg, self.root, for_peer_review=True)[0][0]
        branches = cli._branch_snapshot(self.cfg, self.root, ahead_behind=False)
        target = branches["main"]["tip"]
        with patch.object(gitops, "rev_list_count", wraps=gitops.rev_list_count) as count:
            def collect(cached):
                return peer_review.collect_task_entry(
                    self.task, self.cfg, self.root, branches=branches, target_tip=target,
                    target_merge_verdict=[], row=cached,
                )

            self.assertEqual(collect(row)["ahead"], 1)
            count.assert_not_called()
            self.assertEqual(collect({"ahead": 99, "behind": 88})["ahead"], 1)
            count.assert_called_once_with(target, branches["worker"]["tip"], cwd=self.root)
            count.reset_mock()
            branches["worker"].update(ahead=1, behind=1, target_tip=target)
            self.assertEqual(collect(dict(row, ahead=99))["ahead"], 1)
            count.assert_not_called()


class StartupBudget(unittest.TestCase):
    def test_cold_imports(self):
        modules = doctor._startup_modules()
        self.assertEqual(modules["cli_parser"], 6)
        self.assertEqual(modules["mcp_server"], 3)
        self.assertEqual(modules["mcp_scan"], 3)
        self.assertEqual(modules["top_tui"], 11)
        self.assertEqual(modules["adapters_load"], 3)
        self.assertIs(modules["sqlite3_loaded"], False)
