"""Cold import budgets, built-in store discovery and adapter dispatch."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_taskboard import adapters, doctor, sessions
from agent_taskboard.adapters import _paths, antigravity, base, codex
from agent_taskboard.adapters.claude_code import ClaudeCodeAdapter
from agent_taskboard.adapters.cline import ClineAdapter
from agent_taskboard.adapters.cursor import CursorAdapter
from agent_taskboard.adapters.gemini_cli import GeminiCliAdapter
from agent_taskboard.adapters.opencode import OpenCodeAdapter
from agent_taskboard.adapters.windsurf import WindsurfAdapter
from agent_taskboard.cache import ParseCache

ROOT = Path(__file__).resolve().parents[1]
SINCE = datetime(2020, 1, 1, tzinfo=timezone.utc)
BUILTINS = {
    "antigravity": antigravity.AntigravityAdapter,
    "claude-code": ClaudeCodeAdapter,
    "cline": ClineAdapter,
    "codex": codex.CodexAdapter,
    "cursor": CursorAdapter,
    "gemini-cli": GeminiCliAdapter,
    "opencode": OpenCodeAdapter,
    "windsurf": WindsurfAdapter,
}


class ColdTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("ATB_", "GIT_", "XDG_"))
                    and k not in ("APPDATA", "LOCALAPPDATA")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    def cold(self, code):
        setup = f"""
import sys
sys.path.insert(0, {str(ROOT / "src")!r})
names = {list(BUILTINS)!r}
def loaded():
    return [n for n in names if 'agent_taskboard.adapters.' + n.replace('-', '_') in sys.modules]
