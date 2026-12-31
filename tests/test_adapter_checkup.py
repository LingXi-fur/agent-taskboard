"""Regression tests for T061 adapter checkup fixes and scripts/adapter_checkup.py.

All tests use synthetic fixtures only — no real local logs are ever read.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from agent_taskboard import cache as cache_mod
from agent_taskboard import sessions as sessions_mod
from agent_taskboard.adapters import base
from agent_taskboard.adapters.claude_code import ClaudeCodeAdapter
from agent_taskboard.adapters.codex import CodexAdapter
from agent_taskboard.adapters.gemini_cli import GeminiCliAdapter
from agent_taskboard.adapters.opencode import OpenCodeAdapter
from tests.fixtures import antigravity as antigravity_fixture

ROOT = Path(__file__).resolve().parents[1]
SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)
FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _fixed_datetime(moment: datetime):
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return moment.replace(tzinfo=None)
            return moment.astimezone(tz)

    return _FixedDatetime


def _now_iso(offset_seconds: int = 0) -> str:
    return (
        FIXED_NOW - timedelta(seconds=offset_seconds)
    ).isoformat().replace("+00:00", "Z")


def _load_checkup_module():
    path = ROOT / "scripts" / "adapter_checkup.py"
    spec = importlib.util.spec_from_file_location("adapter_checkup", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OpenCodeModernFormatTests(unittest.TestCase):
    """Covers tokens_reasoning, nested cache tokens, session_part, data.text."""

    def _build_modern_db(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        now_ms = int(FIXED_NOW.timestamp() * 1000)
        con = sqlite3.connect(db_path)
        try:
            con.executescript(
                f"""
                CREATE TABLE session_v2 (
                    id TEXT, directory TEXT, title TEXT, model TEXT,
                    time_created INTEGER, time_updated INTEGER,
                    time_busy INTEGER, time_idle INTEGER, time_archived INTEGER,
                    tokens_input INTEGER, tokens_output INTEGER,
                    tokens_reasoning INTEGER,
                    tokens_cache_read INTEGER, tokens_cache_write INTEGER
                );
                CREATE TABLE session_message (
                    id TEXT, session_id TEXT, type TEXT, seq INTEGER,
                    time_created INTEGER, time_updated INTEGER, data TEXT
                );
                CREATE TABLE session_part (
                    message_id TEXT, session_id TEXT, ordinal INTEGER,
                    type TEXT, call_id TEXT,
                    time_created INTEGER, time_updated INTEGER, data TEXT
                );
                INSERT INTO session_v2 VALUES (
                    'ses_mod1', '/repo', 'modern task',
                    '{{"id":"glm-5.3","providerID":"opencode-go"}}',
                    {now_ms - 60000}, {now_ms},
                    {now_ms - 10000}, {now_ms - 5000}, NULL,
                    1000, 200, 350, 9000, 400
                );
                INSERT INTO session_message VALUES (
                    'm_user', 'ses_mod1', 'user', 1,
                    {now_ms - 50000}, {now_ms - 50000},
                    '{{"text":"Please run atb check T061","time":{{"created":{now_ms - 50000}}}}}'
                );
                INSERT INTO session_message VALUES (
                    'm_asst', 'ses_mod1', 'assistant', 2,
                    {now_ms - 30000}, {now_ms - 30000},
                    '{{"content":[],"time":{{"created":{now_ms - 30000}}},"tokens":{{"input":800,"output":150,"reasoning":300,"cache":{{"read":8000,"write":300}}}}}}'
                );
                INSERT INTO session_message VALUES (
                    'm_comp', 'ses_mod1', 'compaction', 3,
                    {now_ms - 20000}, {now_ms - 20000},
                    '{{"time":{{"created":{now_ms - 20000}}},"tokens":{{"input":200,"output":50,"reasoning":50,"cache":{{"read":1000,"write":100}}}}}}'
                );
                INSERT INTO session_message VALUES (
                    'm_idle', 'ses_mod1', 'idle', 4,
                    {now_ms - 5000}, {now_ms - 5000},
                    '{{"outcome":"completed","time":{{"created":{now_ms - 5000}}}}}'
                );
                INSERT INTO session_part VALUES (
                    'm_asst', 'ses_mod1', 0, 'reasoning', NULL,
                    {now_ms - 29000}, {now_ms - 29000},
                    '{{"type":"reasoning","text":"SECRET_REASONING_TEXT"}}'
                );
                INSERT INTO session_part VALUES (
                    'm_asst', 'ses_mod1', 1, 'tool', 'call_1',
                    {now_ms - 28000}, {now_ms - 28000},
                    '{{"type":"tool","name":"edit_file","state":{{"input":{{"file_path":"/wts/T061/src/a.py"}}}}}}'
                );
                INSERT INTO session_part VALUES (
                    'm_asst', 'ses_mod1', 2, 'text', NULL,
                    {now_ms - 27000}, {now_ms - 27000},
                    '{{"type":"text","text":"All fixes applied."}}'
                );
                """
            )
            con.commit()
        finally:
            con.close()

    def test_session_includes_tokens_reasoning_and_session_part_last_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            self._build_modern_db(root / "opencode.db")
            sessions = list(OpenCodeAdapter(root=root).sessions(SINCE))
            self.assertEqual(len(sessions), 1)
            session = sessions[0]
            self.assertEqual(
                session.usage,
                {
                    "input": 1000,
                    "output": 550,  # 200 output + 350 reasoning
                    "cache_read": 9000,
                    "cache_write": 400,
                    "total": 10950,
                },
            )
            # Latest idle row must not hide the assistant's session_part text.
            self.assertEqual(session.last_message, "All fixes applied.")

    def test_events_extract_nested_tokens_compaction_session_parts_and_user_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            self._build_modern_db(root / "opencode.db")
            session = next(OpenCodeAdapter(root=root).sessions(SINCE))
            events = session.resolved_events()
            self.assertEqual(len(events), 3)
            # 1. user message via data.text
            self.assertIn("atb check T061", events[0].evidence)
            self.assertIsNone(events[0].usage)
            # 2. assistant message: tool evidence from session_part + nested tokens
            self.assertIn("/wts/T061/src/a.py", events[1].evidence)
            self.assertNotIn("SECRET_REASONING_TEXT", events[1].evidence)
            self.assertEqual(
                events[1].usage,
                {
                    "input": 800,
                    "output": 450,  # 150 + 300 reasoning
                    "cache_read": 8000,
                    "cache_write": 300,
                    "total": 9550,
                },
            )
            # 3. compaction message contributes full token usage
            self.assertEqual(
                events[2].usage,
                {
                    "input": 200,
                    "output": 100,  # 50 + 50 reasoning
                    "cache_read": 1000,
                    "cache_write": 100,
                    "total": 1400,
                },
            )
            # Segmentation attributes both assistant and compaction tokens to T061.
            segments = sessions_mod.segment_session(
                session, [(Path("/wts/T061"), "T061")], {}, {}, {"T061"}
            )
            self.assertEqual(len(segments), 1)
            self.assertEqual(segments[0].task_id, "T061")
            self.assertEqual(segments[0].usage["total"], 10950)

    def test_user_data_text_becomes_last_message_when_newest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            db_path = root / "opencode.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            now_ms = int(FIXED_NOW.timestamp() * 1000)
            con = sqlite3.connect(db_path)
            try:
                con.executescript(
                    f"""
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
                        'ses_u1', '/repo', 'u', '{{"id":"glm-5.3"}}',
                        {now_ms - 5000}, {now_ms}, NULL, NULL, NULL,
                        10, 5, 0, 0
                    );
                    INSERT INTO session_message VALUES (
                        'm1', 'ses_u1', 'user', 1, {now_ms - 2000}, {now_ms - 2000},
                        '{{"text":"Follow-up prompt"}}'
                    );
                    INSERT INTO session_message VALUES (
                        'm2', 'ses_u1', 'system', 2, {now_ms - 1000}, {now_ms - 1000},
                        '{{"text":"Internal system notice"}}'
                    );
                    """
                )
                con.commit()
            finally:
                con.close()
            session = next(OpenCodeAdapter(root=root).sessions(SINCE))
            self.assertEqual(session.last_message, "Follow-up prompt")


class GeminiCliProjectsJsonTests(unittest.TestCase):
    """Covers ~/.gemini/projects.json cwd fallback when .project_root is absent."""

    def _write_chat(self, chats_dir: Path, session_id: str) -> None:
        chats_dir.mkdir(parents=True, exist_ok=True)
        stamp = _now_iso()
        payload = {
            "sessionId": session_id,
            "startTime": stamp,
            "lastUpdated": stamp,
            "messages": [
                {"type": "user", "timestamp": stamp, "content": "hi"},
                {
                    "type": "gemini",
                    "timestamp": stamp,
                    "model": "gemini-2.5-pro",
                    "content": "hello",
                    "tokens": {
                        "input": 100,
                        "output": 20,
                        "cached": 50,
                        "thoughts": 10,
                        "tool": 0,
                        "total": 130,
                    },
                },
            ],
        }
        (chats_dir / f"session-{session_id}.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def test_resolves_cwd_from_projects_json_by_name_and_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_a = "/workspace/alpha-repo"
            proj_b = "/workspace/beta-repo"
            sha_b = hashlib.sha256(proj_b.encode("utf-8")).hexdigest()
            (root / "projects.json").write_text(
                json.dumps({"projects": {proj_a: "alpha-slug", proj_b: "beta"}}),
                encoding="utf-8",
            )
            self._write_chat(root / "tmp" / "alpha-slug" / "chats", "g-name")
            self._write_chat(root / "tmp" / sha_b / "chats", "g-hash")

            sessions = {
                s.id: s for s in GeminiCliAdapter(root=root).sessions(SINCE)
            }
            self.assertEqual(sessions["g-name"].cwd, proj_a)
            self.assertEqual(sessions["g-hash"].cwd, proj_b)


class CodexArchivedAndTokenCountTests(unittest.TestCase):
    """Covers archived_sessions discovery and legacy token_count event fallback."""

    def _write_jsonl(self, path: Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")

    def test_discovers_archived_sessions_and_legacy_token_count_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stamp = _now_iso()
            archived = root / "archived_sessions" / "rollout-2026-11-20-arch1.jsonl"
            rows = [
                {
                    "type": "session_meta",
                    "timestamp": stamp,
                    "payload": {"session_id": "arch-1", "cwd": "/repo", "timestamp": stamp},
                },
                {
                    "type": "event_msg",
                    "timestamp": stamp,
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 500,
                                "output_tokens": 50,
                                "cached_input_tokens": 300,
                                "total_tokens": 550,
                            },
                            "total_token_usage": {
                                "input_tokens": 500,
                                "output_tokens": 50,
                                "cached_input_tokens": 300,
                                "total_tokens": 550,
                            },
                        },
                    },
                },
                # Duplicate cumulative snapshot (resume rewrite) must be deduped.
                {
                    "type": "event_msg",
                    "timestamp": stamp,
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 500,
                                "output_tokens": 50,
                                "cached_input_tokens": 300,
                                "total_tokens": 550,
                            },
                            "total_token_usage": {
                                "input_tokens": 500,
                                "output_tokens": 50,
                                "cached_input_tokens": 300,
                                "total_tokens": 550,
                            },
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "timestamp": stamp,
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 200,
                                "output_tokens": 20,
                                "cached_input_tokens": 100,
                                "total_tokens": 220,
                            },
                            "total_token_usage": {
                                "input_tokens": 700,
                                "output_tokens": 70,
                                "cached_input_tokens": 400,
                                "total_tokens": 770,
                            },
                        },
                    },
                },
            ]
            self._write_jsonl(archived, rows)

            adapter = CodexAdapter(root=root)
            self.assertTrue(adapter.available())
            sessions = list(adapter.sessions(SINCE))
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].id, "arch-1")
            events = sessions[0].resolved_events()
            self.assertEqual(len(events), 2)
            self.assertEqual(sum(e.usage["total"] for e in events), 770)

    def test_dual_format_file_does_not_double_count_token_count_and_tur(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stamp = _now_iso()
            path = root / "sessions" / "2026" / "11" / "rollout-dual.jsonl"
            rows = [
                {
                    "type": "session_meta",
                    "timestamp": stamp,
                    "payload": {"session_id": "dual-1", "cwd": "/repo", "timestamp": stamp},
                },
                {
                    "type": "event_msg",
                    "timestamp": stamp,
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 300,
                                "output_tokens": 30,
                                "total_tokens": 330,
                            },
                            "total_token_usage": {
                                "input_tokens": 300,
                                "output_tokens": 30,
                                "total_tokens": 330,
                            },
                        },
                    },
                },
                {
                    "type": "token_usage_record",
                    "timestamp": stamp,
                    "payload": {
                        "response_id": "resp-1",
                        "usage": {
                            "input_tokens": 300,
                            "output_tokens": 30,
                            "total_tokens": 330,
                        },
                        "thread_token_usage": {
                            "input_tokens": 300,
                            "output_tokens": 30,
                            "total_tokens": 330,
                        },
                    },
                },
            ]
            self._write_jsonl(path, rows)
            session = next(CodexAdapter(root=root).sessions(SINCE))
            events = session.resolved_events()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].usage["total"], 330)


class ClaudeCodeSubagentsAndLimitTests(unittest.TestCase):
    """Covers subagent usage/event aggregation, cache invalidation, and scan ceiling."""

    def _write_jsonl(self, path: Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")

    def _msg(
        self,
        stamp: str,
        msg_id: str,
        req_id: str,
        usage: dict,
        *,
        model: str = "claude-opus-5-5",
        tool_path: str | None = None,
    ) -> dict:
        content: list[dict] = [{"type": "text", "text": "done"}]
        if tool_path:
            content.append(
                {"type": "tool_use", "name": "Read", "input": {"file_path": tool_path}}
            )
        return {
            "type": "assistant",
            "timestamp": stamp,
            "cwd": "/repo",
            "sessionId": "parent-1",
            "requestId": req_id,
            "message": {
                "role": "assistant",
                "id": msg_id,
                "model": model,
                "content": content,
                "usage": usage,
            },
        }

    def test_merges_subagent_usage_and_events_into_parent_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "projects" / "demo"
            t1 = _now_iso(120)
            t2 = _now_iso(60)
            t3 = _now_iso(30)
            parent = proj / "parent-1.jsonl"
            sub = proj / "parent-1" / "subagents" / "agent-a.jsonl"

            self._write_jsonl(
                parent,
                [
                    self._msg(t1, "m1", "r1", {"input_tokens": 100, "output_tokens": 20}),
                    # Synthetic placeholder must be ignored.
                    self._msg(
                        t2, "msyn", "rsyn",
                        {"input_tokens": 999, "output_tokens": 999},
                        model="<synthetic>",
                    ),
                ],
            )
            self._write_jsonl(
                sub,
                [
                    self._msg(
                        t3, "sm1", "sr1",
                        {"input_tokens": 50, "output_tokens": 10, "cache_read_input_tokens": 400},
                        tool_path="/wts/T061/src/x.py",
                    ),
                ],
            )

            parse_cache = cache_mod.open_cache(enabled=True, directory=root / "cache")
            adapter = ClaudeCodeAdapter(root=root)
            sessions = list(adapter.sessions(SINCE, cache=parse_cache))
            # Subagent is NOT yielded as a separate user session.
            self.assertEqual(len(sessions), 1)
            session = sessions[0]
            self.assertEqual(
                session.resolved_usage(),
                {"input": 150, "output": 30, "cache_read": 400, "total": 580},
            )
            events = session.resolved_events()
            self.assertEqual(
                sum(e.usage["total"] for e in events if e.usage),
                580,
            )
            self.assertTrue(any("/wts/T061/src/x.py" in e.evidence for e in events))

            # Updating only the subagent file must invalidate the parent's parse cache.
            self._write_jsonl(
                sub,
                [
                    self._msg(
                        t3, "sm1", "sr1",
                        {"input_tokens": 50, "output_tokens": 10, "cache_read_input_tokens": 400},
                    ),
                    self._msg(
                        _now_iso(5), "sm2", "sr2",
                        {"input_tokens": 25, "output_tokens": 5},
                    ),
                ],
            )
            sessions_after = list(adapter.sessions(SINCE, cache=parse_cache))
            self.assertEqual(sessions_after[0].resolved_usage()["total"], 610)

    def test_scan_limit_exceeds_old_64_mib_ceiling(self):
        self.assertGreaterEqual(base.USAGE_SCAN_LIMIT, 1024 * 1024 * 1024)


class AdapterCheckupScriptTests(unittest.TestCase):
    """Covers scripts/adapter_checkup.py counts, field names, and privacy."""

    def test_checkup_reports_counts_and_never_leaks_conversation_text(self):
        checkup = _load_checkup_module()
        secret = "SECRET_CONVERSATION_BODY_NEVER_PRINT_98765"
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            now = FIXED_NOW
            now_iso = now.isoformat().replace("+00:00", "Z")
            now_ts = int(now.timestamp())
            now_ms = now_ts * 1000

            # 1. Antigravity (step 1 is timestamp + 60s, so start 60s before now)
            ag_dir = fake_home / ".gemini" / "antigravity" / "conversations"
            antigravity_fixture.conversation(
                ag_dir / "conv-1.db",
                timestamp=now_ts - 60,
                paths=[f"/tmp/{secret}.py"],
                calls=[{
                    "input": 100, "output": 20, "cache_read": 50,
                    "model": "gemini-4-hydrogen", "step_index": 1,
                    "request_id": "req-1",
                }],
            )

            # 2. Gemini CLI
            gc_chats = fake_home / ".gemini" / "tmp" / "demo" / "chats"
            gc_chats.mkdir(parents=True)
            (gc_chats / "session-1.json").write_text(
                json.dumps({
                    "sessionId": "gc-1",
                    "startTime": now_iso,
                    "lastUpdated": now_iso,
                    "extraRootField": secret,
                    "messages": [
                        {"type": "user", "timestamp": now_iso, "content": secret},
                        {
                            "type": "gemini",
                            "timestamp": now_iso,
                            "model": "gemini-2.5-pro",
                            "content": secret,
                            "tokens": {
                                "input": 10, "output": 5, "cached": 2,
                                "thoughts": 3, "total": 18,
                            },
                        },
                    ],
                }),
                encoding="utf-8",
            )

            # 3. OpenCode
            oc_db = fake_home / ".local" / "share" / "opencode" / "opencode.db"
            oc_db.parent.mkdir(parents=True)
            con = sqlite3.connect(oc_db)
            try:
                con.executescript(
                    f"""
                    CREATE TABLE session_v2 (
                        id TEXT, directory TEXT, title TEXT, model TEXT,
                        time_created INTEGER, time_updated INTEGER,
                        time_busy INTEGER, time_idle INTEGER, time_archived INTEGER,
                        tokens_input INTEGER, tokens_output INTEGER,
                        tokens_reasoning INTEGER,
                        tokens_cache_read INTEGER, tokens_cache_write INTEGER
                    );
                    CREATE TABLE session_message (
                        id TEXT, session_id TEXT, type TEXT, seq INTEGER,
                        time_created INTEGER, time_updated INTEGER, data TEXT
                    );
                    INSERT INTO session_v2 VALUES (
                        'oc-1', '/repo', '{secret}', '{{"id":"glm-5.3"}}',
                        {now_ms}, {now_ms}, NULL, NULL, NULL, 10, 5, 2, 3, 1
                    );
                    INSERT INTO session_message VALUES (
                        'm1', 'oc-1', 'assistant', 1, {now_ms}, {now_ms},
                        '{{"content":[{{"type":"text","text":"{secret}"}}],"customKey":1,"time":{{"created":{now_ms}}},"tokens":{{"input":10,"output":5,"reasoning":2,"cache":{{"read":3,"write":1}}}}}}'
                    );
                    """
                )
                con.commit()
            finally:
                con.close()

            # 4. Claude Code
            cc_file = fake_home / ".claude" / "projects" / "demo" / "cc-1.jsonl"
            cc_file.parent.mkdir(parents=True)
            cc_file.write_text(
                json.dumps({
                    "type": "assistant",
                    "timestamp": now_iso,
                    "cwd": "/repo",
                    "requestId": "r1",
                    "message": {
                        "id": "m1",
                        "model": "claude-opus-5-5",
                        "content": [{"type": "text", "text": secret}],
                        "usage": {
                            "input_tokens": 20, "output_tokens": 10,
                            "service_tier": "standard",
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )

            # 5. Codex
            cx_file = fake_home / ".codex" / "sessions" / "rollout-1.jsonl"
            cx_file.parent.mkdir(parents=True)
            cx_file.write_text(
                "\n".join([
                    json.dumps({
                        "type": "session_meta",
                        "timestamp": now_iso,
                        "payload": {"session_id": "cx-1", "cwd": "/repo", "timestamp": now_iso},
                    }),
                    json.dumps({
                        "type": "response_item",
                        "timestamp": now_iso,
                        "payload": {"type": "message", "role": "user", "content": secret},
                    }),
                    json.dumps({
                        "type": "token_usage_record",
                        "timestamp": now_iso,
                        "payload": {
                            "response_id": "r1",
                            "usage": {
                                "input_tokens": 40, "output_tokens": 5,
                                "reasoning_output_tokens": 2, "total_tokens": 45,
                            },
                            "thread_token_usage": {
                                "input_tokens": 40, "output_tokens": 5,
                                "reasoning_output_tokens": 2, "total_tokens": 45,
                            },
                        },
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            # Pin every fixture file's mtime to `now_ts` so adapter mtime
            # cutoffs never depend on the host wall clock.
            for fixture_file in (
                ag_dir / "conv-1.db",
                gc_chats / "session-1.json",
                oc_db,
                cc_file,
                cx_file,
            ):
                os.utime(fixture_file, (now_ts, now_ts))

            env = {
                "HOME": str(fake_home),
                "ATB_ANTIGRAVITY_DIR": "",
                "ATB_CLAUDE_HOME": "",
                "ATB_CODEX_HOME": "",
                "ATB_GEMINI_HOME": "",
                "ATB_OPENCODE_HOME": "",
                "XDG_DATA_HOME": "",
                "LOCALAPPDATA": "",
            }
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(checkup, "datetime", _fixed_datetime(now)):
                buf_json = io.StringIO()
                with redirect_stdout(buf_json):
                    rc = checkup.main(["--no-tokens", "--json"])
                self.assertEqual(rc, 0)
                raw_json = buf_json.getvalue()
                self.assertNotIn(secret, raw_json)
                report = json.loads(raw_json)

                buf_text = io.StringIO()
                with redirect_stdout(buf_text):
                    rc2 = checkup.main(["--no-tokens"])
                self.assertEqual(rc2, 0)
                self.assertNotIn(secret, buf_text.getvalue())

            adapters_out = report["adapters"]
            self.assertEqual(adapters_out["antigravity"]["events_total_long"], 170)
            self.assertEqual(adapters_out["gemini-cli"]["events_total_long"], 18)
            self.assertIn("tokens.thoughts", adapters_out["gemini-cli"]["unhandled_fields"])
            self.assertIn("root.extraRootField", adapters_out["gemini-cli"]["unhandled_fields"])
            self.assertEqual(adapters_out["opencode"]["events_total_long"], 21)
            self.assertIn("data.customKey", adapters_out["opencode"]["unhandled_fields"])
            self.assertEqual(adapters_out["claude-code"]["events_total_long"], 30)
            self.assertIn("usage.service_tier", adapters_out["claude-code"]["unhandled_fields"])
            self.assertEqual(adapters_out["codex"]["events_total_long"], 45)
            self.assertIn("usage.reasoning_output_tokens", adapters_out["codex"]["unhandled_fields"])

    def test_window_bounds_across_midnight_boundaries(self):
        checkup = _load_checkup_module()
        before = datetime(2026, 12, 15, 23, 59, 59, 900000, tzinfo=timezone.utc)
        after = datetime(2026, 12, 16, 0, 0, 0, 100000, tzinfo=timezone.utc)
        with mock.patch.object(checkup, "datetime", _fixed_datetime(before)):
            b_before = checkup._window_bounds(days=30, recent_days=7)
        with mock.patch.object(checkup, "datetime", _fixed_datetime(after)):
            b_after = checkup._window_bounds(days=30, recent_days=7)
        expected_before = before.astimezone(b_before["tz"]).date().isoformat()
        expected_after = after.astimezone(b_after["tz"]).date().isoformat()
        self.assertEqual(b_before["today"], expected_before)
        self.assertEqual(b_after["today"], expected_after)
        self.assertLessEqual(b_before["since_long_dt"], b_after["since_long_dt"])


if __name__ == "__main__":
    unittest.main()
