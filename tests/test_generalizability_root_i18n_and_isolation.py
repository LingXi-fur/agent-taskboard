"""Cross-command regressions for linked checkouts and portable handoffs."""

import contextlib
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_taskboard import (
    adapters, cache, cli, completion, config, doctor, export, gc, history, hooks, peer_review, stats,
    checks, gitops, lint, live, mcp_server, pr, prompts, render, report, serve, sessions, sheet, usage,
)
from agent_taskboard.adapters.base import Session, SessionEvent
from agent_taskboard.errors import AtbError

ROOT = Path(__file__).resolve().parents[1]
CJK = r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]"


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.base / "my project #1 (50%)"
        self.repo.mkdir()
        self.enterContext(contextlib.chdir(self.repo))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.base), "LANG": "en_US.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }))
        for key in list(os.environ):
            if key.startswith(("ATB_", "XDG_")):
                del os.environ[key]
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        self.atb("init")
        self.board = self.repo / ".taskboard"
        self.cfg = self.board / "config.toml"
        self.cfg.write_text('target = "main"\ntest = "git status --short"\n', encoding="utf-8")
        self.task = self.board / "tasks" / "T001.md"

    def git(self, *args):
        subprocess.run(["git", *args], check=True, capture_output=True)

    def atb(self, *args, code=0, english=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(args))
        text = out.getvalue() + err.getvalue()
        self.assertEqual(rc, code, (args, text))
        if english:
            self.assertNotRegex(text, CJK, args)
        return out.getvalue() if "--json" in args else text

    def start(self):
        self.git("add", ".")
        self.git("commit", "-qm", "board")
        data = json.loads(self.atb("start", "T001", "--json"))
        tree = Path(data["worktree"])
        self.assertEqual(tree, self.repo.with_name(self.repo.name + "-tasks") / "T001")
        return tree

    def test_committed_board_shares_tasks_notes_and_runs(self):
        self.atb("new", "First", "--agent", "dev", "--allow", "src/**")
        tree = self.start()
        nested = tree / "src"
        nested.mkdir()
        with contextlib.chdir(nested):
            self.assertEqual(config.find_board_root(nested), self.repo)
            self.assertEqual(Path(completion.find_tasks_dir()), self.task.parent)
            self.assertEqual(sheet.parse((tree / ".taskboard/tasks/T001.md").read_text(encoding="utf-8")).status, "todo")
            Path("feature").write_text("done", encoding="utf-8")
            self.git("add", "feature")
            self.git("commit", "-qm", "task work")
            self.atb("new", "Second", "--agent", "dev", "--allow", "lib/**")
            self.assertTrue((self.task.parent / "T002.md").exists())
            self.assertFalse((tree / ".taskboard/tasks/T002.md").exists())
            self.assertEqual(self.atb("__complete-ids", "--plain").splitlines(), ["T001", "T002"])
            self.atb("note", "T001", "shared note")
            self.atb("check", "T001", "--test", "--strict")
            self.assertTrue((self.board / "runs/T001.jsonl").exists())
            self.assertFalse((tree / ".taskboard/runs/T001.jsonl").exists())
            self.assertIn("shared note", self.atb("review", "T001"))
            row = json.loads(self.atb("status", "--json"))["tasks"][0]
            self.assertEqual((row["id"], row["test"], row["ready"]), ("T001", "ok", True))
            self.assertEqual(json.loads(self.atb("standup", "--json"))["ready"][0]["id"], "T001")
            self.atb("board", "--html", str(self.base / "board.html"))
            self.assertIn("Second", (self.base / "board.html").read_text(encoding="utf-8"))
            self.assertIn("2 task sheet", self.atb("doctor", "--json"))
            self.atb("lint", "T002", "--json")
            self.assertNotIn("T001-tasks", self.atb("prompt", "T001"))
            self.assertFalse(tree.with_name("T001-tasks").exists())
        self.assertIn("shared note", self.atb("note", "T001"))
        self.assertIn("T002", self.atb("list"))

    def exercise_english(self):
        def run(*args, **kwargs):
            return self.atb(*args, english=True, **kwargs)

        run("new", "First", "--agent", "dev")
        body = self.task.read_text(encoding="utf-8")
        self.assertNotRegex(body, CJK)
        for heading in ("Goal", "Scope", "Acceptance", "Notes"):
            self.assertIn("## " + heading, body)
        dispatch = run("dispatch")
        self.assertIn("atb start T001", dispatch)
        self.assertIn("atb prompt T001", dispatch)
        self.assertNotIn("PYTHONPATH", dispatch)
        tree = self.start()
        self.git("commit", "--allow-empty", "-qm", "target moved")
        with contextlib.chdir(tree):
            prompt = run("prompt", "T001")
            self.assertIn("(no restrictions)", prompt)
            self.assertIn("(none)", prompt)
            self.assertIn(prompts.location(str(tree)), prompt)
            self.assertIn("atb sync", run("status"))
            run("sync", "T001", "--dry-run")
            run("sync", "--all", "--dry-run")
            run("check", "T001")
            run("conflicts")
            run("next")
            run("note", "T001", "started")
            run("review", "T001")
            peer = run("review", "--peer", "T001")
            self.assertIn(prompts.location(str(tree)), peer)
            run("report", "T001")
            run("log", "T001")
            run("board", "--html", str(self.base / "board.html"))
            html = (self.base / "board.html").read_text(encoding="utf-8")
            self.assertIn('lang="en"', html)
            self.assertNotRegex(html, CJK)
            self.assertIn("main worktree", run("done", "T001", "--merge", code=2))
            with contextlib.chdir(self.repo):
                self.assertIn("atb check T001 --test", run("done", "T001", "--merge", code=1))
            self.assertIn("No changes", run("watch", "--timeout", "0.01", code=3))
            run("rework", "T001", "--note", "please fix")
            self.assertIn("## Rework", run("prompt", "T001"))
            run("stats")
            run("sessions")
            run("standup")
            self.assertIn("任务交接", self.atb("prompt", "T001", "--lang", "zh-TW"))

    def test_environment_english(self):
        os.environ["ATB_LANG"] = "en"
        self.exercise_english()

    def test_board_english(self):
        with self.cfg.open("a", encoding="utf-8") as handle:
            handle.write('lang = "en"\n')
        self.exercise_english()

    def test_invalid_config(self):
        self.git("add", ".")
        self.git("commit", "-qm", "board")
        self.cfg.write_text('lang = "de"\n', encoding="utf-8")
        self.assertIn("lang", self.atb("status", code=2))
        checks = json.loads(self.atb("doctor", "--json", code=1))["checks"]
        self.assertEqual(next(c["status"] for c in checks if c["name"] == "config"), "FAIL")

    def test_heading_consumers(self):
        os.environ["ATB_LANG"] = "en"
        self.atb("new", "Review me", "--agent", "dev", "--allow", "src/**")
        self.start()
        for acceptance, rework in (("Acceptance", "Rework"), ("aCcEpTaNcE Criteria", "REWORK Feedback"),
                                   ("验收标准", "返工"), ("验收", "返工")):
            with self.subTest(acceptance=acceptance):
                task = sheet.parse(self.task.read_text(encoding="utf-8"))
                task.body = (f"\n## {acceptance}\n- [ ] deliver proof\n\n## {rework}\n"
                             "- [2026-01-01T00:00:00Z] fix regression\n- [ ] internal only\n\n## Notes\nprivate tail\n")
                self.task.write_text(sheet.dump(task), encoding="utf-8")
                self.assertEqual(cli._acceptance_text(task.body), "- [ ] deliver proof")
                self.assertIn("deliver proof", self.atb("review", task.id))
                report = self.atb("report", task.id)
                self.assertIn("deliver proof", report)
                self.assertNotIn("internal only", report)
                self.assertIn("deliver proof", self.atb("pr", task.id))
                self.assertNotIn("fix regression", self.atb("pr", task.id))
                self.assertNotIn("no-acceptance", self.atb("lint", task.id, "--json"))
                prompt = self.atb("prompt", task.id)
                self.assertLess(prompt.index("fix regression"), prompt.index("Task handoff"))
                self.assertEqual(history.rework_count(task), 1)
                self.assertIn("fix regression", self.atb("log", task.id))
                self.atb("rework", task.id, "--note", "one more")
                self.assertEqual(history.rework_count(sheet.parse(self.task.read_text(encoding="utf-8"))), 2)

    def test_no_home(self):
        self.git("add", ".")
        self.git("commit", "-qm", "board")
        del os.environ["HOME"]
        with patch.object(Path, "home", side_effect=RuntimeError("no home")):
            self.assertIn("--file <path>", self.atb("workspace", "status", code=2))
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(["workspace", "status", "--json"]), 2)
            self.assertIn("--file <path>", json.loads(err.getvalue())["error"])
            self.assertIsNone(cache.cache_dir())
            self.assertIsNone(cache.open_cache())
            for name in adapters._BUILTINS:
                self.assertFalse(adapters.load_adapters(only=name).adapters[0].available(), name)
            self.atb("doctor")
            self.atb("status")
            self.atb("sessions", "--json")
            self.atb("stats", "--json")
            with patch.object(tempfile, "gettempdir", side_effect=FileNotFoundError) as probe:
                for options in ([], ["--no-cache"]):
                    self.assertEqual(json.loads(self.atb("export", "--json", *options))["tasks"], [])
                probe.assert_not_called()
                sessions.ignored_evidence_roots()
            with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.base)}):
                self.assertIsNotNone(cache.open_cache())
            with patch.dict(os.environ, {"ATB_CACHE_DIR": str(self.base)}):
                self.assertIsNotNone(cache.open_cache())

    def test_off_repo_cli_and_usage(self):
        self.atb("new", "Login", "--agent", "dev")
        self.start()
        task = sheet.parse(self.task.read_text(encoding="utf-8"))
        other = Session("claude-code", "remote", cwd="/scratch/unmapped-place",
                        branch=task.branch, usage={"total": 123})
        with patch.object(cli, "_collect_sessions", return_value=([other], [])):
            data = json.loads(self.atb("sessions", "--json"))
        self.assertIsNone(data["sessions"][0]["task"])
        self.assertEqual(data["unmapped"], 1)
        self.assertEqual(usage.task_usage(self.repo, config.load_config(self.repo), [task],
                                          usage_sessions=[other]), {})


    def test_linked_merge_and_cleanup_require_invoking_main(self):
        self.atb("new", "First", "--agent", "dev")
        tree = self.start()
        self.atb("review", "T001")
        with (patch.object(gitops, "merge_no_ff") as merge,
              patch.object(gitops, "worktree_remove") as remove):
            with contextlib.chdir(tree):
                for options in ([], ["--clean"]):
                    self.assertIn("main worktree", self.atb(
                        "done", "T001", "--merge", "--force", *options, code=2))
            with patch.object(checks, "resolve_worktree", return_value=self.repo):
                self.assertIn("invoking checkout", self.atb(
                    "done", "T001", "--merge", "--clean", "--force", code=2))
            merge.assert_not_called()
            remove.assert_not_called()
        self.assertEqual(sheet.parse(self.task.read_text(encoding="utf-8")).status, "review")

    def test_cleanup_checks_filesystem_identity_before_merge_and_remove(self):
        self.atb("new", "First", "--agent", "dev")
        tree = self.start()
        self.atb("check", "T001", "--test")
        alias = self.repo.with_name(self.repo.name.upper())
        if not alias.exists():
            # On case-sensitive filesystems use a second spelling of the same directory.
            alias = self.repo / ".." / self.repo.name
        self.assertTrue(cli._same_directory(self.repo, alias))
        with patch.object(os.path, "samefile", side_effect=PermissionError):
            self.assertTrue(cli._same_directory(self.repo, tree))
        args = ("done", "T001", "--merge", "--clean", "--force")
        with (patch.object(gitops, "merge_no_ff", return_value=subprocess.CompletedProcess([], 0)) as merge,
              patch.object(gitops, "worktree_remove") as remove,
              patch.object(gitops, "branch_delete") as delete):
            with patch.object(checks, "resolve_worktree", return_value=alias):
                self.assertIn("invoking checkout", self.atb(*args, code=2))
            merge.assert_not_called()
            with patch.object(cli, "_same_directory", side_effect=[False, True]):
                self.assertIn("invoking checkout", self.atb(*args, code=2))
            merge.assert_called_once()
            remove.assert_not_called()
            delete.assert_not_called()

    def test_linked_gc_cannot_remove_invoking_checkout_or_case_alias(self):
        self.atb("new", "First", "--agent", "dev")
        tree = self.start()
        task = sheet.parse(self.task.read_text(encoding="utf-8"))
        task.status = "done"
        with (contextlib.chdir(tree), patch.object(gitops, "worktree_remove") as remove,
              patch.object(gitops, "branch_delete") as delete):
            for candidate in (tree, tree.with_name(tree.name.lower())):
                if not candidate.exists():
                    continue
                task.extra["worktree"] = str(candidate)
                self.task.write_text(sheet.dump(task), encoding="utf-8")
                result = json.loads(self.atb("gc", "--apply", "--json", code=1))
                self.assertIn("invoking checkout", result["errors"][0]["error"])
            remove.assert_not_called()
            delete.assert_not_called()

    def test_implicit_console_protects_linked_invocation(self):
        self.atb("new", "First", "--agent", "dev")
        tree = self.start()
        with patch.object(serve, "run", return_value=0) as run:
            self.atb("serve")
            self.assertFalse(run.call_args.kwargs["read_only"])
            with contextlib.chdir(tree):
                for lang, phrase, owner in (("en", "read-only", self.repo), ("zh", "只读", tree)):
                    if owner == tree:
                        self.cfg.unlink()
                    self.assertIn(phrase, self.atb("serve", "--lang", lang))
                    self.assertEqual(run.call_args.args[0], owner)
                    self.assertTrue(run.call_args.kwargs["read_only"])
                    self.assertFalse(run.call_args.kwargs["observe"])
                    self.assertEqual(self.atb("serve", "--read-only"), "")
                    self.assertTrue(run.call_args.kwargs["read_only"])
                self.atb("serve", "--enable-antigravity", code=2)

    def test_receipt_and_subprocess_ignore_git_redirects(self):
        self.atb("new", "First", "--agent", "dev", "--allow", "src/**")
        tree = self.start()
        self.git("-C", str(tree), "commit", "--allow-empty", "-qm", "distinct task tip")
        tip = gitops.rev_parse("HEAD", cwd=tree)
        self.assertNotEqual(tip, gitops.rev_parse("HEAD", cwd=self.repo))
        task = sheet.parse(self.task.read_text(encoding="utf-8"))
        task.test = "git rev-parse HEAD"
        self.task.write_text(sheet.dump(task), encoding="utf-8")
        directory = self.repo / ".git"
        redirects = dict(GIT_DIR=str(directory), GIT_WORK_TREE=str(self.repo),
                         GIT_COMMON_DIR=str(directory), GIT_INDEX_FILE=str(directory / "index"),
                         GIT_OBJECT_DIRECTORY=str(directory / "objects"),
                         GIT_ALTERNATE_OBJECT_DIRECTORIES=str(directory / "objects"))
        with patch.dict(os.environ, redirects, ATB_MARK="preserved"):
            direct = cli._run_test(task.test, tree, 10)
            self.assertEqual(direct["head_sha"], tip)
            self.assertFalse(direct["dirty"])
            self.assertEqual(direct["output"].strip(), tip)
            probe = "import os,json; print(json.dumps([os.environ.get(k) for k in " + repr(
                [*redirects, "HOME", "ATB_MARK"]) + "]))"
            command = f'"{sys.executable}" -c "{probe}"'
            isolated, _ = cli._run_test_isolated(command, tree, 10)
            fields = json.loads(isolated["output"])
            self.assertEqual(fields[:-2], [None] * len(redirects))
            self.assertNotEqual(fields[-2], os.environ["HOME"])
            self.assertEqual(fields[-1], "preserved")
            (tree / "src").mkdir()
            (tree / "src/work").touch()
            result = json.loads(self.atb("check", "T001", "--test", "--json"))
            self.assertEqual(result["uncommitted"], ["src/work"])
            receipt = checks.last_test_record(self.repo, task.id)
            self.assertEqual(receipt["head_sha"], tip)
            self.assertEqual(receipt["output"].strip(), tip)
            self.assertTrue(receipt["dirty"])
            self.assertEqual(os.environ["GIT_DIR"], str(directory))

    def test_cli_rework_closes_fence_and_keeps_multiline_feedback_private(self):
        self.atb("new", "First", "--agent", "dev")
        self.start()
        task = sheet.parse(self.task.read_text(encoding="utf-8"))
        task.body = "\n## Background\n\nVisible\n\n~~~txt\nexample\n"
        self.task.write_text(sheet.dump(task), encoding="utf-8")
        self.atb("rework", "T001", "--note", "review\n## Details\nsecret", "--lang", "en")
        task = sheet.parse(self.task.read_text(encoding="utf-8"))
        self.assertEqual(history.rework_count(task), 1)
        self.assertIn("secret", prompts.split_rework(task.body)[0])
        summary = pr._extract_summary_markdown(task.body)
        self.assertIn("Visible", summary)
        self.assertNotIn("secret", summary)

    def test_foreign_gc_independent_of_board_and_standalone_hook_ownership(self):
        self.atb("new", "First", "--agent", "dev", "--allow", "src/**")
        tree = self.start()
        self.cfg.write_text("[broken", encoding="utf-8")
        with contextlib.chdir(tree), patch.object(config, "find_board_root", side_effect=AssertionError):
            result = json.loads(self.atb("gc", "--foreign", "--json"))
            self.assertEqual(result["repo"], str(tree))
        self.cfg.unlink()
        local = tree / ".taskboard/tasks/T001.md"
        self.task.unlink()
        task = sheet.parse(local.read_text(encoding="utf-8"))
        task.status = "doing"
        local.write_text(sheet.dump(task), encoding="utf-8")
        self.assertEqual(hooks._active_task_context(tree)[:2], (tree, tree))
        self.assertEqual(hooks.run_pre_push(tree)[0], 1)
        (tree / "outside").touch()
        self.git("-C", str(tree), "add", "outside")
        self.assertEqual(hooks.run_pre_commit(tree)[0], 1)

    def test_linked_services_scan_and_hooks(self):
        self.atb("new", "First", "--agent", "dev", "--allow", "file.txt")
        tree = self.start()
        (tree / "file.txt").write_text("work", encoding="utf-8")
        with contextlib.chdir(tree):
            for committed in (True, False):
                if not committed:
                    (tree / ".taskboard/config.toml").unlink()
                with patch.object(serve, "run", return_value=0) as run:
                    self.atb("serve", "--read-only")
                    self.assertEqual(run.call_args.args[0], self.repo)
                    self.assertFalse(run.call_args.kwargs["observe"])
                with patch.object(mcp_server, "serve_stdio", return_value=0) as run:
                    for options, expected in (([], self.repo), (["--repo", str(tree)], tree),
                                              (["--scan-only"], tree)):
                        self.atb("mcp", "--read-only", *options)
                        self.assertEqual(run.call_args.args[0], expected)
                        server = mcp_server.McpServer(*run.call_args.args, **run.call_args.kwargs)
                        self.assertEqual(server.checkout_root, tree)
                        self.assertEqual(server.scan_only, "--scan-only" in options or
                                         (not committed and "--repo" in options))
                result = json.loads(self.atb("scan", "--file", "file.txt", "--with-tasks", "--json"))
                current = next(row for row in result["worktrees"] if row["current"])
                self.assertEqual(current["task"], {"id": "T001", "agent": "dev", "scope": "ok"})
            with patch.object(cli.hooks, "hooks_status", wraps=cli.hooks.hooks_status) as status:
                self.atb("hooks", "status", "--json")
                status.assert_called_once_with(tree)
            with patch.object(cli.hooks, "install_hooks", return_value={}) as install:
                self.atb("hooks", "install", "--json")
                self.assertEqual(install.call_args.args[0], tree)
            with patch.dict(os.environ, GIT_DIR=str(self.repo / ".git"), GIT_WORK_TREE=str(self.repo)):
                self.assertEqual(config.find_repo_root(), tree)
                self.assertEqual(config.find_board_root(), self.repo)

    def test_standalone_notes_and_export(self):
        self.atb("new", "First", "--agent", "dev")
        tree = self.start()
        self.cfg.unlink()
        with contextlib.chdir(tree):
            self.assertEqual(config.find_board_root(), tree)
            local = tree / ".taskboard/tasks/T001.md"
            task = sheet.parse(local.read_text(encoding="utf-8"))
            task.status = "review"
            local.write_text(sheet.dump(task), encoding="utf-8")
            self.atb("note", "T001", "only here")
            self.assertFalse((self.board / "notes/T001.jsonl").exists())
            self.assertIn("only here", self.atb("standup", "--json"))
            self.assertEqual(Path(json.loads(self.atb("export", "--json"))["repo"]), tree)

    def test_bare_common_is_not_a_coordinator(self):
        self.atb("new", "Standalone", "--agent", "dev")
        self.git("add", ".")
        self.git("commit", "-qm", "board")
        bare = self.base / "bare.git"
        self.git("clone", "--bare", str(self.repo), str(bare))
        linked = self.base / "standalone"
        self.git("-C", str(bare), "worktree", "add", "--detach", str(linked))
        self.assertIsNone(gitops.main_worktree_root(linked))
        self.assertEqual(config.find_board_root(linked), linked)
        self.assertFalse(gitops.is_main_worktree(linked))
        self.assertEqual(completion.find_tasks_dir(linked), str(linked / ".taskboard/tasks"))
        self.assertEqual(completion.complete_task_ids(linked), [("T001", "Standalone")])

    def test_symlinked_board_config_and_run_paths(self):
        outside = self.base / "external"
        outside.mkdir()
        target = outside / "file"
        target.write_text('lang = "zh"\n', encoding="utf-8")
        runs = self.board / "runs"
        record = runs / "T001.jsonl"
        result = {"exit_code": 0, "output": "", "duration": 0}
        for path, dest in ((self.cfg, target), (self.board, outside), (runs, outside), (record, target)):
            if path == record:
                runs.mkdir(exist_ok=True)
            saved = path.with_suffix(".old")
            if path.exists():
                path.rename(saved)
            try:
                path.symlink_to(dest, target_is_directory=dest.is_dir())
            except OSError as exc:
                self.skipTest(f"symlink unavailable: {exc}")
            if path in (self.cfg, self.board):
                for read in (config.find_board_root, config.load_config, cli._fingerprint.safe_load_config):
                    with self.assertRaises(AtbError):
                        read(self.repo)
            if path != self.cfg:
                with self.assertRaises(AtbError):
                    cli._append_run(self.repo, "T001", "git status", result)
            path.unlink()
            if saved.exists():
                saved.rename(path)
            self.assertEqual(target.read_text(encoding="utf-8"), 'lang = "zh"\n')
            self.assertEqual(list(outside.iterdir()), [target])

    def test_all_run_readers_refuse_links_and_special_files(self):
        runs = self.board / "runs"
        runs.mkdir(exist_ok=True)
        record = runs / "T001.jsonl"
        line = '{"timestamp":"2026-01-01T00:00:00Z","exit_code":0}\n'
        record.write_text(line, encoding="utf-8")
        self.assertEqual(len(history._test_events(self.repo, "T001", verbose=False)), 1)
        self.assertIsNotNone(export._run_last_ts(self.repo, "T001"))

        def rejected():
            self.assertEqual(history._test_events(self.repo, "T001", verbose=True), [])
            self.assertIsNone(export._run_last_ts(self.repo, "T001"))
            self.assertEqual(stats._last_test(self.repo, "T001"), (None, None))
            self.assertIsNone(checks.last_test_record(self.repo, "T001"))

        for path in (record, runs, self.board):
            target = self.base / "redirected"
            path.rename(target)
            try:
                path.symlink_to(target, target_is_directory=target.is_dir())
            except OSError as exc:
                self.skipTest(f"symlink unavailable: {exc}")
            rejected()
            path.unlink()
            target.rename(path)
        record.write_text(line + '{"exit_code":', encoding="utf-8")
        self.assertIsNone(export._run_last_ts(self.repo, "T001"))
        self.assertIsNone(checks.last_test_record(self.repo, "T001"))
        record.write_text('{"padding":"' + 'a' * (1024 * 1024) + '","exit_code":0}\n', encoding="utf-8")
        rejected()
        if hasattr(os, "mkfifo"):
            record.unlink()
            os.mkfifo(record)
            rejected()

    def test_special_and_oversized_metadata(self):
        self.cfg.write_bytes(b"#" * (256 * 1024 + 1))
        with self.assertRaises(AtbError):
            config.find_board_root()
        if hasattr(os, "mkfifo"):
            self.cfg.unlink()
            os.mkfifo(self.cfg)
            with self.assertRaises(AtbError):
                config.load_config(self.repo)
            runs = self.board / "runs"
            runs.mkdir(exist_ok=True)
            os.mkfifo(runs / "T001.jsonl")
            with self.assertRaises(AtbError):
                cli._append_run(self.repo, "T001", "test", {"exit_code": 0, "output": "", "duration": 1})

    def test_locale_reload_and_optional_board(self):
        for flag, expected in (([], "new task"), (["--lang", "zh"], "新增任务")):
            self.cfg.write_text('lang = "zh"\n', encoding="utf-8")
            def change(_):
                self.cfg.write_text('lang = "en"\n', encoding="utf-8")
            with (patch.object(cli.time, "sleep", side_effect=change),
                  patch.object(cli, "_watch_scan", side_effect=[
                      ({}, set()), ({"T001": {"status": "todo"}}, set())])):
                self.assertIn(expected, self.atb("watch", *flag))
        self.cfg.write_text("invalid [", encoding="utf-8")
        with patch.object(cli.ci, "cmd_ci", return_value=0) as run:
            self.atb("ci", "--repo", "org/name")
            self.assertEqual(run.call_args.args[0].repo, "org/name")

    def test_new_status_adopt_and_evidence_reports(self):
        self.assertIn("## Acceptance", self.atb(
            "new", "Title", "--agent", "dev", "--body", "Just text", "--lang", "en", english=True))
        tree = self.start()
        self.atb("review", "T001")
        status = self.atb("status", "--lang", "zh")
        for text in ("上游", "就绪", "测试", "test_not_passed"):
            self.assertIn(text, status)
        self.assertIn("not run", self.atb("report", "T001", "--lang", "en"))
        for fields, en, zh in (({"home_writes": True}, "Failed", "失败"),
                               ({"passed": False}, "Failed", "失败"),
                               ({"head_sha": "a" * 40}, "Stale", "已过期"), ({}, "Passed", "通过")):
            record = {"head_sha": gitops.rev_parse("HEAD", cwd=tree), "exit_code": 0,
                      "timestamp": "2026-01-01T00:00:00Z", "duration": 1.5, **fields}
            runs = self.board / "runs"
            runs.mkdir(exist_ok=True)
            (runs / "T001.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
            self.assertIn(f"Result: {en} (exit 0)", self.atb("report", "T001", "--lang", "en"))
            self.assertIn(f"结果：{zh}（exit 0）", self.atb("report", "T001", "--lang", "zh"))
        self.assertIn("test exit 0 (1.5s)", self.atb("log", "T001", "--lang", "en", english=True))
        record["timestamp"] = 123
        (runs / "T001.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
        self.assertIn("Time: (not recorded)", self.atb("report", "T001", "--lang", "en"))
        self.assertIn("时间：（未记录）", self.atb("report", "T001", "--lang", "zh"))
        extra = self.base / "adopted"
        self.git("worktree", "add", "-b", "adopted", str(extra))
        self.atb("adopt", str(extra), "--agent", "dev", "--lang", "en")
        body = (self.task.parent / "T002.md").read_text(encoding="utf-8")
        self.assertNotRegex(body, CJK)
        self.assertIn("## Acceptance", body)
        cfg = config.load_config(self.repo)
        task = sheet.parse(body)
        maps = sessions.session_task_maps(cfg, [task])
        self.assertEqual(sessions.map_session_to_task(Session("test", "id", cwd=str(extra)), *maps), "T002")

    def test_implicit_worktree_requires_registration_and_common_repository(self):
        self.atb("new", "First", "--agent", "dev")
        tree = self.start()
        cfg = config.load_config(self.repo)
        task = sheet.parse(self.task.read_text(encoding="utf-8"))
        moved = self.base / "moved"
        self.git("worktree", "move", str(tree), str(moved))
        tree.mkdir()
        self.git("-C", str(tree), "init", "-q")
        now = datetime.now(timezone.utc)
        foreign = Session("test", "id", cwd=str(tree), branch=task.branch, last_active_at=now,
                          usage={"total": 45}, events=[SessionEvent(now, f'"{tree}/a"', {"total": 45})])
        maps = sessions.session_task_maps(cfg, [task])
        self.assertEqual(maps[0], [])
        self.assertIsNone(sessions.map_session_to_task(foreign, *maps))
        self.assertFalse(sessions.task_segments([foreign], *maps, {}, {task.id}))
        self.assertFalse(usage.task_usage(self.repo, cfg, [task], usage_sessions=[foreign]))
        with patch.object(cli, "_collect_sessions", return_value=([foreign], [])):
            payload = serve._payload_sessions(self.repo, cfg, [task], None, None)
            self.assertIsNone(payload["sessions"][0]["task"])
        local = Session("test", "local", cwd=str(self.repo), branch=task.branch)
        self.assertEqual(sessions.map_session_to_task(local, *maps), task.id)
        with patch.object(gitops, "worktree_list", return_value=[{"path": str(tree)}]):
            self.assertFalse(sessions.session_task_maps(cfg, [task])[0])
        task.extra["worktree"] = str(moved)
        maps = sessions.session_task_maps(cfg, [task])
        self.assertEqual(sessions.map_session_to_task(Session("test", "id", cwd=str(moved)), *maps), task.id)

    def test_console_foreign_adapter_and_unregistered_override(self):
        self.atb("new", "First", "--agent", "dev")
        tree = self.start()
        cfg = config.load_config(self.repo)
        task = sheet.parse(self.task.read_text(encoding="utf-8"))
        other = self.base / "other"
        other.mkdir()
        self.git("-C", str(other), "init", "-q")
        now = datetime.now(timezone.utc)
        foreign = Session("test", "id", cwd=str(other), branch=task.branch, last_active_at=now,
                          usage={"total": 45})
        with patch.object(cli, "_collect_sessions", return_value=([foreign], [])):
            self.assertIsNone(serve._payload_sessions(
                self.repo, cfg, [task], None, None)["sessions"][0]["task"])
        fixture = next((ROOT / "tests/fixtures/adapters/claude_code").rglob("*0002*.jsonl"))
        folder = self.base / ".claude/projects/demo"
        folder.mkdir(parents=True)
        (folder / fixture.name).write_text(fixture.read_text(encoding="utf-8").replace(
            "/scratch/unmapped-place", other.as_posix()).replace("opencode/other-task", task.branch),
            encoding="utf-8")
        payload = json.loads(self.atb("sessions", "--adapter", "claude-code", "--since", "2026-01-01", "--json"))
        self.assertEqual(payload["unmapped"], 1)
        self.assertEqual(payload["foreign_cwd"], 1)
        self.assertIsNone(payload["sessions"][0]["task"])
        maps = sessions.session_task_maps(cfg, [task])
        self.assertIsInstance(maps[0], list)
        self.assertEqual(maps[0], [(tree, task.id)])
        foreign.events = [SessionEvent(now, f'"{tree}/file.py"', {"total": 45})]
        group = sessions.task_segments([foreign], *maps, {}, {task.id})
        self.assertEqual(group[task.id][0].basis, "worktree")
        # A plain list plus explicit root must not turn an arbitrary directory
        # into verified event evidence either.
        foreign.events = [SessionEvent(now, f'"{other}/file.py"', {"total": 45})]
        foreign.cwd = str(self.base / "elsewhere")
        self.assertFalse(sessions.task_segments(
            [foreign], [(other, task.id)], {}, {}, {task.id}, repo_root=self.repo))
        foreign.cwd = str(other)
        task.extra["worktree"] = str(other)
        self.assertEqual(usage.task_usage(self.repo, cfg, [task], usage_sessions=[foreign]), {})
        with patch.object(sessions, "collect_sessions", return_value=([foreign], [])):
            self.assertEqual(live.linked_activity(cfg, [task]), {})


class PortabilityTest(unittest.TestCase):
    def test_resolution_and_defaults(self):
        with patch.dict(os.environ, {"LANG": "en_US.UTF-8", "ATB_LANG": ""}):
            self.assertEqual(config.resolve_lang(), "zh")
            self.assertEqual(config.resolve_lang(default="en"), "en")
            cfg = config.Config(lang="zh")
            for en in ("en", "en-US", "en_US.UTF-8"):
                os.environ["ATB_LANG"] = en
                self.assertEqual(config.resolve_lang(None, cfg), "en")
                for zh in ("zh", "zh-CN", "zh_TW"):
                    self.assertEqual(config.resolve_lang(zh, cfg), "zh")
            os.environ["ATB_LANG"] = "invalid"
            self.assertEqual(config.resolve_lang(None, cfg, default="en"), "zh")
        for valid in ("zh-Hans-CN", "zh_TW.utf8"):
            self.assertEqual(config.normalize_lang(valid), "zh")
        for invalid in ("en-", "en.nonsense", "en-US-", "zh..utf8", "en_US.UTF-8.junk"):
            self.assertEqual(config.normalize_lang(invalid), "")
        for invalid in ("fr", "EN", "en-US", 1):
            with self.assertRaises(AtbError):
                config.parse_config(ROOT, f"lang = {json.dumps(invalid)}".encode())

    def test_completion_metadata_and_hostile_ids(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo, checkout = base / "main board", base / "linked tree"
        admin = repo / ".git/worktrees/linked"
        admin.mkdir(parents=True)
        marker = checkout / ".git"
        nested = checkout / "src"
        (nested / ".taskboard/tasks").mkdir(parents=True)
        tasks = repo / ".taskboard/tasks"
        tasks.mkdir(parents=True)
        (tasks.parent / "config.toml").touch()
        common = admin / "commondir"
        back = admin / "gitdir"
        for path, text in ((marker, "gitdir: " + os.path.relpath(admin, checkout)),
                           (back, os.path.relpath(marker, admin)), (common, "../..")):
            path.write_bytes((text + "\r\n").encode())
        for tid in ("T1", "T001-x_a", "T$USER", "`echo`", "T$(id)", "_bad", "非", "T" * 129, "wrong"):
            header = "other" if tid == "wrong" else tid
            (tasks / (tid + ".md")).write_text(
                f'+++\nid = "{header}"\nstatus = "todo"\n+++\n', encoding="utf-8")
        huge = "T" + "9" * 5000
        (tasks / "short.md").write_text(f"+++\nid = '{huge}'\nstatus = 'todo'\n+++\n", encoding="utf-8")
        completion._task_id_sort_key(huge)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("Git on Tab")):
            self.assertEqual(completion.complete_task_ids(nested), [("T1", ""), ("T001-x_a", "")])
            local = checkout / ".taskboard/tasks"
            local.mkdir(parents=True)
            (local.parent / "config.toml").touch()
            (tasks.parent / "config.toml").unlink()
            self.assertEqual(completion.find_tasks_dir(nested), str(local))
            (tasks.parent / "config.toml").touch()
            self.assertEqual(completion.find_tasks_dir(nested), str(tasks))
            for path in (marker, back, common):
                original = path.read_bytes()
                prefix = b"gitdir: " if path == marker else b""
                path.write_bytes(prefix + b"missing/../" + original.removeprefix(prefix))
                self.assertIsNone(completion.find_tasks_dir(nested))
                path.write_bytes(original)
            alias = admin / "alias"
            try:
                alias.symlink_to(admin, target_is_directory=True)
            except OSError:
                pass
            else:
                common.write_text("alias/../../..", encoding="utf-8")
                self.assertIsNone(completion.find_tasks_dir(nested))
                common.write_text("../..", encoding="utf-8")
            for path in (marker, back, common):
                original = path.read_bytes()
                for invalid in (b"", b"\n", original + b"extra\n", original + b"x" * 4097,
                                b"gitdir: \n", b"/other/.git"):
                    path.write_bytes(invalid)
                    self.assertIsNone(completion._linked_board(str(checkout), str(marker)))
                    self.assertIsNone(completion.find_tasks_dir(nested))
                path.unlink()
                if hasattr(os, "mkfifo"):
                    os.mkfifo(path)
                    self.assertIsNone(completion._linked_board(str(checkout), str(marker)))
                    path.unlink()
                target = path.with_suffix(".ptr")
                target.write_bytes(original)
                try:
                    path.symlink_to(target)
                except OSError:
                    pass  # Windows without developer mode
                else:
                    self.assertIsNone(completion._linked_board(str(checkout), str(marker)))
                    path.unlink()
                path.write_bytes(original)
            other = base / "unrelated/.git"
            other.mkdir(parents=True)
            common.write_text(str(other), encoding="utf-8")
            self.assertIsNone(completion._linked_board(str(checkout), str(marker)))

    def test_literal_completion(self):
        parser = cli.build_parser()
        script = completion.generate_completion("powershell", parser)
        self.assertIn("Register-ArgumentCompleter -Native", script)
        self.assertIn(".StartsWith(", script)
        self.assertNotIn("Invoke-Expression", script)
        fish = completion.generate_completion("fish", parser)
        self.assertNotIn("eval ", fish)
        self.assertIn("__complete-ids", fish)
        if os.name != "nt" and shutil.which("bash"):
            script = completion.generate_completion("bash", parser)
            probe = script + r"""
atb() { printf '%s\n' 'T$USER' 'T`echo unsafe`' 'T$(echo unsafe)' 'A001'; }
COMP_WORDS=(atb show T)
COMP_CWORD=2
_atb_completions
printf '%s\n' "${COMPREPLY[@]}"
"""
            result = subprocess.run(["bash"], input=probe, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.splitlines(), ["T$USER", "T`echo unsafe`", "T$(echo unsafe)"])

    def test_powershell_parser_slots_and_quoting(self):
        parser = cli.build_parser()
        script = completion.generate_completion("powershell", parser)
        for name in ("check", "lint"):
            self.assertIn(f"'{name} --format' = @('text', 'json', 'github', 'sarif')", script)
        self.assertIn("'completion 0' = @('zsh', 'bash', 'fish', 'powershell')", script)
        self.assertIn("'check 0' = @('--status', 'doing,review,rework', '--fallback')", script)
        self.assertIn("if ($tasks.ContainsKey($key))", script)
        self.assertIn(".StartsWith($wordToComplete, [System.StringComparison]::Ordinal)", script)
        self.assertNotRegex(script, r"(?i)\s-like\s")  # --like is a valid CLI flag.
        import argparse
        custom = argparse.ArgumentParser(prog="atb")
        cmd = custom.add_subparsers().add_parser("sample")
        cmd.add_argument("--choice", choices=["O'Brien", "two"])
        cmd.add_argument("kind", choices=["one", "a'b"])
        generated = completion.generate_completion("powershell", custom)
        self.assertIn("'sample --choice' = @('O''Brien', 'two')", generated)
        self.assertIn("'sample 0' = @('one', 'a''b')", generated)

    def test_live_completion_without_tempdir(self):
        parser = cli.build_parser()
        for shell in ("bash", "zsh"):
            with self.subTest(shell=shell):
                script = completion.generate_completion(shell, parser)
                self.assertNotIn("<<<", script)
                if os.name == "nt" or not shutil.which(shell):
                    self.skipTest(f"{shell} unavailable")
                if shell == "bash":
                    probe = r"""
atb() { printf '%s\n' T001 T002 A003; }
COMP_WORDS=(atb show T)
COMP_CWORD=2
_atb_completions
printf '%s\n' "${COMPREPLY[@]}"
"""
                    expected = ["T001", "T002"]
                else:
                    probe = r"""
atb() { printf 'T001\tfirst task\nT002\n'; }
_describe() { print -rl -- "${_items[@]}"; }
_atb_complete_ids
"""
                    expected = ["T001:first task", "T002"]
                result = subprocess.run([shell, "-f"] if shell == "zsh" else [shell],
                                        input=script + probe, env=dict(os.environ, TMPDIR="/nonexistent"),
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(result.stdout.splitlines(), expected)

    def test_dialect_roundtrip(self):
        path = """/a b/$VAR/`tick`/%VAR%/O'Brien/"quoted";&"""
        task = sheet.Sheet("T001", "Title", "todo")
        context = {"repo_name": "demo", "repo_root": path, "target": "main",
                   "test_cmd": 'git "arg with $VAR; & `tick` %VAR%"'}
        for dialect in ("bash", "powershell"):
            with patch.object(prompts, "shell_name", return_value=dialect):
                doc = prompts.render_prompt(task, path, "feat", context["test_cmd"], "en")
                peer = peer_review.render_peer_review(context, lang="en")
                cd = prompts.location(path)
                for text in (doc, peer):
                    self.assertIn("```" + dialect + "\n" + cd, text)
                self.assertIn("``" + cd + "``", cli._dispatch_message(path, task, "en"))
                if dialect == "bash":
                    self.assertEqual(shlex.split(cd), ["cd", path])
                    if shutil.which("bash") and os.name != "nt":
                        probe = 'cd() { printf "%s" "$1"; }\n' + cd
                        self.assertEqual(subprocess.check_output(["bash", "-c", probe], text=True), path)
                    self.assertIn("TZ=UTC git 'arg with $VAR; & `tick` %VAR%'", peer)
                else:
                    match = re.fullmatch(r"Set-Location -LiteralPath '((?:[^']|'')*)'", cd)
                    self.assertIsNotNone(match)
                    self.assertEqual(match[1].replace("''", "'"), path)
                    self.assertIn("$env:TZ='UTC'; & 'git' 'arg with $VAR; & `tick` %VAR%'", peer)
                    if pwsh := shutil.which("pwsh"):
                        probe = "function Set-Location { param($LiteralPath) [Console]::Write($LiteralPath) }\n" + cd
                        self.assertEqual(subprocess.check_output(
                            [pwsh, "-NoProfile", "-NonInteractive", "-Command", probe], text=True), path)
                for bad in ("\n", "\r", "\0"):
                    with self.assertRaises(AtbError):
                        cli._dispatch_message(path + bad, task, "en")

    def test_portable_commands(self):
        path = "/my project/worktree #1 (50%) O'Brien/目录"
        task = sheet.Sheet("T001", "Goal", "todo")
        for lang in ("en", "zh"):
            prompt = prompts.render_prompt(task, path, "feat/goal", "git status", lang)
            cd = prompts.location(path)
            self.assertIn(cd, prompt.splitlines())
            if os.name != "nt":
                self.assertEqual(shlex.split(cd), ["cd", path])
            peer = peer_review.render_peer_review({
                "repo_name": "demo", "repo_root": path, "target": "main", "test_cmd": "git status",
            }, lang=lang)
            self.assertIn(cd, peer)
            for status in ("todo", "doing", "rework"):
                task.status = status
                message = cli._dispatch_message(Path(path), task, lang)
                self.assertIn("atb prompt T001", message)
                self.assertNotIn("PYTHONPATH", message)
                self.assertNotIn("python3 -m agent_taskboard", message)
        with patch.object(os, "name", "nt"):
            self.assertIn("O''Brien", prompts.quote_path(path))

    def test_branch_needs_local_or_empty_cwd(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tree = root / "tasks" / "T100"
        worktrees, branches = [(tree, "T100")], {"feat/login": "T200"}
        session = Session("test", "session", branch="feat/login")
        for cwd, expected in (("", "T200"), (root, "T200"), (root / "src", "T200"),
                              (tree / "src", "T100"), (root.parent / "outside", None),
                              (ROOT / "this-other", None), ("relative", None)):
            session.cwd = str(cwd)
            self.assertEqual(sessions.map_session_to_task(
                session, worktrees, branches, repo_root=root), expected, cwd)
        self.assertEqual(sessions.map_session_to_task(session, worktrees, branches), "T200")
        outside = root.parent / "this-tasks" / "T100"
        session.cwd = str(outside)
        self.assertIsNone(sessions.map_session_to_task(
            session, [(outside, "T100")], branches, repo_root=root))

    def test_off_repo_branch_cannot_fall_back_to_time_window(self):
        event = SessionEvent(datetime.now(timezone.utc), usage={"total": 120})
        session = Session("test", "other", cwd=str(ROOT / "other"), branch="feat/login", events=[event])
        self.assertEqual(sessions.task_segments(
            [session], [], {"feat/login": "T001"}, {"T001": (0, None)}, {"T001"},
            repo_root=ROOT / "this",
        ), {})

    def test_foreign_exclusions_for_all_branches(self):
        root = ROOT / "this"
        for branch in ("", "different", "feature"):
            for evidence in ("", "atb check T001"):
                event = SessionEvent(datetime.now(timezone.utc), evidence, {"total": 45})
                s = Session("test", "id", cwd=str(ROOT / "other"), branch=branch, events=[event])
                windows = {"T001": (0, None)}
                self.assertFalse(sessions.task_segments(
                    [s], [], {"feature": "T001"}, windows, {"T001"}, repo_root=root))
                self.assertEqual(sessions.off_repo_time_window_exclusions(
                    [s], [], windows, {"T001"}, [root])["usage"], {"total": 45})
                s.cwd = ""
                self.assertIn("T001", sessions.task_segments(
                    [s], [], {}, windows, {"T001"}, repo_root=root))

    def test_markdown_parity_and_private_rework(self):
        for marker in ("````", "~~~~"):
            fake = f"{marker}md\n## Acceptance\n{marker[:3]}\n- [x] fake\n{marker}\n"
            task = sheet.Sheet("T001", "Task", "doing", body=fake)
            self.assertTrue(lint._check_no_acceptance(task))
            for indent in (" ", "  ", "   "):
                body = (fake + " ## Acceptance ##\n- [x] real\n- [ ] \n" + fake
                        + "## 验收标准\n1. other\n" + indent + "## Rework ##\n"
                        + "- [2026-01-01T00:00:00Z] private1\n- [x] private2\n"
                        + f"{marker}\n- [2026-01-01T00:00:00Z] example\n{marker}\n"
                        + "### Acceptance\n- [x] private3\n" + indent + "## 返工\n"
                        + "- [2026-01-02T00:00:00Z] private4\n## Notes\n- [ ] unrelated\n")
                task.body = body = body.replace("\n", "\r\n")
                self.assertFalse(lint._check_no_acceptance(task))
                items = [{"text": "real", "checked": True}, {"text": "other", "checked": False}]
                self.assertEqual(render.parse_acceptance_items(cli._acceptance_text(body)), items)
                self.assertEqual(report.acceptance_items(body), items)
                self.assertEqual(pr._extract_acceptance(body), items)
                self.assertNotIn("private", pr._extract_summary_markdown(body))
                self.assertEqual(peer_review.extract_review_focus(body)["acceptance"], ["real", "other"])
                self.assertEqual(history.rework_count(task), 2)
                rework, rest = prompts.split_rework(body)
                self.assertIn("private1", rework)
                self.assertIn("private4", rework)
                self.assertNotIn("private", rest)

    def test_fenced_headings_are_not_sections(self):
        body = "```md\n## Acceptance\n- [ ] example\n## Rework\n```\n## Acceptance Criteria\n- [ ] real"
        self.assertEqual(cli._acceptance_text(body), "- [ ] real")
        self.assertEqual(prompts.split_rework(body), ("", body))

    def test_indented_code_and_multiline_rework_stay_private(self):
        ts = "2026-01-01T00:00:00Z"
        for indent in ("    ", "\t"):
            body = (f"## Acceptance\n\n{indent}- [x] example\n- [ ] real\n\n"
                    f"## Rework\n\n{indent}- [{ts}] fake\n- [{ts}] review\n"
                    "  ## Details\n  secret\n\n  ## More\n  secret again\n## Public\nVisible")
            self.assertEqual(pr._extract_acceptance(body), [{"text": "real", "checked": False}])
            self.assertEqual(history.rework_count(sheet.Sheet("T001", "Title", "review", body=body)), 1)
            self.assertNotIn("secret", pr._extract_summary_markdown(body))
            self.assertIn("Visible", pr._extract_summary_markdown(body))
            self.assertIn("secret again", prompts.split_rework(body)[0])
        for marker, heading in (("````", "## Rework"), ("~~~", "## 返工")):
            prefix = f"## Public\nVisible\n{marker}md\nexample"
            old = prefix + f"\n{heading}\n- [{ts}] old secret"
            self.assertNotIn("secret", pr._extract_summary_markdown(old))
            for text, count in ((prefix, 1), (old, 2)):
                body = sheet.append_rework_note(text, "review\r\n## Details\rsecret", ts, lang="en")
                self.assertIn(f"\n{marker}\n", body)
                self.assertIn("  ## Details\n  secret", body)
                self.assertIn("secret", prompts.split_rework(body)[0])
                self.assertNotIn("secret", pr._extract_summary_markdown(body))
                self.assertIn("Visible", pr._extract_summary_markdown(body))
                self.assertEqual(history.rework_count(sheet.Sheet("T001", "Title", "review", body=body)), count)
            # Legacy rework note containing intervening prose, its own fenced code,
            # and a trailing checkbox closes the preceding unfinished public fence.
            for prose in ("", "Please fix:\n"):
                legacy = (
                    f"## Public\nVisible\n{marker}md\nexample\n\n{heading}\n\n"
                    f"{prose}- [{ts}] SECRET\n  {marker}python\n  internal\n  {marker}\n"
                    "## Acceptance\n- [x] private checkbox\n"
                )
                for lang in ("en", "zh"):
                    summary = pr._extract_summary_markdown(legacy)
                    self.assertIsNone(sheet.unclosed_fence(list(sheet.scan_markdown(summary))))
                    rendered = pr.render_pr_markdown({"summary": summary}, lang=lang)
                    self.assertNotIn("SECRET", rendered)
                    self.assertNotIn("internal", rendered)
                    self.assertEqual(pr._extract_acceptance(legacy), [])
                normalized = sheet.append_rework_note(legacy, "follow-up", ts, lang="en")
                self.assertNotIn("SECRET", pr._extract_summary_markdown(normalized))
                self.assertNotIn("follow-up", pr._extract_summary_markdown(normalized))
                self.assertEqual(pr._extract_acceptance(normalized), [])
                self.assertEqual(peer_review.extract_review_focus(normalized)["acceptance"], [])
                self.assertEqual(report.extract_acceptance(normalized), [])
                self.assertEqual(history.rework_count(sheet.Sheet("T001", "Title", "review", body=normalized)), 2)
                self.assertIn("SECRET", prompts.split_rework(normalized)[0])
        list_fence = "## Acceptance\n- ```md\n  - [x] fake\n  ```\n- [ ] real\n"
        self.assertEqual(pr._extract_acceptance(list_fence), [{"text": "real", "checked": False}])
        self.assertEqual(peer_review.extract_review_focus(list_fence)["acceptance"], ["real"])

    def test_foreign_gc_excludes_standalone_board_and_preserves_prunable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_wt = root / "main"
            linked_board = root / "standalone"
            managed_wt = root / "managed"
            missing_wt = root / "missing"
            for d in (main_wt, linked_board, managed_wt):
                d.mkdir()
            (linked_board / ".taskboard" / "tasks").mkdir(parents=True)
            (linked_board / ".taskboard" / "config.toml").write_text(
                'target = "main"\nworktree_root = ".."\n', encoding="utf-8",
            )
            (linked_board / ".taskboard" / "tasks" / "T100.md").write_text(
                sheet.dump(sheet.Sheet(
                    "T100", "Managed", "doing", branch="feat/active",
                    extra={"worktree": str(managed_wt)},
                )),
                encoding="utf-8",
            )
            entries = [
                {"path": str(main_wt), "branch": "main", "head": "1" * 40},
                {"path": str(linked_board), "branch": "board", "head": "2" * 40},
                {"path": str(managed_wt), "branch": "feat/active", "head": "3" * 40},
                {"path": str(missing_wt), "branch": "feat/gone", "head": "4" * 40, "prunable": "true"},
            ]
            with (patch.object(gc.gitops, "worktree_list", return_value=entries),
                  patch.object(gc.gitops, "merged_branches", return_value={"feat/active", "feat/gone"}),
                  patch.object(gc.gitops, "uncommitted_entries", return_value=[])):
                items = gc.collect_foreign_worktrees(linked_board, "main")
                by_path = {Path(i["path"]): i for i in items}
                self.assertNotIn(managed_wt, by_path)
                self.assertEqual(by_path[missing_wt]["classification"], "prunable")
                self.assertEqual(by_path[missing_wt]["action"], "skip: prunable")
                err = gc.apply_foreign_worktree(
                    {"path": str(managed_wt), "branch": "feat/active", "action": "remove"},
                    linked_board, target="main",
                )
                self.assertIn("managed", err or "")
            # Switching a collected foreign checkout onto a standalone-managed branch
            # before apply must abort before touching files, worktrees, or branches.
            foreign_wt = root / "foreign"
            foreign_wt.mkdir()
            switched = [
                {"path": str(main_wt), "branch": "main", "head": "1" * 40},
                {"path": str(linked_board), "branch": "board", "head": "2" * 40},
                {"path": str(foreign_wt), "branch": "feat/active", "head": "5" * 40},
            ]
            with (patch.object(gc.gitops, "worktree_list", return_value=switched),
                  patch.object(gc.gitops, "worktree_remove") as remove,
                  patch.object(gc.gitops, "branch_delete") as delete_branch):
                err = gc.apply_foreign_worktree(
                    {"path": str(foreign_wt), "branch": "feat/foreign", "action": "remove"},
                    linked_board, target="main",
                )
                self.assertIn("changed", err or "")
                remove.assert_not_called()
                delete_branch.assert_not_called()
            # Branch switch during ancestry check and empty registration list must both abort
            # before deleting any ignored untracked files, worktrees, or branches.
            junk = foreign_wt / "ignored.tmp"
            junk.write_text("keep", encoding="utf-8")
            unswitched = [
                {"path": str(main_wt), "branch": "main", "head": "1" * 40},
                {"path": str(linked_board), "branch": "board", "head": "2" * 40},
                {"path": str(foreign_wt), "branch": "feat/foreign", "head": "5" * 40},
            ]
            with (patch.object(gc.gitops, "worktree_list", return_value=unswitched),
                  patch.object(gc.gitops, "uncommitted_entries", return_value=[("??", ["ignored.tmp"])]),
                  patch.object(gc, "_check_merged", return_value=None),
                  patch.object(gc.gitops, "current_branch", return_value="feat/active"),
                  patch.object(gc.gitops, "worktree_remove") as remove,
                  patch.object(gc.gitops, "branch_delete") as delete_branch):
                err = gc.apply_foreign_worktree(
                    {"path": str(foreign_wt), "branch": "feat/foreign", "action": "remove"},
                    linked_board, target="main", ignore_untracked=["*.tmp"],
                )
                self.assertIn("changed", err or "")
                self.assertTrue(junk.exists())
                remove.assert_not_called()
                delete_branch.assert_not_called()
            with (patch.object(gc.gitops, "worktree_list", return_value=[]),
                  patch.object(gc.gitops, "worktree_remove") as remove,
                  patch.object(gc.gitops, "branch_delete") as delete_branch):
                err = gc.apply_foreign_worktree(
                    {"path": str(foreign_wt), "branch": "feat/foreign", "action": "remove"},
                    linked_board, target="main", ignore_untracked=["*.tmp"],
                )
                self.assertIn("cannot verify", err or "")
                self.assertTrue(junk.exists())
                remove.assert_not_called()
                delete_branch.assert_not_called()
            # Ownership acquired or registration lost *during* ancestry check must still
            # abort before deleting ignored untracked files.
            for later_entries in ([], [
                {"path": str(main_wt), "branch": "main", "head": "1" * 40},
                {"path": str(linked_board), "branch": "board", "head": "2" * 40},
                {"path": str(foreign_wt), "branch": "feat/active", "head": "5" * 40},
            ]):
                calls = iter([unswitched, later_entries])
                with (patch.object(gc.gitops, "worktree_list", side_effect=lambda **_: next(calls, later_entries)),
                      patch.object(gc.gitops, "uncommitted_entries", return_value=[("??", ["ignored.tmp"])]),
                      patch.object(gc, "_check_merged", return_value=None),
                      patch.object(gc.gitops, "current_branch", return_value="feat/foreign"),
                      patch.object(gc.gitops, "worktree_remove") as remove,
                      patch.object(gc.gitops, "branch_delete") as delete_branch):
                    err = gc.apply_foreign_worktree(
                        {"path": str(foreign_wt), "branch": "feat/foreign", "action": "remove"},
                        linked_board, target="main", ignore_untracked=["*.tmp"],
                    )
                    self.assertIsNotNone(err)
                    self.assertTrue(junk.exists())
                    remove.assert_not_called()
                    delete_branch.assert_not_called()

    def test_done_merge_clean_force_rejects_absent_worktree_before_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing = root / "absent-wt"
            cfg = config.Config(repo_root=root, target="main")
            task = sheet.Sheet("T001", "Demo", "review", branch="feat/t001", base="a" * 40, extra={"worktree": str(missing)})
            with (patch.object(config, "find_board_root", return_value=root),
                  patch.object(config, "find_repo_root", return_value=root),
                  patch.object(cli, "_require_initialized"),
                  patch.object(cli, "_require_commits"),
                  patch.object(config, "load_config", return_value=cfg),
                  patch.object(cli, "_load_task_with_revision", return_value=(task, "rev")),
                  patch.object(gitops, "is_main_worktree", return_value=True),
                  patch.object(gitops, "merge_no_ff") as merge,
                  patch.object(gitops, "worktree_remove") as remove,
                  contextlib.redirect_stderr(io.StringIO()) as err):
                rc = cli.main(["done", "T001", "--merge", "--clean", "--force"])
            self.assertEqual(rc, 2)
            self.assertIn("worktree does not exist", err.getvalue())
            merge.assert_not_called()
            remove.assert_not_called()

    def test_path_boundaries(self):
        worktrees = [(Path("/x/T100"), "T100")]
        for matcher in (worktrees, sessions._prepare_worktrees(worktrees)):
            for suffix in ("0/foo", "_foo", ".md", "-alt", "Z", "任务"):
                self.assertIsNone(sessions._worktree_hit("/x/T100" + suffix, matcher))
            for suffix in ("", "/src", "\\src", " ", "'foo", '"', ")", ":12"):
                evidence = f"read /x/T1000/foo then /x/T100{suffix}"
                self.assertEqual(sessions._worktree_hit(evidence, matcher), "T100")

    def test_path_tokens_and_canonicalization(self):
        from pathlib import PureWindowsPath
        trees = [(Path("/x/T100"), "T100"), (Path("/x/with space"), "T101"),
                 (PureWindowsPath(r"C:\x\T100"), "win")]
        prepared = sessions._prepare_worktrees(trees)
        for text in ("/else/x/T100/file.py", "/x/T100/../T101", "/x/T100 copy/file", "/x/T100.bak/a",
                     "/x/T100 copy", "/x/T100 copy two/file",
                     "/x/T100 - copy/file", "/x/T100 - copy two/file",
                     "/x/T100,copy/file", "/x/T100,copy two/file"):
            self.assertIsNone(sessions._worktree_hit(text, prepared), text)
        for text in ('"/x/T100"', "'/x/T100'", "/x/./T100", "/x/T100/file.py",
                     "/x/T100,/y/T200", "/x/T100, /y/T200"):
            self.assertEqual(sessions._worktree_hit(text, prepared), "T100")
        self.assertEqual(sessions._worktree_hit('read "/x/with space/file.py"', prepared), "T101")
        self.assertEqual(sessions._worktree_hit(r"c:\X\t100\file.py", prepared), "win")
        # Windows 8.3 short-name paths (e.g. RUNNER~1 vs runneradmin) must match
        # both unresolved raw worktree roots and resolved long-name roots.
        short_wt = PureWindowsPath(r"C:\Users\RUNNER~1\AppData\Local\Temp\t\wts\T044")
        long_wt = PureWindowsPath(r"C:\Users\runneradmin\AppData\Local\Temp\t\wts\T044")
        self.assertEqual(
            sessions._worktree_hit(
                r"read_file C:\Users\RUNNER~1\AppData\Local\Temp\t\wts\T044\src\app.py ; C:\other\a.py",
                [(short_wt, "T044")],
            ),
            "T044",
        )
        prepared_long = sessions._prepare_worktrees([(long_wt, "T044")])

        class FakeWinPath:
            def __init__(self, raw):
                self._raw = str(raw)

            def resolve(self):
                return PureWindowsPath(self._raw.replace("RUNNER~1", "runneradmin"))

        with (patch.object(sessions, "os", type("FakeOS", (), {"name": "nt"})()),
              patch.object(sessions, "Path", FakeWinPath)):
            self.assertEqual(
                sessions._worktree_hit(
                    r"read_file C:\Users\RUNNER~1\AppData\Local\Temp\t\wts\T044\src\app.py",
                    prepared_long,
                ),
                "T044",
            )
        with patch.object(sys, "platform", "darwin"):
            for path in ("/var", "/var/tmp/file.py"):
                self.assertEqual(sessions._worktree_hit(path, [(Path("/private/var"), "T1")]), "T1")
        if sys.platform == "darwin":
            s = Session("test", "id", cwd="/var/tmp", branch="branch")
            self.assertEqual(sessions.map_session_to_task(
                s, [], {"branch": "T1"}, repo_root=Path("/var")), "T1")
            self.assertEqual(sessions.map_session_to_task(s, [(Path("/var"), "T2")], {}), "T2")

    def test_watch_events(self):
        before = {"status": "doing", "tip": "abc", "dirty": 1, "idle": 120}
        after = dict(before, tip="def", dirty=0, last_test=("time", 1))
        with patch.object(cli.gitops, "merge_base", return_value="abc"), \
                patch.object(cli.gitops, "rev_list_count", return_value=(1, 0)), \
                patch.object(cli.watch, "commit_subject", return_value="done"):
            changes = cli._watch_changes(
                {"T001": before}, {"T001": after, "T002": before}, ROOT,
                stall_seconds=60, activity=True, reported_stall=set(), lang="en",
            )
        self.assertEqual({change["kind"] for change in changes},
                         {"commits", "new_task", "ready", "test_fail", "activity", "stall"})
        self.assertNotRegex(str(changes), CJK)

    def test_broken_pipe(self):
        class ClosedPipe(io.StringIO):
            def write(self, text):
                raise BrokenPipeError()

        with contextlib.redirect_stdout(ClosedPipe()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["__complete-ids", "--help"]), 0)
        self.assertEqual(err.getvalue(), "")

    @unittest.skipIf(os.name == "nt", "POSIX pipe descriptors")
    def test_closed_reader_at_process_exit(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        with os.fdopen(write_fd, "wb") as out:
            for argv, rc in ((["--help"], 0), (["__complete-ids", "--help"], 0),
                             (["check", "--format", "sarif", "--invalid-option"], 2),
                             (["lint", "--format", "github", "--invalid-option"], 2)):
                result = subprocess.run(
                    [sys.executable, "-W", "error::ResourceWarning", "-m", "agent_taskboard", *argv],
                    env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                    stdout=out, stderr=subprocess.PIPE, check=False,
                )
                self.assertEqual((result.returncode, result.stderr), (rc, b""), argv)

    def test_flush_preserves_exception_and_exit_code(self):
        class Broken(io.StringIO):
            def flush(self):
                raise BrokenPipeError()
        with contextlib.redirect_stdout(Broken()):
            with patch.object(cli, "_main", return_value=7):
                self.assertEqual(cli.main([]), 7)
            for error in (RuntimeError("active"), BrokenPipeError("internal")):
                with patch.object(cli, "_main", side_effect=error), self.assertRaises(type(error)):
                    cli.main([])

    def test_import_budget(self):
        counts = doctor._startup_modules()
        self.assertEqual([counts[k] for k in ("cli_parser", "mcp_server", "mcp_scan",
                                              "top_tui", "adapters_load")], [6, 3, 3, 11, 3])
        self.assertIs(counts["sqlite3_loaded"], False)

    @unittest.skipUnless((ROOT / ".git").exists(), "requires a source checkout")
    def test_protected_files(self):
        paths = ["src/agent_taskboard/serve.py", "src/agent_taskboard/web",
                 ".github/workflows", "pyproject.toml", "tests/test_board_theme.py"]
        # Compare paths, not just counts. The offline scan page is packaged
        # alongside the console but is intentionally absent from STATIC_FILES.
        expected = {
            "src/agent_taskboard/serve.py", "pyproject.toml", "tests/test_board_theme.py",
            ".github/workflows/ci-retry-infra.yml", ".github/workflows/ci.yml",
            ".github/workflows/release.yml", "src/agent_taskboard/web/scan.html",
            *("src/agent_taskboard/web/" + name for name, _ in serve.STATIC_FILES.values()),
        }
        files = subprocess.check_output(["git", "ls-files", "-z", "--", *paths], cwd=ROOT)
        self.assertEqual(set(files.decode().rstrip("\0").split("\0")), expected)
        for path in ("src/agent_taskboard/web/tokens.css", ".github/workflows/pages.yml"):
            if path not in expected:
                self.assertFalse(os.path.lexists(ROOT / path))
        subprocess.run(["git", "diff", "--exit-code", "HEAD", "--", *paths], cwd=ROOT, check=True)