def check_cold(expected=()):
    assert loaded() == list(expected), loaded()
    assert 'sqlite3' not in sys.modules and '_sqlite3' not in sys.modules
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", setup + textwrap.dedent(code)],
            cwd=self.home, env=self.env, capture_output=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return proc.stdout

    def test_load_and_probe_all(self):
        self.cold("""
            from agent_taskboard import adapters
            assert 'importlib.metadata' not in sys.modules
            state = adapters.load_adapters()
            assert not state.errors
            assert [a.name for a in state.adapters] == names
            assert all(isinstance(a, adapters.LazyAdapter) for a in state.adapters)
            check_cold()
            for adapter in state.adapters:
                assert not adapter.available(), adapter
            check_cold()
        """)

    def test_codex_only_skips_discovery_and_defers_parser_until_read(self):
        self.env["ATB_CODEX_HOME"] = str(ROOT / "tests/fixtures/adapters/codex")
        self.cold("""
            from datetime import datetime, timezone
            from agent_taskboard import adapters, sessions
            since = datetime(2020, 1, 1, tzinfo=timezone.utc)
            state = adapters.load_adapters(only='codex')
            assert 'importlib.metadata' not in sys.modules
            assert not state.errors and len(state.adapters) == 1
            adapter, = state.adapters
            assert adapter.name == 'codex' and adapter.available()
            check_cold()
            from importlib import metadata
            from unittest.mock import patch
            with patch.object(metadata, 'entry_points') as scan:
                assert adapters.load_adapters(only='codex').adapters[0].name == 'codex'
                assert list(adapter.sessions(since))
                rows, entries = sessions.collect_sessions(since, 'codex', cache=None)
                assert rows and [e['name'] for e in entries] == ['codex']
                scan.assert_not_called()
            check_cold(['codex'])
        """)

    def test_session_consumers(self):
        for module in ("sessions", "export", "cache", "usage", "budgets"):
            with self.subTest(module=module):
                self.cold(f"""
                    import agent_taskboard.{module}
                    check_cold()
                    if {module!r} == 'sessions':
                        assert 'agent_taskboard.cache' not in sys.modules
                        from agent_taskboard.sessions import ignored_evidence_roots
                        from pathlib import Path
                        assert Path.home() / '.gemini/antigravity' in ignored_evidence_roots()
                        check_cold()
                """)

    def test_base_sqlite_reexport(self):
        self.cold("""
            from agent_taskboard.adapters import base
            assert 'sqlite3' not in vars(base)
            assert not hasattr(base, 'nonexistent')
            check_cold()
            from agent_taskboard.adapters.base import sqlite3
            assert vars(base)['sqlite3'] is base.sqlite3 is sqlite3 is sys.modules['sqlite3']
            assert sqlite3.connect
        """)

    def init_board(self):
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.home,
                       env=self.env, check=True, timeout=5)
        # Doctor requires an existing target branch in the disposable repo.
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "fixture"],
                       cwd=self.home, env=self.env, check=True, timeout=5)
        (self.home / ".taskboard/tasks").mkdir(parents=True)
        (self.home / ".taskboard/config.toml").write_text('target = "main"\n')

    def test_sessions_cli_only_reads_installed_parser(self):
        self.init_board()
        self.env["ATB_CODEX_HOME"] = str(ROOT / "tests/fixtures/adapters/codex")
        for flags in (["--adapter", "codex"], []):
            with self.subTest(flags=flags):
                payload = json.loads(self.cold(f"""
                    from importlib import metadata
                    from unittest.mock import patch
                    from agent_taskboard import cli
                    with patch.object(metadata, 'entry_points', return_value=[]) as scan:
                        assert cli.main(['sessions', '--json', '--since', '2020-01-01', *{flags!r}]) == 0
                        assert scan.call_count == {int(not flags)}
                    check_cold(['codex'])
                """))
                self.assertEqual([entry["name"] for entry in payload["adapters"]],
                                 ["codex"] if flags else list(BUILTINS))
                self.assertEqual([row["adapter"] for row in payload["sessions"]], ["codex"])

    def test_empty_home_doctor_and_startup_budgets(self):
        self.init_board()
        for flags in ([], ["--perf"]):
            payload = json.loads(self.cold(f"""
                from agent_taskboard import cli
                assert cli.main(['doctor', '--json', *{flags!r}]) == 0
                check_cold()
            """))
            checks = [c for c in payload["checks"] if c["name"].startswith("adapter:")]
            self.assertEqual([c["name"] for c in checks], [f"adapter:{n}" for n in BUILTINS])
            self.assertTrue(all(c["status"] == "INFO" for c in checks))
        startup = payload["runtime_budget"]["startup_modules"]
        self.assertEqual(startup["cli_parser"], 6)
        self.assertEqual(startup["mcp_server"], 3)
        self.assertEqual(startup["mcp_scan"], 3)
        self.assertLessEqual(startup["top_tui"], 13)
        self.assertGreater(startup["adapters_load"], 0)
        self.assertLessEqual(startup["adapters_load"], 4)
        self.assertGreaterEqual(startup["latency_ms"]["adapters_load"], 0)
        self.assertIs(startup["sqlite3_loaded"], False)
        rendered = doctor.render_doctor(payload)
        self.assertIn(f"adapters={startup['adapters_load']} · sqlite3=deferred", rendered)

    def test_probe_failure(self):
        with patch.object(subprocess, "run", side_effect=OSError("probe failed")):
            budget = doctor.collect_runtime_budget(self.home)
        startup = budget["startup_modules"]
        self.assertIsNone(startup["adapters_load"])
        self.assertIsNone(startup["sqlite3_loaded"])
        self.assertIsNone(startup["latency_ms"]["adapters_load"])
        rendered = doctor.render_doctor({"checks": [], "runtime_budget": budget})
        self.assertIn("adapters=unavailable", rendered)
        self.assertNotIn("sqlite3=deferred", rendered)

    def test_cold_root_pinning_parity_across_env_changes(self):
        fixtures = ROOT / "tests" / "fixtures" / "adapters"
        out = self.cold(f"""
            import json, os, tempfile
            from datetime import datetime, timezone
            from pathlib import Path
            from agent_taskboard import adapters
            since = datetime(2020, 1, 1, tzinfo=timezone.utc)
            results = {{}}
            cases = [
                ("codex", "ATB_CODEX_HOME", {str(fixtures / "codex")!r}),
                ("claude-code", "ATB_CLAUDE_HOME", {str(fixtures / "claude_code")!r}),
                ("gemini-cli", "ATB_GEMINI_HOME", {str(fixtures / "gemini_cli")!r}),
            ]
            for name, env_key, fixture_dir in cases:
                os.environ[env_key] = fixture_dir
                proxy = adapters.load_adapters(only=name).adapters[0]
                first = proxy.available()
                os.environ[env_key] = str(Path(fixture_dir).parent / "__missing_store__")
                second = proxy.available()
                count = len(list(proxy.sessions(since)))
                results[name] = [first, second, count]
            with tempfile.TemporaryDirectory() as ag_tmp:
                os.environ["ATB_ANTIGRAVITY_DIR"] = ag_tmp
                ag = adapters.load_adapters(only="antigravity").adapters[0]
                ag_first = ag.available()
                os.environ["ATB_ANTIGRAVITY_DIR"] = str(Path(ag_tmp) / "__missing_ag__")
                ag_second = ag.available()
                ag_store = str(ag.store())
                results["antigravity"] = [ag_first, ag_second, ag_store == ag_tmp]
            os.environ["ATB_CURSOR_HOME"] = {str(fixtures / "codex")!r}
            cur = adapters.load_adapters(only="cursor").adapters[0]
            c_first = cur.available()
            os.environ["ATB_CURSOR_HOME"] = str(Path({str(fixtures)!r}) / "__missing_cursor__")
            c_second = cur.available()
            results["cursor_dynamic"] = [c_first, c_second]
            print(json.dumps(results))
        """)
        data = json.loads(out)
        for name in ("codex", "claude-code", "gemini-cli"):
            self.assertTrue(data[name][0], name)
            self.assertTrue(data[name][1], name)
            self.assertGreaterEqual(data[name][2], 1, name)
        self.assertEqual(data["antigravity"], [True, True, True])
        self.assertEqual(data["cursor_dynamic"], [True, False])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}, clear=True))

    def check_available(self, expected):
        # Hide warm modules only from the proxy. The same test also calls the
        # actual classes and checks against independently constructed paths.
        with patch.object(adapters, "sys", SimpleNamespace(modules={})):
            for name, factory in BUILTINS.items():
                with self.subTest(adapter=name):
                    lazy = adapters.load_adapters(only=name).adapters[0]
                    self.assertIs(lazy.available(), name in expected)
                    self.assertIsNone(lazy._instance)
                    self.assertIs(factory().available(), name in expected)

    def populate(self, stores):
        self.check_available(set())
        present = set()
        for name, path in stores.items():
            if name == "opencode":
                path.parent.mkdir(parents=True)
                path.touch()
            else:
                path.mkdir(parents=True)
            present.add(name)
            self.check_available(present)
        self.assertEqual(present, set(BUILTINS))

    def test_platforms_and_environment_precedence(self):
        for platform, custom in (("linux", False), ("linux", True), ("darwin", True),
                                 ("win32", False), ("win32", True)):
            home = self.root / f"{platform}-{custom}"
            env = {"HOME": str(home)}
            if custom:
                env.update(APPDATA=str(home / "roaming"), LOCALAPPDATA=str(home / "local"),
                           XDG_CONFIG_HOME=str(home / "config"))
                if platform != "win32":
                    env["XDG_DATA_HOME"] = str(home / "data")
            if platform == "darwin":
                config = home / "Library/Application Support"
            elif platform == "win32":
                config = home / ("roaming" if custom else "AppData/Roaming")
            else:
                config = home / ("config" if custom else ".config")
            data = home / ".local/share"
            if custom:
                data = home / ("local" if platform == "win32" else "data")
            # Do not change pathlib's host flavour while simulating os.name.
            os_view = SimpleNamespace(name="nt" if platform == "win32" else "posix",
                                      environ=os.environ)
            with (self.subTest(platform=platform, custom=custom),
                  patch.dict(os.environ, env), patch.object(_paths, "os", os_view),
                  patch.object(_paths, "sys", SimpleNamespace(platform=platform))):
                self.populate({
                    "antigravity": home / ".gemini/antigravity/conversations",
                    "claude-code": home / ".claude/projects",
                    "cline": config / "Code - Insiders/User/globalStorage/rooveterinaryinc.roo-cline/tasks",
                    "codex": home / ".codex/archived_sessions",
                    "cursor": config / "Cursor/User/workspaceStorage",
                    "gemini-cli": home / ".gemini/tmp",
                    "opencode": data / "opencode/opencode.db",
                    "windsurf": config / "Windsurf/User/workspaceStorage",
                })
                self.assertEqual(_paths.windsurf_stores()[0], home / ".codeium/windsurf/cascade")

    def test_overrides_and_explicit_roots(self):
        root = self.root
        env = {
            "ATB_ANTIGRAVITY_DIR": "ag/conversations", "ATB_CLAUDE_HOME": "cc",
            "ATB_CLINE_HOME": "cline", "ATB_CODEX_HOME": "cx", "ATB_CURSOR_HOME": "cursor",
            "ATB_GEMINI_HOME": "gemini", "ATB_OPENCODE_HOME": "oc", "ATB_WINDSURF_HOME": "ws",
            "XDG_DATA_HOME": "xdg", "LOCALAPPDATA": "local", "XDG_CONFIG_HOME": "config",
        }
        os.environ.update({k: str(root / v) for k, v in env.items()})
        self.assertEqual(CursorAdapter().store(), root / "cursor/workspaceStorage")
        self.assertEqual(_paths.antigravity_data_dir(), root / "ag")
        self.populate({
            "antigravity": root / "ag/conversations",
            "claude-code": root / "cc/projects",
            "cline": root / "cline/User/globalStorage/saoudrizwan.claude-dev/tasks",
            "codex": root / "cx/sessions",
            "cursor": root / "cursor/User/workspaceStorage",
            "gemini-cli": root / "gemini/tmp",
            "opencode": root / "oc/opencode.db",
            "windsurf": root / "ws/windsurf/cascade",
        })
        self.assertEqual(CursorAdapter().store(), root / "cursor/User/workspaceStorage")
        self.assertEqual(ClineAdapter().task_dirs(), [
            (root / "cline/User/globalStorage/saoudrizwan.claude-dev/tasks", "cline")
        ])
        other = root / "different"
        for factory in BUILTINS.values():
            self.assertFalse(factory(root=other).available(), factory)
        self.assertEqual(CursorAdapter(root=other).store(), other)
        for folder in ("cascade", "windsurf/cascade", "User/workspaceStorage", "workspaceStorage"):
            (other / folder).mkdir(parents=True)
        self.assertEqual(WindsurfAdapter(root=other).stores(), [
            other / "cascade", other / "windsurf/cascade",
            other / "User/workspaceStorage", other / "workspaceStorage",
        ])
        self.assertEqual(CursorAdapter(root=other).store(), other / "User/workspaceStorage")
        self.assertEqual(codex.CodexAdapter(root=other)._stores(),
                         [other / "sessions", other / "archived_sessions"])

    def test_home_and_store_patches(self):
        home = self.root / "custom"
        (home / ".codex/sessions").mkdir(parents=True)
        with patch.object(base, "home", return_value=home):
            self.check_available({"codex"})
            with patch.object(codex, "home", return_value=self.root):
                self.assertFalse(codex.CodexAdapter().available())
        with patch.object(codex.CodexAdapter, "_stores", return_value=[home]):
            self.assertTrue(adapters.LazyAdapter("codex").available())
        with patch.object(antigravity, "data_dir", return_value=home):
            self.assertIn(home, sessions.ignored_evidence_roots())
            self.assertEqual(antigravity.AntigravityAdapter().store(), home / "conversations")


