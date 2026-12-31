"""Deterministic checks for the console's note-only SSE path."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_taskboard import live, notes, serve, sheet


class NoteUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.board = self.root / ".taskboard"
        self.folder = self.board / "notes"
        self.folder.mkdir(parents=True)
        self.files = live.BoardFiles(self.root, poll=1)
        self.full = Mock(return_value=b"all")
        self.delta = Mock(side_effect=lambda paths: ",".join(paths).encode())
        # fresh=True will always force a new sample, regardless of the clock.
        self.enterContext(patch.object(live, "time", monotonic=lambda: 10.0))

    def read(self, previous=None, *, fresh=False, compact=True):
        return self.files.sample(
            self.folder, self.full, fresh=fresh, previous=previous,
            encode_notes=self.delta if compact else None,
        )

    def test_simultaneous_tabs_slow_reader_reconnect_and_delete(self):
        first, data = self.read()
        self.assertEqual(data, b"all")
        (self.folder / "T001.jsonl").write_text("A")
        second, data = self.read(first, fresh=True)
        self.assertEqual(data, b"T001.jsonl")
        self.assertEqual(self.read(first), (second, data))
        self.assertEqual(self.read(second), (second, b""))
        self.full.assert_called_once_with()
        self.delta.assert_called_once_with(["T001.jsonl"])
        # New and older clients both get a complete snapshot. The other
        # subscriber can still advance from its own previous stamp.
        self.assertEqual(self.read(fresh=True), (second, b"all"))
        self.assertEqual(self.read(first, compact=False), (second, b"all"))
        self.assertEqual(self.read(first), (second, data))
        self.assertEqual(self.full.call_count, 2)
        (self.folder / "T002.jsonl").write_text("B")
        third, data = self.read(second, fresh=True)
        self.assertEqual(data, b"T002.jsonl")
        self.assertEqual(self.read(first), (third, b"T001.jsonl,T002.jsonl"))
        (self.folder / "T001.jsonl").unlink()
        fourth, deleted = self.read(third, fresh=True)
        self.assertEqual(deleted, b"T001.jsonl")
        self.assertEqual(self.read(second), (fourth, b"T001.jsonl,T002.jsonl"))
        self.assertEqual(self.full.call_count, 2)

    def test_sheet_and_receipt_edits_force_refresh_even_with_a_note(self):
        stamp, _ = self.read()
        for store, suffix in (("tasks", "md"), ("runs", "jsonl")):
            (self.board / store).mkdir()
            (self.board / store / f"T001.{suffix}").write_text(store)
            (self.folder / "T001.jsonl").write_text(store)
            before = stamp
            stamp, data = self.read(before, fresh=True)
            self.assertFalse(live.notes_only(before, stamp))
            self.assertEqual(data, b"all")
        self.delta.assert_not_called()
        self.assertEqual(self.full.call_count, 3)
        before, _ = self.files.sample(None, self.full, previous=stamp, encode_notes=self.delta)
        (self.folder / "T001.jsonl").unlink()
        self.assertEqual(self.files.sample(None, self.full, fresh=True, previous=before), (before, b""))

    def test_probe_leaves_the_fast_stores_to_the_stream(self):
        def probe():
            return serve._state_checksum(self.root, progress=True)

        with patch.object(serve.gitops, "rev_parse", side_effect=AssertionError("redundant HEAD")):
            initial = probe()
            for store, name in (("notes", "a.jsonl"), ("runs", "b.jsonl"), ("tasks", "T001.md")):
                (self.board / store).mkdir(exist_ok=True)
                (self.board / store / name).write_text("changed")
                self.assertEqual(probe(), initial)
            (self.board / "config.toml").write_text("changed")
            updated = probe()
            self.assertNotEqual(updated, initial)
            (self.board / "agent-runs").mkdir()
            (self.board / "agent-runs/log.jsonl").write_text("changed")
            self.assertNotEqual(updated, probe())

    def test_progress_watches_live_stores_without_walking_exports_or_tailing_logs(self):
        artifact = self.board / "export" / "assets" / "example.txt"
        artifact.parent.mkdir(parents=True)
        visited = []
        real_scan = os.scandir

        def track(path):
            visited.append(Path(path))
            return real_scan(path)

        def check():
            with patch.object(os, "scandir", side_effect=track):
                return serve._state_checksum(self.root, progress=True)

        saved = check()
        artifact.write_text("unrelated")
        self.assertEqual(check(), saved)
        self.assertNotIn(self.board / "export", visited)
        log = self.board / "agent-runs" / "T001-agent.log"
        log.parent.mkdir(exist_ok=True)
        log.write_text("streaming")
        self.assertEqual(check(), saved)
        for name in ("config.toml", "events.jsonl", "archive/T001.md", "agent-runs/T001.jsonl"):
            target = self.board / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(b"change")
            self.assertNotEqual(check(), saved, name)
            saved = check()

    def test_bounded_history_matches_stable_sort_and_limits_preview(self):
        path = self.folder / "T001.jsonl"
        self.assertEqual(notes.recent_notes(path), [])
        rows = [
            {"timestamp": stamp, "text": text, "by": "private"}
            for stamp, text in (("3", "third"), ("2", "second"), ("3", "fourth"),
                                ("1", "first"), ("3", "测" * 300))
        ]
        path.write_text("\n".join(map(json.dumps, rows)) + "\n[]\n{bad", encoding="utf-8")
        self.assertEqual(notes.recent_notes(path), notes.read_notes_file(path)[-3:])
        sheets = [sheet.Sheet("T001", "active", "doing"), sheet.Sheet("T002", "done", "done")]
        store = self.board / "tasks"
        store.mkdir()
        for item in sheets:
            (store / f"{item.id}.md").write_text(sheet.dump(item), encoding="utf-8")
        (self.folder / "T002.jsonl").write_text(json.dumps(rows[0]))
        updates = serve._note_updates(self.files, self.folder, ["T001.jsonl", "T002.jsonl", "unknown.jsonl"])
        self.assertEqual(updates, [
            {"id": "T001", "latest_note": {"timestamp": "3", "text": "测" * 160}},
            {"id": "T002", "latest_note": None},
        ])
        path.unlink()
        with patch.object(live, "deepcopy", wraps=live.deepcopy) as copy:
            self.assertEqual(self.files.sheets(serve._sheets, note_files=["T001.jsonl"])[0].id, "T001")
            self.assertEqual(len(copy.call_args.args[0]), 1)
        self.assertEqual(serve._note_updates(self.files, self.folder, ["T001.jsonl"]),
                         [{"id": "T001", "latest_note": None}])
