"""OpenCode read plans, event parity and per-session cache isolation."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

from agent_taskboard import adapters, cache as cache_mod, config, doctor, export, sessions
from agent_taskboard.adapters import opencode
from agent_taskboard.adapters.base import AdapterError
from agent_taskboard.cache import ParseCache, _cache_filename, open_cache

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SCHEMA = """
CREATE TABLE session_v2 (
    id TEXT PRIMARY KEY, directory TEXT, title TEXT, model TEXT,
    time_created INTEGER, time_updated INTEGER, time_busy INTEGER,
    time_idle INTEGER, time_archived INTEGER, tokens_input INTEGER,
    tokens_output INTEGER, tokens_reasoning INTEGER, tokens_cache_read INTEGER,
    tokens_cache_write INTEGER
);
CREATE TABLE session_message (
    id TEXT PRIMARY KEY, session_id TEXT, type TEXT, time_created INTEGER,
    time_updated INTEGER, data TEXT
);
CREATE INDEX session_message_session_time_created_id_idx
    ON session_message(session_id, time_created, id);
CREATE TABLE session_part (
    message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT,
    time_created INTEGER, time_updated INTEGER, data TEXT,
    PRIMARY KEY(message_id, ordinal)
);
CREATE INDEX session_part_session_message_idx
    ON session_part(session_id, message_id, ordinal);
INSERT INTO session_v2 VALUES
    ('a','/a','','model',10,2000,NULL,NULL,NULL,1,2,3,4,5),
    ('b','/b','','model',10,1000,NULL,NULL,NULL,1,2,3,4,5);
INSERT INTO session_message VALUES
    ('m0','a','user',10,10,'{"text":"older"}'),
    ('m1','a','assistant',20,20,'{"tokens":{"output":3}}'),
    ('m2','b','user',15,15,'{"content":[{"type":"text","text":"inline"}]}');
INSERT INTO session_part VALUES
    ('m1','a',1,'text',25,25,'{"type":"text","text":"answer"}'),
    ('m2','b',1,'text',25,25,'{"type":"text","text":"ignored"}');
