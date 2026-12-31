"""Tests for the read-only Windsurf and Cline/Roo Code session adapters."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_taskboard import adapters
from agent_taskboard.adapters.cline import ClineAdapter
from agent_taskboard.adapters.windsurf import WindsurfAdapter

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


class WindsurfAdapterTests(unittest.TestCase):
    def test_reads_cascade_json_pb_and_workspace_sqlite_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cascade_dir = root / "cascade"
            cascade_dir.mkdir(parents=True)
            ts_start = int(datetime(2026, 11, 19, 9, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ts_end = int(datetime(2026, 11, 19, 9, 20, tzinfo=timezone.utc).timestamp() * 1000)

            (cascade_dir / "traj-1.json").write_text(
                json.dumps(
                    {
                        "cascadeId": "traj-1",
                        "title": "Implement rate limiter",
                        "workspaceUri": "file:///Users/dev/demo-repo",
                        "createdAt": ts_start,
                        "lastUpdatedAt": ts_end,
                        "status": "running",
                        "model": "claude-sonnet-4",
                        "usage": {
                            "inputTokens": 2000,
                            "outputTokens": 500,
                            "cacheReadTokens": 1000,
                            "totalTokens": 3500,
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Binary protobuf snapshot with embedded file:// URI
            (cascade_dir / "traj-pb-2.pb").write_bytes(
                b"\x0a\x18file:///Users/dev/pb-repo\x12\x04test"
            )
            # Corrupt JSON must be skipped softly
            (cascade_dir / "broken.json").write_text("{not json", encoding="utf-8")

            # Also create workspaceStorage SQLite DB
            ws_dir = root / "User" / "workspaceStorage" / "ws1"
            ws_dir.mkdir(parents=True)
            (ws_dir / "workspace.json").write_text(
                json.dumps({"folder": "file:///c%3A/Users/dev/win%20repo"}),
                encoding="utf-8",
            )
            conn = sqlite3.connect(ws_dir / "state.vscdb")
            try:
                conn.execute(
                    "CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)"
                )
                conn.execute(
                    "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                    (
                        "windsurf.cascadeData",
                        json.dumps(
                            {
                                "cascades": [
                                    {
                                        "cascadeId": "ws-traj-3",
                                        "name": "Fix Windows path handling",
                                        "lastUpdatedAt": ts_end,
                                        "modelName": "gpt-5",
                                    }
                                ]
                            }
                        ),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            with mock.patch.dict(os.environ, {"ATB_WINDSURF_HOME": str(root)}):
                adapter = WindsurfAdapter()
                self.assertTrue(adapter.available())
                sessions = list(adapter.sessions(SINCE))

            by_id = {s.id: s for s in sessions}
            self.assertEqual(set(by_id), {"traj-1", "traj-pb-2", "ws-traj-3"})
            self.assertEqual(by_id["traj-1"].adapter, "windsurf")
            self.assertEqual(by_id["traj-1"].cwd, "/Users/dev/demo-repo")
            self.assertEqual(by_id["traj-1"].state, "working")
            self.assertEqual(by_id["traj-1"].model, "claude-sonnet-4")
            self.assertEqual(
                by_id["traj-1"].usage,
                {"input": 2000, "output": 500, "cache_read": 1000, "total": 3500},
            )
            self.assertEqual(by_id["traj-pb-2"].cwd, "/Users/dev/pb-repo")
            self.assertEqual(by_id["ws-traj-3"].cwd, "c:/Users/dev/win repo")
            self.assertEqual(by_id["ws-traj-3"].model, "gpt-5")


class ClineAdapterTests(unittest.TestCase):
    def test_reads_cline_and_roo_code_tasks_and_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ts1 = int(datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ts2 = int(datetime(2026, 11, 19, 10, 5, tzinfo=timezone.utc).timestamp() * 1000)

            # Cline task
            cline_task = root / "saoudrizwan.claude-dev" / "tasks" / str(ts1)
            cline_task.mkdir(parents=True)
            (cline_task / "ui_messages.json").write_text(
                json.dumps(
                    [
                        {"ts": ts1, "type": "say", "say": "task", "text": "Add retry backoff"},
                        {
                            "ts": ts1 + 1000,
                            "type": "say",
                            "say": "api_req_started",
                            "text": json.dumps(
                                {
                                    "tokensIn": 1500,
                                    "tokensOut": 400,
                                    "cacheReads": 3000,
                                    "cacheWrites": 200,
                                    "cost": 0.012,
                                    "model": "claude-sonnet-4",
                                }
                            ),
                        },
                        {
                            "ts": ts2,
                            "type": "say",
                            "say": "completion_result",
                            "text": "Added exponential backoff with unit tests.",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            (cline_task / "api_conversation_history.json").write_text(
                json.dumps(
                    [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "<environment_details>\n# Current Working Directory (/Users/dev/api-svc)\n</environment_details>",
                                }
                            ],
                        }
                    ]
                ),
                encoding="utf-8",
            )

            # Roo Code task
            roo_task = root / "rooveterinaryinc.roo-cline" / "tasks" / "roo-task-2"
            roo_task.mkdir(parents=True)
            (roo_task / "task_metadata.json").write_text(
                json.dumps({"cwd": "/Users/dev/web-ui", "model": "gemini-2.5-pro"}),
                encoding="utf-8",
            )
            (roo_task / "ui_messages.json").write_text(
                json.dumps(
                    [
                        {"ts": ts2, "type": "say", "say": "task", "text": "Polish dark theme"},
                        {
                            "ts": ts2 + 500,
                            "type": "say",
                            "say": "api_req_started",
                            "text": json.dumps({"tokensIn": 600, "tokensOut": 120}),
                        },
                    ]
                ),
                encoding="utf-8",
            )

            # Malformed folder must be skipped softly
            bad_task = root / "saoudrizwan.claude-dev" / "tasks" / "broken"
            bad_task.mkdir(parents=True)
            (bad_task / "ui_messages.json").write_text("{corrupt", encoding="utf-8")

            with mock.patch.dict(os.environ, {"ATB_CLINE_HOME": str(root)}):
                adapter = ClineAdapter()
                self.assertTrue(adapter.available())
                sessions = list(adapter.sessions(SINCE))

            by_id = {s.id: s for s in sessions}
            self.assertIn(str(ts1), by_id)
            self.assertIn("roo-task-2", by_id)

            c_sess = by_id[str(ts1)]
            self.assertEqual(c_sess.adapter, "cline")
            self.assertEqual(c_sess.cwd, "/Users/dev/api-svc")
            self.assertEqual(c_sess.model, "claude-sonnet-4")
            self.assertEqual(c_sess.extra.get("variant"), "cline")
            self.assertIn("exponential backoff", c_sess.last_message)
            self.assertEqual(
                c_sess.usage,
                {
                    "input": 1500,
                    "output": 400,
                    "cache_read": 3000,
                    "cache_write": 200,
                    "total": 5100,
                },
            )

            r_sess = by_id["roo-task-2"]
            self.assertEqual(r_sess.cwd, "/Users/dev/web-ui")
            self.assertEqual(r_sess.model, "gemini-2.5-pro")
            self.assertEqual(r_sess.state, "working")
            self.assertEqual(r_sess.extra.get("variant"), "roo-code")

    def test_builtin_loader_includes_windsurf_and_cline(self):
        loaded = adapters.load_adapters()
        names = [a.name for a in loaded.adapters]
        self.assertIn("windsurf", names)
        self.assertIn("cline", names)


if __name__ == "__main__":
    unittest.main()
