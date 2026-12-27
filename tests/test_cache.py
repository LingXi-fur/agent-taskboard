"""Tests for the parse cache, single-pass zstd decompression, and _worktree_hit."""

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from unittest import mock

from agent_taskboard import cache as cache_mod
from agent_taskboard import sessions as sessions_mod
from agent_taskboard import sheet as sheet_mod
from agent_taskboard.adapters import base as base_mod
from agent_taskboard.adapters.claude_code import ClaudeCodeAdapter
from agent_taskboard.adapters.codex import CodexAdapter
from agent_taskboard.adapters.gemini_cli import GeminiCliAdapter

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FIXTURES = ROOT / "tests" / "fixtures" / "adapters"
SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _write_claude_file(path: Path, *, text: str = "hello", input_tokens: int = 100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "type": "user",
            "timestamp": "2026-11-19T09:00:00Z",
            "cwd": "/elsewhere",
            "sessionId": path.stem,
            "message": {"role": "user", "content": text},
        },
        {
            "type": "assistant",
            "timestamp": "2026-11-19T09:05:00Z",
            "cwd": "/elsewhere",
            "sessionId": path.stem,
            "requestId": "req-1",
            "message": {
                "role": "assistant",
                "id": "msg-1",
                "model": "claude-opus-5-5",
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "/wts/T001/a.py"}},
                    {"type": "text", "text": "done"},
                ],
                "usage": {"input_tokens": input_tokens, "output_tokens": 20},
            },
        },
    ]
    path.write_text(
        "\n".join(json.dumps(obj) for obj in lines) + "\n", encoding="utf-8"
    )


def _write_codex_file(path: Path, *, sid: str = "codex-1", input_tokens: int = 500) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "type": "session_meta",
            "timestamp": "2026-11-19T09:00:00Z",
            "payload": {
                "session_id": sid,
                "timestamp": "2026-11-19T09:00:00Z",
                "cwd": "/elsewhere",
                "originator": "codex-cli",
                "model": "gpt-5.2-codex",
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-11-19T09:01:00Z",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "atb check T001"}),
            },
        },
        {
            "type": "token_usage_record",
            "timestamp": "2026-11-19T09:02:00Z",
            "payload": {
                "response_id": "r1",
                "usage": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": 100,
                    "output_tokens": 50,
                    "total_tokens": input_tokens + 50,
                },
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-11-19T09:03:00Z",
            "payload": {"role": "assistant", "content": [{"text": "finished"}]},
        },
    ]
    path.write_text(
        "\n".join(json.dumps(obj) for obj in lines) + "\n", encoding="utf-8"
    )


