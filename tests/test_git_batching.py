"""Git process budgets and parity with individual branch and ancestry probes."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from agent_taskboard import checks, config, doctor, export, gc, gitops, scan, sheet


class GitBatchingTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.org", "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.org",
        }))
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.tasks = self.repo / ".taskboard" / "tasks"
        self.tasks.mkdir(parents=True)
        (self.tasks.parent / "config.toml").write_text('target = "main"\n', encoding="utf-8")
        self.cfg = config.load_config(self.repo)
        self.enterContext(patch.object(export.sessions, "collect_sessions", return_value=([], [])))

    def git(self, *args, cwd=None, stdin=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            input=(stdin.encode("utf-8") if stdin is not None else None),
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8").strip()

    def commit(self, cwd, filename):
        (cwd / filename).write_text(filename + "\n", encoding="utf-8")
        self.git("add", filename, cwd=cwd)
        self.git("commit", "-qm", filename, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def checkout(self, name, base="main", *, detached=False):
        path = self.home / name
        flags = ("--detach",) if detached else ("-b", name)
        self.git("worktree", "add", "-q", *flags, str(path), base)
        return path

    def save_tasks(self, tasks):
        for task in tasks:
            (self.tasks / f"{task.id}.md").write_text(sheet.dump(task), encoding="utf-8")

    def measure(self, limit, func, *args, **kwargs):
        # Count direct subprocess calls as well as Git wrappers (including GC).
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            result = func(*args, **kwargs)
        commands = [call.args[0][1:] for call in popen.call_args_list if call.args[0][0] == "git"]
        self.assertGreater(len(commands), 0)
        self.assertLessEqual(len(commands), limit, commands)
        self.assertFalse(any(cmd[0] == "show-ref" for cmd in commands), commands)
        return result, len(commands)

    def test_constant_git_process_counts(self):
        tip = self.commit(self.repo, "base")
        counts = []
        for n in (25, 50):
            tasks = [
                sheet.Sheet(f"T{i:03}", "task", "done" if i % 2 else "dropped", branch=f"b/{i}")
                for i in range(1, n + 1)
            ]
            self.save_tasks(tasks)
            # Both present and absent branches scale with the number of sheets.
            self.git("update-ref", "--stdin", stdin="".join(
                f"update refs/heads/{t.branch} {tip}\n" for t in tasks[::2]
            ))
            (result, code), g = self.measure(4, gc.run_gc, self.repo, self.cfg, tasks)
            self.assertEqual(code, 0)
            self.assertEqual(len(result["candidates"]), len(tasks[::2]))
            (health, code), d = self.measure(12, doctor.run_doctor, self.repo)
            self.assertEqual(code, 0, health)
            leftovers = next(c for c in health["checks"] if c["name"] == "leftovers")
            self.assertIn(f"{len(tasks[::2])} done/dropped", leftovers["message"])
            data, e = self.measure(8, export.build_export, self.repo, self.cfg, tasks, use_cache=False)
            self.assertEqual(len(data["tasks"]), n)
            counts.append((g, d, e))
        self.assertEqual(counts[0], counts[1])

    def test_unresolvable_and_option_like_targets(self):
        with patch.object(gitops, "_run") as run:
            for target in (None, 1, "", "--all", "ma\x00in", "--help", "-a", "--format=%(objectname)"):
                self.assertIsNone(gitops.merged_branches(target, self.repo))
                self.assertFalse(gc.is_branch_merged("topic", target, self.repo))
                self.assertFalse(gc.is_branch_merged(target, "main", self.repo))
            run.assert_not_called()
        self.assertIsNone(gitops.merged_branches("HEAD", self.repo))
        self.commit(self.repo, "base")
        self.assertIsNone(gitops.merged_branches("missing", self.repo))
        with patch.object(gitops, "_run", side_effect=gitops.GitError("failed")):
            self.assertIsNone(gitops.merged_branches("main", self.repo))

    def test_target_oid_validation_and_resolution_order(self):
        for oid in ("a" * 40, "b" * 64, "A" * 40, "a" * 41, "z" * 64, "a" * 40 + "\nextra"):
            with self.subTest(oid=oid), patch.object(gitops, "_run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, oid + "\n")
                expected = oid if oid in ("a" * 40, "b" * 64) else None
                self.assertEqual(gitops.resolve_target_commit("main", self.repo), expected)
                run.assert_called_once_with(
                    ["rev-parse", "--verify", "--quiet", "refs/heads/main^{commit}"],
                    cwd=self.repo, check=False,
                )

    def test_target_branch_wins_over_tag_and_other_revisions_still_work(self):
        base = self.commit(self.repo, "base")
        tip = self.commit(self.checkout("topic"), "new")
        self.git("tag", "main", tip)
        self.git("tag", "-a", "release", "-m", "release", tip)
        self.git("update-ref", "refs/remotes/origin/main", tip)
        for target in ("main", "refs/heads/main", "HEAD", "@"):
            with self.subTest(target=target):
                self.assertEqual(gitops.resolve_target_commit(target, self.repo), base)
                self.assertNotIn("topic", gitops.merged_branches(target, self.repo))
                self.assertFalse(gc.is_branch_merged("topic", target, self.repo))
        for target in ("refs/tags/main", "origin/main", "release", tip):
            with self.subTest(target=target):
                self.assertEqual(gitops.resolve_target_commit(target, self.repo), tip)
                self.assertIn("topic", gitops.merged_branches(target, self.repo))
                self.assertTrue(gc.is_branch_merged("topic", target, self.repo))

    def test_snapshot_never_formats_raw_target(self):
        tip = self.commit(self.repo, "base")
        for target in ("main)", "%(refname)", "main)%09%(objectname"):
            with self.subTest(target=target):
                snap = gitops.branch_snapshot(target, self.repo, ahead_behind=True)
                self.assertNotIn("ahead", snap["main"])
                # Even a real branch containing format characters must use its OID.
                self.git("branch", target, tip)
                with patch.object(gitops, "_run", wraps=gitops._run) as run:
                    try:
                        snap = gitops.branch_snapshot(target, self.repo, ahead_behind=True)
                    except gitops.GitError as exc:
                        self.assertIn("unknown field name", str(exc))  # Git < 2.41
                    else:
                        self.assertEqual(snap["main"]["ahead"], 0)
                    fmt = run.call_args.args[0][1]
                    self.assertTrue(fmt.endswith(f"%(ahead-behind:{tip})"), fmt)
                    self.assertNotIn(target, fmt)

    def test_invalid_utf8_never_aliases_a_real_replacement_character(self):
        tip = self.commit(self.repo, "base")
        names = [b"foo\xff", "foo\ufffd".encode()]
        real_run = subprocess.run

        def emit_refs(args, **kwargs):
            if args[1] != "for-each-ref":
                return real_run(args, **kwargs)
            self.assertIs(kwargs["text"], False)
            suffix = b"" if args[2].startswith("--merged=") else f"\t{tip}\t0".encode()
            return subprocess.CompletedProcess(args, 0, b"".join(n + suffix + b"\n" for n in names), b"")

        with patch.object(subprocess, "run", side_effect=emit_refs):
            with self.assertRaisesRegex(gitops.GitError, "non-UTF-8 branch name in refs/heads"):
                gitops.branch_snapshot(cwd=self.repo)
            self.assertIsNone(gitops.local_branch_names(self.repo))
            self.assertIsNone(gitops.merged_branches("main", self.repo))

    def test_case_only_misses_use_git_for_gc_and_doctor(self):
        self.commit(self.repo, "base")
        worker = self.checkout("worker")
        self.commit(worker, "new")
        active = self.checkout("active")
        self.git("branch", "other")
        tasks = [
            sheet.Sheet("T001", "done", "done", branch="worker", extra={"worktree": str(worker)}),
            sheet.Sheet("T002", "doing", "doing", branch="active", extra={"worktree": str(active)}),
            sheet.Sheet("T003", "done", "done", branch="other"),
        ]
        self.save_tasks(tasks)
        # Simulate loose refs whose stored spelling differs from the Git lookup.
        names = {"MAIN", "WORKER", "ACTIVE", "other"}
        with patch.object(gitops, "local_branch_names", return_value=names), \
                patch.object(gitops, "branch_exists", wraps=gitops.branch_exists) as exists, \
                patch.object(gc, "is_branch_merged", wraps=gc.is_branch_merged) as ancestor:
            result, code = gc.run_gc(self.repo, self.cfg, tasks)
            self.assertEqual(code, 0)
            self.assertEqual(result["candidates"][0]["action"], "skip: unmerged")
            ancestor.assert_called_once_with("worker", "main", self.repo)
            health, code = doctor.run_doctor(self.repo)
            self.assertEqual(code, 0, health)
            states = {item["name"]: item["status"] for item in health["checks"]}
            self.assertEqual((states["config"], states["active"]), ("OK", "OK"))
            self.assertEqual([c.args[0] for c in exists.call_args_list], ["worker", "main", "active", "worker"])
        with patch.object(gitops, "branch_exists", return_value=False) as exists:
            self.assertEqual(gitops.branch_in_snapshot("worker", names, self.repo), (False, False))
            self.assertEqual(gitops.branch_in_snapshot("other", names, self.repo), (True, False))
            self.assertEqual(gitops.branch_in_snapshot("absent", names, self.repo), (False, False))
            exists.assert_called_once_with("worker", cwd=self.repo)

    def test_managed_apply_rechecks_ancestry_and_status(self):
        self.commit(self.repo, "base")
        worker = self.checkout("worker")
        dirty = self.checkout("dirty")
        tasks = [
            sheet.Sheet("T001", "done", "done", branch="worker", extra={"worktree": str(worker)}),
            sheet.Sheet("T002", "done", "done", branch="dirty", extra={"worktree": str(dirty)}),
        ]
        dry, _ = gc.run_gc(self.repo, self.cfg, tasks)
        self.assertEqual([c["action"] for c in dry["candidates"]], ["remove", "remove"])
        tip = self.commit(worker, "new")
        (dirty / "new").touch()
        with patch.object(gc, "collect_candidates", return_value=dry["candidates"]), \
                patch.object(gitops, "worktree_remove", side_effect=AssertionError):
            result, code = gc.run_gc(self.repo, self.cfg, tasks, apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(result["summary"]["failed"], 2)
        self.assertIn("no longer merged", result["errors"][0]["error"])
        self.assertIn("uncommitted", result["errors"][1]["error"])
        self.assertEqual(self.git("rev-parse", "worker"), tip)
        self.assertTrue((worker / "new").exists() and (dirty / "new").exists())

    def test_foreign_apply_validates_all_changes_before_deleting_ignored_files(self):
        self.commit(self.repo, "base")
        paths = [self.checkout(name) for name in ("worker", "tracked", "untracked")]
        for path in paths:
            (path / "cache").write_text("preserve", encoding="utf-8")
        dry, _ = gc.run_foreign_gc(self.repo, "main", ignore_untracked=["cache"])
        self.assertEqual(dry["summary"]["removable"], 3)
        tip = self.commit(paths[0], "new")
        (paths[1] / "base").write_text("edited", encoding="utf-8")
        (paths[2] / "zzz").touch()  # Sorts after the ignored path in git status.
        with patch.object(gc, "collect_foreign_worktrees", return_value=dry["worktrees"]), \
                patch.object(gitops, "worktree_remove", side_effect=AssertionError):
            result, code = gc.run_foreign_gc(self.repo, "main", ignore_untracked=["cache"], apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(result["summary"]["failed"], 3)
        self.assertTrue(any("no longer merged" in e["error"] for e in result["errors"]))
        self.assertEqual(self.git("rev-parse", "worker"), tip)
        for path in paths:
            self.assertEqual((path / "cache").read_text(encoding="utf-8"), "preserve")
            self.assertTrue(gitops.branch_exists(path.name, cwd=self.repo))

    def test_tag_collision_and_gc_parity(self):
        base = self.commit(self.repo, "base")
        clean = self.checkout("clean")
        dirty = self.checkout("dirty")
        (dirty / "scratch").touch()
        worker = self.checkout("worker")
        tip = self.commit(worker, "new")
        # The two tags would reverse both decisions if Git resolved short names.
        self.git("tag", "worker", base)
        self.git("tag", "clean", tip)
        snap = gitops.branch_snapshot(cwd=self.repo)
        self.assertEqual(snap["worker"]["tip"], tip)
        self.assertEqual(snap["clean"]["tip"], base)
        self.assertEqual(gitops.merged_branches("main", self.repo), {"clean", "dirty", "main"})
        tasks = [
            sheet.Sheet("T001", "gone", "dropped", branch="gone"),
            sheet.Sheet("T002", "merged", "done", branch="clean", extra={"worktree": str(clean)}),
            sheet.Sheet("T003", "dirty", "done", branch="dirty", extra={"worktree": str(dirty)}),
            sheet.Sheet("T004", "open", "dropped", branch="worker", extra={"worktree": str(worker)}),
        ]
        ids = [t.id for t in tasks]
        for include in (False, True):
            expected = [gc.evaluate_candidate(
                t, self.cfg, self.repo, include_unmerged=include,
                existing_branches=None, merged_branches=None,
            ) for t in tasks]
            self.assertEqual([item["action"] for item in expected], [
                "skip: missing", "remove", "skip: dirty",
                "remove-worktree" if include else "skip: unmerged",
            ])
            with patch.object(gc, "is_branch_merged", side_effect=AssertionError):
                actual = gc.collect_candidates(
                    tasks, self.cfg, self.repo, task_ids=ids, include_unmerged=include,
                )
            self.assertEqual(actual, expected)
        with patch.object(gitops, "merged_branches", return_value=None):
            fallback = gc.collect_foreign_worktrees(self.repo, "main")
        with patch.object(gc, "is_branch_merged", side_effect=AssertionError), \
                patch.object(gitops, "merged_branches", wraps=gitops.merged_branches) as merged:
            self.assertEqual(gc.collect_foreign_worktrees(self.repo, "main"), fallback)
            merged.assert_called_once_with("main", cwd=self.repo)

    def test_no_unnecessary_gc_queries(self):
        task = sheet.Sheet("T001", "task", "done", branch="gone")
        with patch.object(gitops, "_run", side_effect=AssertionError):
            self.assertEqual(gc.collect_candidates([], self.cfg, self.repo), [])
            self.assertEqual(gc.collect_candidates([task], self.cfg, self.repo, existing_branches=set()), [])
            result = gc.collect_candidates(
                [task], self.cfg, self.repo, existing_branches={"gone"}, merged_branches=set(),
            )
            self.assertEqual(result[0]["action"], "skip: unmerged")

    def test_doctor_export_and_evidence_fallback(self):
        tip = self.commit(self.repo, "base")
        self.git("branch", "topic")
        tasks = [
            sheet.Sheet("T001", "done", "done", branch="topic"),
            sheet.Sheet("T002", "missing", "doing", branch="absent"),
            sheet.Sheet("T003", "active", "doing", branch="topic"),
        ]
        self.save_tasks(tasks)
        runs = self.tasks.parent / "runs"
        runs.mkdir()
        for task in tasks:
            (runs / f"{task.id}.jsonl").write_text(
                json.dumps({"exit_code": 0, "head_sha": tip}) + "\n", encoding="utf-8",
            )
            expected = checks.evaluate_test_evidence(self.repo, self.cfg, task, head_resolved=False)
            with patch.object(gitops, "rev_parse", side_effect=AssertionError):
                actual = checks.evaluate_test_evidence(
                    self.repo, self.cfg, task, current_head=tip if task.branch == "topic" else None,
                    head_resolved=True,
                )
            self.assertEqual(actual, expected)
        with patch.object(gitops, "branch_snapshot", side_effect=gitops.GitError("failed")) as failed:
            health = doctor.run_doctor(self.repo)
            failed.assert_called_once_with(cwd=self.repo)
            payload = export.build_export(self.repo, self.cfg, tasks, use_cache=False)
        with patch.object(gitops, "branch_snapshot", wraps=gitops.branch_snapshot) as snapshot, \
                patch.object(gitops, "branch_exists", side_effect=AssertionError):
            self.assertEqual(doctor.run_doctor(self.repo), health)
            snapshot.assert_called_once_with(cwd=self.repo)
        with patch.object(gitops, "rev_parse", side_effect=AssertionError):
            actual = export.build_export(self.repo, self.cfg, tasks, use_cache=False)
        for data in (payload, actual):
            data.pop("generated")
        self.assertEqual(actual, payload)

    def test_active_export_uses_one_target_lookup_and_batched_counts(self):
        tip = self.commit(self.repo, "base")
        tasks = [
            sheet.Sheet(f"T{i:03}", "task", "doing", branch=f"b/{i}", base=tip)
            for i in range(1, 26)
        ]
        self.git("update-ref", "--stdin", stdin="".join(
            f"update refs/heads/{t.branch} {tip}\n" for t in tasks
        ))
        counts = []
        for size in (1, 25):
            with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen, \
                    patch.object(checks, "base_ref", wraps=checks.base_ref) as base:
                data = export.build_export(self.repo, self.cfg, tasks[:size], use_cache=False)
            self.assertEqual(len(data["tasks"]), size)
            base.assert_called_once_with(self.cfg, self.repo)
            commands = [c.args[0][1:] for c in popen.call_args_list if c.args[0][0] == "git"]
            probes = [cmd for cmd in commands if cmd[0] == "show-ref"]
            self.assertLessEqual(len(probes), 4, probes)
            self.assertTrue(all(cmd[-1] == "refs/heads/main" for cmd in probes), probes)
            counts.append(len(probes))
            self.assertEqual(sum(cmd[0] == "diff" for cmd in commands), size)
            snapshots = [cmd for cmd in commands if cmd[0] == "for-each-ref"]
            self.assertIn("%(ahead-behind:", snapshots[0][1])
            if len(snapshots) == 1:
                self.assertFalse(any(cmd[0] == "rev-list" for cmd in commands), commands)
            else:  # Git < 2.41 retries without the atom.
                self.assertEqual(len(snapshots), 2)
                self.assertEqual(sum(cmd[0] == "rev-list" for cmd in commands), size)
        self.assertEqual(counts[0], counts[1])

    def test_export_older_git_and_missing_target_keep_task_bases(self):
        tip = self.commit(self.repo, "base")
        self.git("branch", "topic")
        task = sheet.Sheet("T001", "active", "doing", branch="topic", base=tip)
        snap = gitops.branch_snapshot(cwd=self.repo)
        with patch.object(gitops, "branch_snapshot", side_effect=[gitops.GitError("unsupported"), snap]), \
                patch.object(gitops, "rev_list_count", wraps=gitops.rev_list_count) as count:
            export.build_export(self.repo, self.cfg, [task], use_cache=False)
            count.assert_called_once_with("refs/heads/main", "refs/heads/topic", cwd=self.repo)
        self.git("branch", "-m", "main", "renamed")
        with patch.object(gitops, "branch_exists", wraps=gitops.branch_exists) as exists, \
                patch.object(gitops, "rev_list_count", wraps=gitops.rev_list_count) as count:
            export.build_export(self.repo, self.cfg, [task], use_cache=False)
            exists.assert_called_once_with("main", cwd=self.repo)
            count.assert_called_once_with(tip, "refs/heads/topic", cwd=self.repo)

    def test_export_rechecks_live_evidence_after_task_probe_failure(self):
        tip = self.commit(self.repo, "base")
        task = sheet.Sheet("T001", "active", "doing", branch="topic", base=tip)
        runs = self.tasks.parent / "runs"
        runs.mkdir()
        (runs / "T001.jsonl").write_text(
            json.dumps({"exit_code": 0, "head_sha": tip, "isolated": True}) + "\n", encoding="utf-8",
        )

        def deleted(*args, **kwargs):
            self.git("branch", "-d", "topic")
            raise failure

        for probe, failure in (("task_changed_paths", gitops.GitError("gone")),
                               ("task_ahead_behind", OSError("gone"))):
            self.git("branch", "topic")
            snap = gitops.branch_snapshot(cwd=self.repo)
            with self.subTest(probe=probe), patch.object(gitops, "branch_snapshot", return_value=snap), \
                    patch.object(checks, probe, side_effect=deleted), \
                    patch.object(gitops, "rev_parse", wraps=gitops.rev_parse) as live, \
                    patch.object(checks, "evaluate_test_evidence", wraps=checks.evaluate_test_evidence) as evidence, \
                    patch.object(checks, "test_status", wraps=checks.test_status) as status:
                export.build_export(self.repo, self.cfg, [task], use_cache=False)
                evidence.assert_called_once_with(
                    self.repo, self.cfg, task, current_head=None, head_resolved=False,
                )
                live.assert_called_once_with("refs/heads/topic", cwd=self.repo)
                self.assertEqual(status.call_args.args[0]["state"], "stale")

    def stack(self):
        base = self.commit(self.repo, "base")
        parent = self.checkout("a")
        left = self.commit(parent, "shared")
        child = self.checkout("b", "a")
        right = self.commit(child, "child")
        return base, left, right

    def test_stacked_and_identical_detached_tips(self):
        base, left, right = self.stack()
        self.checkout("c", left, detached=True)
        self.checkout("d", left, detached=True)
        with patch.object(gitops, "merge_base", wraps=gitops.merge_base) as ancestor, \
                patch.object(gitops, "changed_files", wraps=gitops.changed_files) as diff, \
                patch.object(gitops, "rev_list_count", wraps=gitops.rev_list_count) as count:
            data = scan.collect_scan(self.repo)
        self.assertFalse(data["errors"] or data["mergeable"] or data["pending"] or data["conflicts"])
        self.assertEqual(ancestor.call_args_list, [
            call(left, right, cwd=self.repo), call(right, left, cwd=self.repo),
        ])
        self.assertTrue(all(c.args[0] != c.args[1] for c in diff.call_args_list))
        # The reverse pairs (child vs detached parent) share one child diff.
        self.assertEqual([c.args for c in diff.call_args_list].count((left, right)), 1)
        self.assertGreaterEqual(count.call_count, 2)
        self.assertEqual([r["ahead"] for r in data["worktrees"]], [0, 1, 2, 1, 1])
        self.assertEqual(data["target"]["head"], base)

    def test_local_only_and_required_diff_failures(self):
        base, left, right = self.stack()
        for name in ("a", "b"):
            (self.home / name / "shared").write_text("local", encoding="utf-8")
        with patch.object(gitops, "merge_base", side_effect=AssertionError):
            data = scan.collect_scan(self.repo, file="shared", lines=True, with_tasks=True)
        self.assertEqual(data["pending"], [{"a": "W2", "b": "W3", "files": ["shared"]}])
        self.assertEqual(data["errors"], [])
        (self.home / "b" / "shared").write_text("shared\n", encoding="utf-8")
        original = gitops.changed_files

        def fail_pair(other, tip, cwd):
            if other == base:
                return original(other, tip, cwd=cwd)
            self.assertEqual((other, tip), (left, right))
            raise gitops.GitError("diff failed")

        with patch.object(gitops, "changed_files", side_effect=fail_pair):
            data = scan.collect_scan(self.repo)
        self.assertEqual(data["errors"], [{"tasks": ["W2", "W3"], "code": "diff_failed"}])
        self.assertEqual(scan.exit_code(data, "never"), 2)
        self.checkout("c", left, detached=True)
        with patch.object(gitops, "merge_base", side_effect=gitops.GitError("failed")):
            data = scan.collect_scan(self.repo)
        self.assertEqual(data["errors"], [
            {"tasks": ["W2", "W3"], "code": "diff_failed"},
            {"tasks": ["W3", "W4"], "code": "diff_failed"},
        ])

    def test_scan_counts_require_matching_tips_and_both_counts(self):
        base, left, right = self.stack()
        snap = {"a": {"tip": left, "ahead": 1, "behind": 0},
                "b": {"tip": right, "ahead": 2, "behind": 0}}
        with patch.object(gitops, "branch_snapshot", return_value=snap) as snapshot, \
                patch.object(gitops, "rev_list_count", side_effect=AssertionError):
            expected = scan.collect_scan(self.repo, current_only=True)
            snapshot.assert_called_once_with(base, cwd=self.repo, ahead_behind=True)
        expected.pop("generated_at")
        for partial in (None, {"a": {"tip": right, "ahead": 9, "behind": 0},
                               "b": {"tip": right, "ahead": 9}}):
            error = gitops.GitError("unsupported") if partial is None else None
            with patch.object(gitops, "branch_snapshot", return_value=partial, side_effect=error), \
                    patch.object(gitops, "rev_list_count", wraps=gitops.rev_list_count) as count:
                data = scan.collect_scan(self.repo, current_only=True)
            data.pop("generated_at")
            self.assertEqual(data, expected)
            self.assertEqual([c.args for c in count.call_args_list], [(base, left), (base, right)])


class StartupTests(unittest.TestCase):
    def test_locked_import_budgets(self):
        counts = doctor._startup_modules()
        self.assertEqual(counts["cli_parser"], 6)
        self.assertEqual(counts["mcp_server"], 3)
        self.assertEqual(counts["mcp_scan"], 3)
        self.assertLessEqual(counts["top_tui"], 13)
        self.assertLessEqual(counts["adapters_load"], 4)
        self.assertIs(counts["sqlite3_loaded"], False)


class Round2AuditClosureTests(unittest.TestCase):
    def _git(self, cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True,
        ).stdout.strip()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git(self.repo, "init", "-q", "-b", "main")
        self._git(self.repo, "config", "user.email", "test@example.com")
        self._git(self.repo, "config", "user.name", "Test")
        (self.repo / "a.txt").write_text("base\n", encoding="utf-8")
        self._git(self.repo, "add", ".")
        self._git(self.repo, "commit", "-q", "-m", "init")
        (self.repo / ".taskboard").mkdir()
        (self.repo / ".taskboard" / "config.toml").write_text(
            f'target = "main"\nworktree_root = "{(self.root / "wts").as_posix()}"\n',
            encoding="utf-8",
        )

    def test_doctor_case_insensitive_ref_alias_vs_distinct_case(self):
        cfg = config.load_config(self.repo)
        wt = self.root / "wts" / "T001"
        self._git(self.repo, "worktree", "add", "-q", "-b", "feat/case", str(wt), "main")
        task = sheet.Sheet(id="T001", title="Case", agent="codex", status="doing", branch="FEAT/CASE")
        # Simulated case-insensitive loose ref alias: only lowercase in snapshot, uppercase resolves.
        with patch.object(gitops, "branch_exists", return_value=True):
            entry = doctor._check_active_tasks(
                [task], cfg, self.repo,
                existing_branches={"main", "feat/case"},
                lower_branches={"main", "feat/case"},
            )
        self.assertEqual(entry["status"], "OK", entry)
        # Simulated case-sensitive repo where BOTH spellings exist distinctly: MUST still FAIL.
        with patch.object(gitops, "branch_exists", return_value=True):
            distinct = doctor._check_active_tasks(
                [task], cfg, self.repo,
                existing_branches={"main", "feat/case", "FEAT/CASE"},
                lower_branches={"main", "feat/case"},
            )
        self.assertEqual(distinct["status"], "FAIL", distinct)

    def test_direct_apply_with_target_none_and_status_probe_commit_race(self):
        # 1. Direct apply_candidate(target=None) still checks ancestry against config target.
        wt1 = self.root / "wts" / "T001"
        self._git(self.repo, "worktree", "add", "-q", "-b", "codex/unmerged", str(wt1), "main")
        (wt1 / "u.txt").write_text("unmerged\n", encoding="utf-8")
        self._git(wt1, "add", ".")
        self._git(wt1, "commit", "-q", "-m", "unmerged")
        cand = {"id": "T001", "status": "done", "worktree": str(wt1),
                "branch": "codex/unmerged", "action": "remove"}
        err = gc.apply_candidate(cand, self.repo)
        self.assertIsNotNone(err)
        self.assertTrue(wt1.exists())

        # 2. Managed branch absent in snapshot (branch=None) yet unmerged in live worktree
        # or reappearing as the declared sheet branch even when worktree is on merged main.
        cand_no_branch = {"id": "T001", "status": "done", "worktree": str(wt1),
                          "branch": None, "action": "remove"}
        err2 = gc.apply_candidate(cand_no_branch, self.repo, target="main")
        self.assertIsNotNone(err2)
        self.assertTrue(wt1.exists())

        wt_on_main = self.root / "wts" / "T003"
        self._git(self.repo, "worktree", "add", "-q", "-b", "codex/merged-live", str(wt_on_main), "main")
        cfg = config.load_config(self.repo)
        in_mem = sheet.Sheet(
            id="T003", title="Reappeared", agent="codex", status="done", branch="codex/unmerged",
        )
        # Snapshot omits codex/unmerged so candidate has branch=None, action=remove,
        # while codex/unmerged actually exists and is unmerged and wt_on_main is on a merged branch.
        cand_reappeared = gc.evaluate_candidate(
            in_mem, cfg, self.repo, existing_branches={"main", "codex/merged-live"},
        )
        self.assertIsNone(cand_reappeared["branch"])
        self.assertEqual(cand_reappeared["action"], "remove")
        err2b = gc.apply_candidate(cand_reappeared, self.repo)
        self.assertIsNotNone(err2b)
        self.assertIn("no longer merged", err2b)
        self.assertTrue(wt_on_main.exists())

        # 3. Concurrent commit DURING uncommitted_files status probe aborts managed worktree_remove.
        wt2 = self.root / "wts" / "T002"
        self._git(self.repo, "worktree", "add", "-q", "-b", "codex/race", str(wt2), "main")
        cand2 = {"id": "T002", "status": "done", "worktree": str(wt2),
                 "branch": "codex/race", "action": "remove"}
        real_uncommitted = gitops.uncommitted_files

        def commit_during_status(path):
            (wt2 / "late.txt").write_text("late\n", encoding="utf-8")
            self._git(wt2, "add", ".")
            self._git(wt2, "commit", "-q", "-m", "late commit")
            return real_uncommitted(path)

        with patch.object(gitops, "uncommitted_files", side_effect=commit_during_status):
            err3 = gc.apply_candidate(cand2, self.repo, target="main")
        self.assertIsNotNone(err3)
        self.assertIn("no longer merged", err3)
        self.assertTrue(wt2.exists())

        # 4. Concurrent commit DURING foreign uncommitted_entries preserves ignored untracked files + worktree.
        wt3 = self.root / "foreign-race"
        self._git(self.repo, "worktree", "add", "-q", "-b", "foreign/race", str(wt3), "main")
        ignored = wt3 / "dist" / "keep.bin"
        ignored.parent.mkdir(parents=True)
        ignored.write_text("keep\n", encoding="utf-8")
        item = {"path": str(wt3), "branch": "foreign/race", "action": "remove"}
        real_entries = gitops.uncommitted_entries

        def commit_during_foreign_status(path):
            (wt3 / "late_foreign.txt").write_text("late\n", encoding="utf-8")
            self._git(wt3, "add", "late_foreign.txt")
            self._git(wt3, "commit", "-q", "-m", "late foreign commit")
            return real_entries(path)

        with patch.object(gitops, "uncommitted_entries", side_effect=commit_during_foreign_status):
            err4 = gc.apply_foreign_worktree(item, self.repo, ignore_untracked=["dist"])
        self.assertIsNotNone(err4)
        self.assertIn("no longer merged", err4)
        self.assertTrue(ignored.exists())
        self.assertTrue(wt3.exists())
