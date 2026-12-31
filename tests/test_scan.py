"""Real Git tests for the zero-setup scanner, including detached worktrees."""

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import gitops, scan


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.env = {
            "HOME": str(self.base), "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.enterContext(patch.dict(os.environ, self.env))
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.name", "fixture")
        self.git(self.repo, "config", "user.email", "fixture@example.org")
        self.file = "路径 name.txt"
        (self.repo / self.file).write_text("one\n2\n3\n4\n5\n6\n7\n8\n9\nten\n", encoding="utf-8")
        self.commit(self.repo)

    def git(self, root, *args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

    def commit(self, root):
        self.git(root, "add", "-A")
        self.git(root, "commit", "-qm", "fixture")

    def checkout(self, name, branch=None):
        wt = self.base / name
        flags = ("-b", branch) if branch else ("--detach",)
        self.git(self.repo, "worktree", "add", "-q", *flags, str(wt), "HEAD")
        return wt

    def cli(self, *args, cwd=None, expect=0):
        proc = subprocess.run(
            [sys.executable, "-m", "agent_taskboard", "scan", *args], cwd=cwd or self.repo,
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.returncode, expect, proc.stdout + proc.stderr)
        return proc

    def test_single_checkout_without_init_or_session_reads(self):
        text = self.cli().stdout
        self.assertIn("atb serve --demo --open", text)
        self.assertNotIn("atb adopt", text)
        self.assertIn("工作树", self.cli("--lang", "zh").stdout)
        self.assertFalse((self.repo / ".taskboard").exists())
        self.assertIn("error", json.loads(self.cli("--json", "--target", "bad-ref", expect=2).stderr))
        self.assertIn("error", json.loads(self.cli("--json", cwd=self.base, expect=2).stderr))

    def test_adopt_hint_quotes_first_changed_linked_branch_in_both_languages(self):
        self.checkout("a-clean", "feature/clean")
        detached = self.checkout("b-detached")
        (detached / "draft").touch()
        worker = self.checkout("树's $draft", "claude/review")
        (self.repo / "local").touch()
        self.assertNotIn("atb adopt", self.cli().stdout)
        (worker / "draft").touch()
        for lang, label in (("en", "Next: "), ("zh", "下一步：")):
            with self.subTest(lang=lang):
                output = self.cli("--lang", lang, cwd=worker).stdout
                self.assertEqual(output.count("atb adopt"), 1)
                line = output.splitlines()[-1]
                self.assertTrue(line.startswith(label), line)
                self.assertEqual(shlex.split(line.removeprefix(label)), [
                    "atb", "adopt", f"../{worker.name}", "--agent", "claude", "--dry-run",
                ])

    def test_adopt_hint_skips_linked_target_and_uses_generic_agent(self):
        target = self.checkout("a-target", "integration")
        worker = self.checkout("b-worker", "feature/fix")
        (target / "draft").touch()
        (worker / "other").touch()
        text = self.cli("--target", "integration").stdout
        self.assertEqual(text.splitlines()[-1], "Next: atb adopt ../b-worker --agent agent --dry-run")

    def test_conflict_hint_and_scan_json_contract(self):
        from tests.test_json_contracts import FIXTURES, _shape

        worker = self.checkout("worker", "codex/fix")
        for path in (self.repo, worker):
            (path / self.file).write_text(path.name, encoding="utf-8")
            self.commit(path)
        (worker / "draft").touch()
        text = self.cli(expect=1).stdout
        self.assertEqual(text.splitlines()[-1], "Next: atb adopt ../worker --agent codex --dry-run")
        result = self.cli("--json", expect=1)
        self.assertEqual(_shape(json.loads(result.stdout)), json.loads((FIXTURES / "scan.json").read_text(encoding="utf-8")))
        self.assertNotIn(str(self.base), result.stdout)
        self.assertNotIn("atb adopt", result.stdout)

    def test_detached_overlap_with_main_untracked_staged_and_ignored(self):
        wt = self.checkout("树 with spaces")
        self.git(self.repo, "worktree", "lock", str(wt))
        for path in (self.repo, wt):
            (path / "local.py").write_text("private contents", encoding="utf-8")
            (path / self.file).write_text("uncommitted", encoding="utf-8")
            (path / "ignored.log").touch()
        (self.repo / ".git/info/exclude").write_text("*.log\n", encoding="utf-8")
        self.git(wt, "add", self.file)
        index = Path(self.git(wt, "rev-parse", "--git-path", "index").decode().strip())
        before = (index.stat().st_mtime_ns, index.read_bytes())
        result = self.cli("--json", cwd=wt)
        payload = json.loads(result.stdout)
        self.assertNotIn("private contents", result.stdout)
        self.assertNotIn(str(self.base), result.stdout)
        self.assertEqual(payload["worktrees"][1]["name"], wt.name)
        self.assertIsNone(payload["worktrees"][1]["branch"])
        self.assertTrue(payload["worktrees"][1]["current"])
        self.assertTrue(payload["worktrees"][1]["locked"])
        self.assertEqual(payload["pending"], [{"a": "W1", "b": "W2", "files": ["local.py", self.file]}])
        self.assertFalse(payload["mergeable"])
        self.cli("--fail-on", "overlap", expect=1)
        self.assertEqual(before, (index.stat().st_mtime_ns, index.read_bytes()))
        self.assertFalse((wt / ".taskboard").exists())

    def test_git_hook_overrides_cannot_redirect_other_worktrees(self):
        wt = self.checkout("linked")
        (wt / "worker.txt").write_text("worker", encoding="utf-8")
        self.git(wt, "add", "worker.txt")
        (self.repo / "local.txt").write_text("primary", encoding="utf-8")
        overrides = {
            "GIT_DIR": str(self.repo / ".git"),
            "GIT_WORK_TREE": str(self.repo),
            "GIT_INDEX_FILE": str(self.repo / ".git/index"),
        }
        with patch.dict(os.environ, overrides):
            data = json.loads(self.cli("--json", "--fail-on", "overlap", cwd=wt).stdout)
            self.assertEqual(scan.collect_scan(self.repo)["pending"], [])
            for key, value in overrides.items():
                self.assertEqual(gitops.git_env()[key], value)
        self.assertEqual([r["current"] for r in data["worktrees"]], [False, True])
        self.assertEqual([r["uncommitted"] for r in data["worktrees"]], [["local.txt"], ["worker.txt"]])

    def test_summary_allows_only_counts_and_preserves_exit_policy(self):
        worker = self.checkout("private-directory", "private-branch")
        for path in (self.repo, worker):
            (path / "private-name.txt").write_text("uncommitted", encoding="utf-8")
        counts = {
            "worktrees": 2, "conflicting_pairs": 0, "pending_pairs": 1, "mergeable_pairs": 0,
            "unmerged_worktrees": 0, "errors": 0,
        }
        payload = self.cli("--summary", "--json", "--fail-on", "overlap", expect=1)
        self.assertEqual(json.loads(payload.stdout), counts)
        self.assertEqual(payload.stderr, "")
        revision = self.git(self.repo, "rev-parse", "HEAD").decode().strip()
        for lang in ("zh", "en"):
            output = self.cli("--summary", "--lang", lang, "--target", revision)
            self.assertIn("1", output.stdout)
            for private in ("private", revision[:7], str(self.base), self.repo.name, "main", "atb adopt"):
                self.assertNotIn(private, output.stdout + output.stderr)
        report = self.base / "unexpected.html"
        self.cli("--summary", "--html", str(report), expect=2)
        self.assertFalse(report.exists())
        shutil.rmtree(worker)
        incomplete = self.cli("--json", "--summary", "--fail-on", "never", expect=2)
        self.assertEqual(json.loads(incomplete.stdout), dict(counts, pending_pairs=0, errors=1))

    def test_share_flag_at_scan_handler_only_emits_anonymous_counts(self):
        from agent_taskboard import cli

        worker = self.checkout("private-directory", "codex/private-branch")
        (worker / "private-file").touch()
        for lang in ("en", "zh"):
            args = cli.build_parser().parse_args(["scan", "--lang", lang])
            # The CLI currently exposes anonymous mode as --summary.
            args.share = True
            output = io.StringIO()
            with contextlib.chdir(self.repo), contextlib.redirect_stdout(output):
                self.assertEqual(scan.run_scan(args), 0)
            self.assertEqual(output.getvalue(), self.cli("--summary", "--lang", lang).stdout)
            for private in (str(self.base), self.repo.name, "private", "codex", "main", "atb adopt"):
                self.assertNotIn(private, output.getvalue())

    def test_summary_does_not_expose_repository_details_on_failure(self):
        from agent_taskboard import cli
        from agent_taskboard.errors import AtbError

        args = cli.build_parser().parse_args(["scan", "--summary", "--json"])
        with patch.object(scan, "collect_scan", side_effect=gitops.GitError("private/path")):
            with self.assertRaisesRegex(AtbError, "Scan unavailable") as error:
                scan.run_scan(args)
            self.assertNotIn("private", str(error.exception))
        failed = self.cli("--summary", "--json", "--target", "private-branch", expect=2)
        self.assertIn("error", json.loads(failed.stderr))
        self.assertNotIn("private", failed.stderr + failed.stdout)
        zh = self.cli("--summary", "--lang", "zh", "--target", "private-branch", expect=2)
        self.assertIn("扫描未完成", zh.stderr)
        self.assertNotIn("private", zh.stderr + zh.stdout)

    def test_real_conflict_non_ascii_path_and_clean_overlap(self):
        a, b, c = self.checkout("a", "feature/a"), self.checkout("b"), self.checkout("c", "feature/c")
        for wt, old in ((a, "one"), (b, "one"), (c, "ten")):
            file = wt / self.file
            file.write_text(file.read_text(encoding="utf-8").replace(old, wt.name), encoding="utf-8")
            self.commit(wt)
        payload = json.loads(self.cli("--json", expect=1).stdout)
        self.assertEqual(payload["conflicts"], [{"a": "W2", "b": "W3", "files": [self.file]}])
        self.assertEqual(len(payload["mergeable"]), 2)
        self.assertFalse(payload["pending"])
        self.cli("--fail-on", "never")
        self.assertFalse(self.git(a, "status", "--porcelain"))
        self.assertFalse(self.git(b, "status", "--porcelain"))

    def test_drift_dirty_then_committed_vs_target_without_checkout(self):
        wt = self.checkout("work", "agent")
        (wt / self.file).write_text("worker", encoding="utf-8")
        (self.repo / self.file).write_text("target", encoding="utf-8")
        self.commit(self.repo)
        self.git(self.repo, "tag", "integration")
        data = scan.collect_scan(self.repo)
        self.assertEqual(data["pending"][0]["files"], [self.file])
        self.assertEqual(data["worktrees"][1]["behind"], 1)
        self.commit(wt)
        self.git(self.repo, "switch", "-q", "--detach", "HEAD~1")
        data = json.loads(self.cli("--target", "integration", "--json", expect=1).stdout)
        self.assertEqual(data["conflicts"], [{"a": "BASE", "b": "W2", "files": [self.file]}])

    def test_stacked_branches_do_not_report_inherited_commits(self):
        a = self.checkout("parent", "topic")
        (a / self.file).write_text("shared history", encoding="utf-8")
        self.commit(a)
        child = self.base / "child"
        self.git(a, "worktree", "add", "-q", "-b", "next", str(child), "HEAD")
        (child / "other").write_text("child only", encoding="utf-8")
        self.commit(child)
        (child / self.file).write_text("draft on top of parent", encoding="utf-8")
        result = json.loads(self.cli("--fail-on", "overlap", "--json").stdout)
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["mergeable"], [])
        (a / self.file).write_text("another draft", encoding="utf-8")
        self.cli("--fail-on", "overlap", expect=1)

    def test_file_directory_collision_without_common_path(self):
        a, b = self.checkout("a"), self.checkout("b")
        (a / "new").write_text("a", encoding="utf-8")
        (b / "new").mkdir()
        (b / "new/b").write_text("b", encoding="utf-8")
        for path in (a, b):
            self.commit(path)
        data = json.loads(self.cli("--json", expect=1).stdout)
        self.assertEqual(len(data["conflicts"]), 1)

    def test_missing_worktree_kept_in_denominator_even_with_never(self):
        wt = self.checkout("lost")
        shutil.rmtree(wt)
        data = json.loads(self.cli("--json", "--fail-on", "never", expect=2).stdout)
        self.assertEqual(len(data["worktrees"]), 2)
        self.assertEqual(data["errors"], [{"tasks": ["W2"], "code": "missing_worktree"}])

    def test_merge_batch_falls_back_and_never_marks_empty_conflict_clean(self):
        oid = gitops.rev_parse("HEAD", cwd=self.repo)
        failed = subprocess.CompletedProcess([], 1, stdout=oid + "\0", stderr="")
        with patch.object(gitops, "_run", return_value=failed) as run:
            pairs = [(oid, oid), (oid, "0" * 40)]
            out = gitops.merge_tree_pairs(pairs, self.repo)
            self.assertEqual(run.call_count, 3)
            self.assertTrue(all(isinstance(v, gitops.GitError) for v in out.values()))

    def test_preview_built_only_from_synthetic_checkouts(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "build_scan_demo.py"
        out = self.base / "preview" / "index.html"
        subprocess.run([sys.executable, str(script), "--out", str(out)],
                       cwd=self.repo, check=True, capture_output=True)
        page = out.read_text(encoding="utf-8")
        self.assertNotIn(str(self.base), page)
        payload = json.loads(page.split('id="scan-data">', 1)[1].split("</script>", 1)[0])
        self.assertTrue(payload["demo"])
        self.assertEqual(len(payload["data"]["worktrees"]), 5)
        for key in ("conflicts", "pending", "mergeable"):
            self.assertEqual(len(payload["data"][key]), 1)
        self.assertIn('id="getCopy"', page)
        self.assertFalse(self.git(self.repo, "status", "--porcelain"))

    def test_html_new_file_escaped_local_payload_and_no_overwrite(self):
        from agent_taskboard.scan_report import render_report

        out = self.base / "scan.html"
        result = self.cli("--json", "--html", str(out), "--lang", "zh")
        page = out.read_text(encoding="utf-8")
        self.assertNotIn("https://", page)
        self.assertNotIn("fetch(", page)
        body = page.split('id="scan-data">', 1)[1].split("</script>", 1)[0]
        self.assertEqual(json.loads(body), {"data": json.loads(result.stdout), "lang": "zh", "demo": False})
        self.cli("--html", str(out), expect=2)
        self.assertEqual(out.read_text(encoding="utf-8"), page)
        bad = "</script><div>unexpected</div>"
        escaped = render_report({"filename": bad}, "en")
        self.assertNotIn(bad, escaped)
        self.assertIn(r"\u003c/script>", escaped)

    def test_live_merge_conflict_inside_checkout_blocks_default_exit(self):
        worker = self.checkout("other", "agent")
        for path in (self.repo, worker):
            (path / self.file).write_text(path.name, encoding="utf-8")
            self.commit(path)
        self.git(worker, "config", "commit.gpgSign", "false")
        proc = subprocess.run(["git", "merge", "main"], cwd=worker, capture_output=True)
        self.assertEqual(proc.returncode, 1)
        data = json.loads(self.cli("--json", expect=1).stdout)
        self.assertEqual(data["worktrees"][1]["unmerged"], [self.file])
        self.assertTrue(self.git(worker, "ls-files", "-u"))

    def test_concurrent_checkout_is_incomplete(self):
        entries = gitops.worktree_list(self.repo)
        with patch.object(gitops, "worktree_list", side_effect=[entries, []]):
            data = scan.collect_scan(self.repo)
        self.assertEqual(scan.exit_code(data, "never"), 2)
        self.assertEqual(data["errors"][0]["code"], "worktrees_changed")


if __name__ == "__main__":
    unittest.main()
