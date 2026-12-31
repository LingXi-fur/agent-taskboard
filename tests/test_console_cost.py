"""Fast, deterministic boundaries for reusable notification and HTTP data."""

from __future__ import annotations

from contextlib import nullcontext
import gzip
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_taskboard import quiet
from agent_taskboard.live import BoardFiles, file_stamp
from agent_taskboard.web_assets import AssetStore, accepts_gzip


class BoardFileStampTests(unittest.TestCase):
    def test_replacement_with_same_size_and_time_beats_stale_directory_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for suffix in (".md", ".jsonl", ".toml"):
                with self.subTest(suffix=suffix):
                    target = root / ("T001" + suffix)
                    target.write_bytes(b"A")
                    original = target.stat()
                    with os.scandir(root) as scan:
                        entries = list(scan)
                    for entry in entries:
                        entry.stat(follow_symlinks=False)
                    before = file_stamp(root, suffix)
                    new = root / "new.tmp"
                    new.write_bytes(b"B")
                    os.utime(new, ns=(original.st_atime_ns, original.st_mtime_ns))
                    new.replace(target)
                    # Replay a directory listing containing the old metadata.
                    with patch("os.scandir", return_value=nullcontext(iter(entries))):
                        changed = file_stamp(root, suffix)
                    self.assertNotEqual(before, changed)
                    self.assertEqual(changed, file_stamp(root, suffix))
                    self.assertEqual(changed[0][1], target.stat().st_ino)


class ConsoleAssetsTests(unittest.TestCase):
    def test_accept_encoding_honors_quality_and_explicit_refusal(self):
        for header in ("gzip", "deflate, GZIP; q=1.0", "br, gzip;q=0.05", "*;q=0.4"):
            self.assertTrue(accepts_gzip(header), header)
        for header in ("", "br", "xgzip", "gzip;q=0", "gzip;q=0.000, *",
                       "*;q=1, gzip;q=0", "gzip;q=1.01", "gzip;q=no", "gzip;q=-1"):
            self.assertFalse(accepts_gzip(header), header)

    def test_asset_validator_reuses_gzip_and_invalidates_on_atomic_replacement(self):
        store = AssetStore()
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "app.js"
            script.write_bytes(b"alpha" * 512)
            tag, zipped, encoded = store.get(script.name, script, True, "")
            self.assertTrue(encoded)
            self.assertEqual(gzip.decompress(zipped), script.read_bytes())
            raw, data, encoded = store.get(script.name, script, False, tag)
            self.assertNotEqual(raw, tag)
            self.assertEqual((data, encoded), (script.read_bytes(), False))
            with patch.object(Path, "read_bytes", side_effect=AssertionError("reread")):
                self.assertIs(store.get(script.name, script, True, raw)[1], zipped)
                for compressed, marker in ((True, tag), (False, raw)):
                    for value in (marker, "W/" + marker, "*", '"old", ' + marker):
                        self.assertEqual(store.get(script.name, script, compressed, value),
                                         (marker, None, compressed))
            replacement = Path(tmp) / "temp"
            replacement.write_bytes(b"bravo" * 512)
            st = script.stat()
            os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
            replacement.replace(script)
            changed, data, encoded = store.get(script.name, script, True, tag)
            self.assertTrue(encoded)
            self.assertNotEqual(tag, changed)
            self.assertEqual(gzip.decompress(data), script.read_bytes())
            script.unlink()
            with self.assertRaises(FileNotFoundError):
                store.get(script.name, script, True, changed)


class QuietCheckoutsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git = self.root / ".git"
        self.slot = self.git / "worktrees/T001"
        self.slot.mkdir(parents=True)
        self.index = self.slot / "index"
        self.index.write_bytes(b"index")
        (self.git / "config").write_text("[core]\n")
        (self.slot / "HEAD").write_text("ref: refs/heads/task\n")
        self.tree = self.root / "T001"
        self.tree.mkdir()
        (self.tree / ".git").write_text(f"gitdir: {self.slot.as_posix()}\n", encoding="utf-8")
        self.src = self.tree / "src"
        self.src.mkdir()
        self.file = self.src / "example.txt"
        self.file.write_bytes(b"old")
        self.calls = self.enterContext(patch.object(quiet.gitops, "uncommitted_entries", return_value=[]))
        self.cache = quiet.QuietCheckouts(self.root)
        self.registered = [{"path": str(self.tree), "head": "A"}]
        self.cache.begin(self.registered, [self.tree])

    def read(self):
        return self.cache.entries(self.tree)

    def test_reuse_only_while_head_contents_and_index_match(self):
        self.read()
        self.read()
        self.assertEqual(self.calls.call_count, 1)
        other = self.src / "other.txt"
        other.write_bytes(b"new")
        original = self.file.stat()
        os.utime(other, ns=(original.st_atime_ns, original.st_mtime_ns))
        other.replace(self.file)
        self.read()
        self.assertEqual(self.calls.call_count, 2)
        self.index.write_bytes(b"new index")
        self.read()
        self.assertEqual(self.calls.call_count, 3)
        self.cache.begin([{"path": str(self.tree), "head": "B"}], [self.tree])
        self.read()
        self.assertEqual(self.calls.call_count, 4)
        other.write_bytes(b"created")
        self.read()
        other.unlink()
        self.read()
        self.assertEqual(self.calls.call_count, 6)

    def test_directory_order_does_not_trigger_a_fresh_git_status(self):
        (self.src / "second.txt").write_bytes(b"second")
        with os.scandir(self.src) as scan:
            entries = list(scan)
        self.assertEqual(len(entries), 2)
        real_scan = os.scandir

        def reordered(folder):
            if Path(folder) == self.src:
                entries.reverse()
                return nullcontext(iter(entries))
            return real_scan(folder)

        with patch.object(quiet.os, "scandir", side_effect=reordered):
            self.read()
            self.read()
        self.assertEqual(self.calls.call_count, 1)

    def test_saved_file_is_detected_even_if_directory_metadata_is_stale(self):
        with os.scandir(self.src) as scan:
            entries = list(scan)
        for entry in entries:
            entry.stat(follow_symlinks=False)  # Freeze the directory record.
        real_scan = os.scandir

        def stale(folder):
            if Path(folder) == self.src:
                return nullcontext(iter(entries))
            return real_scan(folder)

        with patch.object(quiet.os, "scandir", side_effect=stale):
            self.read()
            self.file.write_bytes(b"updated contents")
            self.calls.return_value = [(" M", ["src/example.txt"])]
            self.assertEqual(self.read(), self.calls.return_value)
        self.assertEqual(self.calls.call_count, 2)

    def test_oversized_directory_stops_enumeration_at_the_limit(self):
        with os.scandir(self.src) as scan:
            first = next(scan)

        def bounded():
            for _ in range(2):
                yield first
            self.fail("enumerated the rest of the checkout")

        with patch.object(quiet, "_MAX_ENTRIES", 1), patch.object(
            quiet.os, "scandir", return_value=nullcontext(bounded())
        ):
            self.read()
        self.assertEqual(self.calls.call_count, 1)

    def test_unchanged_clean_entry_expires_and_unregistered_entries_never_hit(self):
        with patch.object(quiet.time, "monotonic", side_effect=[0, 9, 18, 27, 31]):
            for _ in range(5):
                self.read()
        self.assertEqual(self.calls.call_count, 2)
        self.cache.begin([], [self.tree])
        self.read()
        self.read()
        self.assertEqual(self.calls.call_count, 4)

    def test_dirty_and_incomplete_checkouts_do_not_reuse(self):
        self.calls.return_value = [("??", ["pending"])]
        self.assertTrue(self.read())
        self.read()
        self.assertEqual(self.calls.call_count, 2)
        self.calls.return_value = []
        self.cache = quiet.QuietCheckouts(self.root)
        self.cache.begin(self.registered, [self.tree])
        with patch.object(quiet, "_MAX_ENTRIES", 1):
            self.read()
        with patch.object(quiet, "_signature", side_effect=AssertionError("rescanned")):
            self.read()
        self.assertEqual(self.calls.call_count, 4)

    def test_symlink_or_untrusted_git_pointer_falls_back(self):
        pointer = self.tree / ".git"
        pointer.write_text(f"gitdir: {self.root.as_posix()}/elsewhere\n", encoding="utf-8")
        self.assertIsNone(quiet._signature(self.root, self.tree))
        pointer.write_text(f"gitdir: {self.slot.as_posix()}\n", encoding="utf-8")
        outside = self.root / "private"
        outside.mkdir()
        try:
            (self.src / "link").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        real_scan = os.scandir

        def checked(folder):
            self.assertNotEqual(Path(folder).resolve(), outside)
            return real_scan(folder)

        with patch.object(quiet.os, "scandir", side_effect=checked):
            self.read()
            self.read()
        self.assertEqual(self.calls.call_count, 2)

    def test_note_root_is_cached_only_for_a_confirmed_main_checkout(self):
        main = BoardFiles(self.root, 1)
        linked = BoardFiles(self.tree, 1)
        with patch("agent_taskboard.live.notes.storage_root", return_value=self.root) as locate:
            for _ in range(3):
                self.assertEqual(main.notes_dir(), self.root / ".taskboard/notes")
            locate.assert_called_once_with(self.root)
            linked.notes_dir()
            linked.notes_dir()
            self.assertEqual(locate.call_count, 3)
            (self.git / "commondir").write_text("other\n")
            main.notes_dir()
            main.notes_dir()
            self.assertEqual(locate.call_count, 5)
