"""Line hints are advisory. Committed Git verdicts and incomplete scans win."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import unittest
from unittest.mock import call, patch

from agent_taskboard import cli, gitops, handoff, line_hints, scan, scan_report
from agent_taskboard.errors import AtbError, GitError
from tests.fixtures.worktree_review import WorktreeFixture


class CoordinateTests(unittest.TestCase):
    def test_gaps_and_shared_subranges(self):
        cases = [
            ([], [(3, 2)], "unknown", []),
            ([(0, 0)], [(0, 0)], "overlap", [[0, 0]]),
            ([(3, 2)], [(3, 0)], "overlap", [[3, 0]]),
            ([(3, 2)], [(4, 0)], "adjacent", []),
            ([(3, 1)], [(4, 1)], "adjacent", []),
            ([(3, 1)], [(5, 1)], "separate", []),
            ([(9, 4), (22, 2)], [(11, 4), (23, 2)], "overlap", [[11, 2], [23, 1]]),
            ([(2, 20)], [(4, 1), (10, 3)], "overlap", [[4, 1], [10, 3]]),
        ]
        for a, b, position, shared in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(line_hints.intersections(a, b), (position, shared))
                self.assertEqual(line_hints.intersections(b, a), (position, shared))
        self.assertEqual(handoff.ranges([[0, 0], [3, 0]], "zh"), "首行前, 第 3 行后")
        self.assertEqual(handoff.ranges([[4, 1], [9, 3]], "en"), "4, 9–11")

    def test_invalid_patch_or_many_hunks_is_not_a_location(self):
        head = b"diff --git a/x b/x\n"
        hunk = b"@@ -3 +3 @@\n-old\n+new\n"
        for bad in (b"", head, hunk, head + b"@@ broken", head + hunk + head + hunk,
                    head + hunk + hunk, head + b"@@ -0 +1 @@\n"):
            self.assertEqual(line_hints.parse_patch(bad), "unavailable")
        many = head + b"".join(f"@@ -{i} +{i} @@\n".encode() for i in range(1, 125))
        self.assertEqual(line_hints.parse_patch(many), "many_hunks")
        self.assertEqual(line_hints.parse_patch(head + b"Binary files a/x and b/x differ\n"), "binary")

    def test_headers_must_match_the_actual_file(self):
        raw = b"diff --git a/other b/other\n@@ -1 +1 @@\n"
        for response in (raw, raw + raw):
            with patch.object(gitops, "line_diff", return_value=response), self.assertRaises(GitError):
                line_hints._read_group(None, "base", None, ["other" if response != raw else "a", "b"])

    def test_exact_path_validation(self):
        for bad in ("", ".", "./file", "a//b", "a/../b", "/etc/passwd", "C:/repo/a", ".git/config",
                    "C:\\path", "\\\\host", "a\0b", "\ud800", None, 12, True):
            with self.subTest(bad=bad), self.assertRaises(AtbError):
                scan.validate_file(bad)
        for path in ("-A", "src/[1] a", ":(glob)*.py", "app/新文件"):
            scan.validate_file(path)

    def test_ambiguous_byte_names_cannot_become_a_false_match(self):
        def status(*_args, **_kwargs):
            return subprocess.CompletedProcess([], 0, b" M a-\xff\0 M a-\xfe\0", b"")

        with patch.object(gitops.subprocess, "run", side_effect=status), gitops.per_worktree():
            with self.assertRaisesRegex(GitError, "non-UTF-8"):
                gitops.uncommitted_entries(".")


class LineReviewTests(WorktreeFixture):
    @unittest.skipIf(os.name == "nt", "Windows does not support CR and LF filenames")
    def test_carriage_return_and_newline_are_distinct_git_paths(self):
        a, b = "src/tab\rfile.ts", "src/tab\nfile.ts"
        self.write(self.a, ["a\n"], name=a)
        self.write(self.b, ["b\n"], name=b)
        self.assertFalse(scan.collect_scan(self.repo, lines=True)["reviews"])
        self.write(self.b, ["b\n"], name=a)
        self.assertEqual(self.one(file=a)["file"], a)

    def test_html_contains_only_allowed_drafts_and_escapes_metadata(self):
        self.edit(self.a, 2)
        self.edit(self.b, 2)
        self.task("T001", "feature/checkout", allow=["docs/**"])
        self.task("T002", "feature/coupons", allow=["src/**"])
        data = scan.collect_scan(self.repo, with_tasks=True)
        row, = data["reviews"]
        hostile = "</script><script>untrusted()</script>"
        row["file"] = hostile
        html = scan_report.render_report(data, "zh")
        for value in (hostile, "private-", "private task title", "fetch(", "https://"):
            self.assertNotIn(value, html)
        payload = json.loads(html.split('id="scan-data">', 1)[1].split("</script>", 1)[0])
        drafts = payload["drafts"][row["id"]]
        self.assertEqual(set(drafts), {"en", "zh"})
        self.assertEqual(set(drafts["en"]), {"joint", "W3"})
        for lang in drafts:
            self.assertEqual(drafts[lang]["W3"], handoff.draft(data, row, "W3", lang)["draft"])
        self.assertIn("Shared base line 2", drafts["en"]["joint"])
        self.assertIn("共同基准第 2 行", drafts["zh"]["joint"])
        data["errors"].append({"tasks": [], "code": "worktrees_changed"})
        self.assertNotIn('"drafts":', scan_report.render_report(data, "en"))

    def test_watch_renews_a_stale_id_on_same_line_but_counts_stay_quiet(self):
        self.edit(self.a, 4)
        self.edit(self.b, 4)
        old = scan.collect_scan(self.a, lines=True)
        self.edit(self.b, 4, text="updated")
        new = scan.collect_scan(self.a, lines=True)
        self.assertNotEqual(scan._watch_key(old, False), scan._watch_key(new, False))
        self.assertEqual(scan._watch_key(old, True), scan._watch_key(new, True))

    def test_multiple_disjoint_intersections_staged_and_unstaged(self):
        self.edit(self.a, 9, 10, 11, 12, 22, 23)
        self.git(self.a, "add", "-A")
        self.edit(self.b, 11, 12, 13, 14, 23, 24)
        before = self.indexes()
        row = self.one()
        self.assertEqual(row["position"], "overlap")
        self.assertEqual(row["a_ranges"], [[9, 4], [22, 2]])
        self.assertEqual(row["b_ranges"], [[11, 4], [23, 2]])
        self.assertEqual(row["shared"], [[11, 2], [23, 1]])
        self.assertEqual(row["action"], "coordinate")
        self.assertEqual(before, self.indexes())
        self.assertFalse((self.repo / ".taskboard").exists())

    def test_shifted_lines_and_insertion_at_start(self):
        self.edit(self.a, 19)
        self.write(self.a, ["prefix\n"] * 20 + (self.a / self.file).read_text(encoding="utf-8").splitlines(True))
        self.commit(self.a)
        self.edit(self.b, 19)
        row = self.one()
        self.assertEqual(row["shared"], [[19, 1]])
        self.assertEqual(row["a_ranges"], [[0, 0], [19, 1]])
        self.write(self.b, ["more\n"] + self.original)
        self.assertEqual(self.one()["shared"], [[0, 0]])

    def test_identical_patches_require_all_edits_to_match(self):
        self.edit(self.a, 8, text="shared secret")
        self.edit(self.b, 8, text="shared secret")
        row = self.one()
        self.assertEqual((row["position"], row["action"]), ("identical", "confirm_submitter"))
        self.assertNotIn("shared secret", json.dumps(row))
        self.edit(self.b, 8, 33, text="shared secret")
        self.assertEqual(self.one()["position"], "overlap")

    def test_adjacent_and_separate_drafts_vs_real_conflicts(self):
        self.edit(self.a, 7)
        self.edit(self.b, 8)
        self.edit(self.a, 7, name="src/other.ts")
        self.edit(self.b, 40, name="src/other.ts")
        data = scan.collect_scan(self.repo, lines=True)
        by_file = {r["file"]: r for r in data["reviews"]}
        self.assertEqual(by_file[self.file]["position"], "adjacent")
        self.assertEqual(by_file["src/other.ts"]["position"], "separate")
        self.assertFalse(by_file["src/other.ts"]["owners"])
        self.assertEqual(scan.exit_code(data, "conflict"), 0)
        self.assertEqual(scan.exit_code(data, "overlap"), 1)
        for tree in (self.a, self.b):
            self.commit(tree)
        data = scan.collect_scan(self.repo, lines=True)
        self.assertEqual(data["conflicts"][0]["files"], [self.file])
        self.assertEqual(data["reviews"][0]["action"], "resolve_conflict")
        self.assertEqual(scan.exit_code(data, "conflict"), 1)

    def test_unsupported_paths_dont_hide_other_files(self):
        for wt in (self.a, self.b):
            self.edit(wt, 23)
            (wt / "image.bin").write_bytes(b"\0modified")
            (wt / "new.md").write_bytes(b"unfinished")
            (wt / "src/other.ts").unlink()
        data = scan.collect_scan(self.repo, lines=True)
        self.assertEqual(scan.summary_counts(data)["unknown"], 3)
        self.assertEqual(len(data["pending"][0]["files"]), 4)
        for row in data["reviews"]:
            if row["file"] == self.file:
                self.assertEqual(row["position"], "overlap")
            else:
                self.assertEqual(row["position"], "unknown")
                self.assertNotIn("id", row)
                self.assertNotIn("a_ranges", row)

    def test_staged_and_working_versions_and_large_files_need_review(self):
        for wt in (self.a, self.b):
            self.edit(wt, 8)
            self.edit(wt, 2, name="src/other.ts")
        self.git(self.a, "add", "-A")
        self.edit(self.a, 12)
        self.assertEqual(self.one(file=self.file)["reason"], "index_or_structure")
        with patch.object(line_hints, "MAX_BYTES", 100):
            self.assertEqual(self.one(file="src/other.ts")["reason"], "large")
        with patch.object(gitops, "unique_merge_base", return_value=None):
            self.assertEqual(self.one(file="src/other.ts")["reason"], "ambiguous_base")
        self.assertEqual(self.one(file="src/other.ts")["position"], "overlap")

    def test_batch_equals_single_and_exact_name_does_not_expand(self):
        for wt in (self.a, self.b):
            self.edit(wt, 12)
            self.edit(wt, 18, name="src/购物车S.ts")
            self.edit(wt, 19, name="src/other.ts")
        with patch.object(gitops, "line_diff", wraps=gitops.line_diff) as diff:
            many = scan.collect_scan(self.repo, lines=True)
        self.assertEqual(diff.call_count, 2)
        with patch.object(line_hints, "BATCH", 1):
            single = scan.collect_scan(self.repo, lines=True)
        self.assertEqual(many["reviews"], single["reviews"])
        self.assertEqual(self.one(file=self.file)["shared"], [[12, 1]])
        self.assertEqual(self.one(file="src/购物车S.ts")["shared"], [[18, 1]])
        self.assertFalse(scan.collect_scan(self.a, lines=True, file="src/*")["pending"])
        with patch.object(handoff, "REVIEW_LIMIT", 1):
            limited = scan.collect_scan(self.repo, lines=True)
            self.assertEqual(limited["unreviewed"], 2)
            self.assertEqual(len(limited["pending"][0]["files"]), 3)
            self.assertEqual(self.one(file=self.file)["shared"], [[12, 1]])

    def test_pending_never_overrides_confirmed_conflict_even_on_probe_failure(self):
        for wt in (self.a, self.b):
            self.edit(wt, 3)
            self.commit(wt)
            self.edit(wt, 8, text="same")
        data = scan.collect_scan(self.repo, lines=True)
        pending, conflict = data["reviews"]
        self.assertTrue(pending["pair_conflict"])
        self.assertTrue(pending["file_conflict"])
        self.assertTrue(conflict["local_edits"])
        self.assertNotIn("id", conflict)
        self.assertEqual(pending["position"], "identical")
        self.assertIn("confirmed commit conflict", handoff.draft(data, pending, None, "en")["draft"])
        self.assertEqual(conflict["action"], "resolve_conflict")
        with patch.object(gitops, "line_diff", side_effect=GitError("private/name")):
            failed = scan.collect_scan(self.repo, lines=True)
            self.assertEqual(scan.exit_code(failed, "conflict"), 1)
            self.assertEqual(failed["reviews"][1]["action"], "resolve_conflict")
            self.assertNotIn("private", str(failed))

    def test_older_commit_handoff_cannot_skip_a_newer_local_edit(self):
        for wt in (self.a, self.b):
            self.edit(wt, 8)
            self.commit(wt)
        original = self.one(file=self.file)
        self.edit(self.b, 8, text="revised after committing")
        data = scan.collect_scan(self.repo, lines=True, file=self.file)
        self.assertEqual(scan.exit_code(data, "conflict"), 1)
        with self.assertRaisesRegex(AtbError, "Stale"):
            handoff.find_draft(data, original["id"], None, "en")
        pending, committed = data["reviews"]
        self.assertNotIn("id", committed)
        self.assertFalse(committed["owners"])
        draft = handoff.find_draft(data, pending["id"], None, "en")
        self.assertIn("local edits", draft["draft"])
        self.assertEqual(draft["action"], "resolve_conflict")
        self.assertIn("未提交版本", scan.render_text(data, "zh"))

    def test_edit_between_reading_sides_invalidates_snapshot(self):
        self.edit(self.a, 3)
        self.edit(self.b, 3)
        original = gitops.line_diff

        def touch(cwd, *args):
            if cwd == self.b:
                self.edit(self.a, 55)
            return original(cwd, *args)

        with patch.object(gitops, "line_diff", side_effect=touch):
            changed = scan.collect_scan(self.repo, lines=True)
        self.assertEqual(scan.exit_code(changed, "never"), 2)
        self.assertEqual(changed["errors"][0]["code"], "edits_changed")
        self.assertEqual(changed["reviews"][0]["reason"], "changed")
        self.assertNotIn("id", changed["reviews"][0])
        self.assertNotIn("shared", changed["reviews"][0])

    def test_filtered_query_and_missing_checkout(self):
        self.edit(self.a, 8)
        self.edit(self.b, 8)
        self.edit(self.a, 3, name="src/other.ts")
        self.assertFalse(scan.collect_scan(self.repo, lines=True, current_only=True)["reviews"])
        query = scan.collect_scan(self.a, lines=True, current_only=True, file=self.file)
        self.assertEqual(len(query["reviews"]), 1)
        self.assertNotIn("other.ts", json.dumps(query))
        shutil.rmtree(self.checkout("lost"))
        partial = scan.collect_scan(self.a, lines=True, file=self.file)
        self.assertEqual(scan.exit_code(partial, "never"), 2)
        self.assertNotIn("id", partial["reviews"][0])
        with self.assertRaisesRegex(AtbError, "incomplete"):
            handoff.find_draft(partial, query["reviews"][0]["id"], None, "en")

    def test_inherited_git_environment_is_ignored_only_inside_scan(self):
        self.edit(self.a, 11)
        self.edit(self.b, 11)
        before = self.indexes()
        env = {"GIT_DIR": str(self.repo / ".git"), "GIT_DIFF_OPTS": "--unified=30",
               "GIT_INDEX_FILE": str(self.repo / ".git/index"), "GIT_GLOB_PATHSPECS": "1"}
        with patch.dict(os.environ, env):
            row = self.one()
            self.assertEqual(row["shared"], [[11, 1]])
            self.assertEqual(gitops.git_env()["GIT_DIFF_OPTS"], env["GIT_DIFF_OPTS"])
        self.assertEqual(self.indexes(), before)

    def test_cli_handoff_and_stale_content_on_same_line(self):
        self.edit(self.a, 6)
        self.edit(self.b, 6)
        data = json.loads(self.cli("scan", "--lines", "--json").stdout)
        row = data["reviews"][0]
        self.assertNotIn("private-", str(data))
        args = ("scan", "--file", self.file, "--handoff", row["id"], "--json")
        draft = json.loads(self.cli(*args, "--owner", row["b"], "--lang", "zh").stdout)
        self.assertEqual(draft["recipient"], row["a"])
        self.assertFalse(draft["sent"])
        self.assertIn("保留", draft["draft"])
        self.assertIn("6", draft["draft"])
        self.cli(*args, "--owner", "W1", expected=2)
        self.edit(self.b, 6, text="revised")
        self.assertIn("Stale", self.cli(*args, expected=2).stderr)

    def test_cli_summary_errors_and_incompatible_flags(self):
        self.edit(self.a, 1)
        self.edit(self.b, 2)
        args = ("scan", "--file", self.file)
        summary = self.cli(*args, "--json", "--summary").stdout
        self.assertEqual(json.loads(summary)["adjacent"], 1)
        self.assertNotIn("src/", summary)
        self.assertNotIn("feature", summary)
        self.assertIn("改动相邻", self.cli(*args, "--lang", "zh").stdout)
        for flags in (("--watch", "1"), ("--cycles", "2"), ("--owner", "W3"),
                      ("--handoff", "anything"), ("--watch", "--html", "x.html"),
                      ("--summary", "--with-tasks"), ("--file", "../x")):
            with self.subTest(flags=flags):
                self.cli("scan", *flags, expected=2)
        self.assertFalse((self.a / "x.html").exists())

    def test_watch_only_outputs_changes_and_respects_cycles(self):
        self.edit(self.a, 10)
        self.edit(self.b, 32)
        states = [scan.collect_scan(self.a, lines=True)]
        self.edit(self.b, 10)
        states.append(scan.collect_scan(self.a, lines=True))
        output = io.StringIO()
        with patch.object(scan, "collect_scan", side_effect=[states[0], states[0], states[1]]), \
                patch.object(scan, "wait_between_scans") as sleep, contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["scan", "--watch", "2", "--cycles", "3", "--json"]), 0)
        self.assertEqual(sleep.call_args_list, [call(2), call(2)])
        self.assertEqual([json.loads(line)["reviews"][0]["position"] for line in output.getvalue().splitlines()],
                         ["separate", "overlap"])


if __name__ == "__main__":
    unittest.main()
