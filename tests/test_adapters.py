"""Unit tests for the built-in session adapters and the loader."""

import importlib.metadata
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_taskboard import adapters
from agent_taskboard import cache as cache_mod
from agent_taskboard import sessions as sessions_mod
from agent_taskboard.adapters import antigravity
from agent_taskboard.adapters import base
from agent_taskboard.adapters.antigravity import AntigravityAdapter
from agent_taskboard.adapters.base import AdapterError
from agent_taskboard.adapters.claude_code import ClaudeCodeAdapter
from agent_taskboard.adapters.codex import CodexAdapter
from agent_taskboard.adapters.gemini_cli import GeminiCliAdapter
from agent_taskboard.adapters.opencode import OpenCodeAdapter
from tests.fixtures import antigravity as antigravity_fixture

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "adapters"

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _build_opencode_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT, directory TEXT, title TEXT, model TEXT,
                time_created INTEGER, time_updated INTEGER,
                time_busy INTEGER, time_idle INTEGER, time_archived INTEGER,
                tokens_input INTEGER, tokens_output INTEGER,
                tokens_cache_read INTEGER, tokens_cache_write INTEGER
            );
            CREATE TABLE session_message (
                id TEXT, session_id TEXT, type TEXT, seq INTEGER,
                time_created INTEGER, time_updated INTEGER, data TEXT
            );
            INSERT INTO session_v2 VALUES (
                'ses_demo1', 'REPO_WT_PLACEHOLDER', 'demo task',
                '{"id":"glm-5.3","providerID":"opencode-go"}',
                1795000000000, 1795000600000,
                1795000600000, 1795000000000, NULL,
                11223, 2537, 99000, 4000
            );
            INSERT INTO session_message VALUES (
                'msg2', 'ses_demo1', 'assistant', 2, 1795000600000, 1795000600000,
                '{"content":[{"type":"text","text":"Skeleton in place."}]}'
            );
            INSERT INTO session_message VALUES (
                'msg1', 'ses_demo1', 'user', 1, 1795000000000, 1795000000000,
                '{"content":[{"type":"text","text":"Start the skeleton"}]}'
            );
            """
        )
        connection.commit()
    finally:
        connection.close()


class AdapterBaseTests(unittest.TestCase):
    def test_parse_iso_and_epoch(self):
        parsed = base.parse_iso("2026-11-19T09:00:00Z")
        self.assertEqual(parsed, datetime(2026, 11, 19, 9, tzinfo=timezone.utc))
        self.assertIsNone(base.parse_iso("nope"))
        self.assertIsNone(base.parse_iso(""))
        self.assertEqual(
            base.epoch_ms(1795000000000),
            datetime.fromtimestamp(1795000000, tz=timezone.utc),
        )
        self.assertIsNone(base.epoch_ms("x"))

    def test_classify_state_rules(self):
        now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        recent = now - base.timedelta(minutes=5)
        old = now - base.timedelta(hours=3)
        self.assertEqual(
            base.classify_state(
                last_user_after_reply=True, last_active=old, now=now
            ),
            "working",
        )
        self.assertEqual(
            base.classify_state(
                last_user_after_reply=False, last_active=recent, now=now
            ),
            "waiting",
        )
        self.assertEqual(
            base.classify_state(
                last_user_after_reply=False, last_active=old, now=now
            ),
            "idle",
        )
        self.assertEqual(
            base.classify_state(
                busy=True, last_user_after_reply=False, last_active=old, now=now
            ),
            "working",
        )
        self.assertEqual(
            base.classify_state(last_user_after_reply=False, last_active=None),
            "unknown",
        )

    def test_summarize_truncates_to_120(self):
        text = "word " * 100
        self.assertEqual(len(base.summarize(text)), 120)
        self.assertTrue(base.summarize(text).endswith("…"))
        self.assertEqual(base.summarize("  a\n b  "), "a b")


class ClaudeCodeAdapterTests(unittest.TestCase):
    def test_reads_fixture(self):
        adapter = ClaudeCodeAdapter(root=FIXTURES / "claude_code")
        self.assertTrue(adapter.available())
        sessions = list(adapter.sessions(SINCE))
        self.assertEqual(len(sessions), 2)
        first = next(s for s in sessions if s.id == "claude-demo-0001")
        self.assertEqual(first.cwd, "REPO_WT_PLACEHOLDER")
        self.assertEqual(first.branch, "opencode/demo-task")
        self.assertEqual(first.model, "claude-opus-5-5")
        self.assertEqual(
            first.resolved_usage(),
            {
                "input": 1200, "output": 340, "cache_read": 8000,
                "cache_write": 1500, "total": 11040,
            },
        )
        self.assertEqual(first.state, "working")  # user turn without a reply
        self.assertEqual(
            first.last_message, "Now add rate limiting on the same endpoint"
        )
        self.assertEqual(
            first.started_at, datetime(2026, 11, 19, 9, tzinfo=timezone.utc)
        )

    def test_env_override(self):
        with mock.patch.dict(
            os.environ, {"ATB_CLAUDE_HOME": str(FIXTURES / "claude_code")}
        ):
            adapter = ClaudeCodeAdapter()
            self.assertEqual(
                adapter.store(), FIXTURES / "claude_code" / "projects"
            )

    def test_missing_store_is_unavailable(self):
        adapter = ClaudeCodeAdapter(root=Path(tempfile.mkdtemp(prefix="nope-")))
        self.assertFalse(adapter.available())
        self.assertEqual(list(adapter.sessions(SINCE)), [])

    def test_directory_named_like_a_file_raises_adapter_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "projects" / "demo"
            store.mkdir(parents=True)
            (store / "not-a-file.jsonl").mkdir()
            adapter = ClaudeCodeAdapter(root=Path(tmp))
            with self.assertRaises(AdapterError):
                list(adapter.sessions(SINCE))

    def test_big_file_is_read_head_and_tail_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "projects" / "big"
            root.mkdir(parents=True)
            path = root / "session.jsonl"
            with path.open("w", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-11-19T09:00:00Z",
                            "cwd": "/big",
                            "sessionId": "big-1",
                            "message": {"role": "user", "content": "start"},
                        }
                    ) + "\n"
                )
                filler = json.dumps(
                    {"type": "user", "timestamp": "2026-11-19T09:01:00Z",
                     "message": {"role": "user", "content": "filler line"}}
                ) + "\n"
                handle.write(filler * 2000)  # well beyond one 64 KB window
                handle.write(
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-11-19T10:00:00Z",
                            "cwd": "/big",
                            "gitBranch": "demo/branch",
                            "sessionId": "big-1",
                            "message": {"role": "user", "content": "final"},
                        }
                    ) + "\n"
                )
            adapter = ClaudeCodeAdapter(root=Path(tmp))
            sessions = list(adapter.sessions(SINCE))
            self.assertEqual(len(sessions), 1)
            session = sessions[0]
            self.assertEqual(session.last_message, "final")
            self.assertEqual(session.cwd, "/big")
            self.assertEqual(session.branch, "demo/branch")
            self.assertGreater(path.stat().st_size, base.TAIL_BYTES)


class CodexAdapterTests(unittest.TestCase):
    def test_reads_fixture(self):
        adapter = CodexAdapter(root=FIXTURES / "codex")
        self.assertTrue(adapter.available())
        sessions = list(adapter.sessions(SINCE))
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertEqual(session.id, "codex-demo-0001")
        self.assertEqual(session.cwd, "REPO_WT_PLACEHOLDER")
        self.assertEqual(session.model, "gpt-5.2-codex")
        self.assertEqual(session.state, "working")
        self.assertEqual(session.last_message, "One more pass on the naming please")
        self.assertEqual(
            session.usage,
            {
                # Codex input_tokens already include the 3000 cache reads,
                # so total is the native total_tokens (input + output).
                "input": 3900, "output": 250, "cache_read": 3000,
                "cache_write": 100, "total": 4150,
            },
        )
        self.assertEqual(session.extra["originator"], "codex-cli")

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"ATB_CODEX_HOME": str(FIXTURES / "codex")}):
            adapter = CodexAdapter()
            self.assertEqual(adapter.store(), FIXTURES / "codex" / "sessions")

    @unittest.skipUnless(
        shutil.which("zstd") is not None,
        "the zstd CLI is an optional external binary; the plain-JSONL path "
        "is what CI exercises",
    )
    def test_zstd_compressed_rollout(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "sessions" / "2026"
            store.mkdir(parents=True)
            source = (
                FIXTURES / "codex" / "sessions" / "2026" / "11" / "19"
            ).glob("rollout-*.jsonl")
            shutil.copyfile(
                next(source),
                store / "rollout-2026-11-19.jsonl",
            )
            subprocess.run(
                ["zstd", "-qf", str(store / "rollout-2026-11-19.jsonl")],
                check=True, capture_output=True,
            )
            (store / "rollout-2026-11-19.jsonl").unlink()  # keep only the .zst
            self.assertTrue((store / "rollout-2026-11-19.jsonl.zst").is_file())
            adapter = CodexAdapter(root=Path(tmp))
            sessions = list(adapter.sessions(SINCE))
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].id, "codex-demo-0001")
            self.assertEqual(sessions[0].last_message, "One more pass on the naming please")


class GeminiCliAdapterTests(unittest.TestCase):
    def test_reads_fixture(self):
        adapter = GeminiCliAdapter(root=FIXTURES / "gemini_cli")
        self.assertTrue(adapter.available())
        sessions = list(adapter.sessions(SINCE))
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertEqual(session.id, "gemini-demo-0001")
        self.assertEqual(session.cwd, "/scratch/gemini-place")
        self.assertEqual(session.model, "gemini-2.5-pro")
        self.assertEqual(session.state, "working")
        self.assertEqual(session.last_message, "Draft the fix next please")
        self.assertEqual(
            session.usage,
            {"input": 700, "output": 120, "cache_read": 2100, "total": 2970},
        )

    def test_env_override(self):
        with mock.patch.dict(
            os.environ, {"ATB_GEMINI_HOME": str(FIXTURES / "gemini_cli")}
        ):
            adapter = GeminiCliAdapter()
            self.assertEqual(adapter.store(), FIXTURES / "gemini_cli" / "tmp")

    def test_corrupt_json_raises_adapter_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "tmp" / "hash" / "chats"
            store.mkdir(parents=True)
            (store / "session-x.json").write_text("{not json", encoding="utf-8")
            adapter = GeminiCliAdapter(root=Path(tmp))
            with self.assertRaises(AdapterError):
                list(adapter.sessions(SINCE))


class OpenCodeAdapterTests(unittest.TestCase):
    def test_reads_database_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode" / "opencode.db"
            _build_opencode_db(db)
            adapter = OpenCodeAdapter(root=Path(tmp) / "opencode")
            self.assertTrue(adapter.available())
            sessions = list(adapter.sessions(SINCE))
            self.assertEqual(len(sessions), 1)
            session = sessions[0]
            self.assertEqual(session.id, "ses_demo1")
            self.assertEqual(session.cwd, "REPO_WT_PLACEHOLDER")
            self.assertEqual(session.model, "glm-5.3")
            self.assertEqual(session.state, "working")  # busy > idle
            self.assertEqual(session.last_message, "Skeleton in place.")
            self.assertEqual(
                session.usage,
                {
                    "input": 11223, "output": 2537, "cache_read": 99000,
                    "cache_write": 4000, "total": 116760,
                },
            )

    def test_corrupt_database_raises_adapter_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode" / "opencode.db"
            db.parent.mkdir(parents=True)
            db.write_bytes(b"this is not sqlite" * 100)
            adapter = OpenCodeAdapter(root=Path(tmp) / "opencode")
            self.assertTrue(adapter.available())
            with self.assertRaises(AdapterError):
                list(adapter.sessions(SINCE))

    def test_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "oc-data"
            _build_opencode_db(target / "opencode.db")
            with mock.patch.dict(os.environ, {"ATB_OPENCODE_HOME": str(target)}):
                adapter = OpenCodeAdapter()
                self.assertEqual(
                    adapter.db_path(), target / "opencode.db"
                )
                self.assertEqual(len(list(adapter.sessions(SINCE))), 1)


class AntigravityAdapterTests(unittest.TestCase):
    START = int(datetime(2026, 11, 19, 9, tzinfo=timezone.utc).timestamp())
    SESSION_ID = "a1b2c3d4-0000-4000-8000-000000000001"

    def _write(self, root: Path, **kwargs) -> Path:
        path = root / f"{self.SESSION_ID}.db"
        antigravity_fixture.conversation(path, **kwargs)
        return path

    def test_conversation_fields_usage_and_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = [
                {"input": 100, "output": 20, "cache_read": 5,
                 "model": "gemini-4-hydrogen", "step_index": 1,
                 "request_id": "req-1"},
                # The same request_id must never count twice.
                {"input": 100, "output": 20, "cache_read": 5,
                 "model": "gemini-4-hydrogen", "step_index": 1,
                 "request_id": "req-1"},
                {"input": 50, "output": 10, "cache_read": 0,
                 "model": "gemini-3.8-flash", "step_index": 1,
                 "request_id": "req-2"},
                # Zero-token rows are skipped, exactly like the tokens reader.
                {"input": 0, "output": 0, "cache_read": 0,
                 "model": "gemini-3.8-flash", "step_index": 1,
                 "request_id": "req-3"},
            ]
            path = self._write(
                root,
                timestamp=self.START,
                paths=["/wts/T001/src/%E4%BB%A3%E7%A0%81.py"],
                calls=calls,
            )
            adapter = AntigravityAdapter(root=root)
            self.assertTrue(adapter.available())
            sessions = list(adapter.sessions(SINCE))
            self.assertEqual(len(sessions), 1)
            session = sessions[0]
            self.assertEqual(session.id, path.stem)
            self.assertEqual(session.cwd, "")
            self.assertEqual(session.branch, "")
            self.assertEqual(
                session.started_at,
                datetime.fromtimestamp(self.START, tz=timezone.utc),
            )
            self.assertEqual(
                session.last_active_at,
                datetime.fromtimestamp(self.START + 60, tz=timezone.utc),
            )
            # most common model across the (deduplicated) calls
            self.assertEqual(session.model, "gemini-4-hydrogen")
            self.assertEqual(session.state, "idle")
            self.assertEqual(
                session.resolved_usage(),
                {"input": 150, "output": 30, "cache_read": 5, "total": 185},
            )
            events = session.resolved_events()
            self.assertEqual(len(events), 1)
            self.assertIn("/wts/T001/src/代码.py", events[0].evidence)
            self.assertEqual(
                events[0].usage,
                {"input": 150, "output": 30, "cache_read": 5, "total": 185},
            )

    def test_each_step_with_usage_or_a_tool_gets_an_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(
                root,
                timestamp=self.START,
                paths=["/wts/T044/a.py", "/wts/T044/b.py"],
                calls=[
                    {"input": 10, "output": 1, "cache_read": 0,
                     "model": "gemini-4-hydrogen", "step_index": 1,
                     "request_id": "req-1"},
                    {"input": 20, "output": 2, "cache_read": 3,
                     "model": "gemini-4-hydrogen", "step_index": 2,
                     "request_id": "req-2"},
                ],
            )
            session = next(AntigravityAdapter(root=root).sessions(SINCE))
            events = session.resolved_events()
            self.assertEqual(2, len(events))
            self.assertEqual(
                [datetime.fromtimestamp(self.START + 60, tz=timezone.utc),
                 datetime.fromtimestamp(self.START + 120, tz=timezone.utc)],
                [event.timestamp for event in events],
            )
            self.assertIn("/wts/T044/a.py", events[0].evidence)
            self.assertIn("/wts/T044/b.py", events[1].evidence)
            self.assertEqual(
                {"input": 10, "output": 1, "cache_read": 0, "total": 11},
                events[0].usage,
            )
            self.assertEqual(
                {"input": 20, "output": 2, "cache_read": 3, "total": 25},
                events[1].usage,
            )

    def test_placeholder_path_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(
                root,
                timestamp=self.START,
                paths=["/absolute/path/to/file"],
                calls=[{"input": 10, "output": 2, "cache_read": 0,
                        "model": "gemini-4-hydrogen", "step_index": 1,
                        "request_id": "req-1"}],
            )
            session = next(AntigravityAdapter(root=root).sessions(SINCE))
            evidence = session.resolved_events()[0].evidence
            self.assertEqual("read_file", evidence)

    def test_worktree_path_segments_the_session_into_a_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            worktree = base / "wts" / "T044"
            worktree.mkdir(parents=True)
            root = base / "antigravity"
            self._write(
                root,
                timestamp=self.START,
                paths=[str(worktree / "src" / "app.py")],
                calls=[{"input": 100, "output": 20, "cache_read": 5,
                        "model": "gemini-4-hydrogen", "step_index": 1,
                        "request_id": "req-1"}],
            )
            session = next(AntigravityAdapter(root=root).sessions(SINCE))
            segments = sessions_mod.segment_session(
                session, [(worktree, "T044")], {}, {}, {"T044"}
            )
            self.assertEqual(1, len(segments))
            self.assertEqual("T044", segments[0].task_id)
            self.assertEqual("worktree", segments[0].basis)
            self.assertEqual(
                segments[0].usage,
                {"input": 100, "output": 20, "cache_read": 5, "total": 125},
            )

    def test_wal_sidecar_change_invalidates_the_parse_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "antigravity"
            cache_dir = base / "cache"
            path = self._write(
                root,
                timestamp=self.START,
                paths=["/wts/T044/src/app.py"],
                calls=[{"input": 10, "output": 2, "cache_read": 0,
                        "model": "gemini-4-hydrogen", "step_index": 1,
                        "request_id": "req-1"}],
            )
            adapter = AntigravityAdapter(root=root)
            parse_cache = cache_mod.open_cache(enabled=True, directory=cache_dir)
            sessions = list(adapter.sessions(SINCE, cache=parse_cache))
            self.assertEqual(1, len(sessions))
            record = parse_cache.get(
                antigravity.NAME, path, antigravity._stamp(path)
            )
            self.assertIsNotNone(record)
            self.assertIsNotNone(parse_cache.decode_events(record))

            # Simulate Antigravity writing only into the WAL sidecar.
            wal = path.with_name(path.name + "-wal")
            wal.write_bytes(b"wal-data" * 8)
            future = int(datetime.now(tz=timezone.utc).timestamp() * 1e9)
            os.utime(wal, ns=(future, future))
            self.assertIsNone(
                parse_cache.get(antigravity.NAME, path, antigravity._stamp(path))
            )

    def test_corrupt_and_locked_databases_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(
                root,
                timestamp=self.START,
                calls=[{"input": 10, "output": 2, "cache_read": 0,
                        "model": "gemini-4-hydrogen", "step_index": 0,
                        "request_id": "req-1"}],
            )
            (root / "broken.db").write_bytes(b"not a database at all")
            adapter = AntigravityAdapter(root=root)
            ids = [session.id for session in adapter.sessions(SINCE)]
            self.assertEqual([self.SESSION_ID], ids)

            real_connect = antigravity._connect_ro

            def connect(path, *, immutable=False):
                target = root / f"{self.SESSION_ID}.db"
                if path == target.resolve() or (
                    immutable and os.path.samestat(os.fstat(int(path.name)), target.stat())
                ):
                    raise sqlite3.OperationalError("database is locked")
                return real_connect(path, immutable=immutable)

            with mock.patch.object(
                antigravity, "_connect_ro", side_effect=connect
            ):
                self.assertEqual([], list(adapter.sessions(SINCE)))

    def test_summaries_database_is_not_a_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.mkdir(exist_ok=True)
            (root / "conversation_summaries.db").write_bytes(b"sqlite-ish")
            adapter = AntigravityAdapter(root=root)
            self.assertTrue(adapter.available())
            self.assertEqual([], list(adapter.sessions(SINCE)))

    def test_many_conversations_keep_their_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(6):
                antigravity_fixture.conversation(
                    root / f"session-{index}.db",
                    timestamp=self.START + index * 100,
                    calls=[{"input": index + 1, "output": 0, "cache_read": 0,
                            "model": "gemini-4-hydrogen", "step_index": 0,
                            "request_id": f"req-{index}"}],
                )
            sessions = list(AntigravityAdapter(root=root).sessions(SINCE))
            self.assertEqual(
                [f"session-{index}" for index in range(6)],
                [session.id for session in sessions],
            )
            self.assertEqual(
                [index + 1 for index in range(6)],
                [session.usage["input"] for session in sessions],
            )

    def test_env_override_and_missing_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "antigravity"
            self._write(
                root,
                timestamp=self.START,
                calls=[{"input": 1, "output": 2, "cache_read": 0,
                        "model": "gemini-4-hydrogen", "step_index": 0,
                        "request_id": None}],
            )
            with mock.patch.dict(os.environ, {"ATB_ANTIGRAVITY_DIR": str(root)}):
                adapter = AntigravityAdapter()
                self.assertEqual(root, adapter.store())
                self.assertEqual(1, len(list(adapter.sessions(SINCE))))
            missing = AntigravityAdapter(root=Path(tmp) / "nope")
            self.assertFalse(missing.available())
            self.assertEqual([], list(missing.sessions(SINCE)))


class LoaderTests(unittest.TestCase):
    def test_builtins_present(self):
        state = adapters.load_adapters()
        names = [adapter.name for adapter in state.adapters]
        self.assertIn("antigravity", names)
        self.assertIn("claude-code", names)
        self.assertIn("codex", names)
        self.assertIn("gemini-cli", names)
        self.assertIn("opencode", names)
        self.assertEqual(state.errors, [])

    def test_entry_point_registration(self):
        class DemoAdapter:
            name = "demo-tool"

            def available(self) -> bool:
                return True

            def sessions(self, since):
                return iter([])

        def broken():
            raise RuntimeError("plugin exploded")

        fake_entries = [
            SimpleNamespace(name="demo-tool", load=lambda: DemoAdapter),
            SimpleNamespace(name="broken", load=broken),
        ]
        with mock.patch.object(
            importlib.metadata,
            "entry_points",
            return_value=fake_entries,
        ):
            state = adapters.load_adapters()
        names = [adapter.name for adapter in state.adapters]
        self.assertIn("demo-tool", names)
        self.assertEqual(len(state.errors), 1)
        self.assertEqual(state.errors[0]["adapter"], "broken")
        self.assertIn("plugin exploded", state.errors[0]["error"])


if __name__ == "__main__":
    unittest.main()