"""


class OpenCodeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"ATB_NO_CACHE": ""}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cache_dir = root / "cache"
        store = root / ("store # % 数据" + ("?" if os.name != "nt" else ""))
        store.mkdir()
        self.adapter = opencode.OpenCodeAdapter(store)
        self.db = self.adapter.db_path()
        self.execute(SCHEMA)

    def execute(self, sql):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.executescript(sql)

    def read(self, cache=None, since=EPOCH):
        return {s.id: s for s in self.adapter.sessions(since, cache=cache)}

    def populate(self):
        cache = ParseCache(self.cache_dir)
        rows = self.read(cache)
        for session in rows.values():
            session.resolved_events()
        cache.finish()
        return rows

    def entry(self, sid):
        return self.cache_dir / _cache_filename("opencode", f"{self.db.resolve()}\0{sid}")

    def test_paging_priority_and_malformed_json(self):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.executemany(
                "INSERT INTO session_message VALUES (?, 'a', ?, ?, 0, ?)",
                [(f"tail{i}", kind, 50 + i,
                  '{"text":"internal"}' if kind != "assistant" else ("{" if i % 2 else "{}"))
                 for i, kind in enumerate(["synthetic", "system", "compaction", "assistant",
                                           "assistant"] * 5)],
            )
            writer.commit()
        self.execute("""
            INSERT INTO session_part VALUES
                ('m1','a',2,'text',30,30,'not-json'),
                ('m1','a',3,'text',32,32,'{"text":"  "}'),
                ('m1','a',4,'reasoning',33,33,'{"text":"secret"}');
        """)
        rows = self.read()
        self.assertEqual((rows["a"].last_message, rows["a"].last_message_role),
                         ("answer", "assistant"))
        self.assertEqual((rows["b"].last_message, rows["b"].last_message_role),
                         ("inline", "user"))
        self.execute("DROP TABLE session_part")
        a = self.populate()["a"]
        self.assertEqual((a.last_message, a.last_message_role), ("older", "user"))
        self.assertEqual(a.events[1].usage["output"], 3)

    def test_summary_is_conversational_as_in_head(self):
        self.assertEqual(opencode._NON_CONVERSATION_TYPES, {
            "system", "synthetic", "idle", "compaction", "model-switched",
        })
        self.execute("""
            INSERT INTO session_message VALUES
                ('m3','a','summary',30,30,'{"text":"recap"}');
        """)
        for a in (self.populate()["a"], self.populate()["a"]):
            self.assertEqual((a.last_message, a.last_message_role), ("recap", ""))
            self.assertEqual(a.events[-1].evidence, "recap")

    def test_mixed_storage_classes_for_both_part_sort_keys(self):
        self.execute("""
            DROP TABLE session_part;
            CREATE TABLE session_part (message_id, session_id, ordinal, time_created, data);
        """)
        values = [None, -1, 0.5, "alpha", b"blob"]
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany(
                "INSERT INTO session_part VALUES ('m1','a',?,?,?)",
                [(ordinal, created, json.dumps({"type": "text", "text": f"{i}{j}"}))
                 for i, ordinal in reversed(list(enumerate(values)))
                 for j, created in reversed(list(enumerate(values)))],
            )
            db.commit()
        expected = " ".join(f"{i}{j}" for i in range(5) for j in range(5))
        for a in (self.populate()["a"], self.populate()["a"]):
            self.assertEqual(a.last_message, "44")
            self.assertEqual(a.events[-1].evidence, expected)
        self.assertEqual(opencode._sqlite_sort_key(float("nan")), (0, 1))
        self.assertEqual(opencode._sqlite_sort_key(bytearray(b"a")), (3, b"a"))

    def test_legacy_parts_require_explicit_text(self):
        self.execute("""
            DROP TABLE session_part;
            CREATE TABLE session_part (message_id, session_id, ordinal, data);
            INSERT INTO session_part VALUES ('m1','a',0,'{"type":"text","text":"public"}');
        """)
        with closing(sqlite3.connect(self.db)) as db:
            for i, kind in enumerate(("reasoning", "tool", "tool-call", "tool-result",
                                      "unknown", None), 1):
                part = {"text": "internal"}
                if kind:
                    part["type"] = kind
                db.execute("INSERT INTO session_part VALUES ('m1','a',?,?)",
                           (i, json.dumps(part)))
            db.commit()
        for a in (self.populate()["a"], self.populate()["a"]):
            self.assertEqual(a.last_message, "public")
            self.assertEqual(a.events[-1].evidence, "public")
            self.assertNotIn(b"internal", self.entry("a").read_bytes())

    def test_discriminator_conflict_with_sql_text(self):
        self.execute("""
            INSERT INTO session_part VALUES
                ('m1','a',2,'text',30,30,'{"type":"reasoning","text":"internal"}');
        """)
        self.assertEqual(self.populate()["a"].last_message, "answer")
        self.assertNotIn(b"internal", self.entry("a").read_bytes())

    def test_minimal_part_columns_and_duplicate_ordinals(self):
        for columns, expected, latest in [
            ("ordinal, time_created", "low first second last", "last"),
            ("ordinal", "low last first second", "last"),
            ("time_created", "first second last low", "low"),
            ("", "last first low second", "last"),
        ]:
            with self.subTest(columns=columns):
                suffix = ", " + columns if columns else ""
                self.execute(f"""
                    DROP TABLE session_part;
                    CREATE TABLE session_part (message_id, session_id, type, data{suffix});
                """)
                with closing(sqlite3.connect(self.db)) as writer:
                    for text, ordinal, created in [
                        ("last", 2, 3), ("first", 2, 1), ("low", 1, 5), ("second", 2, 1),
                    ]:
                        values = ["m1", "a", "text", json.dumps({"type": "text", "text": text})]
                        if "ordinal" in columns:
                            values.append(ordinal)
                        if "time_created" in columns:
                            values.append(created)
                        writer.execute(f"INSERT INTO session_part VALUES ({','.join('?' * len(values))})",
                                       values)
                    writer.commit()
                a = self.read()["a"]
                self.assertEqual(a.last_message, latest)
                self.assertEqual([e.evidence for e in a.resolved_events()], ["older", expected])

    def test_actual_query_plans_and_bounded_candidates(self):
        self.execute("""
            INSERT INTO session_message VALUES ('m3','a','assistant',30,30,'{}');
        """)
        traces = []
        opened = []
        connect = sqlite3.connect

        def traced(database, **kwargs):
            self.assertEqual(database, self.db.as_uri() + "?mode=ro")
            self.assertTrue(kwargs["uri"])
            db = connect(database, **kwargs)
            try:
                opened.append(db)
                traces.append([])
                db.set_trace_callback(traces[-1].append)
            except BaseException:
                db.close()
                raise
            return db

        with patch.object(sqlite3, "connect", side_effect=traced):
            a = self.read(ParseCache(self.cache_dir))["a"]
            self.assertEqual(a.last_message, "answer")
            self.assertEqual(a.resolved_events()[1].evidence, "answer")
        self.assertEqual(len(opened), 2)
        for db, statements in zip(opened, traces):
            self.assertEqual(statements[0], "PRAGMA query_only = 1")
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")

        def plan(sql):
            with opencode._reader(self.db) as db:
                details = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql))
            self.assertNotIn("TEMP B-TREE", details)
            self.assertIn("SEARCH", details)
            return details

        groups = [sql for sql in traces[0] if "GROUP BY" in sql]
        self.assertEqual(len(groups), 2)
        for sql in groups:
            self.assertIn("COVERING INDEX", plan(sql))
        tails = [sql for sql in traces[0] if "FROM session_message" in sql and "data" in sql]
        self.assertEqual(len(tails), 2)
        for sql in tails:
            self.assertIn("ORDER BY time_created DESC, id DESC", sql)
            self.assertNotIn("OFFSET", sql)
            self.assertIn("session_message_session_time_created_id_idx", plan(sql))
        events, = [sql for sql in traces[1] if "FROM session_message" in sql]
        self.assertIn("ORDER BY time_created ASC, id ASC", events)
        self.assertIn("session_message_session_time_created_id_idx", plan(events))
        tails = [sql for sql in traces[0] if "FROM session_part" in sql and "data" in sql]
        self.assertEqual(len(tails), 1)
        self.assertIn("message_id IN ('m3','m1')", tails[0])
        plan(tails[0])
        parts, = [sql for sql in traces[1] if "FROM session_part" in sql]
        self.assertIn("session_part_session_message_idx", plan(parts))

    def test_single_cursor_for_long_tail_and_equal_timestamps(self):
        self.execute("""
            INSERT INTO session_message VALUES
                ('z','a','user',30,30,'{"text":"last"}'),
                ('x','a','assistant',30,30,'{"text":"first"}');
        """)
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany(
                "INSERT INTO session_message VALUES (?, 'a', 'system', 40, 40, '{}')",
                [(f"sys{i}",) for i in range(2000)],
            )
            db.commit()
        batches = []
        closed = []

        class Cursor(sqlite3.Cursor):
            def fetchmany(self, size):
                batches.append(size)
                return super().fetchmany(size)

            def close(self):
                closed.append(self)
                super().close()

        class Connection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                return self.cursor(factory=Cursor).execute(sql, parameters)

        statements = []
        with closing(sqlite3.connect(opencode._sqlite_uri(self.db), uri=True,
                                     factory=Connection)) as db:
            db.execute("PRAGMA query_only = 1")
            db.set_trace_callback(statements.append)
            self.assertEqual(self.adapter._last_message(db, "a", set()), ("last", "user"))
        self.assertEqual(len(statements), 1)
        self.assertNotIn("OFFSET", statements[0])
        self.assertEqual(batches, [8] * 251)
        self.assertEqual(len(closed), 1)
        self.assertEqual([e.evidence for e in self.read()["a"].resolved_events()][-2:],
                         ["first", "last"])

    def test_lazy_warm_events_and_metadata(self):
        cold = self.populate()
        cache = ParseCache(self.cache_dir)
        statements = []
        connect = sqlite3.connect

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            try:
                db.set_trace_callback(statements.append)
            except BaseException:
                db.close()
                raise
            return db

        with (patch.object(self.adapter, "_attach_last_messages", side_effect=AssertionError),
              patch.object(self.adapter, "_events_for", side_effect=AssertionError),
              patch.object(cache, "decode_events", wraps=cache.decode_events) as decode,
              patch.object(cache_mod, "_atomic_write_json", wraps=cache_mod._atomic_write_json) as write,
              patch.object(sqlite3, "connect", side_effect=traced) as opens):
            warm = self.read(cache)
            decode.assert_not_called()
            self.assertEqual(sum(sql.lstrip().startswith("SELECT") for sql in statements), 3)
            statements.clear()
            for session in warm.values():
                session.resolved_events()
            cache.finish()
            self.assertEqual(statements, [])
            write.assert_not_called()
            self.assertEqual(decode.call_count, 2)
            self.assertEqual(opens.call_count, 1)
            self.assertEqual(warm, cold)
        self.assertEqual(len(list(self.cache_dir.glob("*.json"))), 2)

    def test_lazy_load_after_metadata_flush_and_failed_read(self):
        cache = ParseCache(self.cache_dir)
        rows = self.read(cache)
        cache.flush()
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(rows["b"].resolved_events(), [])
        self.assertEqual(rows["a"].resolved_events()[1].evidence, "answer")
        # A late load should persist even without a second caller-owned flush.
        warm = self.read(ParseCache(self.cache_dir))
        with patch.object(self.adapter, "_events_for", wraps=self.adapter._events_for) as read:
            self.assertEqual(warm["a"].resolved_events(), rows["a"].events)
            self.assertEqual(warm["b"].resolved_events()[0].evidence, "inline")
            self.assertEqual([call.args[0] for call in read.call_args_list], ["b"])

    def test_empty_results_are_cacheable(self):
        self.execute("DELETE FROM session_message; DELETE FROM session_part;")
        rows = self.populate()
        self.assertEqual(rows["a"].events, [])
        self.assertEqual(rows["b"].last_message, "")
        with (patch.object(self.adapter, "_attach_last_messages", side_effect=AssertionError),
              patch.object(self.adapter, "_events_for", side_effect=AssertionError)):
            self.assertEqual(self.populate(), rows)

    def assert_only_a_missed(self, *, revalidated=False):
        with (patch.object(self.adapter, "_attach_last_messages",
                           wraps=self.adapter._attach_last_messages) as attach,
              patch.object(self.adapter, "_events_for", wraps=self.adapter._events_for) as events):
            rows = self.populate()
            if revalidated:
                attach.assert_not_called()  # Reuse the freshly read tail.
            else:
                attach.assert_called_once()
                self.assertEqual([s.id for s in attach.call_args.args[1]], ["a"])
            self.assertEqual([call.args[0] for call in events.call_args_list], ["a"])
            self.assertEqual(rows["b"].events[0].evidence, "inline")
            return rows["a"]

    def test_independent_changes_in_wal(self):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            self.populate()
            before = self.db.stat().st_mtime_ns
            writer.executescript("UPDATE session_v2 SET tokens_reasoning=9 WHERE id='a';")
            self.assertEqual(self.assert_only_a_missed().usage["output"], 11)
            writer.executescript("""
                INSERT INTO session_part VALUES
                    ('m1','a',2,'text',40,40,'{"type":"text","text":"new part"}');
            """)
            self.assertEqual(self.assert_only_a_missed().last_message, "new part")
            writer.executescript("""
                INSERT INTO session_message VALUES ('m4','a','user',50,50,'{"text":"turn"}');
            """)
            self.assertEqual(self.assert_only_a_missed().last_message, "turn")
            self.assertEqual(self.db.stat().st_mtime_ns, before)
            self.assertGreater(Path(str(self.db) + "-wal").stat().st_size, 0)

    def test_in_place_edits_without_counter_or_timestamp_changes(self):
        self.populate()
        self.execute("""UPDATE session_part SET data='{"type":"text","text":"edited"}'
                        WHERE message_id='m1';""")
        self.assertEqual(self.assert_only_a_missed(revalidated=True).last_message, "edited")
        self.execute("""UPDATE session_message SET data='{"text":"other"}' WHERE id='m0';""")
        # A metadata-only run must not mark the old events as fresh.
        cache = ParseCache(self.cache_dir)
        self.read(cache)
        cache.flush()
        rows = self.populate()
        self.assertEqual([e.evidence for e in rows["a"].events], ["other", "edited"])

    def test_wal_only_history_edit_revalidates_once_then_stays_warm(self):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            self.populate()
            before = self.db.stat().st_mtime_ns
            writer.executescript("""UPDATE session_message SET data='{"text":"other"}'
                                    WHERE id='m0';""")
            self.assertEqual(self.db.stat().st_mtime_ns, before)
            self.assertGreater(self.db.with_name("opencode.db-wal").stat().st_size, 0)
            with (patch.object(cache_mod, "_atomic_write_json",
                               wraps=cache_mod._atomic_write_json) as write,
                  patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens,
                  patch.object(self.adapter, "_events_for", wraps=self.adapter._events_for) as parse):
                a = self.populate()["a"]
                self.assertEqual(a.last_message, "answer")
                self.assertEqual([e.evidence for e in a.events], ["other", "answer"])
                self.assertEqual([call.args[0] for call in parse.call_args_list], ["a"])
                targets = [call.args[0] for call in write.call_args_list]
                self.assertIn(self.entry("a"), targets)
                self.assertEqual(len(set(targets)), len(targets))
                write.reset_mock()
                opens.reset_mock()
                parse.reset_mock()
                self.assertEqual(self.populate()["a"].events, a.events)
                self.assertEqual(opens.call_count, 1)  # Session scan only.
                parse.assert_not_called()
                write.assert_not_called()

    def test_symlink_tracks_actual_wal_and_pins_lazy_reads(self):
        actual = self.cache_dir.parent / "actual" / "database.db"
        actual.parent.mkdir()
        self.db.rename(actual)
        try:
            self.db.symlink_to(actual)
        except OSError as exc:
            if os.name == "nt":
                self.skipTest(f"symlinks unavailable: {exc}")
            raise
        with closing(sqlite3.connect(actual)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            self.populate()
            self.assertEqual(json.loads(self.entry("a").read_bytes())["path"], f"{actual}\0a")
            before = actual.stat()
            writer.executescript("""
                UPDATE session_part SET data='{"type":"text","text":"edited"}'
                WHERE message_id='m1';
                UPDATE session_message SET data='{"text":"revised"}' WHERE id='m0';
            """)
            self.assertEqual(actual.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertGreater(actual.with_name("database.db-wal").stat().st_size, 0)
            self.assertFalse(self.db.with_name("opencode.db-wal").exists())
            cache = ParseCache(self.cache_dir)
            a = self.read(cache)["a"]
            self.assertEqual(a.last_message, "edited")
            self.db.unlink()
            self.assertEqual([e.evidence for e in a.resolved_events()], ["revised", "edited"])
            cache.finish()

    def test_zero_inode_identical_stats_cannot_hide_replacement(self):
        stat = Path.stat
        original = self.db.stat()
        replacement = self.db.with_suffix(".replacement")
        shutil.copy2(self.db, replacement)
        with closing(sqlite3.connect(replacement)) as writer:
            writer.executescript("""
                UPDATE session_part SET data='{"type":"text","text":"edited"}'
                WHERE message_id='m1';
                UPDATE session_message SET data='{"text":"other"}' WHERE id='m0';
            """)
        self.assertEqual(replacement.stat().st_size, original.st_size)

        def unreliable(path, **kwargs):
            if path != self.db:
                return stat(path, **kwargs)
            return SimpleNamespace(st_mode=original.st_mode, st_dev=original.st_dev,
                                   st_ino=0, st_size=original.st_size,
                                   st_mtime_ns=original.st_mtime_ns, st_ctime_ns=original.st_ctime_ns)

        with patch.object(Path, "stat", unreliable):
            self.assertEqual(self.populate()["a"].last_message, "answer")
            replacement.replace(self.db)
            a = self.populate()["a"]
            self.assertEqual(a.last_message, "edited")
            self.assertEqual([e.evidence for e in a.events], ["other", "edited"])

    def test_replacement_with_same_size_and_time(self):
        self.populate()
        replacement = self.db.with_suffix(".replacement")
        shutil.copy2(self.db, replacement)
        replacement.replace(self.db)
        with patch.object(self.adapter, "_attach_last_messages",
                          wraps=self.adapter._attach_last_messages) as attach:
            self.populate()
            self.assertEqual({s.id for s in attach.call_args.args[1]}, {"a", "b"})

    def test_window_protection_and_full_prune(self):
        self.populate()
        other = self.cache_dir / "codex__unrelated.json"
        other.write_text("{}", encoding="utf-8")
        cache = ParseCache(self.cache_dir)
        self.assertEqual(set(self.read(cache, datetime.fromtimestamp(2, timezone.utc))), {"a"})
        cache.mark_adapter_complete("opencode")  # windowed export
        self.assertEqual(cache.prune(), 0)
        self.execute("DELETE FROM session_v2 WHERE id='b'")
        cache = ParseCache(self.cache_dir)
        self.read(cache)
        self.assertEqual(cache.prune(), 1)
        self.assertFalse(self.entry("b").exists())
        self.assertTrue(self.entry("a").exists())
        self.assertTrue(other.exists())

    def test_utf8_safe_stamps_collection_and_export(self):
        self.execute(r"""
            UPDATE session_v2 SET model=X'FF00' WHERE id='a';
            UPDATE session_message SET data='{"text":"hello \ud800"}' WHERE id='m1';
            UPDATE session_part SET data='{"type":"text","text":"part \ud800"}'
                WHERE message_id='m1';
        """)
        normalized = [opencode._stamp_value(v) for v in (
            bytearray(b"\xff"), float("inf"), float("-inf"), float("nan"), "\ud800",
        )]
        json.dumps(normalized, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.assertEqual(normalized[:2], [["bytes", "/w=="], ["float", "inf"]])
        root = self.cache_dir.parent
        with (patch.dict(os.environ, {"ATB_CACHE_DIR": str(self.cache_dir)}),
              patch.object(adapters, "load_adapters", return_value=adapters.LoaderState([self.adapter])),
              patch.object(export.gitops, "main_worktree_root", return_value=root),
              patch.object(export, "_transitions", return_value=({}, {})),
              patch.object(export, "_merge_map", return_value={}),
              patch.object(export, "_branch_heads", return_value={})):
            rows, entries = sessions.collect_sessions(EPOCH, "opencode")
            self.assertIsNone(entries[0]["error"])
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0].last_message, r"hello \ud800")
            self.assertIn(["bytes", "/wA="], json.loads(self.entry("a").read_bytes())["stamp"])
            self.assertTrue(self.entry("b").exists())
            self.entry("a").unlink()  # Force a cold export, including its own flush.
            payload = export.build_export(root, config.Config(), [])
            json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            record = json.loads(self.entry("a").read_text(encoding="utf-8"))
            self.assertEqual(record["meta"]["last_message"], rows[0].last_message)
            self.assertEqual(record["events"][-1][1], r"part \ud800")
            self.assertFalse(list(self.cache_dir.glob(".tmp-*")))

    def test_flush_skips_only_bad_records_and_cleans_temp_files(self):
        cache = ParseCache(self.cache_dir)
        cache.put("opencode", self.db, None, {}, member="missing-meta", stamp=[])
        for sid, value in (("binary", b"bad"), ("nan", float("nan")), ("utf8", "\ud800"),
                           ("io", "valid"), ("good", "valid")):
            cache.put("opencode", self.db, None, cache_mod.encode_meta(session_id=sid),
                      member=sid, stamp=[value])
        replace = os.replace

        def fail_one(source, target):
            if target == self.entry("io"):
                raise OSError("replacement failed")
            replace(source, target)

        with patch.object(os, "replace", side_effect=fail_one):
            cache.flush()
        self.assertEqual(list(self.cache_dir.iterdir()), [self.entry("good")])
        self.assertEqual(json.loads(self.entry("good").read_bytes())["meta"]["id"], "good")

    def test_prune_requires_digest_and_owner(self):
        self.populate()
        paths = [
            self.cache_dir / "opencode__notes.json",
            self.cache_dir / _cache_filename("opencode__files", "/other"),
            self.cache_dir / _cache_filename("opencode", "/wrong-owner"),
            self.cache_dir / _cache_filename("opencode", "/unreadable"),
        ]
        for path, owner in zip(paths, ["opencode", "opencode__files", "other"]):
            path.write_text(json.dumps({"adapter": owner}), encoding="utf-8")
        paths[-1].write_bytes(b"bad-json")
        cache = ParseCache(self.cache_dir)
        cache.mark_adapter_complete("opencode")
        self.assertEqual(cache.prune(), 2)
        self.assertEqual(set(self.cache_dir.iterdir()), set(paths))

    def test_sqlite_uri_unc_drive_and_escaping(self):
        for path in (PureWindowsPath(r"\\server\share\dir\opencode.db"),
                     Path("//server/share/dir/opencode.db")):
            self.assertEqual(opencode._sqlite_uri(path),
                             "file:////server/share/dir/opencode.db?mode=ro")
        self.assertEqual(opencode._sqlite_uri(PureWindowsPath(r"C:\dir #?%\opencode.db")),
                         "file:///C:/dir%20%23%3F%25/opencode.db?mode=ro")
        self.assertEqual(opencode._sqlite_uri(PureWindowsPath(r"\\host\share\a #?%.db")),
                         "file:////host/share/a%20%23%3F%25.db?mode=ro")
        if os.name != "nt":
            self.assertEqual(opencode._sqlite_uri(Path("/dir #?%/opencode.db")),
                             "file:///dir%20%23%3F%25/opencode.db?mode=ro")

    def test_disabled_and_corrupt(self):
        self.assertEqual(self.read(None)["a"].last_message, "answer")
        with patch.dict(os.environ, {"ATB_NO_CACHE": "1"}):
            self.assertIsNone(open_cache(directory=self.cache_dir))
            self.populate()
        self.assertFalse(self.cache_dir.exists())
        self.populate()
        self.entry("a").write_bytes(b"{bad json")
        self.assertEqual(self.assert_only_a_missed().last_message, "answer")
        payload = json.loads(self.entry("a").read_bytes())
        payload["events"] = [["broken"]]
        self.entry("a").write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(self.populate()["a"].events[1].evidence, "answer")

    def test_malformed_events_matching_digest_new_generation_flush_once(self):
        expected = self.populate()["a"].events
        path = self.entry("a")
        data = json.loads(path.read_bytes())
        data["events"] = [["broken"]]
        data["meta"]["extra"]["event_generation"] = ["old"]
        path.write_text(json.dumps(data), encoding="utf-8")
        store = ParseCache(self.cache_dir)
        session = self.read(store)["a"]
        store.enable_late_flush()
        with patch.object(cache_mod, "_atomic_write_json", wraps=cache_mod._atomic_write_json) as write:
            self.assertEqual(session.resolved_events(), expected)
            write.assert_called_once()
        payload = json.loads(path.read_bytes())
        extra = payload["meta"]["extra"]
        self.assertEqual(extra["event_generation"], extra["generation"])
        self.assertEqual(cache_mod.deserialize_events(payload["events"]), expected)

    def test_closed_connection_reports_error_without_pruning(self):
        self.populate()
        before = {path: path.read_bytes() for path in self.cache_dir.iterdir()}
        cache = ParseCache(self.cache_dir)
        closed = sqlite3.connect(":memory:")
        closed.close()
        with (patch.object(sqlite3, "connect", return_value=closed),
              patch.object(adapters, "load_adapters", return_value=adapters.LoaderState([self.adapter])),
              patch.object(cache, "mark_adapter_complete", wraps=cache.mark_adapter_complete) as complete):
            with self.assertRaises(AdapterError):
                self.read(cache)
            rows, entries = sessions.collect_sessions(EPOCH, "opencode", cache=cache)
            self.assertEqual(rows, [])
            self.assertIn("AdapterError", entries[0]["error"])
            complete.assert_not_called()
            self.assertEqual(self.adapter._events_for("a"), [])
        cache.finish()
        self.assertEqual({path: path.read_bytes() for path in self.cache_dir.iterdir()}, before)

    def test_read_failure_closes_connection(self):
        self.execute("DROP TABLE session_message")
        db = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)
        try:
            with patch.object(sqlite3, "connect", return_value=db):
                with self.assertRaises(AdapterError):
                    self.read()
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
        finally:
            db.close()

    def test_startup_budgets(self):
        counts = doctor._startup_modules()
        self.assertEqual(counts["cli_parser"], 6)
        self.assertEqual(counts["mcp_server"], 3)
        self.assertEqual(counts["mcp_scan"], 3)
        self.assertLessEqual(counts["top_tui"], 13)
        self.assertLessEqual(counts["adapters_load"], 4)
        self.assertIs(counts["sqlite3_loaded"], False)

    def test_round2_precision_inline_reasoning_blob_counters_and_hash_tags(self):
        # P1-1: exact int ordering above 2**53 (no float precision loss)
        big_lo = (1 << 53)
        big_hi = (1 << 53) + 1
        self.assertLess(opencode._sqlite_sort_key(big_lo), opencode._sqlite_sort_key(big_hi))
        con = sqlite3.connect(self.db)
        try:
            con.execute("DELETE FROM session_part WHERE message_id = 'm1'")
            con.execute(
                "INSERT INTO session_part VALUES ('m1','a',?,'text',1,0,?), ('m1','a',?,'text',1,0,?)",
                (big_hi, '{"type":"text","text":"high"}', big_lo, '{"type":"text","text":"low"}'),
            )
            con.commit()
        finally:
            con.close()
        out = self.read(None)
        self.assertEqual(out["a"].last_message, "high")
        self.assertEqual(out["a"].resolved_events()[-1].evidence, "low high")

        # P2-7: TEXT vs BLOB with identical UTF-8 bytes produce distinct _hashed_rows digests
        import hashlib
        d_str = hashlib.sha256()
        d_bytes = hashlib.sha256()
        bom_text = "\ufeff{\"text\":\"bom\"}"
        list(opencode._hashed_rows([("m0", "user", 1, bom_text)], d_str))
        list(opencode._hashed_rows([("m0", "user", 1, bom_text.encode("utf-8"))], d_bytes))
        self.assertNotEqual(d_str.hexdigest(), d_bytes.hexdigest())

        # P1-2: inline reasoning blocks in session_message.data.content never leak to last_message or cache
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "UPDATE session_message SET data = ? WHERE id = 'm1'",
                (json.dumps({"content": [
                    {"type": "reasoning", "text": "secret-reasoning"},
                    {"type": "text", "text": "public"},
                ]}),),
            )
            con.commit()
        finally:
            con.close()
        populated = self.populate()
        self.assertEqual(populated["a"].last_message, "public")
        self.assertNotIn("secret-reasoning", self.entry("a").read_text(encoding="utf-8"))

        # P1-4: BLOB token counters and time_busy never crash healthy sibling sessions
        self.execute("UPDATE session_v2 SET tokens_input = X'FF00', time_busy = X'FF00' WHERE id = 'a'")
        recovered = self.read(None)
        self.assertIn("a", recovered)
        self.assertIn("b", recovered)
