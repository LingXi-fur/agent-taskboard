"""Exercise the real watch loop on disposable refs, without sleeping between polls."""

from __future__ import annotations

import errno
import gzip
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_taskboard import _fingerprint, cli, completion, config, doctor, gitops, sheet, top_tui

ROOT = Path(__file__).resolve().parents[1]


class BoardFixture(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ATB_", "GIT_"))}
        env.update(HOME=str(temp), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.repo = temp / "repo"
        self.repo.mkdir()
        self.enterContext(chdir(self.repo))
        self.git("init", "-q", "-b", "main")
        (self.repo / ".git/info/exclude").write_text(".taskboard/\npyproject.toml\n", encoding="utf-8")
        self.tree = self.git("write-tree")
        self.advance()
        self.board = self.repo / ".taskboard"
        self.path = self.board / "tasks/T001.md"
        self.path.parent.mkdir(parents=True)
        self.cfg = self.board / "config.toml"
        self.cfg.write_text('target = "main"\n', encoding="utf-8")
        self.task = sheet.Sheet("T001", "Example", "doing", agent="test", branch="main",
                                extra={"worktree": "."})
        self.path.write_text(sheet.dump(self.task), encoding="utf-8")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True,
                              timeout=5, text=True, check=True).stdout.strip()

    def advance(self):
        parent = ["-p", "HEAD"] if hasattr(self, "tip") else []
        self.tip = self.git("commit-tree", self.tree, *parent, "-m", "fixture")
        self.git("update-ref", "HEAD", self.tip)


class WatchTests(BoardFixture):
    def drive(self, *options, ticks=4, interval=1, mutate=None, expected=3):
        # Spy below _watch_scan so its identity guard is genuinely exercised.
        self.now = 0
        self.wall_offset = 0
        self.scans = []
        self.forks = []
        self.configs = []
        clock_start = (self.repo / ".git").stat().st_mtime + 1
        run = subprocess.run
        snapshot = cli._branch_snapshot

        def sleep(delay):
            self.now += delay
            if mutate:
                mutate(self.now)

        def record_run(*args, **kwargs):
            self.forks.append(self.now)
            return run(*args, **kwargs)

        def record_scan(cfg, *args, **kwargs):
            self.scans.append(self.now)
            self.configs.append(cfg)
            return snapshot(cfg, *args, **kwargs)

        out = io.StringIO()
        with (
            patch.object(cli, "time") as clock,
            patch.object(cli, "_branch_snapshot", record_scan),
            patch.object(subprocess, "run", record_run),
            patch.object(_fingerprint, "resolve_trusted_git", wraps=_fingerprint.resolve_trusted_git) as trust,
            redirect_stdout(out),
        ):
            clock.monotonic.side_effect = lambda: self.now
            clock.time.side_effect = lambda: clock_start + self.now + self.wall_offset
            clock.sleep.side_effect = sleep
            rc = cli.main(["watch", "--interval", str(interval), "--timeout", str(ticks * interval),
                           "--json", *options])
            trust.assert_called_once_with(self.repo)
        self.assertEqual(rc, expected, out.getvalue())
        self.reports = ([json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
                        if "--loop" in options else [json.loads(out.getvalue())])
        return [change["kind"] for report in self.reports for change in report["changes"]]

    def test_loop_json_timeout_is_one_ndjson_record(self):
        for options in ((), ("--activity",)):
            with self.subTest(options=options):
                self.drive("--loop", *options)
                self.assertEqual(self.reports, [{"changed": False, "changes": [], "timeout": True}])

    def test_unchecked_task_branch_wakes_on_each_loose_ref_change(self):
        self.task.branch = "topic/unattached"
        self.task.extra.clear()
        self.path.write_text(sheet.dump(self.task), encoding="utf-8")
        ref = "refs/heads/" + self.task.branch
        forward = self.git("commit-tree", self.tree, "-p", self.tip, "-m", "next")
        for kind, old, new in (("commits", self.tip, forward),
                               ("branch_rewritten", forward, self.tip),
                               ("branch_deleted", self.tip, None)):
            with self.subTest(kind=kind):
                self.git("update-ref", ref, old)

                def mutate(tick):
                    if tick == 2:
                        if new:
                            self.git("update-ref", ref, new)
                        else:
                            self.git("update-ref", "-d", ref)

                self.assertEqual(self.drive(mutate=mutate, expected=0), [kind])
                self.assertEqual(self.scans, [0, 2])

    def test_monitored_ref_names_cap_and_symbolic_chain(self):
        def sample(*branches):
            return _fingerprint.repo_fingerprint(self.repo, config.Config(), extra_refs=iter(branches))

        self.assertNotEqual(sample("a"), sample("b"))
        self.assertEqual(sample("a", "b"), sample("refs/heads/b", "a"))
        self.assertIsNotNone(sample(*(f"ref{i}" for i in range(256))))
        self.assertIsNone(sample(*(f"ref{i}" for i in range(257))))
        for bad in ("../outside", "refs/../file", "bad:stream", r"bad\path", "NUL"):
            self.assertIsNone(sample(bad))
        heads = self.repo / ".git/refs/heads"
        (heads / "alias").write_text("ref: refs/heads/middle\n", encoding="utf-8")
        (heads / "middle").write_text("ref: refs/heads/real\n", encoding="utf-8")
        before = sample("alias")
        self.assertIsNotNone(before)
        (heads / "real").write_text(self.tip + "\n", encoding="utf-8")
        self.assertNotEqual(sample("alias"), before)

    def test_review_commit_does_not_keep_polling(self):
        self.task.status = "review"
        self.path.write_text(sheet.dump(self.task), encoding="utf-8")

        def mutate(tick):
            if tick == 1:
                self.advance()

        self.assertEqual(self.drive("--loop", mutate=mutate, expected=0), ["commits"])
        self.assertEqual(self.scans, [0, 1])

    def test_deleted_pending_task_returns_to_idle(self):
        def mutate(tick):
            if tick == 1:
                self.advance()
                (self.repo / "scratch").touch()
            if tick == 2:
                self.path.unlink()

        self.assertEqual(self.drive("--loop", ticks=7, mutate=mutate, expected=0), ["commits"])
        # Dropping the ref from the monitored set can cause one more scan.
        self.assertEqual(self.scans[:3], [0, 1, 2])
        self.assertLessEqual(max(self.scans), 3)

    def test_fractional_idle_crosses_threshold_before_timeout(self):
        activity = (self.repo / ".git").stat().st_mtime + 0.1
        with patch.object(cli, "_last_activity", return_value=activity):
            self.assertEqual(self.drive("--stall", str(1 / 60), interval=0.25, ticks=2,
                                        expected=0), ["stall"])
        self.assertEqual(self.scans, [0, 0.25])

    def test_wall_clock_jump_wakes_before_monotonic_threshold(self):
        def jump(tick):
            self.wall_offset = 60

        activity = (self.repo / ".git").stat().st_mtime
        with patch.object(cli, "_last_activity", return_value=activity):
            self.assertEqual(self.drive("--stall", "1", mutate=jump, expected=0), ["stall"])
        self.assertEqual(self.scans, [0, 1])

    def test_legacy_idle_margin_only_requests_confirmation(self):
        state = {"idle": 0, "activity_ts": None}
        self.assertTrue(cli._stall_due(state, 1, elapsed=0.1))
        self.assertFalse(cli._stall_due(state, 1))

    def test_no_git_on_idle_and_periodic_resync(self):
        with patch.object(gitops, "_run", wraps=gitops._run) as calls:
            self.assertEqual(self.drive(), [])
            self.assertTrue(calls.called)
        self.assertEqual(self.scans, [0])
        self.assertTrue(self.forks)
        self.assertEqual(set(self.forks), {0})
        for interval, due in ((1, 30), (5, 50)):
            with self.subTest(interval=interval):
                self.drive(interval=interval, ticks=due // interval + 1)
                self.assertEqual(self.scans, [0, due])
                self.assertEqual(set(self.forks), {0, due})

    def test_linked_worktree_verifies_once_and_polls_without_git(self):
        linked = self.repo.parent / "linked"
        self.git("worktree", "add", "-q", "-b", "feature", str(linked))
        (linked / ".taskboard/tasks").mkdir(parents=True)
        (linked / ".taskboard/config.toml").write_bytes(self.cfg.read_bytes())
        self.cfg.unlink()  # Isolate the linked board so it owns the watched Git metadata.
        self.repo = linked
        with chdir(linked), patch.object(gitops, "_run", wraps=gitops._run) as calls:
            self.drive()
        self.assertEqual(set(self.forks), {0})
        self.assertEqual(sum("--git-common-dir" in call.args[0] for call in calls.call_args_list), 1)

    def test_board_changes_wake_on_next_poll(self):
        def mutate(tick):
            if tick == 2:
                self.task.status = "rework"
                self.path.write_text(sheet.dump(self.task), encoding="utf-8")
            if tick == 4:
                (self.board / "notes").mkdir()
                (self.board / "notes/T001.jsonl").write_text('{"text":"hello"}\n', encoding="utf-8")
            if tick == 6:
                (self.board / "runs").mkdir()
                (self.board / "runs/T001.jsonl").write_text('{"timestamp":"now","exit_code":1}\n', encoding="utf-8")

        self.assertEqual(self.drive("--loop", ticks=7, mutate=mutate, expected=0),
                         ["status", "test_fail"])
        self.assertEqual(self.scans, [0, 2, 4, 6])

    def test_commit_then_unstaged_cleanup_confirms_pending_ready(self):
        dirty = self.repo / "scratch"

        def mutate(tick):
            if tick == 2:
                self.advance()
                dirty.write_text("editing", encoding="utf-8")
            if tick == 3:
                dirty.unlink()  # No index or ref change on the confirmation poll.

        self.assertEqual(self.drive("--loop", mutate=mutate, expected=0), ["commits", "ready"])
        self.assertEqual(self.scans, [0, 2, 3])

    def test_activity_forces_every_poll(self):
        def edit(tick):
            if tick == 3:
                (self.repo / "new").touch()

        self.assertEqual(self.drive("--activity", mutate=edit, expected=0), ["activity"])
        self.assertEqual(self.scans, [0, 1, 2, 3])

    def test_stall_rechecks_live_files_before_reporting(self):
        with patch.object(cli, "_last_activity", return_value=(self.repo / ".git").stat().st_mtime):
            self.assertEqual(self.drive("--stall", str(4 / 60), expected=0), ["stall"])
            self.assertEqual(self.scans, [0, 3])

        def edit(tick):
            if tick == 2:
                path = self.repo / "edit"
                path.touch()
                stamp = (self.repo / ".git").stat().st_mtime + 3
                os.utime(path, (stamp, stamp))

        self.assertEqual(self.drive("--stall", str(4 / 60), mutate=edit), [])
        self.assertEqual(self.scans, [0, 3])

    def test_three_failed_rounds_without_more_writes(self):
        def break_sheet(tick):
            if tick == 1:
                self.path.write_text("incomplete", encoding="utf-8")

        self.assertEqual(self.drive(mutate=break_sheet, expected=0), ["sheet_error"])
        self.assertEqual(self.scans, [0, 1, 2, 3])

    def assert_rejected_sheet(self):
        cfg = config.load_config(self.repo)
        self.assertIsNone(_fingerprint.repo_fingerprint(self.repo, cfg))
        self.assertEqual(cli._watch_scan(self.repo, cfg), ({}, {"T001"}))
        self.assertEqual(self.drive(ticks=1), [])
        self.assertEqual(self.drive(expected=0), ["sheet_error"])
        self.assertEqual(self.scans, [0, 1, 2])

    def test_symlink_sheet_cannot_read_external_task(self):
        outside = self.path.rename(self.repo.parent / "outside.md")
        try:
            self.path.symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))
        self.assert_rejected_sheet()

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFOs")
    def test_fifo_sheet_does_not_block_watch_timeout(self):
        self.path.unlink()
        os.mkfifo(self.path)
        self.assert_rejected_sheet()

    def test_directory_sheet_and_oversize_sheet_are_failed(self):
        self.path.unlink()
        self.path.mkdir()
        self.assert_rejected_sheet()
        self.path.rmdir()
        self.path.write_text(sheet.dump(self.task) + "x" * (256 * 1024), encoding="utf-8")
        self.assertEqual(cli._watch_scan(self.repo, config.load_config(self.repo)), ({}, {"T001"}))

    def test_windows_markdown_suffix_matches_scan_and_fingerprint(self):
        # Simulate only the probe's OS, leaving the host's pathlib implementation intact.
        windows = SimpleNamespace(**{**vars(os), "name": "nt"})
        self.path = self.path.rename(self.path.with_suffix(".MD"))

        def mutate(tick):
            if tick == 2:
                self.task.status = "review"
                self.path.write_text(sheet.dump(self.task), encoding="utf-8")

        with patch.object(_fingerprint, "os", windows):
            self.assertEqual(self.drive(mutate=mutate, expected=0), ["status"])
            self.assertEqual(self.scans, [0, 2])

    @unittest.skipIf(os.name == "nt", "POSIX filename syntax")
    def test_native_repo_path_is_not_a_git_pointer(self):
        for name in ("repo:colon", r"repo\backslash"):
            with self.subTest(name=name):
                self.repo = self.repo.rename(self.repo.with_name(name))
                with self.assertRaises(ValueError):
                    _fingerprint._pointer_path(self.repo.parent, name)
                cfg = _fingerprint.safe_load_config(self.repo)
                self.assertEqual(cfg.repo_root, self.repo)
                self.assertIsNotNone(_fingerprint.repo_fingerprint(self.repo, cfg))
                self.drive()
                self.assertEqual(self.scans, [0])

    def test_untrusted_pointer_syntax_remains_strict(self):
        for value in ("//server/share", r"\\server\share", "a:b", r"sub\path",
                      "../outside", "folder/../outside", "NUL", "dir/COM1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _fingerprint._pointer_path(self.repo, value)

    @unittest.skipUnless(_fingerprint._USE_DIR_FD, "requires directory descriptors")
    def test_unsupported_directory_open_falls_back_to_full_scans(self):
        original = os.open

        def unsupported(path, flags, *args, **kwargs):
            if path == self.repo.name and flags & os.O_DIRECTORY:
                raise OSError(errno.ENOTSUP, "descriptor unavailable")
            return original(path, flags, *args, **kwargs)

        self.cfg.write_text('target = "release"\n', encoding="utf-8")
        with patch.object(os, "open", unsupported):
            self.drive(ticks=2)
        self.assertEqual(self.scans, [0, 1, 2])
        self.assertEqual([cfg.target for cfg in self.configs], ["release"] * 3)

    def test_initial_watch_config_edit_before_sample_is_applied(self):
        real = _fingerprint.repo_fingerprint
        sampled = []

        def race(root, cfg, **kwargs):
            if not sampled:
                self.cfg.write_text('target = "release"\nstale_hours = 7\n', encoding="utf-8")
            sampled.append(cfg.target)
            return real(root, cfg, **kwargs)

        with patch.object(_fingerprint, "repo_fingerprint", race):
            self.drive()
        self.assertEqual(sampled[:2], ["main", "release"])
        self.assertEqual(self.scans, [0])
        self.assertEqual((self.configs[0].target, self.configs[0].stale_hours), ("release", 7))

    def test_initial_top_snapshot_reloads_after_first_sample(self):
        cfg = config.load_config(self.repo)
        self.cfg.write_text('target = "new-target"\nstale_hours = 8\n', encoding="utf-8")
        stream = io.StringIO()
        stream.isatty = lambda: True
        stream.fileno = lambda: 0
        if os.name != "nt":
            self.enterContext(patch("termios.tcgetattr", return_value=[]))
            self.enterContext(patch("termios.tcsetattr"))
            self.enterContext(patch("tty.setcbreak"))
        key_fn = "_read_key_windows" if os.name == "nt" else "_read_key_posix"
        with (
            patch.object(sys, "stdin", stream), redirect_stdout(stream),
            patch.object(top_tui, key_fn, return_value="q"),
            patch.object(top_tui, "collect_snapshot", return_value={}) as collect,
            patch.object(top_tui, "_top_fingerprint", wraps=top_tui._top_fingerprint) as sample,
        ):
            self.assertEqual(top_tui.run_top(self.repo, cfg), 0)
        self.assertEqual([call.args[1].target for call in sample.call_args_list], ["main", "new-target"])
        applied = collect.call_args.args[1]
        self.assertEqual((applied.target, applied.stale_hours), ("new-target", 8))

    def test_config_reload_keeps_last_safe_value_and_paths(self):
        outside = self.repo.parent / "other.toml"
        outside.write_text('target = "outside"', encoding="utf-8")
        try:
            (self.repo / "link").symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))

        def mutate(tick):
            if tick == 1:
                self.cfg.write_text('target = "release"\nstale_hours = 2', encoding="utf-8")
            if tick == 2:
                self.cfg.unlink()
                self.cfg.symlink_to(outside)
            if tick == 3 and hasattr(os, "mkfifo"):
                self.cfg.unlink()
                os.mkfifo(self.cfg)

        self.drive(ticks=3, mutate=mutate)
        self.assertEqual(self.scans, [0, 1, 2, 3])
        for cfg in self.configs[1:]:
            self.assertEqual((cfg.target, cfg.stale_hours), ("release", 2))
            self.assertEqual((cfg.repo_root, cfg.config_path), (self.repo, self.cfg))

    def test_second_target_change_forces_next_scan(self):
        load = _fingerprint.safe_load_config

        def race(*args, **kwargs):
            cfg = load(*args, **kwargs)
            if cfg.target == "first":
                self.cfg.write_text('target = "second"', encoding="utf-8")
            return cfg

        def edit(tick):
            if tick == 1:
                self.cfg.write_text('target = "first"', encoding="utf-8")

        with patch.object(_fingerprint, "safe_load_config", race):
            self.drive(mutate=edit)
        self.assertEqual(self.scans, [0, 1, 2])
        self.assertEqual([cfg.target for cfg in self.configs], ["main", "second", "second"])

    def test_tui_hooks_are_local(self):
        cfg = config.Config()
        with (
            patch.object(top_tui, "_USE_DIR_FD", False),
            patch.object(top_tui, "_directory", wraps=top_tui._directory) as directory,
            patch.object(top_tui, "_git_line", return_value="") as line,
        ):
            self.assertIsNone(top_tui._top_fingerprint(self.repo, cfg))
            self.assertTrue(directory.called)
            self.assertTrue(line.called)
            self.assertIsNone(line.call_args.args[1].fd)
            self.assertIsNotNone(_fingerprint.repo_fingerprint(self.repo, cfg))


