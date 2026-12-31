"""Regression checks for bounded discovery, metadata decoding and doctor reads."""

import errno
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock, call, patch

from agent_taskboard import adapters, cache, doctor, sessions
from agent_taskboard.adapters import _files, cursor, opencode, windsurf
from agent_taskboard.adapters import antigravity as ag
from agent_taskboard.adapters.base import AdapterError, SessionEvent
from agent_taskboard.adapters.claude_code import ClaudeCodeAdapter
from agent_taskboard.adapters.codex import CodexAdapter
from agent_taskboard.adapters.gemini_cli import GeminiCliAdapter
from tests.fixtures import antigravity as fixture
from tests.fixtures.antigravity import _bytes_field as blob, _varint_field as number

if TYPE_CHECKING:
    # The adapter intentionally references a type absent at runtime. Introspection
    # must inspect the call signature without evaluating its annotations.
    class UnresolvedType: ...

SINCE = datetime(2020, 1, 1, tzinfo=timezone.utc)
TIME = "2026-11-30T12:00:00Z"


class TempStore(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "cache"
        self.enterContext(patch.dict(os.environ, {
            "ATB_CACHE_DIR": str(self.directory), "ATB_NO_CACHE": "",
        }))

    def link(self, link, target):
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink unavailable: {exc}")


class DecoderTests(TempStore):
    def test_wire_errors_match_reference_even_when_skipping(self):
        oversized = b"\x80" * 10 + b"\x00"
        for bad in (
            b"\x00", b"\x02\x00", b"\x80\x00", b"\x33", b"\x34", b"\x36", b"\x37",
            b"\x80", oversized, b"\x30", b"\x30\x80", b"\x30" + oversized,
            b"\x31" + b"x" * 7, b"\x35xxx", b"\x32", b"\x32\x80",
            b"\x32" + oversized, b"\x32\x04abc", b"\x32" + b"\xff" * 9 + b"\x7f",
            b"\x0a\x03ab", b"\x12\x80", b"\x1a", b"\x22" + oversized,
            b"\x10\x80", b"\x18" + oversized,
        ):
            with self.assertRaises(ag._BadProtobuf) as reference:
                list(ag._iter_fields(bad))
            for reader in (ag._step_info, ag._tool_parts, ag._usage_parts,
                           ag._kv_entry, ag._gen_call):
                with self.subTest(reader=reader.__name__, bad=bad):
                    with self.assertRaises(ag._BadProtobuf) as caught:
                        reader(bad)
                    self.assertEqual(str(caught.exception), str(reference.exception))

    def test_nested_readers_cannot_consume_following_fields(self):
        tail = number(7, 1)
        for bad in (b"\x08\x80", b"\x12\x02x", b"\x31xxx", b"\x10", b"\x80"):
            for field in (1, 4):
                with self.assertRaises(ag._BadProtobuf):
                    ag._step_info(blob(field, bad) + tail)
            for field in (4, 20):
                with self.assertRaises(ag._BadProtobuf):
                    ag._gen_call(blob(1, blob(field, bad) + tail))

    def test_large_ignored_fields_and_nested_messages_are_not_sliced(self):
        class CheckedBytes(bytes):
            def __getitem__(self, key):
                if isinstance(key, slice) and key.stop - key.start > 100:
                    raise AssertionError("copied a large field")
                return super().__getitem__(key)

        noise = (blob(300, b"x" * 1_000_000) + number(31, 2**69)
                 + b"\x31abcdefgh\x35abcd")
        usage = noise + number(2, 255) + number(3, 17) + number(5, 2**40)
        call = blob(1, blob(4, usage) + blob(19, b"model")
                    + fixture._kv("unknown", noise) + fixture._kv("request_id", b"id"))
        step = blob(1, noise + number(1, 123)) + blob(4, noise + blob(2, b"read"))
        with patch.object(ag, "_iter_fields", side_effect=AssertionError("slow path")):
            self.assertEqual(ag._step_info(CheckedBytes(step)), (123, "read"))
            self.assertEqual(ag._gen_call(CheckedBytes(call)),
                             ag._GenCall("model", 255, 17, 2**40, None, "id"))

    def test_selection_order_and_single_byte_fast_path(self):
        with patch.object(ag, "_read_varint", side_effect=AssertionError("slow path")):
            self.assertEqual(ag._step_info(blob(1, number(1, 0))), (None, ""))
            self.assertEqual(ag._step_info(blob(1, b"\x08\x03\x00")), (3, ""))
            self.assertEqual(ag._tool_parts(blob(2, b"read") + blob(3, b'{"path":"a"}')),
                             ["read", "a"])
            self.assertEqual(ag._kv_entry(blob(2, b"v") + blob(1, b"k")), ("k", b"v"))
            self.assertEqual(ag._usage_parts(b"\x10\x01\x10\x02\x18\x03"), (2, 3, 0))
            # First envelope wins, last usage wins. Superseded contents are opaque.
            call = blob(1, blob(4, b"\x00") + blob(4, number(3, 7))) + b"\x00"
            self.assertEqual(ag._gen_call(call), ag._GenCall("", 0, 7, 0, None, None))
        self.assertEqual(ag._step_info(b"\x8a\x00\x82\x00\x08\x03"), (3, ""))
        self.assertEqual(ag._kv_entry(blob(1, b"\xff") + blob(2, b"")), (None, b""))

    def test_parse_values_invalid_times_and_deduplication(self):
        db = self.root / "example.db"
        start = 1_796_000_000
        steps = [
            (0, fixture.step_metadata(0)),
            (1, fixture.step_metadata(2**64 - 1)),  # int64 -1, outside datetime range
            (2, fixture.step_metadata(start + 60, tool="read_file", args={
                "Path": "file:///repo/a%20b", "TargetFile": "/absolute/path/to/file",
                "path": "file:///absolute/path/to/file", "ignored": "x" * 200,
            })),
            (3, fixture.step_metadata(start)), (4, b"\x80"),
        ]
        call = fixture.gen_data(input=200, output=3, cache_read=4, model="demo",
                                step_index=2, request_id="same")
        fixture.write_conversation(db, steps, [(0, call), (1, call), (2, b"\x00")])
        parsed = ag.AntigravityAdapter()._parse(db)
        end = datetime.fromtimestamp(start + 60, timezone.utc)
        usage = {"input": 200, "output": 3, "cache_read": 4, "total": 207}
        self.assertEqual(parsed, ag._Parsed(
            "example", datetime.fromtimestamp(start, timezone.utc), end, "demo", usage,
            [SessionEvent(end, 'read_file "/repo/a b"', usage)],
        ))

    def test_deep_tool_json_keeps_time_tool_and_sibling(self):
        stamp = 1_796_000_000
        args = ("[" * 2000 + "]" * 2000).encode()
        step = fixture.step_metadata(stamp) + blob(4, blob(2, b"read") + blob(3, args))
        fixture.write_conversation(self.root / "deep.db", [(0, step)], [])
        fixture.conversation(self.root / "other.db")
        reader = ag.AntigravityAdapter(self.root)
        rows = list(reader.sessions(SINCE))
        self.assertEqual([s.id for s in rows], ["deep", "other"])
        when = datetime.fromtimestamp(stamp, timezone.utc)
        self.assertEqual(rows[0].last_active_at, when)
        self.assertEqual(rows[0].resolved_events(), [SessionEvent(when, "read", None)])
        with patch.object(reader, "_parse", side_effect=RecursionError):
            self.assertIsNone(reader._parse_safe(self.root / "deep.db"))


class DatabaseTests(TempStore):
    @unittest.skipIf(os.name == "nt", "requires POSIX file locks")
    def test_parse_and_probe_preserve_another_readers_shared_lock(self):
        db = self.root / "locked.db"
        fixture.conversation(db)
        reader = ag.AntigravityAdapter(self.root)

        # BEGIN IMMEDIATE reserves a write alongside a SHARED reader. Only
        # committing the change requires the writer to take an EXCLUSIVE lock.
        child = """
import sqlite3, sys
writer = sqlite3.connect(sys.argv[1], timeout=0)
try:
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO steps(idx) VALUES (42)")
    try:
        writer.commit()
    except sqlite3.OperationalError as exc:
        print(exc)
    else:
        print("committed")
finally:
    writer.close()
"""

        def attempt_write():
            return subprocess.check_output(
                [sys.executable, "-c", child, db], text=True, timeout=10,
            ).strip()

        holder = sqlite3.connect(db)
        try:
            self.assertEqual(holder.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
            holder.execute("BEGIN DEFERRED")
            self.assertEqual(holder.execute("SELECT COUNT(*) FROM steps").fetchone(), (1,))
            self.assertIsNotNone(reader._parse(db))
            self.assertEqual(attempt_write(), "database is locked")
            reader._doctor_probe()
            self.assertEqual(attempt_write(), "database is locked")

            # Missing tables exercise the WAL check, which used to reopen the DB.
            holder.rollback()
            holder.execute("DROP TABLE gen_metadata")
            holder.commit()
            holder.execute("BEGIN DEFERRED")
            self.assertEqual(holder.execute("SELECT COUNT(*) FROM steps").fetchone(), (1,))
            with self.assertRaises(AdapterError):
                reader._doctor_probe()
            self.assertEqual(attempt_write(), "database is locked")
        finally:
            holder.close()
        self.assertEqual(attempt_write(), "committed")

    def test_pragma_failure_closes_every_reader(self):
        db = self.root / "fixture.db"
        for module in (ag, opencode, cursor, windsurf):
            con = Mock()
            con.execute.side_effect = sqlite3.OperationalError("setup failed")
            with self.subTest(adapter=module.NAME), patch.object(sqlite3, "connect", return_value=con):
                with self.assertRaisesRegex(sqlite3.OperationalError, "setup failed"):
                    if module is opencode:
                        with opencode._reader(db):
                            self.fail("reader yielded after setup failure")
                    else:
                        module._connect_ro(db)
                con.execute.assert_called_once_with("PRAGMA query_only = 1")
                con.close.assert_called_once_with()

    def test_retarget_between_stamp_and_open_pins_cache_and_lazy_events(self):
        store = self.root / "store"
        store.mkdir()
        a, b = self.root / "a.db", self.root / "b.db"
        for db in (a, b):
            fixture.conversation(db, paths=["/" + db.stem], calls=[{
                "input": 1 if db == a else 17, "output": 0, "cache_read": 0,
                "model": db.stem, "step_index": 1,
            }])
        alias = store / "logical.db"
        self.link(alias, a)
        reader = ag.AntigravityAdapter(store)
        writer = cache.ParseCache(self.directory)
        connect = ag._connect_ro

        def retarget(path):
            alias.unlink()
            self.link(alias, b)
            self.assertEqual(path, a.resolve())
            return connect(path)

        with (patch.object(ag, "_connect_ro", side_effect=retarget) as opened,
              patch.object(os.path, "realpath", wraps=os.path.realpath) as resolve):
            row, = reader.sessions(SINCE, cache=writer)
        self.assertEqual(resolve.call_args_list.count(call(alias)), 1)
        opened.assert_called_once()
        self.assertEqual((row.id, row.model, row.usage["total"]), ("logical", "a", 1))
        writer.flush()
        record = writer.get(ag.NAME, a, ag._stamp(a))
        self.assertEqual(record.meta["model"], "a")
        record.has_events = False
        self.assertEqual(row.resolved_events()[0].evidence, "read_file /a")
        row, = reader.sessions(SINCE, cache=cache.ParseCache(self.directory))
        self.assertEqual((row.id, row.model, row.usage["total"]), ("logical", "b", 17))
        alias.unlink()
        self.link(alias, a)
        with patch.object(reader, "_parse", side_effect=AssertionError("missed A")):
            row, = reader.sessions(SINCE, cache=cache.ParseCache(self.directory))
        self.assertEqual((row.model, row.usage["total"]), ("a", 1))

    def test_immutable_fallback_never_persists_a_checkpoint_with_live_wal(self):
        db = self.root / "live.db"
        original = dict(input=1, output=0, cache_read=0, model="checkpointed", step_index=0)
        fixture.conversation(db, calls=[original])
        reader = ag.AntigravityAdapter(self.root)
        store = cache.ParseCache(self.directory)
        connect = sqlite3.connect

        def fail_ordinary(database, **kwargs):
            if "immutable=1" not in database:
                raise sqlite3.OperationalError("unable to open database file")
            return connect(database, **kwargs)

        writer = connect(db)
        try:
            writer.execute("PRAGMA journal_mode=WAL").fetchone()
            writer.execute("PRAGMA wal_autocheckpoint=0")
            fresh = fixture.gen_data(**dict(original, input=17, model="wal"))
            writer.execute("UPDATE gen_metadata SET data = ?", (fresh,))
            writer.commit()
            self.assertGreater((self.root / "live.db-wal").stat().st_size, 0)
            with (patch.object(sqlite3, "connect", side_effect=fail_ordinary) as opens,
                  patch.object(store, "put", wraps=store.put) as put):
                row, = reader.sessions(SINCE, cache=store)
                self.assertEqual(opens.call_count, 2)
                self.assertEqual((row.model, row.usage["total"]), ("checkpointed", 1))
                put.assert_not_called()
            store.finish()
            store = cache.ParseCache(self.directory)
            self.assertIsNone(store.get(ag.NAME, db, ag._stamp(db)))
            row, = reader.sessions(SINCE, cache=store)
            self.assertEqual((row.model, row.usage["total"]), ("wal", 17))
            record = store.get(ag.NAME, db, ag._stamp(db))
            self.assertEqual(record.meta["model"], "wal")
            record.has_events = False
            with (patch.object(sqlite3, "connect", side_effect=fail_ordinary),
                  patch.object(store, "set_events", wraps=store.set_events) as repair):
                self.assertEqual(row.resolved_events(), [])
                repair.assert_not_called()
        finally:
            writer.close()

    def test_immutable_read_rechecks_for_wal_after_close(self):
        db = self.root / "late.db"
        fixture.conversation(db)
        reader = ag.AntigravityAdapter(self.root)
        store = cache.ParseCache(self.directory)
        connect = ag._connect_ro
        parse = reader._parse

        def add_wal(path):
            result = parse(path)
            self.assertTrue(result.used_immutable)
            self.assertIsNotNone(result.validated_stamp)
            (self.root / "late.db-wal").write_bytes(b"new frames")
            return result

        def immutable_reader(path, *, immutable=False):
            return connect(path, immutable=True)

        with (patch.object(ag, "_connect_ro", side_effect=immutable_reader),
              patch.object(reader, "_parse", side_effect=add_wal),
              patch.object(store, "put", wraps=store.put) as put):
            self.assertEqual(len(list(reader.sessions(SINCE, cache=store))), 1)
            put.assert_not_called()

    def test_wal_salt_change_invalidates_an_otherwise_identical_stamp(self):
        db = self.root / "live.db"
        wal = self.root / "live.db-wal"
        source = self.root / "source"
        fixture.conversation(source)
        writer = sqlite3.connect(source)
        try:
            writer.execute("PRAGMA journal_mode=WAL").fetchone()
            writer.execute("UPDATE steps SET status = 2")
            writer.commit()
            db.write_bytes(source.read_bytes())
            wal.write_bytes((self.root / "source-wal").read_bytes())
        finally:
            writer.close()
        original_stat = wal.stat()
        before = ag._stamp(db)
        self.assertTrue(before.cacheable)
        data = bytearray(wal.read_bytes())
        data[16] ^= 1
        wal.write_bytes(data)
        stat = os.stat

        def same_stat(path, *args, **kwargs):
            return original_stat if path == str(wal) else stat(path, *args, **kwargs)

        with patch.object(os, "stat", side_effect=same_stat):
            self.assertFalse(ag._unchanged(db, before))
            self.assertNotEqual(ag._stamp(db).cache_stamp, before.cache_stamp)

    @unittest.skipUnless(os.name == "posix", "requires renaming an open SQLite file")
    def test_transient_canonical_swap_never_caches_b_under_a(self):
        a, b, saved = self.root / "a.db", self.root / "b", self.root / "saved"
        for path in (a, b):
            fixture.conversation(path, calls=[dict(
                input=1, output=0, cache_read=0, model=path.stem, step_index=0,
            )])
        reader = ag.AntigravityAdapter(self.root)
        store = cache.ParseCache(self.directory)
        connect = ag._connect_ro

        def swap(path):
            a.rename(saved)
            b.rename(a)
            try:
                return connect(path)
            finally:
                a.rename(b)
                saved.rename(a)

        with (patch.object(ag, "_connect_ro", side_effect=swap) as opened,
              patch.object(store, "put", wraps=store.put) as put):
            row, = reader.sessions(SINCE, cache=store)
            opened.assert_called_once_with(a.resolve())
            self.assertEqual(row.model, "b")
            put.assert_not_called()
        store.finish()
        row, = reader.sessions(SINCE, cache=cache.ParseCache(self.directory))
        self.assertEqual(row.model, "a")

    def _matching_headers(self):
        a, b = (self.root / directory / "session.db" for directory in ("dir_a", "dir_b"))
        for db, model in ((a, "a"), (b, "b")):
            fixture.conversation(db, calls=[dict(
                input=1, output=0, cache_read=0, model=model, step_index=0,
            )])
        self.assertEqual(a.read_bytes()[:100], b.read_bytes()[:100])
        return a.resolve(), b.resolve()

    @unittest.skipUnless(os.name == "posix", "requires renaming an open directory")
    def test_parent_swap_and_restore_cannot_cache_b_under_a(self):
        a, b = self._matching_headers()
        saved = self.root / "saved"
        reader = ag.AntigravityAdapter(a.parent)
        store = cache.ParseCache(self.directory)
        connect = ag._connect_ro
        before = ag._stamp(a)

        def swap(path):
            self.assertEqual(path, a)
            a.parent.rename(saved)
            b.parent.rename(a.parent)
            try:
                return connect(path)
            finally:
                a.parent.rename(b.parent)
                saved.rename(a.parent)

        # Neither the file identity nor SQLite's reported main path changes.
        os.utime(self.root, (100, 100))
        ancestors = ag._ancestor_stamps(a)
        with (patch.object(ag, "_connect_ro", side_effect=swap),
              patch.object(store, "put", wraps=store.put) as put):
            row, = reader.sessions(SINCE, cache=store)
            self.assertEqual(row.model, "b")
            self.assertEqual(ag._stamp(a), before)
            self.assertNotEqual(ag._ancestor_stamps(a), ancestors)
            put.assert_not_called()
        store.finish()
        row, = reader.sessions(SINCE, cache=cache.ParseCache(self.directory))
        self.assertEqual(row.model, "a")

    def test_different_main_path_even_with_matching_header_is_not_cacheable(self):
        a, b = self._matching_headers()
        reader = ag.AntigravityAdapter(a.parent)
        store = cache.ParseCache(self.directory)

        other = ag._connect_ro(b)
        try:
            with (patch.object(ag, "_connect_ro", return_value=other) as opened,
                  patch.object(store, "put", wraps=store.put) as put):
                row, = reader.sessions(SINCE, cache=store)
                self.assertEqual(row.model, "b")
                opened.assert_called_once_with(a)
                put.assert_not_called()
        finally:
            other.close()
        store.finish()
        row, = reader.sessions(SINCE, cache=cache.ParseCache(self.directory))
        self.assertEqual(row.model, "a")

    def test_missing_main_path_is_not_cacheable(self):
        db = self.root / "a.db"
        fixture.conversation(db)
        reader = ag.AntigravityAdapter(self.root)
        store = cache.ParseCache(self.directory)
        connection = sqlite3.connect(":memory:", factory=ag._ReadConnection)
        try:
            connection.used_immutable = False
            source = ag._connect_ro(db)
            try:
                source.backup(connection)
            finally:
                source.close()
            with (patch.object(ag, "_connect_ro", return_value=connection),
                  patch.object(store, "put", wraps=store.put) as put):
                self.assertEqual(len(list(reader.sessions(SINCE, cache=store))), 1)
                put.assert_not_called()
        finally:
            connection.close()

    def test_page_count_size_mismatch_only_disables_caching(self):
        db = self.root / "example.db"
        fixture.conversation(db)
        with db.open("ab") as handle:
            handle.write(b"trailing byte")
        store = cache.ParseCache(self.directory)
        with patch.object(store, "put", wraps=store.put) as put:
            rows = list(ag.AntigravityAdapter(self.root).sessions(SINCE, cache=store))
            self.assertEqual(len(rows), 1)
            put.assert_not_called()

    def test_changed_source_after_parse_is_not_cached(self):
        db = self.root / "source.db"
        fixture.conversation(db)
        reader = ag.AntigravityAdapter(self.root)
        writer = cache.ParseCache(self.directory)
        parse = reader._parse

        def change(path):
            result = parse(path)
            os.utime(path, (100, 100))
            return result

        with (patch.object(reader, "_parse", side_effect=change),
              patch.object(writer, "put", wraps=writer.put) as put):
            self.assertEqual(len(list(reader.sessions(SINCE, cache=writer))), 1)
            put.assert_not_called()

    def test_canonical_alias_count_and_id_stable_across_cache_hits(self):
        db = self.root / "real.db"
        fixture.conversation(db, calls=[{
            "input": 7, "output": 3, "cache_read": 0, "model": "demo", "step_index": 0,
        }])
        alias = self.root / "alias.db"
        self.link(alias, db)
        reader = ag.AntigravityAdapter(self.root)

        def scan():
            store = cache.ParseCache(self.directory)
            rows = [(s.id, s.usage["total"]) for s in reader.sessions(SINCE, cache=store)]
            store.finish()
            return rows

        with patch.object(reader, "_parse", wraps=reader._parse) as parse:
            self.assertEqual(scan(), [("alias", 10)])
            self.assertEqual(scan(), [("alias", 10)])
            alias.unlink()
            self.assertEqual(scan(), [("real", 10)])
            parse.assert_called_once_with(db.resolve())

    def test_zero_inode_main_replacement(self):
        db = self.root / "active.db"
        replacement = self.root / "new"
        fixture.conversation(db, timestamp=1_796_000_000)
        fixture.conversation(replacement, timestamp=1_796_000_060)
        self._check_zero_inode(db, db, replacement)

    def test_zero_inode_wal_replacement(self):
        # Copy committed WAL frames from a live writer, leaving the scanned
        # main database entirely unchanged across the two snapshots.
        db = self.root / "active.db"
        wal = self.root / "active.db-wal"
        replacement = self.root / "new"
        source = self.root / "source"
        fixture.conversation(source)
        con = sqlite3.connect(source)
        try:
            con.execute("PRAGMA journal_mode=WAL").fetchone()
            db.write_bytes(source.read_bytes())
            for offset, target in ((0, wal), (60, replacement)):
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                con.execute("UPDATE steps SET metadata = ?",
                            (fixture.step_metadata(1_796_000_000 + offset, nanos=1),))
                con.commit()
                target.write_bytes((self.root / "source-wal").read_bytes())
        finally:
            con.close()
        self._check_zero_inode(db, wal, replacement)

    def _check_zero_inode(self, db, source, replacement):
        stat = os.stat
        reader = ag.AntigravityAdapter(self.root)
        original = source.stat()
        self.assertGreater(original.st_size, 0)
        self.assertEqual(original.st_size, replacement.stat().st_size)

        def zero_inode(path, *args, **kwargs):
            st = stat(path, *args, **kwargs)
            if os.path.basename(path) == source.name:
                return SimpleNamespace(st_dev=st.st_dev, st_ino=0, st_size=st.st_size,
                                       st_mtime_ns=st.st_mtime_ns)
            return st

        with patch.object(os, "stat", zero_inode):
            before = ag._stamp(db)
            old, = reader.sessions(SINCE)
            self.assertEqual(old.last_active_at.timestamp(), 1_796_000_000)
            writer = cache.ParseCache(self.directory)
            meta = cache.encode_meta(session_id=old.id)
            meta["last_active_at"] = old.last_active_at
            record = writer.put(ag.NAME, db, before, meta)
            writer.flush()
            replacement.replace(source)
            os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertEqual(ag._stamp(db), before)
            store = cache.ParseCache(self.directory)
            with (patch.object(store, "get", wraps=store.get) as get,
                  patch.object(store, "put", wraps=store.put) as put):
                fresh, = reader.sessions(SINCE, cache=store)
                get.assert_not_called()
                put.assert_not_called()
            self.assertEqual(fresh.last_active_at.timestamp(), 1_796_000_060)
            store.mark_adapter_complete(ag.NAME)
            store.finish()
            self.assertTrue((self.directory / record.filename).exists())

    def test_link_tracks_canonical_wal_including_empty_and_older_files(self):
        db = self.root / "target.db"
        fixture.conversation(db)
        link = self.root / "alias.db"
        self.link(link, db)
        wal = Path(str(db) + "-wal")
        initial = ag._stamp(link.resolve())
        writer = cache.ParseCache(self.directory)
        writer.put(ag.NAME, link, initial, cache.encode_meta(session_id="alias"))
        writer.finish()
        reader = cache.open_cache(read_only=True)
        self.assertIsNotNone(reader.get(ag.NAME, link, initial))
        wal.touch()
        os.utime(wal, (100, 100))
        empty = ag._stamp(link.resolve())
        self.assertNotEqual(initial, empty)
        self.assertIsNone(reader.get(ag.NAME, link, empty))
        wal.write_bytes(b"123")
        os.utime(wal, (100, 100))
        resized = ag._stamp(link.resolve())
        self.assertNotEqual(empty, resized)
        self.assertEqual(resized, ag._stamp(db))
        wal.unlink()
        self.assertEqual(ag._stamp(link.resolve()), initial)

    def test_read_only_uri_and_probe_leave_no_sidecars(self):
        self.assertEqual(ag._sqlite_uri(PureWindowsPath(r"\\host\share\a #?%.db")),
                         "file:////host/share/a%20%23%3F%25.db?mode=ro")
        self.assertEqual(ag._sqlite_uri(PureWindowsPath(r"C:\dir #?%\a.db")),
                         "file:///C:/dir%20%23%3F%25/a.db?mode=ro")
        db = self.root / ("a #%.db" if os.name == "nt" else "a #?%.db")
        fixture.conversation(db)
        con = ag._connect_ro(db)
        try:
            self.assertEqual(con.execute("SELECT count(*) FROM steps").fetchone(), (1,))
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("DELETE FROM steps")
        finally:
            con.close()
        con = sqlite3.connect(db)
        try:
            con.execute("PRAGMA journal_mode=WAL").fetchone()
        finally:
            con.close()
        before = {p: p.stat().st_mtime_ns for p in self.root.iterdir()}
        adapter = ag.AntigravityAdapter(self.root)
        with patch.object(adapter, "_parse", side_effect=AssertionError("full parse")):
            adapter._doctor_probe()
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.iterdir()})

    def test_probe_empty_unreadable_and_corrupt(self):
        adapter = ag.AntigravityAdapter(self.root)
        with patch.object(ag, "_connect_ro") as connect:
            adapter._doctor_probe()
            (self.root / "conversation_summaries.db").touch()
            adapter._doctor_probe()
            connect.assert_not_called()
        with patch.object(os, "scandir", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(AdapterError, "denied"):
                adapter._doctor_probe()
        for i in range(4):
            db = self.root / f"{i}.db"
            db.write_bytes(b"bad")
            os.utime(db, (100 + i, 100 + i))
        with patch.object(ag, "_connect_ro", wraps=ag._connect_ro) as connect:
            with patch.object(adapters, "load_adapters", return_value=adapters.LoaderState([adapter])):
                check, = doctor._check_adapters()
            self.assertEqual(check["status"], "WARN")
            self.assertIn("3 sampled databases", check["message"])
            self.assertEqual([c.args[0].name for c in connect.call_args_list],
                             ["3.db", "2.db", "1.db"])

    def _doctor_status(self):
        state = adapters.LoaderState([ag.AntigravityAdapter(self.root)])
        with patch.object(adapters, "load_adapters", return_value=state):
            item, = doctor._check_adapters()
        return item["status"]

    def test_probe_unclassifiable_databases_warn(self):
        for operation in ("is_file", "stat"):
            entry = SimpleNamespace(name="hidden.db", path=str(self.root / "hidden.db"),
                                    is_file=Mock(return_value=True), stat=Mock())
            getattr(entry, operation).side_effect = PermissionError("denied")
            with (self.subTest(operation=operation),
                  patch.object(os, "scandir", return_value=nullcontext([entry])),
                  patch.object(ag, "_connect_ro") as connect):
                self.assertEqual(self._doctor_status(), "WARN")
                connect.assert_not_called()

    def test_probe_nonempty_wal_does_not_hide_corrupt_or_unopenable_database(self):
        (self.root / "bad.db").write_bytes(b"not SQLite" * 100)
        (self.root / "bad.db-wal").write_bytes(b"nonempty")
        self.assertEqual(self._doctor_status(), "WARN")
        for error in (PermissionError("denied"),
                      sqlite3.OperationalError("unable to open database file"),
                      sqlite3.OperationalError("no such table: steps")):
            with self.subTest(error=error), patch.object(ag, "_connect_ro", side_effect=error):
                self.assertEqual(self._doctor_status(), "WARN")

    def test_probe_large_blobs_never_reach_python(self):
        db = self.root / "large.db"
        fixture.write_conversation(db, [], [])
        con = sqlite3.connect(db)
        try:
            con.execute("INSERT INTO steps(idx, metadata) VALUES(1, zeroblob(4000000))")
            con.execute("INSERT INTO gen_metadata VALUES(2, zeroblob(4000000))")
            con.commit()
        finally:
            con.close()
        self.assertEqual(self._probe_rows(), [("integer", "blob"), ("integer", "blob")])

    def test_probe_blob_indices_never_reach_python(self):
        con = sqlite3.connect(self.root / "indices.db")
        try:
            con.executescript("""
                CREATE TABLE steps(idx BLOB, metadata BLOB);
                CREATE TABLE gen_metadata(idx BLOB, data BLOB);
                INSERT INTO steps VALUES(zeroblob(4000000), NULL);
                INSERT INTO gen_metadata VALUES(zeroblob(4000000), NULL);
            """)
        finally:
            con.close()
        self.assertEqual(self._probe_rows(), [("blob", "null"), ("blob", "null")])

    def _probe_rows(self):
        rows = []
        connect = ag._connect_ro

        def capture(path, *, immutable):
            self.assertTrue(immutable)
            connection = connect(path, immutable=immutable)
            ready = False
            try:
                connection.row_factory = lambda cursor, row: rows.append(row)
                ready = True
                return connection
            finally:
                if not ready:
                    connection.close()

        with patch.object(ag, "_connect_ro", side_effect=capture):
            ag.AntigravityAdapter(self.root)._doctor_probe()
        return rows

    def test_probe_missing_tables_rejects_short_or_inconsistent_wal(self):
        db = self.root / "missing.db"
        wal = self.root / "missing.db-wal"
        reader = ag.AntigravityAdapter(self.root)
        con = sqlite3.connect(db)
        try:
            con.execute("CREATE TABLE unrelated(value)")
            size, = con.execute("PRAGMA page_size").fetchone()
            self.assertEqual(con.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        finally:
            con.close()
        self.assertEqual(db.read_bytes()[18:20], b"\x02\x02")
        magic = b"\x37\x7f\x06\x82"
        version = (3007000).to_bytes(4, "big")
        page = size.to_bytes(4, "big")
        frame = bytes(20 + 24 + size)
        for case, data in (
            ("one byte", b"x"),
            ("short frame", magic + version + page + frame[:-1]),
            ("full-sized zero body", magic + version + page + frame),
            ("magic", b"junk" + version + page + frame),
            ("version", magic + bytes(4) + page + frame),
            ("page size", magic + version + bytes(4) + frame),
        ):
            with self.subTest(case=case):
                wal.write_bytes(data)
                with self.assertRaises(AdapterError):
                    reader._doctor_probe()
                self.assertEqual(self._doctor_status(), "WARN")

    def test_probe_rejects_corruption_in_real_wal_header_and_first_frame(self):
        db = self.root / "missing.db"
        wal = self.root / "missing.db-wal"
        con = sqlite3.connect(db)
        try:
            self.assertEqual(con.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("CREATE TABLE unrelated(value)")
            con.commit()
            original = wal.read_bytes()
        finally:
            con.close()

        # Mutate only a detached copy, after the SQLite writer has closed.
        wal.write_bytes(original)
        self.assertEqual(self._doctor_status(), "OK")
        for case, offset in (
            ("header checksum", 24), ("frame salt", 40),
            ("frame checksum", 48), ("page content", 56),
        ):
            with self.subTest(case=case):
                damaged = bytearray(original)
                damaged[offset] ^= 1
                wal.write_bytes(damaged)
                self.assertEqual(self._doctor_status(), "WARN")

    def test_probe_non_wal_database_rejects_even_a_full_sized_fake_wal(self):
        db = self.root / "rollback.db"
        con = sqlite3.connect(db)
        try:
            con.execute("PRAGMA journal_mode=DELETE").fetchone()
            con.execute("CREATE TABLE unrelated(value)")
            size, = con.execute("PRAGMA page_size").fetchone()
        finally:
            con.close()
        self.assertEqual(db.read_bytes()[18:20], b"\x01\x01")
        wal = self.root / "rollback.db-wal"
        wal.write_bytes(b"\x37\x7f\x06\x83" + (3007000).to_bytes(4, "big")
                        + size.to_bytes(4, "big") + bytes(20 + 24 + size))
        with self.assertRaises(AdapterError):
            ag.AntigravityAdapter(self.root)._doctor_probe()
        self.assertEqual(self._doctor_status(), "WARN")

    def test_probe_uncheckpointed_schema_is_inconclusive(self):
        db = self.root / "live.db"
        reader = ag.AntigravityAdapter(self.root)
        con = sqlite3.connect(db)
        try:
            con.execute("PRAGMA journal_mode=WAL").fetchone()
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.executescript("""
                CREATE TABLE steps(idx INTEGER, metadata BLOB);
                CREATE TABLE gen_metadata(idx INTEGER, data BLOB);
            """)
            checkpoint = ag._connect_ro(db, immutable=True)
            try:
                self.assertTrue(ag._has_plausible_wal(checkpoint, db))
                self.assertEqual(checkpoint.execute("SELECT name FROM sqlite_master").fetchall(), [])
            finally:
                checkpoint.close()
            reader._doctor_probe()
            self.assertEqual(self._doctor_status(), "OK")
        finally:
            con.close()
        (self.root / "live.db-wal").touch()
        with patch.object(ag, "_connect_ro", side_effect=sqlite3.DatabaseError("bad")):
            with self.assertRaises(AdapterError):
                reader._doctor_probe()

    def test_probe_retries_and_closes_after_either_query(self):
        for i in range(3):
            (self.root / f"{i}.db").touch()
        bad, good = Mock(), Mock()
        bad.execute.side_effect = [Mock(), sqlite3.DatabaseError("missing table")]
        with patch.object(ag, "_connect_ro", side_effect=[bad, good]) as connect:
            ag.AntigravityAdapter(self.root)._doctor_probe()
        self.assertEqual(connect.call_count, 2)
        for con in (bad, good):
            con.close.assert_called_once_with()
        queries = [
            "SELECT 1 FROM sqlite_master LIMIT 1",
            "SELECT typeof(idx), typeof(metadata) FROM steps LIMIT 1",
            "SELECT typeof(idx), typeof(data) FROM gen_metadata LIMIT 1",
        ]
        self.assertEqual([c.args[0] for c in bad.execute.call_args_list], queries[:2])
        self.assertEqual([c.args[0] for c in good.execute.call_args_list], queries)


class ReadOnlyTests(TempStore):
    def test_unresolved_plugin_annotations_are_not_evaluated(self):
        class Plugin:
            name = "legacy"

            def available(self):
                return True

            if sys.version_info >= (3, 14):
                def sessions(self, since: UnresolvedType):
                    return iter([since])
            else:
                def sessions(self, since: "UnresolvedType"):
                    return iter([since])

        plugin = Plugin()
        for disabled in ("", "1"):
            with (self.subTest(disabled=disabled),
                  patch.dict(os.environ, {"ATB_NO_CACHE": disabled}),
                  patch.object(adapters, "load_adapters", return_value=adapters.LoaderState([plugin]))):
                self.assertEqual(list(adapters.iter_sessions(plugin, SINCE, cache.open_cache())),
                                 [SINCE])
                check, = doctor._check_adapters()
                self.assertEqual(check["status"], "OK")

    def test_dynamic_plugin_probe_cannot_bypass_sessions(self):
        lookups = []

        class Plugin:
            name = "antigravity"

            def available(self):
                return True

            def __getattr__(self, name):
                lookups.append(name)
                return lambda: None

            def sessions(self, since):
                raise AdapterError("unreadable plugin store")

        with patch.object(adapters, "load_adapters", return_value=adapters.LoaderState([Plugin()])):
            check, = doctor._check_adapters()
        self.assertEqual(check["status"], "WARN")
        self.assertIn("unreadable plugin store", check["message"])
        self.assertNotIn("_doctor_probe", lookups)

    def test_cache_miss_hit_mutations_and_prune_never_write(self):
        source = self.root / "source"
        source.touch()
        st = source.stat()
        meta = cache.encode_meta(session_id="fixture")
        ro = cache.open_cache(read_only=True)
        self.assertTrue(ro.read_only)
        self.assertIsNone(ro.get("demo", source, st))
        record = ro.put("demo", source, st, meta)
        self.assertFalse(record.dirty)
        self.assertIs(ro.get("demo", source, st), record)
        ro.finish()
        self.assertFalse(self.directory.exists())

        writer = cache.ParseCache(self.directory)
        writer.put("demo", source, st, meta)
        writer.put("demo", self.root / "stale", st, meta)
        writer.finish()

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.directory.iterdir()}

        before = snapshot()
        self.assertEqual(len(before), 2)
        ro = cache.ParseCache(self.directory, read_only=True)
        hit = ro.get("demo", source, st)
        self.assertEqual(hit.meta["id"], "fixture")
        ro.set_usage(hit, {"total": 3})
        self.assertFalse(hit.dirty)
        events = [SessionEvent(SINCE, "read", None)]
        ro.set_events(hit, events)
        self.assertFalse(hit.dirty)
        self.assertEqual(ro.decode_events(hit), events)
        self.assertEqual(hit.usage, {"total": 3})
        ro.put("demo", self.root / "new", st, meta)
        ro.mark_adapter_complete("demo")
        hit.dirty = True  # flush must be inert even with a dirty handle
        with (patch.object(Path, "iterdir", side_effect=AssertionError("listed cache")),
              patch.object(cache, "_atomic_write_json", side_effect=AssertionError("write"))):
            ro.flush(only=hit)
            ro.flush()
            self.assertEqual(ro.prune(), 0)
            with patch.object(ro, "flush") as flush, patch.object(ro, "prune") as prune:
                ro.finish()
                flush.assert_not_called()
                prune.assert_not_called()
        self.assertEqual(snapshot(), before)

    def test_run_doctor_uses_lazy_probe_and_read_only_cache(self):
        observed = []

        def sessions(since, *, cache):
            observed.append(cache)
            cache.put("test", self.root, self.root.stat(), {
                "id": "x", "cwd": "", "branch": "", "started_at": None,
                "last_active_at": None, "pending_user_turn": False,
                "model": "", "last_message": "",
            })
            cache.finish()
            return iter(())

        state = adapters.LoaderState([
            adapters.LazyAdapter("antigravity"),
            SimpleNamespace(name="test", available=lambda: True, sessions=sessions),
        ])
        with (patch.dict(os.environ, {"ATB_ANTIGRAVITY_DIR": str(self.root)}),
              patch.object(adapters, "load_adapters", return_value=state),
              patch.object(ag.AntigravityAdapter, "_doctor_probe", autospec=True) as probe,
              patch.object(ag.AntigravityAdapter, "sessions") as read):
            result, _ = doctor.run_doctor(self.root)
        probe.assert_called_once_with(state.adapters[0]._instance)
        read.assert_not_called()
        self.assertEqual([item["status"] for item in result["checks"]
                          if item["name"].startswith("adapter:")], ["OK", "OK"])
        self.assertTrue(observed[0].read_only)
        self.assertFalse(self.directory.exists())

    def test_legacy_plugin_internal_type_error_and_unavailable_lazy_reader(self):
        called = []

        def legacy(since):
            called.append("legacy")
            return iter(())

        def broken(since, *, cache):
            called.append(cache.read_only)
            raise TypeError("internal failure")

        unavailable = adapters.LazyAdapter("antigravity")
        state = adapters.LoaderState([
            SimpleNamespace(name="legacy", available=lambda: True, sessions=legacy),
            SimpleNamespace(name="broken", available=lambda: True, sessions=broken),
            unavailable,
        ])
        with (patch.object(adapters, "load_adapters", return_value=state),
              patch.object(unavailable, "available", return_value=False)):
            checks = doctor._check_adapters()
        self.assertEqual([item["status"] for item in checks], ["OK", "WARN", "INFO"])
        self.assertIn("TypeError: internal failure", checks[1]["message"])
        self.assertEqual(called, ["legacy", True])
        self.assertIsNone(unavailable._instance)

    def test_plugin_wrappers_required_cache_and_public_probes(self):
        calls = []

        def legacy(since):
            calls.append("legacy")
            return iter(())

        def wrapper(since, **options):
            return legacy(since, **options)

        def required(since, *, cache):
            calls.append(None if cache is None else cache.read_only)
            return iter(())

        def broken(since, **options):
            calls.append("broken")
            raise TypeError("internal failure")

        state = adapters.LoaderState([
            SimpleNamespace(name="forward", available=lambda: True, sessions=wrapper,
                            probe=lambda key: True),
            SimpleNamespace(name="required", available=lambda: True, sessions=required),
            SimpleNamespace(name="broken", available=lambda: True, sessions=broken,
                            probe=lambda: False),
        ])
        for disabled in ("", "1"):
            with (self.subTest(disabled=disabled),
                  patch.dict(os.environ, {"ATB_NO_CACHE": disabled}),
                  patch.object(adapters, "load_adapters", return_value=state)):
                calls.clear()
                checks = doctor._check_adapters()
                self.assertEqual([c["status"] for c in checks], ["OK", "OK", "WARN"])
                self.assertIn("TypeError: internal failure", checks[2]["message"])
                self.assertEqual(calls, ["legacy", None if disabled else True, "broken"])
                calls.clear()
                _, entries = sessions.collect_sessions(SINCE, None)
                self.assertEqual([e["error"] for e in entries],
                                 [None, None, "TypeError: internal failure"])
                self.assertEqual(calls, ["legacy", None if disabled else False, "broken"])

    @unittest.skipUnless(os.name == "posix", "raw byte filenames require POSIX")
    def test_surrogate_escape_filename_in_read_only_doctor(self):
        reader = CodexAdapter(self.root)
        reader.store().mkdir()
        path = reader.store() / Path(os.fsdecode(b"rollout-\xff.jsonl"))
        target = path
        if sys.platform == "darwin":
            # APFS rejects 0xff. Supply the same DirEntry result as on Linux,
            # backing only stat and open with an encodable file.
            target = self.root / "backing"

            class RawPath(type(path)):
                def stat(self, **kwargs):
                    return target.stat(**kwargs)

                def open(self, *args, **kwargs):
                    return target.open(*args, **kwargs)

            self.enterContext(patch("agent_taskboard.adapters.codex.session_files",
                                    return_value=[RawPath(path)]))
        target.write_text(json.dumps({
            "type": "session_meta", "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": {"session_id": "raw"},
        }), encoding="utf-8")
        for name in (str(path), "rollout-正常.jsonl"):
            digest = hashlib.sha256(b"codex\0" + os.fsencode(name)).hexdigest()[:32]
            self.assertEqual(cache._cache_filename("codex", name), f"codex__{digest}.json")
        ro = cache.ParseCache(self.directory, read_only=True)
        self.assertEqual([s.id for s in reader.sessions(SINCE, cache=ro)], ["raw"])
        with patch.object(adapters, "load_adapters", return_value=adapters.LoaderState([reader])):
            check, = doctor._check_adapters()
        self.assertEqual(check["status"], "OK")
        self.assertFalse(self.directory.exists())

    def test_startup_limits(self):
        startup = doctor._startup_modules()
        self.assertEqual(startup["cli_parser"], 6)
        self.assertEqual(startup["mcp_server"], 3)
        self.assertEqual(startup["mcp_scan"], 3)
        self.assertLessEqual(startup["top_tui"], 13)
        self.assertLessEqual(startup["adapters_load"], 4)
        self.assertIs(startup["sqlite3_loaded"], False)


class DiscoveryTests(TempStore):
    def test_claude_unreadable_transcript_keeps_both_siblings(self):
        reader = ClaudeCodeAdapter(self.root)
        store = reader.store()
        store.mkdir()
        for name in ("a", "b", "c"):
            (store / f"{name}.jsonl").write_text(json.dumps({"timestamp": TIME}), encoding="utf-8")
        original = Path.open
        denied = []

        def open_file(path, *args, **kwargs):
            if path == store / "b.jsonl":
                denied.append(path)
                raise PermissionError("denied")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", open_file):
            self.assertEqual([row.id for row in reader.sessions(SINCE)], ["a", "c"])
        self.assertEqual(denied, [store / "b.jsonl"])

    def test_claude_unreadable_root_raises(self):
        reader = ClaudeCodeAdapter(self.root)
        reader.store().mkdir()
        with patch.object(os, "scandir", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(AdapterError, "denied"):
                list(reader.sessions(SINCE))

    def test_claude_partial_or_malformed_first_line_keeps_both_siblings(self):
        reader = ClaudeCodeAdapter(self.root)
        store = reader.store()
        store.mkdir()
        line = json.dumps({"type": "user", "timestamp": TIME})
        for name in ("a", "c"):
            (store / f"{name}.jsonl").write_text(line, encoding="utf-8")
        for invalid in (line[:-1].encode(), b"{bad json}", b'{"x":' + b'1' * 5000):
            with self.subTest(prefix=invalid[:16]):
                (store / "b.jsonl").write_bytes(invalid)
                self.assertEqual([row.id for row in reader.sessions(SINCE)], ["a", "c"])
        valid_usage = json.dumps({
            "type": "assistant",
            "timestamp": TIME,
            "requestId": "req-1",
            "message": {
                "id": "msg-1",
                "model": "claude-sonnet-4",
                "usage": {"input_tokens": 12, "output_tokens": 3},
                "content": [{"type": "text", "text": "ok"}],
            },
        }).encode()
        oversized_usage = (
            b'{"type":"assistant","timestamp":"2026-11-30T12:01:00Z",'
            b'"message":{"id":"msg-2","usage":{"input_tokens":' + b"9" * 5000 + b"}}}"
        )
        (store / "b.jsonl").write_bytes(valid_usage + b"\n" + oversized_usage + b"\n")
        by_id = {row.id: row for row in reader.sessions(SINCE)}
        self.assertEqual(sorted(by_id), ["a", "b", "c"])
        self.assertEqual(by_id["b"].resolved_usage(), {"input": 12, "output": 3, "total": 15})
        self.assertEqual(len(by_id["b"].resolved_events()), 1)

    def test_gemini_missing_store_returns_empty(self):
        root = self.root / "nonexistent"
        self.assertEqual(list(GeminiCliAdapter(root=root).sessions(SINCE)), [])
        root.mkdir()
        (root / "tmp").touch()
        self.assertEqual(list(GeminiCliAdapter(root=root).sessions(SINCE)), [])

    def test_bad_entry_does_not_hide_healthy_siblings(self):
        for reader, prefix in ((ClaudeCodeAdapter(self.root), ""),
                               (CodexAdapter(self.root), "rollout-")):
            store = reader.store()
            store.mkdir()
            for name in ("a", "c"):
                (store / f"{prefix}{name}.jsonl").write_text(json.dumps({
                    "type": "session_meta", "timestamp": TIME, "payload": {"session_id": name},
                }), encoding="utf-8")
            with os.scandir(store) as stream:
                a, c = sorted(stream, key=lambda e: e.name)
            for failure in (OSError(errno.ELOOP, "symlink loop"), PermissionError("denied")):
                for operation in ("is_dir", "is_file", "is_junction"):
                    bad = SimpleNamespace(name=f"{prefix}b.jsonl", is_file=Mock(),
                                          is_dir=Mock(return_value=operation == "is_junction"))
                    setattr(bad, operation, Mock(side_effect=failure))
                    with (self.subTest(adapter=reader.name, error=failure, operation=operation),
                          patch.object(os, "scandir", return_value=nullcontext([a, bad, c]))):
                        self.assertEqual([s.id for s in reader.sessions(SINCE)], ["a", "c"])
                        getattr(bad, operation).assert_called_once()

    def test_stream_error_keeps_previous_entries_and_queued_directories(self):
        folder = self.root / "nested"
        folder.mkdir()
        top = self.root / "top.jsonl"
        child = folder / "child.jsonl"
        top.touch()
        child.touch()
        scan = os.scandir

        def interrupted():
            with scan(self.root) as stream:
                yield from stream
            raise PermissionError("stream interrupted")

        def open_dir(path):
            return nullcontext(interrupted()) if Path(path) == self.root else scan(path)

        with patch.object(os, "scandir", side_effect=open_dir):
            self.assertEqual(_files.session_files(self.root, "*.jsonl"), [child, top])

    def test_windows_junction_and_reparse_point_are_excluded(self):
        junction = SimpleNamespace(name="unsafe", path=str(self.root / "unsafe"),
                                   is_dir=Mock(return_value=True), is_junction=lambda: True)
        with patch.object(os, "scandir", return_value=nullcontext([junction])) as scan:
            self.assertEqual(_files.session_files(self.root, "*"), [])
            scan.assert_called_once()
        del junction.is_junction
        junction.stat = Mock(return_value=SimpleNamespace(st_file_attributes=0x410))
        with patch.object(os, "name", "nt"):
            self.assertTrue(_files._is_junction(junction))
            junction.stat.assert_called_once_with(follow_symlinks=False)
            junction.stat.return_value.st_file_attributes = 0x10
            self.assertFalse(_files._is_junction(junction))

    def test_ancestor_cycle_uses_inode_or_real_path(self):
        ancestor = self.root / "nested" / ".."
        (self.root / "nested").mkdir()
        entry = SimpleNamespace(name="loop", path=str(ancestor),
                                is_dir=Mock(return_value=True), is_junction=lambda: False)
        for ino in (123, 0):
            st = SimpleNamespace(st_dev=1, st_ino=ino)
            with (self.subTest(inode=ino), patch.object(os, "stat", return_value=st),
                  patch.object(os, "scandir", side_effect=[
                      nullcontext([entry]), AssertionError("visited an ancestor twice")
                  ]) as scan):
                self.assertEqual(_files.session_files(self.root, "*.jsonl"), [])
                scan.assert_called_once()

    def test_gemini_terminal_link_and_inaccessible_scratch(self):
        store = self.root / "tmp"
        for name in ("healthy", "denied", "junction", "external"):
            folder = (self.root if name == "external" else store) / name / "chats"
            folder.mkdir(parents=True)
            (folder / "session-a.json").write_text(json.dumps({
                "sessionId": name, "lastUpdated": TIME,
            }), encoding="utf-8")
        (store / "linked").mkdir()
        self.link(store / "linked" / "chats", self.root / "external" / "chats")
        self.link(store / "scratch-link", self.root / "external")
        scan = os.scandir

        def open_dir(path):
            if Path(path) == store / "denied" / "chats":
                raise PermissionError("denied")
            return scan(path)

        with (patch.object(os, "scandir", side_effect=open_dir),
              patch("agent_taskboard.adapters.gemini_cli._is_junction",
                    side_effect=lambda e: e.name == "junction")):
            rows = list(GeminiCliAdapter(self.root).sessions(SINCE))
        self.assertEqual([s.id for s in rows], ["healthy", "external"])

    def test_gemini_direct_and_scratch_only(self):
        store = self.root / "tmp"
        for name in ("scratch", "", "scratch/node_modules/pkg"):
            folder = store / name / "chats"
            folder.mkdir(parents=True)
            (folder / "session-a.json").write_text(json.dumps({
                "sessionId": name or "direct", "lastUpdated": TIME,
            }), encoding="utf-8")
        reader = GeminiCliAdapter(self.root)
        with patch.object(os, "scandir", wraps=os.scandir) as scan:
            self.assertEqual([s.id for s in reader.sessions(SINCE)], ["direct", "scratch"])
        self.assertFalse(any("node_modules" in Path(c.args[0]).parts for c in scan.call_args_list))
        with patch.object(os, "scandir", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(AdapterError, "denied"):
                list(reader.sessions(SINCE))

    def test_claude_prunes_before_descent(self):
        store = self.root / "projects"
        for name in ("z.jsonl", "a/b.jsonl", "other/subagents/skip.jsonl"):
            path = store / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"timestamp": TIME}), encoding="utf-8")
        with patch.object(os, "scandir", wraps=os.scandir) as scan:
            ids = [s.id for s in ClaudeCodeAdapter(self.root).sessions(SINCE)]
        self.assertEqual(ids, ["b", "z"])
        self.assertFalse(any("subagents" in Path(c.args[0]).parts for c in scan.call_args_list))

    def test_directory_links_are_not_walked(self):
        self.directory.mkdir()
        for reader, name in ((ClaudeCodeAdapter(self.root), "projects"),
                             (CodexAdapter(self.root), "sessions")):
            store = self.root / name
            store.mkdir()
            self.link(store / "alias", self.directory)
            with patch.object(os, "scandir", wraps=os.scandir) as scan:
                self.assertEqual(list(reader.sessions(SINCE)), [])
            self.assertEqual([Path(c.args[0]) for c in scan.call_args_list], [store])

    def test_codex_zero_inode_distinguishes_files_and_deduplicates_paths(self):
        reader = CodexAdapter(self.root)
        store = reader.store()
        store.mkdir()
        for name in ("b", "a"):
            (store / f"rollout-{name}.jsonl").write_text(json.dumps({
                "type": "session_meta", "timestamp": TIME, "payload": {"session_id": name},
            }), encoding="utf-8")
        stat = Path.stat

        def zero_inode(path, *args, **kwargs):
            st = stat(path, *args, **kwargs)
            if path.name.startswith("rollout-"):
                return SimpleNamespace(st_dev=st.st_dev, st_ino=0, st_mtime=st.st_mtime,
                                       st_size=st.st_size, st_mtime_ns=st.st_mtime_ns)
            return st

        with (patch.object(Path, "stat", zero_inode),
              patch.object(reader, "_stores", return_value=[store, store])):
            self.assertEqual([s.id for s in reader.sessions(SINCE)], ["a", "b"])
