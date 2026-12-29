"""Cold imports and interactive runtime budgets for MCP, CLI and top."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from agent_taskboard import _lazy, cli, config, mcp_server, top_tui
from agent_taskboard._lazy import LazyModule
from tests.fixtures.worktree_review import WorktreeFixture

_HEAVY = {"serve", "runner", "doctor", "pr", "standup", "archive", "issues", "adapters", "sessions"}
_OVERLAYS = {"handoff", "scan", "standup"}


def _fresh(code, *, cwd=None, stdin=""):
    """Collect the actual CLI output and the loaded package modules at EOF."""
    probe = """
import sys, json
print(json.dumps(sorted(n.removeprefix('agent_taskboard.') for n in sys.modules
                        if n.startswith('agent_taskboard.'))))
"""
    proc = subprocess.run(
        [sys.executable, "-c", code + "\n" + probe], cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True, input=stdin, encoding="utf-8", timeout=30,
    )
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout)
    *lines, modules = proc.stdout.splitlines()
    return set(json.loads(modules)), lines


class ImportTests(unittest.TestCase):
    def test_mcp_modules(self):
        for name in ("mcp_server", "mcp_scan"):
            with self.subTest(module=name):
                loaded, _ = _fresh(f"import agent_taskboard.{name}")
                self.assertIn(name, loaded)
                self.assertLessEqual(len(loaded), 5, loaded)
                self.assertFalse(loaded & (_HEAVY | _OVERLAYS | {"sheet", "config", "cli"}), loaded)
                if name == "mcp_server":
                    self.assertNotIn("mcp_scan", loaded)
                    self.assertLessEqual(len(loaded), 4, loaded)

    def test_mcp_explicit_imports(self):
        from agent_taskboard.mcp_server import scan, to_dict
        from agent_taskboard import scan as actual_scan, sheet

        self.assertIs(scan, actual_scan)
        self.assertIs(to_dict, sheet.to_dict)

    def test_parser_and_top(self):
        loaded, _ = _fresh("from agent_taskboard import cli; cli.build_parser()")
        forbidden = _HEAVY | _OVERLAYS | {
            "checks", "prompts", "records", "scope", "storage", "completion", "mcp_server", "top_tui",
        }
        self.assertFalse(loaded & forbidden, loaded)
        loaded, _ = _fresh("import agent_taskboard.top_tui")
        self.assertFalse(loaded & (_HEAVY | _OVERLAYS), loaded)

    def test_choices_match_implementations(self):
        from agent_taskboard import completion, runner

        self.assertEqual(mcp_server.PRINT_CONFIG_CLIENTS, config.MCP_CONFIG_CHOICES)
        sub = next(a.choices for a in cli.build_parser()._actions
                   if isinstance(a, argparse._SubParsersAction))
        preset = next(a for a in sub["run"]._actions if "--preset" in a.option_strings)
        self.assertEqual(tuple(preset.choices), tuple(sorted(runner.PRESETS)))
        shells = next(a for a in sub["completion"]._actions if a.dest == "shell")
        self.assertEqual(set(shells.choices), set(completion.SUPPORTED_SHELLS))


class StdioTests(WorktreeFixture):
    def test_scan_only_and_board_startup(self):
        self.task("T001", "checkout")
        requests = [
            ("initialize", {}), ("tools/list", {}), ("resources/list", {}), ("prompts/list", {}),
            ("tools/call", {"name": "atb_scan", "arguments": {}}),
        ]
        for count in (4, 5):
            with self.subTest(requests=count):
                stdin = "".join(
                    json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)) + "\n"
                    for i, (method, params) in enumerate(requests[:count])
                )
                loaded, lines = _fresh(
                    "from agent_taskboard import cli; rc = cli.main(['mcp', '--scan-only']); assert rc == 0",
                    cwd=self.repo, stdin=stdin,
                )
                results = [json.loads(line)["result"] for line in lines]
                self.assertEqual(len(results), count)
                self.assertIn("serverInfo", results[0])
                self.assertEqual({t["name"] for t in results[1]["tools"]}, {"atb_scan", "atb_handoff"})
                self.assertEqual(results[2]["resources"][0]["uri"], "atb://scan")
                self.assertEqual(results[3]["prompts"][0]["name"], "atb_review_file")
                self.assertFalse(loaded & (_HEAVY | {"handoff"}), loaded)
                if count == 4:
                    self.assertFalse(loaded & {"scan", "checks", "line_hints"}, loaded)
                else:
                    self.assertFalse(results[4]["isError"], results[4])
                    self.assertIn("counts", results[4]["structuredContent"])
                    self.assertIn("scan", loaded)
        loaded, lines = _fresh(
            "from agent_taskboard import cli; rc = cli.main(['top', '--once', '--no-color']); assert rc == 0",
            cwd=self.repo,
        )
        self.assertIn("T001", "\n".join(lines))
        self.assertFalse(loaded & _OVERLAYS, loaded)


class LazyModuleTests(unittest.TestCase):
    def bounded(self, *jobs):
        errors = []

        def run(job):
            try:
                job()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(job,), daemon=True) for job in jobs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "lazy import deadlocked")
        if errors:
            raise errors[0]

    def test_concurrent_access_binds_once(self):
        namespace = {}
        proxy = namespace["cfg"] = LazyModule("config", namespace, global_name="cfg")
        self.assertIn("config", repr(proxy))
        barrier = threading.Barrier(4)

        def load():
            barrier.wait(timeout=3)
            self.assertIs(proxy.Config, config.Config)

        self.bounded(*([load] * 4))
        self.assertIs(namespace["cfg"], config)
        with mock.patch.object(_lazy, "importlib") as imports:
            self.assertIs(proxy.Config, config.Config)
            imports.import_module.assert_not_called()

    def test_recursive_initialization(self):
        namespace = {}
        proxy = namespace["config"] = LazyModule("config", namespace)
        with mock.patch.object(_lazy, "importlib") as imports:
            def initialize(name, package):
                # A recursive import sees the partially initialized module.
                imports.import_module.side_effect = None
                imports.import_module.return_value = config
                self.assertIs(proxy.Config, config.Config)
                return config

            imports.import_module.side_effect = initialize
            self.bounded(lambda: self.assertIs(proxy.Config, config.Config))
        self.assertIs(namespace["config"], config)

    def test_cross_module_initialization(self):
        namespace = {}
        a = namespace["config"] = LazyModule("config", namespace)
        b = namespace["cli"] = LazyModule("cli", namespace)
        barrier = threading.Barrier(2)
        state = threading.local()

        def initialize(name, package):
            if not getattr(state, "initializing", False):
                state.initializing = True
                barrier.wait(timeout=3)
                if name == ".config":
                    self.assertIs(b.build_parser, cli.build_parser)
                else:
                    self.assertIs(a.Config, config.Config)
            return {".config": config, ".cli": cli}[name]

        with mock.patch.object(_lazy, "importlib") as imports:
            imports.import_module.side_effect = initialize
            self.bounded(lambda: a.Config, lambda: b.build_parser)
        self.assertIs(namespace["config"], config)
        self.assertIs(namespace["cli"], cli)

    def test_retained_proxy_respects_patched_global(self):
        for owner, name in ((mcp_server, "serve"), (cli, "runner")):
            proxy = LazyModule(name, vars(owner))
            fake = object()
            with self.subTest(name=name), mock.patch.object(owner, name, proxy):
                with mock.patch.object(owner, name, fake):
                    self.bounded(lambda: self.assertEqual(proxy.__name__, f"agent_taskboard.{name}"))
                    self.assertIs(getattr(owner, name), fake)
                self.assertIs(getattr(owner, name), proxy)

    def test_patch_set_delete_and_retry(self):
        namespace = {}
        proxy = namespace["config"] = LazyModule("config", namespace)
        with mock.patch("importlib.import_module", side_effect=ImportError):
            with self.assertRaises(ImportError):
                proxy.Config
        self.assertIs(namespace["config"], proxy)
        original = config.load_config
        with mock.patch.object(proxy, "load_config", return_value=42):
            self.assertEqual(config.load_config(), 42)
        self.assertIs(config.load_config, original)
        self.assertIs(namespace["config"], config)
        proxy._temporary_test_attribute = 1
        self.assertIn("_temporary_test_attribute", dir(proxy))
        del proxy._temporary_test_attribute
        self.assertFalse(hasattr(config, "_temporary_test_attribute"))
        self.assertIsInstance(cli._LazyModule("config", global_name="_cfg"), LazyModule)


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cfg = config.Config()
        for target in ("subprocess.run", "subprocess.Popen"):
            self.enterContext(mock.patch(target, side_effect=AssertionError("unexpected fork")))

    def fp(self, root=None, *, trusted_git=None):
        if trusted_git is None:
            return top_tui._top_fingerprint(root or self.root, self.cfg)
        return top_tui._top_fingerprint(root or self.root, self.cfg, trusted_git=trusted_git)

    def test_changes_and_missing_repo(self):
        self.assertIsNone(self.fp(self.root / "missing"))
        self.assertIsNone(self.fp())
        oid_a = "a" * 40 + "\n"
        oid_b = "b" * 40 + "\n"
        for name in (
            ".taskboard/config.toml", ".taskboard/tasks/T001.md", ".taskboard/notes/T001.jsonl",
            ".taskboard/runs/T001.jsonl", ".taskboard/agent-runs/T001.log", ".git/HEAD", ".git/refs/heads/feature/topic",
            ".git/index", ".git/packed-refs", ".git/worktrees/w/HEAD", ".git/worktrees/w/index",
            ".git/worktrees/w/gitdir",
        ):
            with self.subTest(name=name):
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if name == ".git/HEAD":
                    path.write_text("ref: refs/heads/feature/topic\n", encoding="utf-8")
                elif name == ".git/worktrees/w/HEAD":
                    path.write_text(oid_a, encoding="utf-8")
                elif name == ".git/refs/heads/feature/topic":
                    path.write_text(oid_a, encoding="utf-8")
                else:
                    path.write_text("a", encoding="utf-8")
                before = self.fp()
                self.assertIsNotNone(before)
                self.assertEqual(before, self.fp())
                if name in (".git/HEAD", ".git/worktrees/w/HEAD", ".git/refs/heads/feature/topic"):
                    path.write_text(oid_b, encoding="utf-8")
                else:
                    path.write_text("new", encoding="utf-8")
                self.assertNotEqual(before, self.fp())
                if name == ".git/HEAD":
                    path.write_text("ref: refs/heads/feature/topic\n", encoding="utf-8")
        before = self.fp()
        (self.root / ".taskboard/tasks/temp.txt").write_text("ignored", encoding="utf-8")
        self.assertEqual(before, self.fp())
        with mock.patch("os.scandir", side_effect=PermissionError):
            self.assertIsNone(self.fp())

    def test_record_creation_append_and_same_mtime_replacement(self):
        board = self.root / ".taskboard"
        board.mkdir()
        for record in ("runs/T001.jsonl", "agent-runs/T001.jsonl", "events.jsonl", "config.toml"):
            with self.subTest(record=record):
                path = board / record
                path.parent.mkdir(exist_ok=True)
                empty = self.fp()
                self.assertIsNotNone(empty)
                path.write_bytes(b"{}\n")
                created = self.fp()
                self.assertIsNotNone(created)
                self.assertNotEqual(empty, created)
                with path.open("ab") as stream:
                    stream.write(b"{}\n")
                appended = self.fp()
                self.assertIsNotNone(appended)
                self.assertNotEqual(created, appended)
                old = path.stat()
                new = board / "replacement"
                new.write_bytes(b"[]\n[]\n")
                os.utime(new, ns=(old.st_atime_ns, old.st_mtime_ns))
                new.replace(path)
                self.assertEqual(old.st_mtime_ns, path.stat().st_mtime_ns)
                self.assertEqual(old.st_size, path.stat().st_size)
                self.assertNotEqual(old.st_ino, path.stat().st_ino)
                self.assertIsNotNone(self.fp())
                self.assertNotEqual(appended, self.fp())

    def linked_checkout(self):
        checkout = self.root / "linked"
        checkout.mkdir()
        common = self.root / "main/.git"
        gitdir = common / "worktrees/linked"
        gitdir.mkdir(parents=True)
        (common / "objects").mkdir()
        (common / "refs/heads").mkdir(parents=True)
        (common / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (gitdir / "HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
        (checkout / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
        (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        (gitdir / "gitdir").write_text(f"{checkout / '.git'}\n", encoding="utf-8")
        return checkout, common, gitdir

    def test_linked_checkout_relative_and_absolute_pointers(self):
        checkout, common, gitdir = self.linked_checkout()
        trusted = (gitdir, common)
        # Without startup-verified trusted_git, external pointers are never probed.
        self.assertIsNone(self.fp(checkout))
        for pointer, shared in (("../main/.git/worktrees/linked", "../.."), (gitdir, common)):
            (checkout / ".git").write_text(f"gitdir: {pointer}\n", encoding="utf-8")
            (gitdir / "commondir").write_text(f"{shared}\n", encoding="utf-8")
            for path in (common / "refs/heads/topic", common / "index", gitdir / "index",
                         common.parent / ".taskboard/notes/T001.jsonl", common / ".taskboard/runs/T001.jsonl"):
                path.parent.mkdir(parents=True, exist_ok=True)
                is_ref = path == common / "refs/heads/topic"
                path.write_text("a" * 40 + "\n" if is_ref else "a", encoding="utf-8")
                before = self.fp(checkout, trusted_git=trusted)
                self.assertIsNotNone(before)
                path.write_text("b" * 40 + "\n" if is_ref else "updated", encoding="utf-8")
                self.assertNotEqual(before, self.fp(checkout, trusted_git=trusted), path)

    def test_other_worktree_symbolic_branch_changes(self):
        _, common, _ = self.linked_checkout()
        topic = common / "refs/heads/topic"
        topic.write_text("1" * 40 + "\n", encoding="utf-8")
        before = self.fp(common.parent)
        self.assertIsNotNone(before)
        topic.write_text("2" * 40 + "\n", encoding="utf-8")
        self.assertIsNotNone(self.fp(common.parent))
        self.assertNotEqual(before, self.fp(common.parent))

    def test_chained_symref_and_invalid_or_unreadable_head(self):
        checkout, common, gitdir = self.linked_checkout()
        trusted = (gitdir, common)
        alias = common / "refs/heads/topic"
        real = common / "refs/heads/real-topic"
        alias.write_text("ref: refs/heads/real-topic\n", encoding="utf-8")
        real.write_text("1" * 40 + "\n", encoding="utf-8")
        before = self.fp(checkout, trusted_git=trusted)
        self.assertIsNotNone(before)
        real.write_text("2" * 40 + "\n", encoding="utf-8")
        after = self.fp(checkout, trusted_git=trusted)
        self.assertIsNotNone(after)
        self.assertNotEqual(before, after)
        # Cyclic symbolic ref fails open.
        real.write_text("ref: refs/heads/topic\n", encoding="utf-8")
        self.assertIsNone(self.fp(checkout, trusted_git=trusted))
        real.write_text("2" * 40 + "\n", encoding="utf-8")
        # Nonempty invalid HEAD (not a ref or 40/64-hex OID) fails open.
        (common / "HEAD").write_text("not-a-valid-head\n", encoding="utf-8")
        self.assertIsNone(self.fp(checkout, trusted_git=trusted))
        (common / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        # Missing/unreadable linked HEAD fails open.
        (gitdir / "HEAD").unlink()
        self.assertIsNone(self.fp(common.parent))

    def test_untrusted_git_pointers_are_cache_misses(self):
        checkout, common, gitdir = self.linked_checkout()
        trusted = (gitdir, common)
        self.assertIsNotNone(self.fp(checkout, trusted_git=trusted))
        for file in (common / "HEAD", common / "objects", common / "refs",
                     gitdir / "commondir", gitdir / "gitdir"):
            with self.subTest(missing=file):
                moved = file.rename(file.with_name("absent"))
                self.assertIsNone(self.fp(checkout, trusted_git=trusted))
                moved.rename(file)
        for file, value in (
            (gitdir / "commondir", str(self.root)),
            (gitdir / "gitdir", str(common)),
            (checkout / ".git", "gitdir: //host/share/worktrees/name"),
            (checkout / ".git", r"gitdir: \\host\share\worktrees\name"),
            (checkout / ".git", f"gitdir: {self.root / 'outside'}"),
        ):
            with self.subTest(pointer=value):
                original = file.read_text(encoding="utf-8")
                file.write_text(value, encoding="utf-8")
                self.assertIsNone(self.fp(checkout, trusted_git=trusted))
                file.write_text(original, encoding="utf-8")
        (common / "commondir").write_text(str(self.root), encoding="utf-8")
        self.assertIsNone(self.fp(common.parent))

    def test_linked_root_and_pointer_replacements_reject_symlinks(self):
        checkout, common, gitdir = self.linked_checkout()
        trusted = (gitdir, common)
        for path in (gitdir / "commondir", gitdir / "gitdir", gitdir, gitdir.parent,
                     common / "objects", common / "refs", common, common.parent, checkout / ".git"):
            with self.subTest(path=path):
                self.assertIsNotNone(self.fp(checkout, trusted_git=trusted))
                parked = path.rename(path.with_name("original"))
                try:
                    path.symlink_to(parked, target_is_directory=parked.is_dir())
                except OSError as exc:
                    self.skipTest(str(exc))
                self.assertIsNone(self.fp(checkout, trusted_git=trusted))
                path.unlink()
                parked.rename(path)

    def test_lstat_fallback_rejects_intermediate_reparse_point(self):
        checkout, common, gitdir = self.linked_checkout()
        trusted = (gitdir, common)
        original = Path.lstat

        def lstat(path):
            info = original(path)
            if path == common / "worktrees":
                return mock.Mock(st_mode=info.st_mode, st_reparse_tag=0xA0000003)
            return info

        with mock.patch.object(top_tui, "_USE_DIR_FD", False):
            self.assertIsNotNone(self.fp(checkout, trusted_git=trusted))
            with mock.patch.object(Path, "lstat", lstat):
                self.assertIsNone(self.fp(checkout, trusted_git=trusted))

    def test_external_pointer_targets_are_never_probed(self):
        checkout, common, gitdir = self.linked_checkout()
        trusted = (gitdir, common)
        outside = self.root / "unrelated"
        outside.mkdir()
        original = Path.lstat

        def checked(path):
            self.assertFalse(path.is_relative_to(outside), path)
            return original(path)

        # Even without trusted_git, neither sibling dirs nor parent via
        # `gitdir: worktrees/example` are ever probed.
        def no_sibling_probe(path):
            self.assertFalse(path.is_relative_to(common.parent), path)
            return original(path)

        with mock.patch.object(top_tui, "_USE_DIR_FD", False), mock.patch.object(Path, "lstat", no_sibling_probe):
            self.assertIsNone(self.fp(checkout))
            prev_git = (checkout / ".git").read_text(encoding="utf-8")
            (checkout / ".git").write_text("gitdir: worktrees/example\n", encoding="utf-8")
            self.assertIsNone(self.fp(checkout))
            (checkout / ".git").write_text(prev_git, encoding="utf-8")

        with mock.patch.object(top_tui, "_USE_DIR_FD", False), mock.patch.object(Path, "lstat", checked):
            for root, file, value, tg in (
                (common.parent, common / "commondir", str(outside), None),
                (checkout, gitdir / "commondir", str(outside), trusted),
                (checkout, gitdir / "gitdir", str(outside / ".git"), trusted),
                (checkout, checkout / ".git", f"gitdir: {outside}", trusted),
                (checkout, checkout / ".git", f"gitdir: {outside / 'repo/.git/worktrees/linked'}", trusted),
            ):
                with self.subTest(pointer=file):
                    previous = file.read_text(encoding="utf-8") if file.exists() else None
                    file.write_text(value, encoding="utf-8")
                    self.assertIsNone(self.fp(root, trusted_git=tg))
                    if previous is None:
                        file.unlink()
                    else:
                        file.write_text(previous, encoding="utf-8")

    def test_resolve_trusted_git_handles_linked_worktree_via_rev_parse(self):
        checkout, common, gitdir = self.linked_checkout()
        fake = mock.Mock(returncode=0, stdout=f"{gitdir}\n{common}\n")
        with mock.patch.object(top_tui.gitops, "_run", return_value=fake):
            self.assertEqual(top_tui._resolve_trusted_git(checkout), (gitdir, common))
        self.assertIsNone(top_tui._resolve_trusted_git(common.parent))

    def test_directory_budgets_limit_enumeration_before_sorting(self):
        for name in ("tasks", "notes", "runs", "agent-runs", "worktrees"):
            with self.subTest(name=name):
                repo = self.root / name
                git = name == "worktrees"
                folder = repo / (".git" if git else ".taskboard") / name
                folder.mkdir(parents=True)
                cap = 128 if git else 512
                if git:
                    (repo / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
                    (folder / "linked").mkdir()
                    (folder / "linked/HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
                else:
                    (folder / "ignored.txt").touch()
                with os.scandir(folder) as actual:
                    entry = next(actual)
                count = 0

                def entries():
                    nonlocal count
                    for _ in range(cap + 10):
                        count += 1
                        yield entry

                with mock.patch("os.scandir", return_value=nullcontext(iter([entry] * cap))):
                    self.assertIsNotNone(self.fp(repo))
                with mock.patch("os.scandir", return_value=nullcontext(entries())):
                    self.assertIsNone(self.fp(repo))
                self.assertEqual(count, cap + 1)

    def test_symlinks_and_traversal_do_not_follow_external_files(self):
        repo = self.root / "repo"
        git = repo / ".git"
        (git / "refs").mkdir(parents=True)
        (repo / ".taskboard").mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (git / "refs/alias").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        for ref in ("refs/alias/file", "refs/../../../outside/file", str(outside / "file")):
            (git / "HEAD").write_text(f"ref: {ref}\n", encoding="utf-8")
            self.assertIsNone(self.fp(repo))
        (git / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
        for folder in (repo / ".taskboard/notes", git / "worktrees"):
            self.assertIsNotNone(self.fp(repo))
            folder.symlink_to(outside, target_is_directory=True)
            self.assertIsNone(self.fp(repo))
            folder.unlink()
        (git / "HEAD").write_bytes(b"ref: refs/" + b"a" * 4096)
        self.assertEqual(top_tui._git_line(git / "HEAD"), "")
        (git / "HEAD").write_bytes(b"ref: refs/bad\0path")
        self.assertEqual(top_tui._git_line(git / "HEAD"), "")


class TopLoopTests(unittest.TestCase):
    def drive(self, keys, fingerprints, *, interval=2.0, resize=False, repo=Path("unused"),
              collect=None, standup_payload=None):
        stream = io.StringIO()
        stream.isatty = lambda: True
        stream.fileno = lambda: 0
        self.enterContext(mock.patch.object(sys, "stdin", stream))
        self.enterContext(mock.patch.object(sys, "stdout", stream))
        if os.name != "nt":
            self.enterContext(mock.patch("termios.tcgetattr", return_value=[]))
            self.enterContext(mock.patch("termios.tcsetattr"))
            self.enterContext(mock.patch("tty.setcbreak"))
        now = 0.0
        events = iter(keys)
        lines = 26

        def read(timeout):
            nonlocal now, lines
            event = next(events)
            if isinstance(event, (float, int)):
                now += event
                if resize:
                    lines += 1
                return None
            return event

        def patch(name, **kw):
            return self.enterContext(mock.patch.object(top_tui, name, **kw))

        self.enterContext(mock.patch.object(top_tui.time, "monotonic", side_effect=lambda: now))
        self.enterContext(mock.patch.object(
            top_tui.shutil, "get_terminal_size", side_effect=lambda _: os.terminal_size((120, lines)),
        ))
        patch("_read_key_windows" if os.name == "nt" else "_read_key_posix", side_effect=read)
        self.fp = patch("_top_fingerprint", side_effect=fingerprints, wraps=top_tui._top_fingerprint)
        self.snapshot = patch("collect_snapshot", side_effect=collect, return_value={
            "tasks": [{"id": "T001"}, {"id": "T002", "stale": True}],
        })
        self.radar = patch("_collect_radar_payload", return_value={})
        self.standup = patch("_collect_standup_payload", return_value=standup_payload or {})
        self.render = patch("render_frame", wraps=top_tui.render_frame)
        self.assertEqual(top_tui.run_top(repo, config.Config(), interval=interval, color=False), 0)
        self.frames = stream.getvalue().split("\033[H\033[2J")[1:]

    def test_unchanged_idle_skips_collection_render_and_write(self):
        self.drive([2, 2, 2, "q"], [(1,)] * 4)
        self.assertEqual(self.fp.call_count, 4)
        self.snapshot.assert_called_once()
        self.render.assert_called_once()
        self.assertEqual(len(self.frames), 1)

    def test_first_change_refreshes_active_overlay_on_that_tick(self):
        self.drive(["u", 2, "q"], [(1,), (2,)])
        self.assertEqual(self.snapshot.call_count, 2)
        self.assertEqual(self.standup.call_count, 2)

    def test_changed_and_missing_refresh_immediately_but_deduplicate_frames(self):
        self.drive(["r", 2, 2, 2, 2, "q"], [(1,), (1,), (2,), None, None])
        self.assertEqual(self.snapshot.call_count, 4)
        self.assertEqual(self.radar.call_count, 4)
        self.assertEqual(len(self.frames), 2)

    def test_unchanged_standup_forced_at_thirty_seconds(self):
        self.drive(["u", 29, 1, "q"], [(1,)] * 3, interval=1)
        self.assertEqual(self.snapshot.call_count, 2)
        self.assertEqual(self.standup.call_count, 2)
        self.assertEqual(len(self.frames), 2)

    def test_long_interval_fallback_at_fifteen_ticks(self):
        self.drive([30, 30, 4, "q"], [(1,)] * 4, interval=4)
        self.assertEqual(self.snapshot.call_count, 2)
        self.assertEqual(len(self.frames), 1)

    def test_resize_repaints_identical_text(self):
        self.drive([2, "q"], [(1,)] * 2, resize=True)
        self.snapshot.assert_called_once()
        self.assertEqual(len(self.frames), 2)
        self.assertEqual(self.frames[0], self.frames[1].split("\033[?25h")[0])

    def test_pause_navigation_one_shot_refresh_and_resume(self):
        self.drive(["p", 45, "j", "d", "k", "ESC", "s", "l", "?", "ESC", "r", 60, "R",
                    "u", 60, " ", 60, "P", 2, "q"], [(1,)] * 4 + [(2,)])
        self.assertEqual(self.fp.call_count, 5)
        self.assertEqual(self.snapshot.call_count, 5)  # initial, l, R, Space and changed after resume
        self.assertEqual(self.radar.call_count, 2)
        self.assertEqual(self.standup.call_count, 3)
        calls = [c.kwargs for c in self.render.call_args_list]
        self.assertTrue(all(c["paused"] for c in calls[1:-2]))
        self.assertTrue(calls[3]["show_detail"])
        self.assertEqual(calls[3]["selected_idx"], 1)
        self.assertEqual(calls[4]["selected_idx"], 0)
        self.assertTrue(any(c["show_help"] and c["stale_only"] for c in calls))
        self.assertFalse(calls[-1]["paused"])
        self.assertIn("PAUSED", self.frames[1])
        self.assertTrue(any("已暂停" in f for f in self.frames))
        self.assertNotIn("已暂停", self.frames[-1])

    def test_badge_footer_help_and_narrow_width(self):
        for lang, badge, shortcut in (("en", "PAUSED", "[p] pause"), ("zh", "已暂停", "[p] 暂停")):
            help_text = top_tui.render_frame({}, color=False, lang=lang, show_help=True)
            self.assertIn(shortcut, help_text)
            self.assertIn("p / P", help_text)
            self.assertNotIn(badge, help_text)
            for width in (1, 14, 37, 56, 100):
                for overlay in ({}, {"show_radar": True}, {"show_help": True}, {"show_standup": True}):
                    frame = top_tui.render_frame({"repo_name": "中文" * 20}, color=False, lang=lang,
                                                 width=width, paused=True, **overlay)
                    if width >= 14:
                        self.assertIn(badge, frame.splitlines()[0])
                    for line in frame.splitlines():
                        self.assertLessEqual(top_tui._display_width(line), width, line)

    def test_manual_refresh_rebases_automatic_poll(self):
        self.drive(["R", 2, "q"], [("A",), ("B",), ("A",)])
        self.assertEqual(self.snapshot.call_count, 3)
        self.assertEqual(self.fp.call_count, 3)

    def test_change_during_collection_is_not_suppressed(self):
        state = ["A"]

        def collect(*args, **kwargs):
            state[0] = "B"
            return {}

        self.drive([2, 2, "q"], lambda *_: tuple(state), collect=collect)
        self.assertEqual(self.snapshot.call_count, 2)

    def test_config_change_and_invalid_edit(self):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        board = repo / ".taskboard"
        board.mkdir()
        path = board / "config.toml"
        path.write_text('target = "main"\n', encoding="utf-8")

        def keys():
            yield "r"
            path.write_text('target = "release"\nstale_hours = 5\n', encoding="utf-8")
            yield 2
            path.write_text('target = "unfinished', encoding="utf-8")
            yield 2
            yield "R"
            path.write_text('target = "next"\n', encoding="utf-8")
            yield " "
            yield "q"

        self.drive(keys(), None, repo=repo)
        configs = [call.args[1] for call in self.snapshot.call_args_list]
        self.assertEqual([cfg.target for cfg in configs], ["main", "release", "release", "release", "next"])
        self.assertEqual(configs[1].stale_hours, 5)
        self.assertIs(configs[2], configs[1])
        self.assertEqual([c.args[1] for c in self.radar.call_args_list], configs)

    def test_paused_language_refresh_localizes_task_messages(self):
        from agent_taskboard import render, stale

        def collect(root, cfg, *, lang):
            ready, blockers, warnings = render.evaluate_readiness(
                task_id="T001", uncommitted=["a.py"], test_result="ok",
                pending=[{"a": "T001", "b": "T002"}], lang=lang,
            )
            return {"tasks": [{
                "id": "T001", "title": "Example", "status": "doing", "ready": ready,
                "blockers": blockers, "warnings": warnings, "stale": True,
                "stale_reason": stale.REASON_QUESTION,
            }]}

        self.drive(["p", "s", "d", "l", 90, "L", "q"], [(1,)] * 3, collect=collect)
        self.assertEqual(self.snapshot.call_count, 3)
        en, zh, again = self.frames[-3:]
        for english, chinese in (
            ("PAUSED", "已暂停"), ("STALE ONLY", "仅卡住"), ("Task Detail", "任务详情"),
            ("BLOCKED", "被阻塞"), ("uncommitted changes", "存在未提交改动"),
            ("Uncommitted overlap", "修改的文件重叠"), ("agent question", "代理提问"),
            ("[doing]", "[进行中]"),
        ):
            self.assertIn(english, en)
            self.assertIn(chinese, zh)
            self.assertNotIn(english, zh)
            self.assertIn(english, again)
            self.assertNotIn(chinese, again)

    def test_both_badges_fit_populated_narrow_frames(self):
        snap = {
            "repo_name": "长名字" * 25, "summary": {"doing": 1234},
            "tasks": [{"id": "T001", "title": "任务", "status": "doing", "stale": True}],
        }
        for lang, paused, stale in (("zh", "已暂停", "仅卡住"), ("en", "PAUSED", "STALE ONLY")):
            for width in (40, 60):
                for overlay in ({}, {"show_detail": True}, {"show_help": True},
                                {"show_radar": True}, {"show_standup": True}):
                    frame = top_tui.render_frame(snap, lang=lang, width=width, color=False,
                                                 paused=True, stale_only=True, **overlay)
                    header = frame.splitlines()[0]
                    self.assertIn(paused, header)
                    self.assertIn(stale, header)
                    for line in frame.splitlines():
                        self.assertLessEqual(top_tui._display_width(line), width, line)

    def test_paused_standup_switch_preserves_cached_data(self):
        from agent_taskboard import stale

        payload = {"in_progress": [{
            "status": "doing", "id": "T002", "title": "Example", "agent": "a",
            "stale": True, "stale_reason": stale.REASON_QUESTION, "dirty": 1,
        }]}
        self.drive(["p", "u", "l", "L", "q"], [(1,)] * 3, standup_payload=payload)
        self.standup.assert_called_once()
        en, zh, again = self.frames[-3:]
        self.assertIn("STALE:last session message", en)
        self.assertIn("卡住:会话以代理提问结束", zh)
        self.assertIn("未提交=1", zh)
        self.assertNotIn("STALE:", zh)
        self.assertIn("STALE:last session message", again)
        self.assertIn("[doing", again)

    def test_chinese_standup_and_u0085_line_injection_protection(self):
        from agent_taskboard import standup

        payload = {
            "window": {"since_spec": "24h", "agent_filter": "\x1b[31mbot\x1b[0m\x1b]0;HDR_ATTACK\x07\u0085[ready] T888 @evil"},
            "summary": {"shipped": 1, "ready": 1, "blocked": 1, "in_progress": 1, "up_next": 1},
            "shipped": [{"id": "T001", "agent": "a", "title": "Shipped"}],
            "ready": [{"id": "T002", "agent": "a", "title": "Ready", "ahead": 2, "files_changed": 3}],
            "blocked": [{
                "id": "T003", "agent": "a", "title": "Blocked",
                "blockers": ["scope_violation", "test_not_passed", "doctor_fail", "git_error"],
            }],
            "in_progress": [{
                "status": "doing", "id": "T004", "agent": "a",
                "title": "\x1b[31mA\x1b[0m\x1b]0;ATTACK\x07B\u0085[ready] T999 @evil Forged",
            }],
            "up_next": [{"id": "T005", "agent": "a", "title": "Next"}],
        }
        zh_text = standup.render_standup(payload, lang="zh", fmt="text")
        self.assertIn("3 个文件", zh_text)
        self.assertNotIn("3 files", zh_text)
        self.assertIn("[就绪]", zh_text)
        self.assertIn("[阻塞]", zh_text)
        for zh_code in ("范围越界", "测试未通过", "环境检查失败", "Git 检查错误"):
            self.assertIn(zh_code, zh_text)
        for en_code in ("test_not_passed", "doctor_fail", "git_error", "[31m", "ATTACK", "HDR_ATTACK"):
            self.assertNotIn(en_code, zh_text)
        self.assertIn("[@bot [ready] T888 @evil]", zh_text.split("\n")[0])
        self.assertIn("AB [ready] T999", zh_text)
        self.assertFalse(any(ln.lstrip().startswith("[ready]") for ln in zh_text.split("\n")))
        self.assertNotIn("\u0085", zh_text)
        # Even raw U+0085 passed directly into render_frame(show_standup=True)
        # must never split into an extra line before sanitization.
        frame = top_tui.render_frame(
            {}, width=120, height=20, color=False, show_standup=True,
            standup_text="Header:\n  [doing] T004 Safe\u0085[ready] T999 Forged",
        )
        t999_lines = [ln for ln in frame.splitlines() if "T999" in ln]
        self.assertEqual(len(t999_lines), 1)
        self.assertIn("T004", t999_lines[0])

    def test_safe_config_reload_rejects_symlink_fifo_and_double_save_race(self):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        board = repo / ".taskboard"
        board.mkdir()
        cfg_path = board / "config.toml"
        outside = repo / "secret.toml"
        outside.write_text('target = "hijacked"\n', encoding="utf-8")
        base_cfg = config.Config(target="main")

        # Symlink config.toml must be ignored cleanly.
        try:
            cfg_path.symlink_to(outside)
        except OSError:
            pass
        else:
            self.assertIs(top_tui._safe_load_config(repo, base_cfg), base_cfg)
            cfg_path.unlink()

        # FIFO config.toml must never block.
        if hasattr(os, "mkfifo"):
            os.mkfifo(cfg_path)
            self.assertIs(top_tui._safe_load_config(repo, base_cfg), base_cfg)
            cfg_path.unlink()

        # Concurrent second save during target reload cannot skip next poll.
        cfg_path.write_text('target = "release"\n', encoding="utf-8")
        calls = {"n": 0}
        real_safe = top_tui._safe_load_config

        def racing_load(root, fallback):
            calls["n"] += 1
            res = real_safe(root, fallback)
            if calls["n"] == 1:
                # Second edit lands right after first load before re-sampling fp.
                cfg_path.write_text('target = "release"\nstale_hours = 9\n', encoding="utf-8")
            return res

        with mock.patch.object(top_tui, "_safe_load_config", side_effect=racing_load):
            self.drive(["R", "q"], None, repo=repo)
        final_cfg = self.snapshot.call_args_list[-1].args[1]
        self.assertEqual(final_cfg.stale_hours, 9)
        self.assertEqual(final_cfg.repo_root, repo)
        self.assertEqual(final_cfg.config_path, cfg_path)
        self.assertIn(f"{repo.name}-tasks", str(config.resolve_worktree_root(final_cfg)))

    def test_terminal_payloads_stripped_before_layout_and_color(self):
        bad = "\x1b[31mA\x1b[0m\x1b]0;ATTACK\x07B\x9b2J\x9dATTACK\x9c\x01\x7f\x81"
        self.assertEqual(top_tui._sanitize_terminal_text(bad), "AB")
        self.assertEqual(top_tui._truncate(bad, 2), "AB")
        note = {"text": bad, "by": bad}
        task = {
            "id": bad, "title": bad, "branch": bad, "agent": bad, "issue": bad,
            "stale": True, "stale_reason": bad, "allow": [bad], "deny": [bad],
            "depends": [bad], "test_cmd": bad, "recent_notes": [note],
            "warnings": [{"message": bad}], "blockers": [{"code": bad, "message": bad}],
        }
        snap = {
            "repo_name": bad, "target": bad, "tasks": [task], "notes_by_id": {bad: note},
            "conflicts": {"conflicts": [{"a": bad, "b": bad, "files": [bad]}]},
        }
        for overlay in ({}, {"show_detail": True}, {"show_standup": True, "standup_text": bad},
                        {"show_radar": True, "radar_payload": {"worktrees": [{"id": bad, "branch": bad}]}}):
            frame = top_tui.render_frame(snap, width=150, height=40, color=False, **overlay)
            self.assertNotRegex(frame, r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
            self.assertNotIn("ATTACK", frame)
            self.assertNotIn("[31m", frame)
            self.assertIn("AB", frame)