class RuntimeTests(BoardFixture):
    def command(self, *flags):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["doctor", *flags]), 0, output.getvalue())
        return output.getvalue()

    def test_cli_budget_and_default_compatibility(self):
        with patch.object(doctor, "collect_runtime_budget", side_effect=AssertionError):
            plain = json.loads(self.command("--json"))
            self.assertEqual(set(plain), {"status", "checks", "exit_code"})
            text = self.command()
            self.assertEqual(text, doctor.render_doctor(plain) + "\n")
            self.assertNotIn("Runtime Budget", text)

        with patch.object(metadata, "requires", side_effect=metadata.PackageNotFoundError):
            result = json.loads(self.command("--perf", "--json"))
        budget = result.pop("runtime_budget")
        self.assertEqual(result, plain)
        self.assertNotIn(str(self.repo), json.dumps(budget))
        self.assertNotIn(str(ROOT), json.dumps(budget))
        self.assertEqual(budget["dependencies"], {
            "runtime": [], "runtime_count": 0, "source": "pyproject.toml",
        })
        web = budget["web_assets"]
        self.assertGreaterEqual(web["savings_pct"], 70.0)
        self.assertEqual(web["backdrop_filter_count"], 5)
        self.assertEqual(web["idle_animation_count"], 0)
        names = ("index.html", "app.js", "style.css", "locales/en.json", "locales/zh.json")
        files = [(ROOT / "src/agent_taskboard/web" / name).read_bytes() for name in names]
        self.assertEqual(set(web["files"]), set(names))
        self.assertEqual(web["raw_bytes"], sum(map(len, files)))
        self.assertEqual(web["gzip_bytes"], sum(len(gzip.compress(f, 6)) for f in files))
        startup = budget["startup_modules"]
        for name, cap in (("mcp_server", 3), ("mcp_scan", 3), ("cli_parser", 6), ("top_tui", 13)):
            self.assertGreater(startup[name], 0)
            self.assertLessEqual(startup[name], cap)
            self.assertGreaterEqual(startup["latency_ms"][name], 0)
        self.assertTrue(budget["fingerprint"]["active"])
        self.assertGreater(budget["fingerprint"]["entries"], 0)
        self.assertEqual(budget["process"]["python_version"], sys.version.split()[0])
        with patch.object(doctor, "collect_runtime_budget", return_value=budget):
            rendered = self.command("--perf")
        self.assertTrue(rendered.startswith(text + "\nRuntime Budget (Lightweight Audit)"))
        for token in ("Runtime dependencies: 0", "Web Console bundle:", "backdrop-filter: 5/5",
                      "mcp_server=3", "Idle fingerprint: active", "0 git forks"):
            self.assertIn(token, rendered)

    def test_timeout_or_missing_interpreter_does_not_leak_or_fail(self):
        for exc in (OSError(str(self.repo)), subprocess.TimeoutExpired(str(self.repo), 5)):
            with self.subTest(exc=exc), patch("subprocess.run", side_effect=exc) as run:
                budget = doctor.collect_runtime_budget(self.repo)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["timeout"], 5)
                self.assertEqual(run.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
                self.assertIsNone(budget["startup_modules"]["cli_parser"])
                self.assertNotIn(str(self.repo), json.dumps(budget))
                self.assertIn("cli=unavailable", doctor.render_doctor({"checks": [], "runtime_budget": budget}))

    def test_inspected_project_cannot_spoof_runtime_dependencies(self):
        (self.repo / "pyproject.toml").write_text(
            '[project]\nname = "agent-taskboard"\ndependencies = ["evil-dep"]\n', encoding="utf-8"
        )
        with patch.object(metadata, "requires", side_effect=metadata.PackageNotFoundError):
            budget = json.loads(self.command("--perf", "--json"))["runtime_budget"]
        self.assertEqual(budget["dependencies"], {
            "runtime": [], "runtime_count": 0, "source": "pyproject.toml",
        })

    def test_installed_metadata_wins_and_excludes_extras(self):
        deps = ['dev; extra == "tests"', "runtime>=1", "sample @ file:///private/test"]
        with (
            patch.object(metadata, "requires", return_value=deps) as requires,
            patch.object(_fingerprint, "read_regular_file", side_effect=AssertionError),
        ):
            self.assertEqual(doctor._collect_dependencies(), {
                "runtime": ["runtime", "sample"], "runtime_count": 2, "source": "importlib.metadata",
            })
            requires.assert_called_once_with("agent-taskboard")

    def test_dependency_sources_are_bounded_and_path_free(self):
        source = self.repo.parent / "source"
        package = source / "src/agent_taskboard"
        package.mkdir(parents=True)
        self.enterContext(patch.object(doctor, "__file__", str(package / "doctor.py")))
        self.enterContext(patch.object(metadata, "requires", side_effect=metadata.PackageNotFoundError))
        path = source / "pyproject.toml"
        data = '[project]\nname="agent-taskboard"\ndependencies=["sample @ file:///private/test"]\n'
        path.write_text(data, encoding="utf-8")
        self.assertEqual(doctor._collect_dependencies()["source"], "unavailable")
        (package / "__init__.py").touch()
        self.assertEqual(doctor._collect_dependencies()["runtime"], ["sample"])
        path.write_text(data + "#" * 65536, encoding="utf-8")
        self.assertEqual(doctor._collect_dependencies()["source"], "unavailable")
        path.unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(path)
            self.assertEqual(doctor._collect_dependencies()["source"], "unavailable")
            path.unlink()
        outside = self.repo.parent / "outside"
        outside.write_text(data, encoding="utf-8")
        try:
            path.symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))
        self.assertEqual(doctor._collect_dependencies()["source"], "unavailable")