class DispatchTests(unittest.TestCase):
    def test_warm_module_and_instance_honor_patches(self):
        proxy = adapters.load_adapters(only="codex").adapters[0]
        self.assertIn("codex", repr(proxy))
        self.assertIsNone(proxy._instance)
        row = base.Session("codex", "fixture")
        with (patch.object(codex.CodexAdapter, "available", side_effect=[True, False]) as probe,
              patch.object(codex.CodexAdapter, "sessions", return_value=iter([row])) as read):
            self.assertTrue(proxy.available())
            self.assertFalse(proxy.available())
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(list(proxy.sessions(SINCE)), [row])
            read.assert_called_once_with(SINCE)

    def test_resolve_once_and_forward_attributes(self):
        proxy = adapters.LazyAdapter("codex")
        with (patch.object(codex, "CodexAdapter", wraps=codex.CodexAdapter) as factory,
              ThreadPoolExecutor(max_workers=2) as pool):
            instances = list(pool.map(lambda _: proxy._resolve(), range(8)))
            factory.assert_called_once_with()
        self.assertTrue(all(a is instances[0] for a in instances))
        self.assertIs(proxy.store.__self__, instances[0])

    def test_forward_cache_by_real_signature(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = ParseCache(directory)
        for name, factory in BUILTINS.items():
            with self.subTest(adapter=name), patch.object(factory, "sessions", autospec=True) as read:
                proxy = adapters.LazyAdapter(name)
                proxy.sessions(SINCE, cache=cache)
                # Antigravity also supports ParseCache in this checkout.
                if name in ("claude-code", "codex", "gemini-cli", "antigravity"):
                    read.assert_called_once_with(proxy._resolve(), SINCE, cache=cache)
                else:
                    read.assert_called_once_with(proxy._resolve(), SINCE)
                read.reset_mock()
                proxy.sessions(SINCE)
                read.assert_called_once_with(proxy._resolve(), SINCE)

        def legacy(self, since):
            return iter([since])

        with patch.object(antigravity.AntigravityAdapter, "sessions", legacy):
            proxy = adapters.LazyAdapter("antigravity")
            self.assertEqual(list(proxy.sessions(SINCE, cache=cache)), [SINCE])

    def test_plugins_and_empty_filter(self):
        class Demo:
            name = "demo-tool"

            def available(self):
                return True

            def sessions(self, since):
                return iter([base.Session(self.name, "demo")])

        entries = [
            SimpleNamespace(name="registered", load=lambda: Demo),
            SimpleNamespace(name="broken", load=Mock(side_effect=RuntimeError("exploded"))),
            SimpleNamespace(name="invalid", load=lambda: object()),
            SimpleNamespace(name="incomplete", load=lambda: SimpleNamespace(name="incomplete")),
        ]
        with patch.object(metadata, "entry_points", return_value=entries) as scan:
            for only in (None, ""):
                state = adapters.load_adapters(only=only)
                self.assertEqual([a.name for a in state.adapters], [*BUILTINS, "demo-tool"])
                self.assertEqual([e["adapter"] for e in state.errors],
                                 ["broken", "invalid", "incomplete"])
                self.assertIn("RuntimeError: exploded", state.errors[0]["error"])
            for only in ("demo-tool", "registered"):
                state = adapters.load_adapters(only=only)
                self.assertEqual([a.name for a in state.adapters], ["demo-tool"])
                self.assertEqual(state.errors, [])
                rows, entries_out = sessions.collect_sessions(SINCE, only, cache=None)
                self.assertEqual([s.id for s in rows], ["demo"])
                self.assertEqual([e["name"] for e in entries_out], ["demo-tool"])
            nope = adapters.load_adapters(only="nope")
            self.assertEqual(nope.adapters, [])
            self.assertEqual(nope.errors, [])
            broken = adapters.load_adapters(only="broken")
            self.assertFalse(broken.adapters)
            self.assertEqual(broken.errors, [{"adapter": "broken", "error": "RuntimeError: exploded"}])
            incomplete_entry = [
                SimpleNamespace(name="alias-bad", load=lambda: SimpleNamespace(name="incomplete")),
                SimpleNamespace(name="broken", load=Mock(side_effect=RuntimeError("exploded"))),
            ]
            with patch.object(metadata, "entry_points", return_value=incomplete_entry):
                matched_err = adapters.load_adapters(only="incomplete")
                self.assertFalse(matched_err.adapters)
                self.assertEqual([e["adapter"] for e in matched_err.errors], ["alias-bad"])
            scan.assert_called_with(group=adapters.ENTRY_POINT_GROUP)
            scan.reset_mock()
            for name in BUILTINS:
                state = adapters.load_adapters(only=name)
                self.assertEqual([a.name for a in state.adapters], [name])
                self.assertFalse(state.errors)
            scan.assert_not_called()

    def test_plugin_alias_collision_prefers_runtime_adapter_name(self):
        class Demo:
            name = "demo-tool"

            def available(self):
                return True

            def sessions(self, since):
                return iter([base.Session(self.name, "demo")])

        class Unrelated:
            name = "unrelated"

            def available(self):
                return True

            def sessions(self, since):
                return iter([base.Session(self.name, "other")])

        entries = [
            SimpleNamespace(name="registered", load=lambda: Demo),
            SimpleNamespace(name="demo-tool", load=lambda: Unrelated),
        ]
        with patch.object(metadata, "entry_points", return_value=entries):
            exact = adapters.load_adapters(only="demo-tool")
            self.assertEqual([a.name for a in exact.adapters], ["demo-tool"])
            self.assertEqual(exact.errors, [])
            alias = adapters.load_adapters(only="registered")
            self.assertEqual([a.name for a in alias.adapters], ["demo-tool"])
            other = adapters.load_adapters(only="unrelated")
            self.assertEqual([a.name for a in other.adapters], ["unrelated"])

    def test_partial_antigravity_module_never_crashes_session_attribution(self):
        import types

        partial = types.ModuleType("agent_taskboard.adapters.antigravity")
        with patch.dict(sys.modules, {"agent_taskboard.adapters.antigravity": partial}):
            roots = sessions.ignored_evidence_roots([])
            self.assertTrue(roots)
            self.assertEqual(sessions.task_segments([], [], {}, {}, set(), allowed_roots=[]), {})
