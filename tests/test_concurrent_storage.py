"""Cross-process creation, optimistic updates and no-clobber moves."""

from __future__ import annotations

import errno
import hashlib
import multiprocessing
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest import mock

from agent_taskboard import notes, sheet, storage
from agent_taskboard.errors import AtbError


def _create_worker(root: Path, barrier, index: int) -> None:
    title = f"worker {index} — 测试"
    barrier.wait(timeout=60)
    storage.create_task_sheet(root, lambda tid: sheet.Sheet(tid, title, "todo"))
    notes.append_note(root, "T001", title, by="worker")


class ConcurrentStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tasks = self.root / ".taskboard" / "tasks"

    def test_twenty_processes_create_unique_complete_sheets_and_append_notes(self):
        # Use spawn even on POSIX so the test also exercises Windows semantics.
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(20)
        workers = [
            ctx.Process(target=_create_worker, args=(self.root, barrier, i))
            for i in range(20)
        ]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=90)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
        files = list(self.tasks.glob("*.md"))
        self.assertEqual(len(files), 20)
        rows = [sheet.parse(path.read_text(encoding="utf-8")) for path in files]
        self.assertEqual([row.id for row in rows], [path.stem for path in files])
        self.assertEqual(len({row.id for row in rows}), 20)
        expected = [f"worker {i} — 测试" for i in range(20)]
        self.assertCountEqual([row.title for row in rows], expected)
        self.assertCountEqual(
            [row["text"] for row in notes.load_notes(self.root, "T001")], expected
        )

    def test_creation_skips_archived_ids_and_retries_existing_claim(self):
        archive = self.tasks.parent / "archive"
        archive.mkdir(parents=True)
        (archive / "A-001.md").write_bytes(b"archived")
        self.tasks.mkdir()

        def factory(tid):
            if tid == "A-002":
                (self.tasks / f"{tid}.md").write_bytes(b"concurrent claim")
            return sheet.Sheet(tid, "new", "todo")

        item, path = storage.create_task_sheet(self.root, factory, prefix="A-")
        self.assertEqual(item.id, "A-003")
        self.assertEqual(path, self.tasks / "A-003.md")
        self.assertEqual((self.tasks / "A-002.md").read_bytes(), b"concurrent claim")
        self.assertEqual((archive / "A-001.md").read_bytes(), b"archived")
        self.assertEqual(path.read_bytes(), sheet.dump(item).encode("utf-8"))

    def test_rejects_bad_prefix_and_factory_or_update_id_mismatch(self):
        for bad in ("../escape", "a/b", "a\\b", "_hidden", "x\n", "wrong"):
            with self.subTest(bad=bad):
                item = sheet.Sheet(bad, "bad", "todo")
                with self.assertRaises(AtbError):
                    storage.create_task_sheet(self.root, lambda tid: item)
                with self.assertRaises(AtbError):
                    storage.update_task_sheet(self.tasks / "T001.md", item)
        with self.assertRaises(AtbError):
            storage.create_task_sheet(self.root, lambda tid: sheet.Sheet(tid, "", "todo"),
                                      prefix="../evil")
        self.assertFalse(list(self.root.rglob("*.md")))

    def test_revision_conflict_and_atomic_lf_write(self):
        path = self.tasks / "T001.md"
        self.assertEqual(storage.sheet_revision(path), "")
        item = sheet.Sheet("T001", "雪", "doing")
        revision = storage.update_task_sheet(path, item, expected_revision="")
        self.assertEqual(revision, hashlib.sha256(sheet.dump(item).encode()).hexdigest())
        self.assertEqual(revision, storage.sheet_revision(path))
        path.write_bytes(b"other\r\n")
        with self.assertRaises(storage.RevisionConflictError):
            storage.update_task_sheet(path, item, expected_revision=revision)
        self.assertEqual(path.read_bytes(), b"other\r\n")
        self.assertEqual(storage.sheet_revision(path), hashlib.sha256(b"other\r\n").hexdigest())

    def test_only_one_concurrent_update_accepts_the_same_revision(self):
        item, path = storage.create_task_sheet(self.root, lambda tid: sheet.Sheet(tid, "old", "todo"))
        revision = storage.sheet_revision(path)
        barrier = Barrier(8)

        def update(index):
            new = sheet.Sheet(item.id, str(index), "doing")
            barrier.wait(timeout=10)
            try:
                return storage.update_task_sheet(path, new, expected_revision=revision)
            except storage.RevisionConflictError:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(update, range(8)))
        self.assertEqual([r for r in results if r is not None], [storage.sheet_revision(path)])

    def test_write_failure_cleans_claim_and_preserves_previous_version(self):
        path = self.tasks / "T001.md"
        with mock.patch.object(os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                storage.create_task_sheet(self.root, lambda tid: sheet.Sheet(tid, "test", "todo"))
            self.assertEqual(list(self.tasks.iterdir()), [])
            path.write_bytes(b"old")
            with self.assertRaises(OSError):
                storage.atomic_write_text(path, "new")
            self.assertEqual(path.read_bytes(), b"old")
            self.assertEqual(list(self.tasks.iterdir()), [path])

    def test_short_writes_preserve_every_utf8_byte(self):
        write = os.write
        with mock.patch.object(os, "write", side_effect=lambda fd, data: write(fd, data[:7])):
            item, path = storage.create_task_sheet(
                self.root, lambda tid: sheet.Sheet(tid, "中文" * 50, "todo")
            )
        self.assertEqual(path.read_bytes(), sheet.dump(item).encode("utf-8"))

    def test_move_refuses_existing_destination(self):
        src, dst = self.root / "source.md", self.root / "target.md"
        src.write_bytes(b"source")
        dst.write_bytes(b"keep")
        # Force a stale preflight result. The system call must still refuse.
        with mock.patch.object(os.path, "lexists", return_value=False), self.assertRaises(FileExistsError):
            storage.move_sheet_no_overwrite(src, dst)
        self.assertEqual(src.read_bytes(), b"source")
        self.assertEqual(dst.read_bytes(), b"keep")

    def test_cross_device_or_windows_copy_is_exclusive_and_byte_exact(self):
        src, dst = self.root / "source.md", self.root / "target.md"
        data = "中文\n".encode() + b"\r\n\x1a"
        src.write_bytes(data)
        with mock.patch.object(os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
            dst.write_bytes(b"taken")
            with mock.patch.object(os.path, "lexists", return_value=False), self.assertRaises(FileExistsError):
                storage.move_sheet_no_overwrite(src, dst)
            self.assertEqual(dst.read_bytes(), b"taken")
            dst.unlink()
            with mock.patch.object(os, "fsync", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    storage.move_sheet_no_overwrite(src, dst)
            self.assertFalse(dst.exists())
            self.assertEqual(src.read_bytes(), data)
            storage.move_sheet_no_overwrite(src, dst)
        self.assertFalse(src.exists())
        self.assertEqual(dst.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
