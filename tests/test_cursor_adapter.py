"""Tests for the read-only Cursor session adapter."""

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
from agent_taskboard.adapters.cursor import CursorAdapter

SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _create_workspace(
    root: Path,
    ws_hash: str,
    *,
    folder_uri: str,
    composer_data: dict | None = None,
    aichat_data: dict | None = None,
) -> Path:
    ws_dir = root / ws_hash
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "workspace.json").write_text(
        json.dumps({"folder": folder_uri}), encoding="utf-8"
    )
    db_path = ws_dir / "state.vscdb"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        if composer_data is not None:
            conn.execute(
                "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                ("composer.composerData", json.dumps(composer_data)),
            )
        if aichat_data is not None:
            conn.execute(
                "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                ("workbench.panel.aichat.view.aichat.chatdata", json.dumps(aichat_data)),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


class CursorAdapterTests(unittest.TestCase):
    def test_reads_composer_and_aichat_sessions_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspaceStorage"
            ts_start = int(datetime(2026, 11, 19, 9, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ts_end = int(datetime(2026, 11, 19, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)
            _create_workspace(
                root,
                "abc123",
                folder_uri="file:///Users/dev/demo-repo",
                composer_data={
                    "allComposers": [
                        {
                            "composerId": "comp-1",
                            "name": "Refactor auth middleware",
                            "createdAt": ts_start,
                            "lastUpdatedAt": ts_end,
                            "status": "running",
                            "unifiedMode": "agent",
                            "modelConfig": {"modelName": "claude-4-sonnet"},
                            "usageData": {
                                "inputTokens": 1200,
                                "outputTokens": 300,
                                "cacheReadTokens": 4000,
                                "totalTokens": 5500,
                            },
                        }
                    ]
                },
                aichat_data={
                    "tabs": [
                        {
                            "tabId": "tab-1",
                            "chatTitle": "Quick question",
                            "lastSendTime": ts_end,
                            "bubbles": [
                                {"type": "user", "rawText": "How does worktree work?"},
                                {
                                    "type": "ai",
                                    "text": "Each task uses an isolated git worktree.",
                                    "modelType": "gpt-5",
                                },
                            ],
                        }
                    ]
                },
            )
            adapter = CursorAdapter(root=Path(tmp))
            self.assertTrue(adapter.available())
            sessions = list(adapter.sessions(SINCE))
            self.assertEqual(len(sessions), 2)
            by_id = {s.id: s for s in sessions}

            comp = by_id["comp-1"]
            self.assertEqual(comp.adapter, "cursor")
            self.assertEqual(comp.cwd, "/Users/dev/demo-repo")
            self.assertEqual(comp.state, "working")
            self.assertEqual(comp.model, "claude-4-sonnet")
            self.assertEqual(comp.last_message, "Refactor auth middleware")
            self.assertEqual(
                comp.usage,
                {"input": 1200, "output": 300, "cache_read": 4000, "total": 5500},
            )

            chat = by_id["tab-1"]
            self.assertEqual(chat.cwd, "/Users/dev/demo-repo")
            self.assertEqual(chat.model, "gpt-5")
            self.assertEqual(chat.last_message_role, "assistant")
            self.assertIn("isolated git worktree", chat.last_message)

    def test_windows_file_uri_and_corrupt_db_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspaceStorage"
            ts = int(datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
            _create_workspace(
                root,
                "win-ws",
                folder_uri="file:///c%3A/Users/dev/my%20repo",
                composer_data={
                    "allComposers": [
                        {"composerId": "win-1", "name": "Fix path", "lastUpdatedAt": ts}
                    ]
                },
            )
            # Corrupt DB in sibling folder must be skipped softly
            bad = root / "broken"
            bad.mkdir(parents=True)
            (bad / "state.vscdb").write_bytes(b"not a sqlite file")

            with mock.patch.dict(os.environ, {"ATB_CURSOR_HOME": str(tmp)}):
                adapter = CursorAdapter()
                self.assertTrue(adapter.available())
                sessions = list(adapter.sessions(SINCE))
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].cwd, "c:/Users/dev/my repo")

    def test_builtin_loader_includes_cursor(self):
        loaded = adapters.load_adapters()
        names = [a.name for a in loaded.adapters]
        self.assertIn("cursor", names)


if __name__ == "__main__":
    unittest.main()