def _write_gemini_file(path: Path, *, sid: str = "gem-1", input_tokens: int = 300) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent.parent / ".project_root").write_text("/elsewhere\n", encoding="utf-8")
    payload = {
        "sessionId": sid,
        "startTime": "2026-11-19T09:00:00Z",
        "lastUpdated": "2026-11-19T09:05:00Z",
        "messages": [
            {"type": "user", "timestamp": "2026-11-19T09:00:00Z", "content": "hi"},
            {
                "type": "gemini",
                "timestamp": "2026-11-19T09:05:00Z",
                "model": "gemini-2.5-pro",
                "content": "checked",
                "toolCalls": [{"name": "read_file", "args": {"path": "/wts/T001/x.py"}}],
                "tokens": {"input": input_tokens, "output": 40, "cached": 10, "total": input_tokens + 50},
            },
        ],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


class CacheDirAndDisableTests(unittest.TestCase):
    def test_cache_dir_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with mock.patch.dict(
                os.environ,
                {
                    "ATB_CACHE_DIR": str(base / "explicit"),
                    "XDG_CACHE_HOME": str(base / "xdg"),
                    "HOME": str(base / "home"),
                },
                clear=False,
            ):
                self.assertEqual(cache_mod.cache_dir(), base / "explicit")

            env_no_atb = {
                "XDG_CACHE_HOME": str(base / "xdg"),
                "HOME": str(base / "home"),
            }
            with mock.patch.dict(os.environ, env_no_atb, clear=False):
                os.environ.pop("ATB_CACHE_DIR", None)
                self.assertEqual(
                    cache_mod.cache_dir(), base / "xdg" / "agent-taskboard"
                )

            with mock.patch.dict(os.environ, {"HOME": str(base / "home")}, clear=False):
                os.environ.pop("ATB_CACHE_DIR", None)
                os.environ.pop("XDG_CACHE_HOME", None)
                self.assertEqual(
                    cache_mod.cache_dir(),
                    base / "home" / ".cache" / "agent-taskboard",
                )

    def test_open_cache_respects_disable_flag_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "cache"
            self.assertIsNone(cache_mod.open_cache(enabled=False, directory=target))
            self.assertFalse(target.exists())

            with mock.patch.dict(os.environ, {"ATB_NO_CACHE": "1"}):
                self.assertIsNone(cache_mod.open_cache(enabled=True, directory=target))
                self.assertFalse(target.exists())


class ParseCacheBehaviorTests(unittest.TestCase):
    def test_cache_hit_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache_root = base / "cache"
            claude_root = base / "claude"
            codex_root = base / "codex"
            gemini_root = base / "gemini"

            _write_claude_file(claude_root / "projects" / "demo" / "s1.jsonl")
            _write_codex_file(codex_root / "sessions" / "2026" / "rollout-1.jsonl")
            _write_gemini_file(gemini_root / "tmp" / "h" / "chats" / "session-1.json")

            # Cold run populates cache for all three file-based adapters
            c1 = cache_mod.ParseCache(cache_root)
            s_claude_1 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c1))
            s_codex_1 = list(CodexAdapter(root=codex_root).sessions(SINCE, cache=c1))
            s_gemini_1 = list(GeminiCliAdapter(root=gemini_root).sessions(SINCE, cache=c1))
            for sess in s_claude_1 + s_codex_1 + s_gemini_1:
                sess.resolved_usage()
                sess.resolved_events()
            c1.finish()

            cache_files = sorted(cache_root.glob("*.json"))
            self.assertEqual(len(cache_files), 3)
            if os.name == "posix":
                for cf in cache_files:
                    self.assertEqual(stat.S_IMODE(cf.stat().st_mode), 0o600)

            # Warm run must hit cache without re-reading source files
            c2 = cache_mod.ParseCache(cache_root)
            with (
                mock.patch("agent_taskboard.adapters.claude_code.read_head", side_effect=AssertionError("should hit cache")),
                mock.patch("agent_taskboard.adapters.claude_code.read_tail", side_effect=AssertionError("should hit cache")),
                mock.patch.object(ClaudeCodeAdapter, "_usage_from_file", side_effect=AssertionError("should hit cache")),
                mock.patch.object(ClaudeCodeAdapter, "_events_for_file", side_effect=AssertionError("should hit cache")),
                mock.patch("agent_taskboard.adapters.codex.read_head", side_effect=AssertionError("should hit cache")),
                mock.patch("agent_taskboard.adapters.codex.read_tail", side_effect=AssertionError("should hit cache")),
                mock.patch.object(CodexAdapter, "_events_for_file", side_effect=AssertionError("should hit cache")),
                mock.patch.object(GeminiCliAdapter, "_events_from_messages", side_effect=AssertionError("should hit cache")),
            ):
                s_claude_2 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c2))
                s_codex_2 = list(CodexAdapter(root=codex_root).sessions(SINCE, cache=c2))
                s_gemini_2 = list(GeminiCliAdapter(root=gemini_root).sessions(SINCE, cache=c2))
                for sess in s_claude_2 + s_codex_2 + s_gemini_2:
                    sess.resolved_usage()
                    sess.resolved_events()
            c2.finish()

            for a, b in zip(
                s_claude_1 + s_codex_1 + s_gemini_1,
                s_claude_2 + s_codex_2 + s_gemini_2,
            ):
                self.assertEqual(a.id, b.id)
                self.assertEqual(a.cwd, b.cwd)
                self.assertEqual(a.started_at, b.started_at)
                self.assertEqual(a.last_active_at, b.last_active_at)
                self.assertEqual(a.model, b.model)
                self.assertEqual(a.last_message, b.last_message)
                self.assertEqual(a.usage, b.usage)
                self.assertEqual(a.events, b.events)
                self.assertEqual(a.extra, b.extra)

    def test_invalidation_on_size_and_mtime_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache_root = base / "cache"
            claude_root = base / "claude"
            path = claude_root / "projects" / "demo" / "s1.jsonl"
            _write_claude_file(path, text="aaaa", input_tokens=100)

            c1 = cache_mod.ParseCache(cache_root)
            s1 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c1))[0]
            self.assertEqual(s1.resolved_usage()["input"], 100)
            c1.finish()

            # 1. Change file size (keep mtime if possible, size alone invalidates)
            old_stat = path.stat()
            _write_claude_file(path, text="a much longer message", input_tokens=250)
            os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            self.assertNotEqual(path.stat().st_size, old_stat.st_size)

            c2 = cache_mod.ParseCache(cache_root)
            s2 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c2))[0]
            self.assertEqual(s2.resolved_usage()["input"], 250)
            c2.finish()

            # 2. Keep exact same size, change only st_mtime_ns
            mid_stat = path.stat()
            _write_claude_file(path, text="a much longer message", input_tokens=350)
            self.assertEqual(path.stat().st_size, mid_stat.st_size)
            os.utime(path, ns=(mid_stat.st_atime_ns, mid_stat.st_mtime_ns + 5_000_000))

            c3 = cache_mod.ParseCache(cache_root)
            s3 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c3))[0]
            self.assertEqual(s3.resolved_usage()["input"], 350)
            c3.finish()

    def test_opencode_v2_summary_cannot_be_reused(self):
        # Version 2 could contain non-text parts in the last-message summary.
        self.assertGreaterEqual(cache_mod.CACHE_VERSION, 3)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "opencode.db"
            with mock.patch.object(cache_mod, "CACHE_VERSION", 2):
                old = cache_mod.ParseCache(root)
                meta = cache_mod.encode_meta(session_id="a", last_message="internal")
                old.put("opencode", db, None, meta, member="a", stamp=[1])
                old.flush()
            current = cache_mod.ParseCache(root)
            self.assertIsNone(current.get("opencode", db, None, member="a", stamp=[1]))

    def test_invalidation_on_cache_version_bump(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache_root = base / "cache"
            codex_root = base / "codex"
            _write_codex_file(codex_root / "sessions" / "2026" / "rollout-1.jsonl")

            c1 = cache_mod.ParseCache(cache_root)
            list(CodexAdapter(root=codex_root).sessions(SINCE, cache=c1))
            c1.finish()

            # Bump CACHE_VERSION -> must miss cache and re-read source file
            with mock.patch.object(
                cache_mod, "CACHE_VERSION", cache_mod.CACHE_VERSION + 1
            ):
                c2 = cache_mod.ParseCache(cache_root)
                with mock.patch(
                    "agent_taskboard.adapters.codex.read_head",
                    wraps=base_mod.read_head,
                ) as spy_head:
                    sessions = list(CodexAdapter(root=codex_root).sessions(SINCE, cache=c2))
                    self.assertEqual(len(sessions), 1)
                    self.assertEqual(spy_head.call_count, 1)
                c2.finish()

                # New version was persisted
                cf = next(cache_root.glob("*.json"))
                self.assertEqual(
                    json.loads(cf.read_text(encoding="utf-8"))["version"],
                    cache_mod.CACHE_VERSION,
                )

    def test_corrupt_cache_files_recover_silently(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache_root = base / "cache"
            claude_root = base / "claude"
            path = claude_root / "projects" / "demo" / "s1.jsonl"
            _write_claude_file(path, input_tokens=123)

            c1 = cache_mod.ParseCache(cache_root)
            s1 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c1))[0]
            s1.resolved_events()
            c1.finish()

            cf = next(cache_root.glob("*.json"))

            # Case 1: invalid JSON garbage
            cf.write_text("{corrupt json!!!", encoding="utf-8")
            c2 = cache_mod.ParseCache(cache_root)
            s2 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c2))[0]
            self.assertEqual(s2.resolved_usage()["input"], 123)
            self.assertTrue(len(s2.resolved_events()) > 0)
            c2.finish()

            # Cache file was repaired
            repaired = json.loads(cf.read_text(encoding="utf-8"))
            self.assertEqual(repaired["version"], cache_mod.CACHE_VERSION)

            # Case 2: valid top-level JSON, corrupted events list
            repaired["has_events"] = True
            repaired["events"] = [["not-a-timestamp", 999, "bad"]]
            cf.write_text(json.dumps(repaired), encoding="utf-8")

            c3 = cache_mod.ParseCache(cache_root)
            s3 = list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c3))[0]
            events = s3.resolved_events()
            self.assertTrue(len(events) > 0)
            self.assertEqual(events[0].usage["input"], 123)
            c3.finish()

    def test_prunes_deleted_files_and_keeps_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache_root = base / "cache"
            claude_root = base / "claude"
            p1 = claude_root / "projects" / "demo" / "keep.jsonl"
            p2 = claude_root / "projects" / "demo" / "delete-me.jsonl"
            _write_claude_file(p1)
            _write_claude_file(p2)

            c1 = cache_mod.ParseCache(cache_root)
            list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c1))
            c1.mark_adapter_complete("claude-code")
            c1.finish()
            self.assertEqual(len(list(cache_root.glob("*.json"))), 2)

            # Delete p2 from disk and run again -> its cache entry is pruned
            p2.unlink()
            c2 = cache_mod.ParseCache(cache_root)
            list(ClaudeCodeAdapter(root=claude_root).sessions(SINCE, cache=c2))
            c2.mark_adapter_complete("claude-code")
            c2.finish()

            remaining = list(cache_root.glob("*.json"))
            self.assertEqual(len(remaining), 1)
            data = json.loads(remaining[0].read_text(encoding="utf-8"))
            self.assertEqual(data["path"], os.path.realpath(p1))

    def test_disabled_cache_neither_reads_nor_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            repo.mkdir()
            env = os.environ.copy()
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            env["GIT_CONFIG_SYSTEM"] = os.devnull
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            env["HOME"] = str(base)
            env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")

            def git(*args):
                subprocess.run(
                    ["git", *args], cwd=str(repo), env=env,
                    capture_output=True, text=True, check=True,
                )

            git("init", "-q", "-b", "main")
            git("config", "user.name", "t")
            git("config", "user.email", "t@t")
            (repo / "a.txt").write_text("hi\n", encoding="utf-8")
            git("add", "-A")
            git("commit", "-qm", "init")
            (repo / ".taskboard" / "tasks").mkdir(parents=True)
            (repo / ".taskboard" / "config.toml").write_text(
                'worktree_root = "../wts"\n', encoding="utf-8"
            )
            sheet = sheet_mod.Sheet(
                id="T001", title="Demo", agent="claude", status="todo",
                allow=["**"], body="\n## 验收\n\n- [ ] ok\n",
            )
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(sheet), encoding="utf-8"
            )
            git("add", "-A")
            git("commit", "-qm", "add T001")

            claude_root = base / "claude-home"
            _write_claude_file(claude_root / "projects" / "demo" / "s1.jsonl")
            cache_dir = base / "never-created-cache"

            base_env = dict(env)
            base_env.update({
                "ATB_CLAUDE_HOME": str(claude_root),
                "ATB_CODEX_HOME": str(base / "empty-codex"),
                "ATB_GEMINI_HOME": str(base / "empty-gemini"),
                "ATB_OPENCODE_HOME": str(base / "empty-oc"),
                "ATB_CACHE_DIR": str(cache_dir),
            })

            # 1. --no-cache must not create or write cache_dir
            r1 = subprocess.run(
                [sys.executable, "-m", "agent_taskboard", "export", "--json", "--no-cache"],
                cwd=str(repo), env=base_env, capture_output=True, text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertFalse(cache_dir.exists())

            # 2. ATB_NO_CACHE=1 must not create or write cache_dir
            env_no_cache = dict(base_env, ATB_NO_CACHE="1")
            r2 = subprocess.run(
                [sys.executable, "-m", "agent_taskboard", "export", "--json"],
                cwd=str(repo), env=env_no_cache, capture_output=True, text=True,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertFalse(cache_dir.exists())

            # 3. Even if a stale/poisoned cache entry exists on disk, --no-cache ignores it
            r3 = subprocess.run(
                [sys.executable, "-m", "agent_taskboard", "export", "--json"],
                cwd=str(repo), env=base_env, capture_output=True, text=True,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertTrue(cache_dir.is_dir())
            cache_file = next(cache_dir.glob("*.json"))
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            raw["meta"]["id"] = "POISONED_ID"
            cache_file.write_text(json.dumps(raw), encoding="utf-8")
            before_bytes = cache_file.read_bytes()

            r4 = subprocess.run(
                [sys.executable, "-m", "agent_taskboard", "export", "--json", "--no-cache"],
                cwd=str(repo), env=base_env, capture_output=True, text=True,
            )
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertNotIn("POISONED_ID", r4.stdout)
            self.assertEqual(cache_file.read_bytes(), before_bytes)


class ZstdSinglePassTests(unittest.TestCase):
    def test_zst_file_spawns_single_popen_mocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            codex_root = base / "codex"
            plain = base / "plain.jsonl"
            _write_codex_file(plain, sid="codex-zst-1", input_tokens=777)
            decompressed_bytes = plain.read_bytes()

            zst_path = codex_root / "sessions" / "2026" / "rollout-2026-11-19.jsonl.zst"
            zst_path.parent.mkdir(parents=True)
            zst_path.write_bytes(b"fake-zst-bytes")

            class FakeProc:
                def __init__(self, data: bytes):
                    self.stdout = io.BytesIO(data)
                    self.killed = False
                    self.waited = False

                def kill(self):
                    self.killed = True

                def wait(self):
                    self.waited = True
                    return 0

            calls: list[list[str]] = []

            def fake_popen(argv, **_kwargs):
                calls.append(list(argv))
                return FakeProc(decompressed_bytes)

            with (
                mock.patch("agent_taskboard.adapters.base.shutil.which", return_value="/usr/bin/zstd"),
                mock.patch("agent_taskboard.adapters.base.subprocess.Popen", side_effect=fake_popen),
            ):
                adapter = CodexAdapter(root=codex_root)
                sessions = list(adapter.sessions(SINCE))
                self.assertEqual(len(sessions), 1)
                session = sessions[0]
                self.assertEqual(session.id, "codex-zst-1")
                self.assertEqual(session.usage["input"], 777)
                events = session.resolved_events()
                self.assertEqual(len(events), 2)
                self.assertIn("atb check T001", events[0].evidence)
                self.assertEqual(events[1].usage["input"], 777)
                # Calling resolved_events() again still spawns nothing
                self.assertEqual(len(session.resolved_events()), 2)

            # Exactly ONE zstd -dc subprocess for head + tail + events
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][:2], ["zstd", "-dc"])

    @unittest.skipUnless(
        shutil.which("zstd") is not None,
        "zstd CLI not installed",
    )
    def test_zst_real_binary_single_popen_and_warm_cache_zero_popen(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            codex_root = base / "codex"
            cache_root = base / "cache"
            plain = codex_root / "sessions" / "2026" / "rollout-real.jsonl"
            _write_codex_file(plain, sid="codex-real-zst", input_tokens=900)
            subprocess.run(["zstd", "-qf", str(plain)], check=True, capture_output=True)
            plain.unlink()

            # Cold cache: exactly 1 zstd subprocess for head + tail + events
            c1 = cache_mod.ParseCache(cache_root)
            with mock.patch(
                "agent_taskboard.adapters.base.subprocess.Popen",
                wraps=subprocess.Popen,
            ) as spy_popen:
                sessions1 = list(CodexAdapter(root=codex_root).sessions(SINCE, cache=c1))
                self.assertEqual(len(sessions1), 1)
                events1 = sessions1[0].resolved_events()
                self.assertEqual(len(events1), 2)
                self.assertEqual(spy_popen.call_count, 1)
            c1.finish()

            # Warm cache: 0 zstd subprocesses
            c2 = cache_mod.ParseCache(cache_root)
            with mock.patch(
                "agent_taskboard.adapters.base.subprocess.Popen",
                side_effect=AssertionError("warm cache should not spawn zstd"),
            ):
                sessions2 = list(CodexAdapter(root=codex_root).sessions(SINCE, cache=c2))
                self.assertEqual(len(sessions2), 1)
                self.assertEqual(sessions2[0].id, sessions1[0].id)
                self.assertEqual(sessions2[0].usage, sessions1[0].usage)
                self.assertEqual(sessions2[0].resolved_events(), events1)
            c2.finish()

    def test_scan_zstd_respects_line_limit(self):
        # Emit > line_limit bytes and verify on_raw_line stops at line_limit
        # while head and tail still capture the true beginning and end.
        line = b'{"n":1,"pad":"' + (b"x" * 100) + b'"}\n'
        data = b"HEAD_LINE\n" + (line * 2000) + b"TAIL_LINE\n"

        class FakeProc:
            def __init__(self, blob: bytes):
                self.stdout = io.BytesIO(blob)

            def kill(self):
                pass

            def wait(self):
                return 0

        seen_bytes = 0

        def on_line(raw: bytes) -> None:
            nonlocal seen_bytes
            seen_bytes += len(raw) + 1

        with (
            mock.patch("agent_taskboard.adapters.base.shutil.which", return_value="/usr/bin/zstd"),
            mock.patch("agent_taskboard.adapters.base.subprocess.Popen", return_value=FakeProc(data)),
        ):
            head, tail = base_mod.scan_zstd(
                Path("dummy.jsonl.zst"),
                head_limit=32,
                tail_limit=32,
                line_limit=65536,
                on_raw_line=on_line,
            )

        self.assertTrue(head.startswith("HEAD_LINE\n"))
        self.assertTrue(tail.endswith("TAIL_LINE\n"))
        self.assertLessEqual(seen_bytes, 65536 + 256)
        self.assertLess(seen_bytes, len(data))

    def test_zstd_nonzero_exit_discards_partial_output_and_skips_cache(self):
        from agent_taskboard.adapters.codex import CodexAdapter

        payload = (
            json.dumps({
                "type": "session_meta",
                "timestamp": "2026-11-19T09:00:00Z",
                "payload": {
                    "session_id": "corrupt-1",
                    "timestamp": "2026-11-19T09:00:00Z",
                    "cwd": "/repo/corrupt",
                },
            })
            + "\n"
            + json.dumps({
                "type": "turn_context",
                "timestamp": "2026-11-19T09:05:00Z",
                "payload": {"cwd": "/repo/corrupt", "model": "gpt-5.4"},
            })
            + "\n"
        ).encode("utf-8")

        class FailingZstdProc:
            def __init__(self, blob: bytes):
                self.stdout = io.BytesIO(blob)

            def kill(self):
                pass

            def wait(self):
                return 1

        with (
            mock.patch("agent_taskboard.adapters.base.shutil.which", return_value="/usr/bin/zstd"),
            mock.patch(
                "agent_taskboard.adapters.base.subprocess.Popen",
                side_effect=lambda *a, **kw: FailingZstdProc(payload),
            ),
        ):
            self.assertEqual(base_mod._tail_zstd(Path("bad.jsonl.zst"), 1024), "")
            self.assertEqual(base_mod.scan_zstd(Path("bad.jsonl.zst")), ("", ""))

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                day_dir = root / "sessions" / "2026" / "11" / "19"
                day_dir.mkdir(parents=True)
                zst_file = day_dir / "rollout-2026-11-19-bad.jsonl.zst"
                zst_file.write_bytes(b"corrupt")
                fake_cache = mock.MagicMock()
                fake_cache.get.return_value = None
                sessions = list(
                    CodexAdapter(root=root).sessions(
                        datetime(2026, 1, 1, tzinfo=timezone.utc),
                        cache=fake_cache,
                    )
                )
            self.assertEqual(sessions, [])
            fake_cache.put.assert_not_called()


class WorktreeHitTests(unittest.TestCase):
    def test_longest_match_wins(self):
        worktrees = [
            (Path("/repo-tasks/T001"), "T001"),
            (Path("/repo-tasks/T0010"), "T0010"),
            (Path("/repo-tasks/T001/nested"), "T001_NESTED"),
        ]
        matchers = sessions_mod._prepare_worktrees(worktrees)
        for target in (worktrees, matchers):
            self.assertEqual(
                sessions_mod._worktree_hit("Read /repo-tasks/T0010/src/a.py", target),
                "T0010",
            )
            self.assertEqual(
                sessions_mod._worktree_hit("Read /repo-tasks/T001/nested/a.py", target),
                "T001_NESTED",
            )
            self.assertEqual(
                sessions_mod._worktree_hit("Read /repo-tasks/T001/src/a.py", target),
                "T001",
            )
            self.assertIsNone(
                sessions_mod._worktree_hit("Read /other/place/a.py", target)
            )

    def test_equal_length_keeps_first_entry(self):
        worktrees = [
            (Path("/repo-tasks/T002"), "T002"),
            (Path("/repo-tasks/T001"), "T001"),
            (Path("/repo-tasks/T003"), "T003"),
        ]
        matchers = sessions_mod._prepare_worktrees(worktrees)
        # Text mentions T003, T001, and T002; all have length 16 -> T002 comes first in worktrees
        text = "diff /repo-tasks/T003/a /repo-tasks/T001/b /repo-tasks/T002/c"
        self.assertEqual(sessions_mod._worktree_hit(text, worktrees), "T002")
        self.assertEqual(sessions_mod._worktree_hit(text, matchers), "T002")

        # When only T001 and T003 appear -> T001 comes before T003
        text2 = "diff /repo-tasks/T003/a /repo-tasks/T001/b"
        self.assertEqual(sessions_mod._worktree_hit(text2, worktrees), "T001")
        self.assertEqual(sessions_mod._worktree_hit(text2, matchers), "T001")

    def test_windows_style_paths_match_both_separators(self):
        worktrees = [
            (PureWindowsPath(r"C:\work\wts\T001"), "T001"),
            (PureWindowsPath(r"C:\work\wts\T0010"), "T0010"),
        ]
        matchers = sessions_mod._prepare_worktrees(worktrees)
        self.assertEqual(
            sessions_mod._worktree_hit(r"Read C:\work\wts\T0010\a.py", matchers),
            "T0010",
        )
        self.assertEqual(
            sessions_mod._worktree_hit("Read C:/work/wts/T001/a.py", matchers),
            "T001",
        )


if __name__ == "__main__":
    unittest.main()