class EntryPointTests(unittest.TestCase):
    def test_fresh_import_budgets(self):
        for code, count in (("from agent_taskboard import cli; cli.build_parser()", 6),
                            ("import agent_taskboard.mcp_server", 3)):
            probe = code + """
import sys
loaded = [k for k in sys.modules if k.startswith('agent_taskboard.')]
assert 'agent_taskboard._fingerprint' not in loaded, loaded
print(len(loaded))
"""
            proc = subprocess.run([sys.executable, "-B", "-c", probe], timeout=5, check=True,
                                  env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                                  capture_output=True, text=True)
            self.assertEqual(int(proc.stdout), count)

    def test_doctor_completions(self):
        parser = cli.build_parser()
        for shell in ("bash", "zsh", "fish"):
            script = completion.generate_completion(shell, parser)
            if shell == "fish":
                self.assertRegex(script, r"__atb_using_subcommand doctor'.* -l perf\b")
            else:
                self.assertIn("--perf", script.split("        doctor)", 1)[1].split(";;", 1)[0])


class FinalRegressionEdgeCaseTests(unittest.TestCase):
    def test_vendored_install_never_reads_sibling_project_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve() / "host-project"
            (project / "src/agent_taskboard").mkdir(parents=True)
            (project / "src/agent_taskboard/__init__.py").touch()
            (project / "vendor/agent_taskboard").mkdir(parents=True)
            vendored_doc = project / "vendor/agent_taskboard/doctor.py"
            vendored_doc.touch()
            (project / "pyproject.toml").write_text(
                '[project]\nname = "agent-taskboard"\ndependencies = ["spoofed"]\n', encoding="utf-8"
            )
            try:
                (project / "src/agent_taskboard/doctor.py").symlink_to(vendored_doc)
            except OSError:
                pass
            with (
                patch.object(doctor, "__file__", str(vendored_doc)),
                patch.object(metadata, "requires", side_effect=metadata.PackageNotFoundError),
            ):
                self.assertEqual(doctor._collect_dependencies()["source"], "unavailable")

    def test_branch_named_refs_prefix_and_failed_sheet_and_worktreeless_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            git = repo / ".git"
            (git / "refs/heads/refs").mkdir(parents=True)
            (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (git / "refs/heads/main").write_text("0" * 40 + "\n", encoding="utf-8")
            target_ref = git / "refs/heads/refs/topic"
            target_ref.write_text("a" * 40 + "\n", encoding="utf-8")
            cfg = config.Config(target="main", repo_root=repo)
            fp1 = _fingerprint.repo_fingerprint(repo, cfg, extra_refs=("refs/topic",))
            self.assertIsNotNone(fp1)
            target_ref.write_text("b" * 40 + "\n", encoding="utf-8")
            fp2 = _fingerprint.repo_fingerprint(repo, cfg, extra_refs=("refs/topic",))
            self.assertNotEqual(fp1, fp2)

        # Failed sheet retaining prior activity_ts must NEVER emit a false stall.
        reported: set[str] = set()
        snap = {
            "T001": {
                "status": "doing", "title": "x", "tip": "a" * 40,
                "dirty": 0, "idle": 999, "activity_ts": 0.0, "last_test": None,
            }
        }
        self.assertEqual(
            cli._stall_changes(snap, 10, reported, skip_ids={"T001"}), []
        )
        self.assertEqual(reported, set())

        # Active task with dirty=None (no worktree) remains pending for future
        # worktree creation but must not force idle polling scans.
        self.assertTrue(cli._ready_eligible(
            {"status": "doing", "tip": "a" * 40, "dirty": None}, "a" * 40
        ))
        self.assertFalse(cli._ready_poll_needed(
            {"status": "doing", "tip": "a" * 40, "dirty": None}, "a" * 40
        ))
        self.assertTrue(cli._ready_poll_needed(
            {"status": "doing", "tip": "a" * 40, "dirty": 1}, "a" * 40
        ))
