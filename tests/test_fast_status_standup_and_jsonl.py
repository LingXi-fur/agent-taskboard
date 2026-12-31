"""Regression tests for deferred session reads and per-request Git snapshots."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

from agent_taskboard import adapters, cache, checks, cli, config, doctor, export, gitops
from agent_taskboard import next_cmd, sessions, standup
from agent_taskboard.adapters import base, claude_code, codex
from agent_taskboard.sheet import Sheet

if TYPE_CHECKING:
    # The adapter intentionally references a type absent at runtime. Introspection
    # must inspect the call signature without evaluating its annotations.
    class UnresolvedType: ...


class LateCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "cache"
        self.enterContext(patch.dict(os.environ, {
            "ATB_CACHE_DIR": str(self.directory), "ATB_NO_CACHE": "",
        }))
        self.now = datetime.now(timezone.utc)
        self.since = self.now - timedelta(days=1)
        self.claude = claude_code.ClaudeCodeAdapter(self.root)
        self.codex = codex.CodexAdapter(self.root)
        self.enterContext(patch.object(adapters, "load_adapters", return_value=adapters.LoaderState(
            [self.claude, self.codex],
        )))
        for reader in (self.claude, self.codex):
            reader.store().mkdir()
        self.write_claude("recent", self.now)
        (self.codex.store() / "rollout-test.jsonl").write_bytes(json.dumps({
            "timestamp": self.now.isoformat(), "type": "token_usage_record",
            "payload": {"usage": {"input_tokens": 7}},
        }).encode())

    def write_claude(self, name, when):
        path = self.claude.store() / f"{name}.jsonl"
        path.write_bytes(json.dumps({
            "timestamp": when.isoformat(), "type": "assistant", "gitBranch": "task",
            "message": {"usage": {"input_tokens": 2}, "content": [
                {"type": "text", "text": "atb check T001"},
            ]},
        }).encode())
        os.utime(path, (when.timestamp(), when.timestamp()))
        return path

    def collect(self, **kwargs):
        rows, entries = sessions.collect_sessions(self.since, None, **kwargs)
        self.assertEqual([e["error"] for e in entries], [None, None])
        self.assertEqual(len(rows), 2)
        return rows

    def resolve(self, rows):
        results = [(s.resolved_events(), s.resolved_usage()) for s in rows]
        self.assertEqual([usage["input"] for _, usage in results], [2, 7])
        self.assertTrue(all(events for events, _ in results))
        return results

    def test_owned_cache_persists_late_results_and_skips_warm_parsing(self):
        with (patch.object(self.claude, "_events_for_file", wraps=self.claude._events_for_file) as a,
              patch.object(self.codex, "_events_for_file", wraps=self.codex._events_for_file) as b,
              patch.object(self.claude, "_usage_from_file", wraps=self.claude._usage_from_file) as u):
            cold = self.collect()
            self.assertEqual([m.call_count for m in (a, b, u)], [0, 0, 0])
            expected = self.resolve(cold)
            self.assertEqual([m.call_count for m in (a, b, u)], [1, 1, 1])
            with patch.object(cache, "_atomic_write_json") as write:
                self.assertEqual(self.resolve(self.collect()), expected)
                write.assert_not_called()
            self.assertEqual([m.call_count for m in (a, b, u)], [1, 1, 1])

    def test_window_preserves_older_export_and_explicit_batch(self):
        old = self.write_claude("old", self.now - timedelta(days=60))
        store = cache.ParseCache(self.directory)
        rows, _ = sessions.collect_sessions(self.now - timedelta(days=90), None, cache=store)
        older, = [s for s in rows if s.id == "old"]
        older.resolved_usage()
        older.resolved_events()
        self.assertFalse(self.directory.exists())
        store.finish()
        old_entry = self.directory / store.mark_seen(self.claude.name, old)
        original = old_entry.read_bytes()
        old.rename(self.root / "outside.jsonl")  # Invisible even to mark_seen.
        with patch.object(cache.ParseCache, "prune", side_effect=AssertionError):
            self.resolve(self.collect())
        self.assertEqual(old_entry.read_bytes(), original)
        self.assertTrue(all(json.loads(p.read_bytes())["has_events"]
                            for p in self.directory.glob("*.json")))

    def test_read_only_and_disabled_never_write(self):
        with patch.object(cache, "_atomic_write_json") as write:
            read_only = cache.ParseCache(self.directory, read_only=True)
            read_only.enable_late_flush()
            self.resolve(self.collect(cache=read_only))
            read_only.finish()
            with patch.dict(os.environ, {"ATB_NO_CACHE": "1"}):
                self.resolve(self.collect())
                self.assertIn("T001", self.activity())
            write.assert_not_called()
        self.assertFalse(self.directory.exists())

    def test_late_failed_write_preserves_result(self):
        rows = self.collect()
        with patch.object(cache, "_atomic_write_json", side_effect=OSError("full")) as write:
            self.resolve(rows)
            self.assertEqual(write.call_count, 3)

    def test_opencode_only_flushes_once_even_when_write_fails(self):
        from agent_taskboard.adapters.opencode import OpenCodeAdapter

        reader = OpenCodeAdapter(self.root)
        store = cache.ParseCache(self.directory)
        record = store.put("opencode", self.root, None, cache.encode_meta(session_id="a"),
                           member="a", stamp=[1])
        store.flush()
        store.enable_late_flush()

        def load(path, owner, entry):
            owner.set_events(entry, [])
            return []

        with (patch.object(reader, "_load_events", side_effect=load),
              patch.object(cache, "_atomic_write_json", side_effect=OSError("full")) as write):
            self.assertEqual(reader._cached_events(self.root, store, record), [])
            write.assert_called_once()

        # A clean metadata hit during an explicit export remains batched.
        batch = cache.ParseCache(self.directory)
        hit = batch.get("opencode", self.root, None, member="a", stamp=[1])
        with (patch.object(reader, "_load_events", side_effect=load),
              patch.object(batch, "flush", wraps=batch.flush) as flush):
            reader._cached_events(self.root, batch, hit)
            flush.assert_not_called()
            batch.finish()
            flush.assert_called_once_with()

    def activity(self):
        task = Sheet("T001", "work", "doing", branch="task")
        with patch.object(export, "_transitions", return_value=({}, {})):
            return cli._session_activity_by_task(config.Config(repo_root=self.root), self.root, [task])

    def test_status_single_batch_including_early_exit(self):
        store = cache.ParseCache(self.directory)
        with (patch.object(cache, "open_cache", return_value=store) as opened,
              patch.object(store, "flush", wraps=store.flush) as flush,
              patch.object(store, "prune", side_effect=AssertionError)):
            cold = self.activity()
            self.assertIn("T001", cold)
            opened.assert_called_once_with(enabled=True)
            flush.assert_called_once_with()
            with patch.object(cli, "_task_session_activity", side_effect=ValueError):
                self.assertEqual(self.activity(), {})
            self.assertEqual(flush.call_count, 2)
        with (patch.object(self.claude, "_events_for_file", side_effect=AssertionError),
              patch.object(self.codex, "_events_for_file", side_effect=AssertionError)):
            self.assertEqual(self.activity(), cold)


    def test_cli_collector_signature_and_internal_type_error(self):
        with patch.object(cli, "_collect_sessions", lambda since, adapter: ([], [])):
            self.assertEqual(self.activity(), {})
        calls = []

        def failing(since, adapter, *, cache: "UnresolvedType"):
            calls.append(cache)
            raise TypeError("inside collector")

        with patch.object(cli, "_collect_sessions", failing), self.assertRaisesRegex(TypeError, "inside"):
            self.activity()
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0], cache.ParseCache)

    def test_explicit_disabled_cache_skips_all_io(self):
        store = cache.ParseCache(self.directory)
        st = self.root.stat()
        record = store.put("test", self.root, st, cache.encode_meta(session_id="test"))
        store.mark_adapter_complete("test")
        with (patch.dict(os.environ, {"ATB_NO_CACHE": "1"}),
              patch.object(Path, "read_text", side_effect=AssertionError),
              patch.object(Path, "is_dir", side_effect=AssertionError),
              patch.object(cache, "_atomic_write_json", side_effect=AssertionError)):
            self.assertIsNone(store.get("test", self.root, st))
            self.assertIsNone(cache.ParseCache(self.directory).get("test", self.root, st))
            store.enable_late_flush()
            self.assertFalse(store.auto_flush_late)
            store.set_events(record, [])
            store.set_usage(record, None)
            store.flush()
            self.assertEqual(store.prune(), 0)
            store.finish()
        self.assertFalse(self.directory.exists())

    def test_windowed_export_and_unavailable_store_never_prune_old_entries(self):
        self.collect()
        path, = self.directory.glob("codex__*.json")
        original = path.read_bytes()
        with (patch.object(gitops, "main_worktree_root", return_value=self.root),
              patch.object(export, "_transitions", return_value=({}, {})),
              patch.object(export, "_merge_map", return_value={}),
              patch.object(export, "_branch_heads", return_value={})):
            with (patch.object(self.codex, "sessions", return_value=[]),
                  patch.object(cache.ParseCache, "prune", side_effect=AssertionError)):
                export.build_export(self.root, config.Config(), [], max_days=1)
            self.assertEqual(path.read_bytes(), original)
            with patch.object(self.codex, "available", return_value=False):
                export.build_export(self.root, config.Config(), [])
            self.assertEqual(path.read_bytes(), original)
            with patch.object(self.codex, "sessions", return_value=[]):
                export.build_export(self.root, config.Config(), [])
            self.assertFalse(path.exists())

    def test_full_export_preserves_codex_cache_after_incomplete_enumeration(self):
        nested = self.codex.store() / "nested"
        nested.mkdir()
        transcript = nested / "rollout-test.jsonl"
        (self.codex.store() / transcript.name).rename(transcript)
        self.collect()
        entry, = self.directory.glob("codex__*.json")
        original = entry.read_bytes()
        scan, stat = os.scandir, Path.stat

        def deny_scan(path):
            if Path(path) == nested:
                raise PermissionError("subdirectory")
            return scan(path)

        def deny_stat(path, *args, **kwargs):
            if path == transcript:
                raise OSError("transcript")
            return stat(path, *args, **kwargs)

        with (patch.object(gitops, "main_worktree_root", return_value=self.root),
              patch.object(export, "_transitions", return_value=({}, {})),
              patch.object(export, "_merge_map", return_value={}),
              patch.object(export, "_branch_heads", return_value={})):
            for failure in (patch.object(os, "scandir", deny_scan), patch.object(Path, "stat", deny_stat)):
                with self.subTest(failure=failure), failure:
                    self.assertTrue(self.codex.available())
                    export.build_export(self.root, config.Config(), [])
                    self.assertEqual(entry.read_bytes(), original)
            transcript.unlink()
            export.build_export(self.root, config.Config(), [])
            self.assertFalse(entry.exists())

    def test_other_stores_veto_pruning_on_unreadable_directories(self):
        from agent_taskboard.adapters.antigravity import AntigravityAdapter
        from agent_taskboard.adapters.gemini_cli import GeminiCliAdapter

        gemini = GeminiCliAdapter(self.root)
        gravity = AntigravityAdapter(self.root / "conversations")
        scan = os.scandir
        for reader, folder in (
            (self.claude, self.claude.store() / "nested"),
            (gemini, gemini.store() / "scratch" / "chats"),
            (gravity, gravity.store()),
        ):
            with self.subTest(adapter=reader.name):
                folder.mkdir(parents=True)
                seed = cache.ParseCache(self.directory)
                old = seed.put(reader.name, folder / "old", folder.stat(), cache.encode_meta(session_id="old"))
                seed.flush()
                store = cache.ParseCache(self.directory)

                def partial(path):
                    if Path(path) == folder:
                        raise PermissionError("unreadable directory")
                    return scan(path)

                with patch.object(os, "scandir", partial):
                    list(reader.sessions(self.since, cache=store))
                store.mark_adapter_complete(reader.name)
                self.assertEqual(store.prune(), 0)
                self.assertTrue((self.directory / old.filename).is_file())

    def test_incomplete_mark_survives_later_completion_and_is_adapter_local(self):
        self.collect()
        store = cache.ParseCache(self.directory)
        store.mark_adapter_complete("codex")
        store.mark_adapter_incomplete("codex")
        store.mark_adapter_complete("codex")
        store.mark_adapter_complete("claude-code")
        self.assertEqual(store.prune(), 1)
        self.assertEqual(len(list(self.directory.glob("codex__*.json"))), 1)

    def test_merge_permission_failure_defers_usage_until_retry(self):
        first = self.collect()[0]
        store = cache.ParseCache(self.directory)
        second = self.collect(cache=store)[0]
        expected = first.resolved_events()
        usage = second.resolved_usage()
        path, = self.directory.glob("claude-code__*.json")
        original = path.read_bytes()
        record = store._entries[path.name]
        with patch.object(Path, "read_text", side_effect=PermissionError("locked merge")) as read:
            store.flush()
            read.assert_called_once()
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue(record.dirty)
        store.flush()
        self.assertFalse(record.dirty)
        saved = json.loads(path.read_bytes())
        self.assertEqual(cache.deserialize_events(saved["events"]), expected)
        self.assertEqual(saved["usage"], usage)

    def test_late_flush_merges_complementary_fields_only_for_same_source(self):
        self.collect()
        path, = self.directory.glob("claude-code__*.json")
        metadata = path.read_bytes()
        for order in ("events", "usage"):
            path.write_bytes(metadata)
            a, b = self.collect()[0], self.collect()[0]
            if order == "events":
                a.resolved_events()
                b.resolved_usage()
            else:
                b.resolved_usage()
                a.resolved_events()
            saved = json.loads(path.read_bytes())
            self.assertTrue(saved["has_events"] and saved["has_usage"])
            self.assertEqual(saved["usage"]["input"], 2)
            self.assertEqual(saved["events"][0][2]["input"], 2)
        path.write_bytes(metadata)
        a = self.collect()[0]
        saved["stamp"][0][2][-1] += 1
        path.write_text(json.dumps(saved), encoding="utf-8")
        a.resolved_usage()
        self.assertFalse(json.loads(path.read_bytes())["has_events"])

    def test_strict_record_types(self):
        st = self.root.stat()
        store = cache.ParseCache(self.directory)
        record = store.put("test", self.root, st, cache.encode_meta(session_id="test"))
        store.flush()
        path = self.directory / record.filename
        original = path.read_bytes()
        for key, value in (("version", 4.0), ("version", True), ("has_usage", "false"),
                           ("has_events", "false"), ("last_message_role", "system")):
            data = json.loads(original)
            (data["meta"] if key == "last_message_role" else data)[key] = value
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(key=key, value=value):
                self.assertIsNone(cache.ParseCache(self.directory).get("test", self.root, st))

    def test_append_replacement_and_restoration(self):
        claude, codex_row = self.collect()
        main = self.claude.store() / "recent.jsonl"
        rollout = self.codex.store() / "rollout-test.jsonl"
        with rollout.open("ab") as handle:
            handle.write(b'\n' + rollout.read_bytes())
        backup = main.rename(self.root / "original")
        main.write_bytes(backup.read_bytes().replace(b'"input_tokens": 2', b'"input_tokens": 77'))
        with patch.object(cache, "_atomic_write_json", side_effect=AssertionError):
            self.assertEqual(len(codex_row.resolved_events()), 2)
            self.assertEqual(claude.resolved_events()[0].usage["input"], 77)
            self.assertEqual(claude.resolved_usage()["input"], 77)
        backup.replace(main)
        self.assertEqual(self.collect()[0].resolved_usage()["input"], 2)

    def test_descriptor_swap_and_change_after_read(self):
        main = self.claude.store() / "recent.jsonl"
        other = self.write_claude("other", self.now)
        other.write_bytes(main.read_bytes().replace(b'"input_tokens": 2', b'"input_tokens": 9'))
        other = other.rename(self.root / "other")
        real_open = Path.open

        def swap(path, *args, **kwargs):
            return real_open(other if path == main else path, *args, **kwargs)

        row, rollout = self.collect()
        original = self.codex._events_for_file

        def append_after(path, **kwargs):
            result = original(path, **kwargs)
            with path.open("ab") as handle:
                handle.write(b"\n")
            return result

        with patch.object(cache, "_atomic_write_json", side_effect=AssertionError):
            with patch.object(Path, "open", swap):
                self.assertEqual(row.resolved_usage()["input"], 9)
            with patch.object(self.codex, "_events_for_file", append_after):
                self.assertTrue(rollout.resolved_events())
        self.assertEqual(self.collect()[0].resolved_usage()["input"], 2)

    def test_subagent_membership_and_same_size_edit(self):
        sub = self.claude.store() / "recent/subagents/a.jsonl"
        sub.parent.mkdir(parents=True)
        for change, total in (("add", 4), ("edit", 8), ("remove", 2)):
            row = self.collect()[0]
            if change == "add":
                sub.write_bytes((self.claude.store() / "recent.jsonl").read_bytes())
            elif change == "edit":
                before = sub.stat()
                replacement = self.root / "replacement"
                replacement.write_bytes(sub.read_bytes().replace(b'"input_tokens": 2', b'"input_tokens": 6'))
                os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
                replacement.replace(sub)
            else:
                sub.unlink()
            with self.subTest(change=change), patch.object(cache, "_atomic_write_json", side_effect=AssertionError):
                self.assertEqual(row.resolved_usage()["input"], total)
                self.assertEqual(sum(e.usage["input"] for e in row.resolved_events()), total)

    def test_gemini_deferred_retarget_and_transient_failure(self):
        from agent_taskboard.adapters.gemini_cli import GeminiCliAdapter

        reader = GeminiCliAdapter(self.root)
        path = reader.store() / "demo/chats/session-test.json"
        path.parent.mkdir(parents=True)
        first, second = self.root / "first", self.root / "second"
        for file, text in ((first, "one"), (second, "two")):
            file.write_text(json.dumps({
                "lastUpdated": self.now.isoformat(), "messages": [{"content": text}],
            }), encoding="utf-8")
        try:
            path.symlink_to(first)
        except OSError as exc:
            self.skipTest(str(exc))

        def scan():
            store = cache.ParseCache(self.directory)
            row, = reader.sessions(self.since, cache=store)
            store.flush()
            store.enable_late_flush()
            return row

        scan()
        row = scan()
        with patch.object(Path, "open", side_effect=PermissionError):
            self.assertEqual(row.resolved_events(), [])
        row = scan()
        path.unlink()
        path.symlink_to(second)
        with patch.object(cache, "_atomic_write_json", side_effect=AssertionError):
            self.assertEqual(row.resolved_events()[0].evidence, "two")
        path.unlink()
        path.symlink_to(first)
        self.assertEqual(scan().resolved_events()[0].evidence, "one")

    def test_tail_offset_uses_open_descriptor_despite_transient_path_size(self):
        def transient(path, **kwargs):
            # Only the pathname lookup before opening the tail sees the larger file.
            with patch.object(Path, "stat", return_value=Mock(st_size=10 * base.TAIL_BYTES)):
                return base.read_tail(path, **kwargs)

        with (patch.object(codex, "read_tail", transient),
              patch.object(claude_code, "read_tail", transient)):
            expected = self.resolve(self.collect())
        self.assertEqual(self.resolve(self.collect()), expected)

    def test_metadata_short_reads_and_premature_eof(self):
        original = Path.open

        class ShortReader(io.BufferedReader):
            def read(self, size=-1):
                return super().read(min(size, 13))

        def short_open(path, *args, **kwargs):
            if path.suffix == ".jsonl":
                return ShortReader(io.FileIO(path, "rb"))
            return original(path, *args, **kwargs)

        for part in ("read_head", "read_tail"):
            reader = getattr(base, part)

            def early_eof(path, *args, **kwargs):
                with patch.object(ShortReader, "read", return_value=b""):
                    return reader(path, *args, **kwargs)

            with (self.subTest(part=part), patch.object(Path, "open", short_open),
                  patch.object(codex, part, early_eof), patch.object(claude_code, part, early_eof),
                  patch.object(cache.ParseCache, "put") as put):
                rows, entries = sessions.collect_sessions(self.since, None)
                put.assert_not_called()
                self.assertEqual(rows, [])
                self.assertFalse(any(entry["error"] for entry in entries))
                self.assertFalse(self.directory.exists())
        with patch.object(Path, "open", short_open):
            expected = self.resolve(self.collect())
        self.assertEqual(self.resolve(self.collect()), expected)

    def test_deferred_corrupt_events_retry_after_missing_zstd(self):
        plain = self.codex.store() / "rollout-test.jsonl"
        body = plain.read_bytes()
        plain.rename(plain.with_suffix(".jsonl.zst"))

        def decompress(*args, **kwargs):
            return Mock(stdout=io.BytesIO(body), **{"wait.return_value": 0})

        with patch.object(base, "_stream_decompressed", decompress):
            expected = self.collect()[1].resolved_events()
        self.assertTrue(expected)
        path, = self.directory.glob("codex__*.json")
        data = json.loads(path.read_bytes())
        data["events"] = [["broken"]]
        path.write_text(json.dumps(data), encoding="utf-8")
        store = cache.ParseCache(self.directory)
        row = self.collect(cache=store)[1]
        record = store._entries[path.name]
        with patch.object(base.shutil, "which", return_value=None):
            self.assertEqual(row.resolved_events(), [])
            self.assertIsNotNone(row.events_loader)
            self.assertFalse(record.dirty)
            self.assertEqual(record.raw_events, data["events"])
            self.assertEqual(json.loads(path.read_bytes()), data)
        with patch.object(base, "_stream_decompressed", decompress):
            self.assertEqual(row.resolved_events(), expected)
        self.assertIsNone(row.events_loader)
        store.flush()
        self.assertEqual(cache.deserialize_events(json.loads(path.read_bytes())["events"]), expected)

    def test_failed_open_and_midstream_errors_retry_without_stat_change(self):
        sub = self.claude.store() / "recent/subagents/child.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_bytes((self.claude.store() / "recent.jsonl").read_bytes())
        real_open = Path.open

        class Interrupted(io.BufferedReader):
            def readline(self, limit=-1):
                if self.tell():
                    raise PermissionError("sharing violation")
                return super().readline(limit)

        def interrupt(path, *args, **kwargs):
            if path == sub or path.name.startswith("rollout-"):
                return Interrupted(io.FileIO(path, "rb"))
            return real_open(path, *args, **kwargs)

        for failure in (Mock(side_effect=PermissionError), interrupt):
            rows = self.collect()
            with (patch.object(Path, "open", failure),
                  patch.object(cache.ParseCache, "set_usage", side_effect=AssertionError),
                  patch.object(cache.ParseCache, "set_events", side_effect=AssertionError)):
                for row in rows:
                    self.assertEqual(row.resolved_events(), [])
                self.assertIsNone(rows[0].resolved_usage())
        for row in rows:
            self.assertTrue(row.resolved_events())
        self.assertEqual(rows[0].resolved_usage()["input"], 4)
        self.assertEqual(self.collect()[0].resolved_usage()["input"], 4)

    def test_zero_inode_bypasses_cache_and_successful_empty_reads_persist(self):
        from types import SimpleNamespace

        real_stat = Path.stat

        def weak_stat(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path.suffix != ".jsonl":
                return info
            values = {k: getattr(info, k) for k in dir(info) if k.startswith("st_")}
            return SimpleNamespace(**{**values, "st_ino": 0})

        with (patch.object(Path, "stat", weak_stat),
              patch.object(cache.ParseCache, "put", side_effect=AssertionError)):
            self.resolve(self.collect())
        self.assertFalse(self.directory.exists())
        path = self.claude.store() / "recent.jsonl"
        path.write_bytes(json.dumps({"timestamp": self.now.isoformat()}).encode())
        row = self.collect()[0]
        self.assertEqual(row.resolved_events(), [])
        self.assertIsNone(row.resolved_usage())
        entry, = self.directory.glob("claude-code__*.json")
        data = json.loads(entry.read_bytes())
        self.assertTrue(data["has_events"] and data["has_usage"])
        self.assertEqual((data["events"], data["usage"]), ([], None))

class CacheLockTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"ATB_NO_CACHE": ""}))
        self.writer = cache.ParseCache(self.directory)
        self.records = [
            self.writer.put("demo", self.directory / str(i), self.directory.stat(),
                            cache.encode_meta(session_id=str(i)))
            for i in range(4)
        ]

    def test_windows_contention_has_one_budget_and_permission_denial_stops(self):
        from agent_taskboard import storage

        for error in (FileExistsError, PermissionError):
            clock = Mock()
            clock.monotonic.return_value = 0.0

            def advance(seconds):
                clock.monotonic.return_value += seconds

            clock.sleep.side_effect = advance
            win = Mock(name="os", O_CREAT=1, O_EXCL=2, O_RDWR=4, O_TEMPORARY=8)
            win.name = "nt"
            win.open.side_effect = error
            with (self.subTest(error=error), patch.object(storage, "os", win),
                  patch.object(storage, "time", clock)):
                self.writer.flush()
                self.assertTrue(all(record.dirty for record in self.records))
                self.assertLessEqual(clock.monotonic(), 0.51)
                if error is PermissionError:
                    win.open.assert_called_once()
                    clock.sleep.assert_not_called()
                else:
                    self.assertGreater(win.open.call_count, 1)
        with patch.object(Path, "mkdir", side_effect=PermissionError) as mkdir:
            self.writer.flush()
            mkdir.assert_called_once()
        with patch.object(storage, "_directory_lock", wraps=storage._directory_lock) as lock:
            self.writer.flush()
            lock.assert_called_once()
        self.assertTrue(all(record.flushed for record in self.records))

    def test_windows_delete_pending_winerror5_retries_until_clear(self):
        from agent_taskboard import storage

        access_denied = PermissionError(13, "Access is denied")
        access_denied.winerror = 5

        clock = Mock()
        clock.monotonic.return_value = 0.0
        clock.sleep.side_effect = lambda seconds: setattr(
            clock.monotonic, "return_value", clock.monotonic.return_value + seconds
        )
        win = Mock(name="os", O_CREAT=1, O_EXCL=2, O_RDWR=4, O_TEMPORARY=8)
        win.name = "nt"
        win.path.lexists.side_effect = [True, False]
        win.open.side_effect = [access_denied, access_denied, 42]
        with patch.object(storage, "os", win), patch.object(storage, "time", clock):
            with storage._directory_lock(self.directory, timeout=0.5):
                pass
        self.assertEqual(win.open.call_count, 3)
        self.assertEqual(clock.sleep.call_count, 1)
        win.close.assert_called_once_with(42)

        # Persistent directory-level WinError 5 with no lock entry stops without sleeping.
        win2 = Mock(name="os", O_CREAT=1, O_EXCL=2, O_RDWR=4, O_TEMPORARY=8)
        win2.name = "nt"
        win2.path.lexists.return_value = False
        win2.open.side_effect = access_denied
        clock2 = Mock()
        clock2.monotonic.return_value = 0.0
        with patch.object(storage, "os", win2), patch.object(storage, "time", clock2):
            with self.assertRaises(PermissionError):
                with storage._directory_lock(self.directory, timeout=0.5):
                    pass
        self.assertEqual(win2.open.call_count, 2)
        clock2.sleep.assert_not_called()

    def test_windows_identity_matches_stat_and_fstat_despite_ctime_divergence(self):
        from types import SimpleNamespace

        path = self.directory / "sample.jsonl"
        path.write_bytes(b"{}\n")
        stat_result = SimpleNamespace(
            st_dev=7, st_ino=123, st_size=3, st_mtime_ns=500,
            st_ctime_ns=100, st_birthtime_ns=100,
        )
        fstat_result = SimpleNamespace(
            st_dev=7, st_ino=123, st_size=3, st_mtime_ns=500,
            st_ctime_ns=999, st_birthtime_ns=100,
        )
        fake_os = SimpleNamespace(
            name="nt",
            fstat=lambda _fd: fstat_result,
            path=os.path,
        )
        with patch.object(base, "os", fake_os):
            source = base.TranscriptRead(path, stat_result)
            with path.open("rb") as handle:
                source.check_handle(path, handle)
        self.assertTrue(source.valid)

    @unittest.skipIf(os.name == "nt", "requires flock")
    def test_posix_busy_directory_times_out_for_flush_and_prune(self):
        import fcntl
        import time
        from agent_taskboard import storage

        self.writer.flush()
        self.writer.set_usage(self.records[0], {"input": 5})
        pruner = cache.ParseCache(self.directory)
        pruner.mark_adapter_complete("demo")
        flock = fcntl.flock

        def nonblocking(fd, flags):
            self.assertEqual(flags, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return flock(fd, flags)

        with (storage._directory_lock(self.directory),
              patch.object(fcntl, "flock", nonblocking)):
            start = time.monotonic()
            self.writer.flush()
            self.assertTrue(self.records[0].dirty)
            self.assertEqual(pruner.prune(), 0)
            self.assertLess(time.monotonic() - start, 2)
        self.writer.flush()
        self.assertFalse(self.records[0].dirty)
        self.assertEqual(pruner.prune(), 3)  # The newly published record survives.

    def test_prune_cannot_unlink_replacement_during_owner_check(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from agent_taskboard import storage

        self.writer.flush()
        pruner = cache.ParseCache(self.directory)
        pruner.mark_adapter_complete("demo")
        record = self.records[0]
        path = self.directory / record.filename
        self.writer.set_usage(record, {"input": 7})
        reading, contended = Event(), Event()
        read = Path.read_text

        def pause_after_read(entry, **kwargs):
            text = read(entry, **kwargs)
            if entry == path and not reading.is_set():
                reading.set()
                self.assertTrue(contended.wait(2))
            return text

        wait = storage._wait_for_lock

        def signal_contention(deadline):
            contended.set()
            wait(deadline)

        with (ThreadPoolExecutor(max_workers=1) as worker,
              patch.object(Path, "read_text", pause_after_read),
              patch.object(storage, "_wait_for_lock", signal_contention)):
            result = worker.submit(pruner.prune)
            self.assertTrue(reading.wait(2))
            self.writer.flush()
            self.assertEqual(result.result(timeout=3), 4)
        self.assertFalse(record.dirty)
        self.assertEqual(json.loads(path.read_bytes())["usage"], {"input": 7})


class BoundedLinesTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data.jsonl"

    def test_bounded_lines_preserve_existing_plain_and_zstd_boundaries(self):
        data = b"\nA\r\n\xff\n" + b"x" * 150000 + b"\nend\nlast"
        self.path.write_bytes(data)
        for compressed, limit, expected in (
            (False, len(data), [b"\n", b"A\r\n", b"\xff\n", b"end\n", b"last"]),
            (False, 3, [b"\n"]),
            (False, 4, [b"\n", b"A\r\n"]),
            (False, 0, []),
            (True, len(data), [b"", b"A\r", b"\xff", b"end", b"last"]),
            (True, 3, [b"", b"A\r"]),
            (True, 100000, [b"", b"A\r", b"\xff"]),
        ):
            with self.subTest(compressed=compressed, limit=limit):
                path = self.path.with_suffix(".zst") if compressed else self.path
                for reader in (base.iter_raw_lines_bounded, base.iter_lines_bounded):
                    proc = Mock(stdout=io.BytesIO(data))
                    with patch.object(base, "_stream_decompressed", return_value=proc):
                        result = list(reader(path, limit, max_line_bytes=4))
                    if compressed:
                        self.assertTrue(proc.stdout.closed)
                        proc.wait.assert_called_once()
                    if reader is base.iter_raw_lines_bounded:
                        self.assertEqual(result, expected)
                    else:
                        self.assertEqual(result, [x.decode("utf-8", "replace") for x in expected])

    def test_nonmatching_bytes_never_decoded_or_parsed(self):
        class NoDecode(bytes):
            def decode(self, *args, **kwargs):
                raise AssertionError("decoded unrelated line")

        for module, reader in ((codex, codex.CodexAdapter()._events_for_file),
                               (claude_code, claude_code.ClaudeCodeAdapter()._events_for_one)):
            with (patch.object(module, "iter_raw_lines_bounded", return_value=[NoDecode(b'{"skip":1}')]),
                  patch.object(json, "loads", side_effect=AssertionError)):
                self.assertEqual(reader(self.path), [])

    def test_codex_raw_text_and_eager_zstd_parity(self):
        reader = codex.CodexAdapter()
        lines = [
            b'{"type":"response_item","payload":{"name":"skip"}}',
            b'{"type":"response_item","payload":{"type":"function_call","name":"bad\xff"}}',
            b'{"type":"response_item","payload":{"type":"custom_tool_call","name":"custom"}}',
            b'{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":1}}}}',
            b'{"type":"token_usage_record","payload":{"usage":{"input_tokens":4}},"timestamp":"2026-01-01T00:00:00Z"}',
        ]
        self.path.write_bytes(b"\r\n".join(lines))
        tagged, turns, counts = [], set(), set()
        for line in base.iter_lines_bounded(self.path):
            reader._consume_event_line(line, tagged, turns, counts)
        self.assertEqual([tag for tag, _ in tagged], ["tool", "tool", "tc", "tur"])
        expected = reader._finalize_events(tagged)
        self.assertEqual([e.evidence for e in expected], ["bad\ufffd", "custom", ""])
        self.assertEqual(expected[-1].usage, {"input": 4, "total": 4})
        self.assertEqual(reader._events_for_file(self.path), expected)
        proc = Mock(stdout=io.BytesIO(self.path.read_bytes()), **{"wait.return_value": 0})
        compressed = self.path.with_suffix(".zst")
        compressed.touch()
        with patch.object(base, "_stream_decompressed", return_value=proc) as stream:
            now = datetime.now(timezone.utc)
            session = reader._session_from_file(compressed, datetime.fromtimestamp(0, timezone.utc), now)
            self.assertEqual(session.resolved_events(), expected)
            stream.assert_called_once()

    def test_oversized_integer_and_deep_json_do_not_abort_codex(self):
        deep = b"[" * 3000 + b"0" + b"]" * 3000
        self.path.write_bytes(b"\n".join([
            b'{"type":"function_call","bad":' + value + b'}'
            for value in (b"1" * 5000, deep)
        ] + [
            b'{"type":"response_item","payload":{"type":"function_call","arguments":"' + deep + b'"}}',
            b'{"type":"response_item","payload":{"type":"function_call","name":"after"}}',
        ]))
        self.assertEqual([e.evidence for e in codex.CodexAdapter()._events_for_file(self.path)],
                         ["function_call", "after"])

    def test_claude_raw_events_match_replacement_decoding(self):
        self.path.write_bytes(b'\n'.join([
            b'{"message":{"content":"skip"}}',
            b'{"message":{"content":[{"type":"tool_use","name":"Read","input":{"path":"a"}}]}}',
            b'{"message":{"content":[{"type":"text","text":"a\xffb"}]}}',
            b'{"type":"assistant","message":{"id":"m","usage":{"output_tokens":5}}}',
            b'{"type":"assistant","message":{"id":"m","usage":{"output_tokens":5}}}',
        ]))
        decoded = [json.loads(line) for line in base.iter_lines_bounded(self.path)]
        text = decoded[2]["message"]["content"][0]["text"]
        self.assertEqual(claude_code.ClaudeCodeAdapter()._events_for_one(self.path), [
            base.SessionEvent(None, "Read path=a"), base.SessionEvent(None, text),
            base.SessionEvent(None, "", {"output": 5, "total": 5}),
        ])


    def test_usage_bounded_replacement_and_malformed_tokens(self):
        self.path.write_bytes(b'\n'.join([
            b'{"type":"assistant","message":{"usage":{"input_tokens":99},"text":"' +
            b'x' * base.MAX_LINE_BYTES + b'"}}',
            b'{"type":"assistant","message":{"usage":{"input_tokens":"bad","output_tokens":true}}}',
            b'{"type":"assistant","message":{"text":"\xff","usage":{"input_tokens":7}}}',
        ]))
        reader = claude_code.ClaudeCodeAdapter()
        self.assertEqual(reader._usage_from_file(self.path), {"input": 7, "total": 7})
        self.assertEqual([e.usage["input"] for e in reader._events_for_file(self.path)], [7])

    def test_codex_invalid_shapes_preserve_later_usage(self):
        self.path.write_bytes(b'\n'.join([
            b'[]', b'{"type":"session_meta","payload":[1]}',
            b'{"type":"turn_context","payload":[1]}',
            b'{"type":"event_msg","payload":{"type":"token_count","info":[1]}}',
            b'{"type":"token_usage_record","payload":{"usage":{"input_tokens":"bad"}}}',
            b'{"type":"event_msg","payload":{"type":"token_count","info":'
            b'{"total_token_usage":{"input_tokens":[1]},"last_token_usage":{"input_tokens":5}}}}',
            b'{"timestamp":"2026-01-01T00:00:00Z","type":"event_msg","payload":{"type":"token_count",'
            b'"info":{"total_token_usage":{"input_tokens":7},"last_token_usage":{"input_tokens":2}}}}',
        ]))
        reader = codex.CodexAdapter()
        row = reader._session_from_file(
            self.path, datetime.fromtimestamp(0, timezone.utc), datetime.now(timezone.utc),
        )
        self.assertEqual(row.resolved_usage()["input"], 7)
        self.assertEqual([e.usage["input"] for e in row.resolved_events()], [5, 2])
        for value in (True, "bad", [], {}, float("inf"), float("nan")):
            self.assertIsNone(reader._usage_from({"input_tokens": value}))

    def test_strict_zstd_discards_partial_output(self):
        proc = Mock(stdout=io.BytesIO(b"partial\n"), **{"wait.return_value": 1})
        with patch.object(base, "_stream_decompressed", return_value=proc):
            with self.assertRaises(OSError):
                list(base.iter_raw_lines_bounded(self.path.with_suffix(".zst"), strict=True))
        self.assertTrue(proc.stdout.closed)
        proc.wait.assert_called_once()

class GitReuseTests(unittest.TestCase):
    def git(self, cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.PIPE).decode().strip()

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.name", "tester")
        self.git(self.repo, "config", "user.email", "tester@example.org")
        self.cfg = config.Config(repo_root=self.repo, worktree_root="../trees")
        self.base = self.commit(self.repo, "shared", "base")
        self.runs = self.repo / ".taskboard" / "runs"
        self.runs.mkdir(parents=True)
        self.now = datetime.now(timezone.utc) + timedelta(days=1)

    def commit(self, path, name, value):
        (path / name).write_bytes(value.encode() + b"\n")
        self.git(path, "add", name)
        self.git(path, "commit", "-qm", value)
        return self.git(path, "rev-parse", "HEAD")

    def task(self, number, status="review"):
        tid = f"T{number:03}"
        item = Sheet(tid, tid, status, branch=f"task{number}", base=self.base, allow=["**"])
        path = checks.resolve_worktree(self.cfg, item)
        self.git(self.repo, "worktree", "add", "-q", "-b", item.branch, str(path), "main")
        return item, path

    def passed(self, item):
        head = self.git(self.repo, "rev-parse", item.branch)
        (self.runs / f"{item.id}.jsonl").write_bytes(json.dumps({
            "exit_code": 0, "passed": True, "head_sha": head,
        }).encode() + b"\n")

    def measured(self, fn):
        with patch.object(gitops, "_run", wraps=gitops._run) as calls:
            result = fn()
        args = [call.args[0] for call in calls.call_args_list]
        return result, Counter(a[1] if a[0] == "--no-optional-locks" else a[0] for a in args)

    def assert_snapshot_budget(self, calls, pairs, *, detached=0):
        try:
            gitops.branch_snapshot("main", self.repo, ahead_behind=True)
        except gitops.GitError as exc:
            self.assertIn("ahead-behind", str(exc))
            # Unsupported atom, followed by one successful tips-only snapshot.
            self.assertEqual((calls["for-each-ref"], calls["rev-list"]), (2, pairs), calls)
        else:
            self.assertEqual((calls["for-each-ref"], calls["rev-list"]), (1, 0), calls)
        self.assertEqual(calls["show-ref"], 0, calls)
        self.assertEqual(calls["symbolic-ref"], detached, calls)

    def test_standup_snapshot_counts_conflicts_drift_and_review_parity(self):
        ready, one = self.task(1)
        ready.base = self.commit(one, "first", "parent")
        self.commit(one, "second", "child")
        wrong, two = self.task(2)
        self.git(two, "switch", "-qc", "other")
        detached, three = self.task(3)
        self.git(three, "switch", "--detach", "-q")
        detached.base = ""
        for item in (ready, wrong, detached):
            self.passed(item)
        left, four = self.task(4, "doing")
        right, five = self.task(5, "rework")
        self.commit(four, "shared", "left")
        self.commit(five, "shared", "right")
        for path in (four, five):
            (path / "pending").write_bytes(b"pending")
        self.commit(self.repo, "shared", "target")
        items = [ready, wrong, detached, left, right]

        def collect():
            return standup.collect_standup(self.repo, self.cfg, items, now=self.now)

        expected_counts = checks.task_ahead_behind(ready, self.cfg, self.repo)
        expected_conflicts = checks.compute_conflicts(items, self.cfg, self.repo)
        with patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as compare:
            result, calls = self.measured(collect)
        self.assertEqual(set(compare.call_args.kwargs["changes"]), {s.id for s in items})
        self.assertEqual(result["conflicts"], expected_conflicts)
        self.assertEqual(result["summary"]["conflicts"], 3)
        self.assertEqual(expected_conflicts["pending"], [{"a": left.id, "b": right.id, "files": ["pending"]}])
        self.assertEqual([d["task"] for d in expected_conflicts["drift"]], [left.id, right.id])
        row, = result["ready"]
        self.assertEqual((row["id"], row["files_changed"]), (ready.id, 2))
        self.assertEqual((row["ahead"], row["behind"]), expected_counts)
        self.assertEqual([(s["id"], s["blockers"]) for s in result["blocked"]],
                         [(wrong.id, ["doctor_fail"]), (detached.id, ["doctor_fail"])])
        self.assertEqual([s["dirty"] for s in result["in_progress"]], [1, 1])
        self.assert_snapshot_budget(calls, 4, detached=1)
        self.assertEqual(calls["worktree"], 0, calls)  # Board root already resolved.
        self.assertEqual(calls["status"], 5, calls)
        self.assertEqual(calls["diff"], 5, calls)  # Three tips plus two drift baselines.
        # Two batches on Git with merge-tree --stdin, otherwise individual probes.
        self.assertLessEqual(calls["merge-tree"], 2 + 2 + 6, calls)
        self.assertLessEqual(calls.total() - calls["merge-tree"] - calls["rev-list"]
                             - calls["for-each-ref"], 12, calls)

        # Older Git supplies no counts. Missing registrations and failed
        # worktree listing must both use the live branch (including detached).
        plain = gitops.branch_snapshot(cwd=self.repo)
        for kwargs in ({"return_value": []}, {"side_effect": gitops.GitError("unavailable")}):
            with (patch.object(cli, "_branch_snapshot", return_value=plain),
                  patch.object(gitops, "worktree_list", **kwargs),
                  patch.object(gitops, "current_branch", wraps=gitops.current_branch) as live):
                self.assertEqual(collect(), result)
                live.assert_called_once_with(cwd=three)

    def test_missing_target_uses_chained_base_without_show_ref(self):
        task, tree = self.task(1, "doing")
        task.base = self.commit(tree, "first", "parent")
        self.commit(tree, "second", "child")
        task.allow = ["second"]
        self.cfg.target = "absent"
        expected = checks.task_ahead_behind(task, self.cfg, self.repo)
        self.assertEqual(expected, (1, 0))
        result, calls = self.measured(lambda: standup.collect_standup(self.repo, self.cfg, [task]))
        self.assertEqual(result["in_progress"][0]["ahead"], expected[0])
        self.assertEqual(calls["show-ref"], 0, calls)
        result, calls = self.measured(lambda: next_cmd.collect_next(self.repo, self.cfg, [task]))
        row, = result["awaiting_review"]
        self.assertEqual((row["commits"], row["violations"]), (1, 0))
        self.assertEqual(calls["show-ref"], 0, calls)

    def test_target_merge_blocked_and_main_notes_visible_from_linked_checkout(self):
        task, tree = self.task(1)
        self.commit(tree, "shared", "branch")
        self.passed(task)
        self.commit(self.repo, "shared", "target")
        notes_dir = self.repo / ".taskboard" / "notes"
        notes_dir.mkdir()
        (notes_dir / "T001.jsonl").write_bytes(
            b'{"timestamp":"2","text":"new"}\n{"timestamp":"1","text":"old"}\n'
        )
        missing = Sheet("T002", "gone", "review", base=self.base, branch="missing")
        main = standup.collect_standup(self.repo, self.cfg, [task], now=self.now)
        self.assertEqual(main["blocked"][0]["blockers"], ["merge_conflict"])
        # Notes are shared, but the passing test record exists only in the main checkout.
        result = standup.collect_standup(tree, self.cfg, [task, missing], now=self.now)
        failed, gone = result["blocked"]
        self.assertEqual(failed["blockers"], ["test_not_passed", "merge_conflict"])
        self.assertEqual(failed["last_note"]["text"], "new")
        self.assertEqual(gone["blockers"], ["missing_branch"])
        self.assertEqual(result["conflicts"]["errors"][0]["tasks"], [missing.id])

    def test_next_shared_checkout_single_diff_and_independent_scope(self):
        first, tree = self.task(1)
        self.commit(tree, "file", "change")
        second = Sheet("T002", "other", "doing", branch=first.branch, base=self.base,
                       extra={"worktree": str(tree)}, allow=["**"], deny=["file"])
        dirty, path = self.task(3, "doing")
        (path / "pending").write_bytes(b"x")
        items = [first, second, dirty]
        now = self.now.timestamp()

        def collect():
            return next_cmd.collect_next(self.repo, self.cfg, items, now=now)

        result, calls = self.measured(collect)
        self.assert_snapshot_budget(calls, 2)
        self.assertEqual((calls["status"], calls["diff"]), (2, 1), calls)
        self.assertEqual([r["violations"] for r in result["awaiting_review"]], [0, 1])
        self.assertEqual(result["in_progress"][0]["dirty"], 1)
        unbatched = [next_cmd.collect_next(self.repo, self.cfg, [item], now=now) for item in items]
        expected = dict(result)
        for section in ("awaiting_review", "in_progress"):
            expected[section] = [row for part in unbatched for row in part[section]]
        self.assertEqual(result, expected)
        self.assertEqual(next_cmd.render_next(result), next_cmd.render_next(expected))
        plain = gitops.branch_snapshot(cwd=self.repo)
        with patch.object(cli, "_branch_snapshot", return_value=plain):
            fallback, calls = self.measured(collect)
        self.assertEqual(fallback, result)
        self.assertEqual(calls["show-ref"], 0, calls)

    def test_case_only_target_miss_uses_git(self):
        task = Sheet("T001", "case", "doing", base=self.base)
        self.cfg.target = "MAIN"
        for exists in (True, False):
            with patch.object(gitops, "branch_exists", return_value=exists) as check:
                rev = checks.task_base_rev(task, self.cfg, self.repo, existing_branches={"main"})
                self.assertEqual(rev, "MAIN" if exists else self.base)
                check.assert_called_once_with("MAIN", cwd=self.repo)


    def test_switch_after_listing_and_stale_checkout_cannot_pass_review(self):
        item, tree = self.task(1)
        self.passed(item)
        rows = gitops.worktree_list(self.repo)
        self.git(tree, "switch", "-qc", "other")
        with patch.object(gitops, "worktree_list", return_value=rows):
            for state in ("other", "detached", "unborn", "stale"):
                if state == "detached":
                    self.git(tree, "switch", "-q", "--detach")
                elif state == "unborn":
                    self.git(tree, "switch", "--orphan", "empty")
                elif state == "stale":
                    tree.rename(self.root / "moved")
                    tree.mkdir()
                with self.subTest(state=state):
                    result, calls = self.measured(
                        lambda: standup.collect_standup(self.repo, self.cfg, [item]))
                    self.assertEqual(result["ready"], [])
                    self.assertEqual(result["blocked"][0]["blockers"], ["doctor_fail"])
                    self.assertEqual(calls["symbolic-ref"], int(state == "detached"))
                    self.assertEqual(calls["status"], int(state != "stale"))

    def test_live_status_preserves_rename_and_literal_paths(self):
        _, tree = self.task(1, "doing")
        self.git(tree, "mv", "shared", "renamed with spaces")
        (tree / "untracked file").write_bytes(b"pending")
        status, actual, oid = gitops.uncommitted_entries_and_branch(tree)
        self.assertEqual(status, gitops.uncommitted_entries(tree))
        self.assertEqual((actual, oid), ("task1", self.base))

    def test_moving_target_cannot_hide_scope_violation(self):
        task, tree = self.task(1)
        tip = self.commit(tree, "denied", "task")
        task.deny = ["denied"]
        self.passed(task)
        self.commit(self.repo, "unrelated", "main moved")
        with patch.object(gitops, "resolve_target_commit", return_value=tip):
            snapshot = cli._branch_snapshot(self.cfg, self.repo, ahead_behind=True)
            self.assertNotIn("ahead", snapshot[task.branch])
            result = standup.collect_standup(self.repo, self.cfg, [task])
            self.assertEqual(result["ready"], [])
            self.assertEqual(result["blocked"][0]["blockers"], ["scope_violation"])
            row, = next_cmd.collect_next(self.repo, self.cfg, [task])["awaiting_review"]
            self.assertEqual((row["commits"], row["violations"]), (1, 1))
        for unverified in ({}, {"target_tip": tip}):
            snapshot[task.branch].update(ahead=0, behind=0, **unverified)
            with patch.object(cli, "_branch_snapshot", return_value=snapshot):
                result = standup.collect_standup(self.repo, self.cfg, [task])
                self.assertEqual(result["blocked"][0]["blockers"], ["scope_violation"])

    def test_case_only_target_alias_matches_drift_and_scope(self):
        task, tree = self.task(1, "doing")
        task.base = self.commit(tree, "shared", "branch")
        self.commit(tree, "allowed", "later")
        task.deny = ["shared"]
        self.commit(self.repo, "shared", "target")
        expected = standup.collect_standup(self.repo, self.cfg, [task], now=self.now)
        self.assertEqual(expected["conflicts"]["drift"], [{"task": task.id, "files": ["shared"]}])
        expected_next = next_cmd.collect_next(self.repo, self.cfg, [task], now=0)
        self.cfg.target = "MAIN"
        with patch.object(gitops, "branch_exists", return_value=True) as alias:
            actual = standup.collect_standup(self.repo, self.cfg, [task], now=self.now)
            self.assertEqual(actual, expected)
            alias.assert_called_once_with("MAIN", cwd=self.repo)
            self.assertEqual(next_cmd.collect_next(self.repo, self.cfg, [task], now=0), expected_next)
            self.assertEqual(alias.call_count, 2)
            self.assertEqual(checks.compute_conflicts([task], self.cfg, self.repo), actual["conflicts"])
            self.assertEqual(alias.call_count, 3)
        with patch.object(gitops, "branch_exists", return_value=False) as absent:
            row, = next_cmd.collect_next(self.repo, self.cfg, [task])["awaiting_review"]
            self.assertEqual((row["commits"], row["violations"]), (1, 0))
            absent.assert_called_once()

    def test_snapshot_failure_uses_individual_refs(self):
        task, tree = self.task(1)
        self.commit(tree, "allowed", "task")
        self.passed(task)
        expected = standup.collect_standup(self.repo, self.cfg, [task], now=self.now)
        self.assertEqual(expected["summary"]["ready"], 1)
        with (patch.object(gitops, "branch_snapshot", side_effect=gitops.GitError("failed")),
              patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as compare):
            actual = standup.collect_standup(self.repo, self.cfg, [task], now=self.now)
            self.assertIsNone(compare.call_args.kwargs["branches"])
            self.assertEqual(actual, expected)

    def test_failed_snapshot_and_target_lookup_cannot_hide_denied_parent(self):
        task, tree = self.task(1)
        task.base = self.commit(tree, "denied", "parent")
        self.commit(tree, "allowed", "child")
        task.deny = ["denied"]
        self.passed(task)
        resolve = gitops.rev_parse

        def fail_target(ref, cwd=None):
            if ref == "refs/heads/main":
                raise gitops.GitError("unreadable target")
            return resolve(ref, cwd=cwd)

        with patch.object(gitops, "branch_snapshot", side_effect=gitops.GitError("snapshot")):
            result = standup.collect_standup(self.repo, self.cfg, [task])
            self.assertEqual(result["blocked"][0]["blockers"], ["scope_violation"])
            with patch.object(gitops, "rev_parse", fail_target):
                result = standup.collect_standup(self.repo, self.cfg, [task])
            self.assertEqual(result["ready"], [])
            self.assertEqual(result["blocked"][0]["blockers"], ["git_error"])

    def test_next_non_utf8_untracked_and_failed_status_are_not_clean(self):
        task, tree = self.task(1)
        tip = self.commit(tree, "allowed", "change")
        run = subprocess.run

        def dirty_status(args, **kwargs):
            if "--porcelain=v2" in args:
                header = f"# branch.oid {tip}\0# branch.head {task.branch}\0".encode()
                return subprocess.CompletedProcess(args, 0, header + b"? dirty-\xff\0", b"")
            return run(args, **kwargs)

        with patch.object(subprocess, "run", dirty_status):
            entries, _, _ = gitops.uncommitted_entries_and_branch(tree)
            self.assertEqual(entries, [("??", ["dirty-\ufffd"])])
            result = next_cmd.collect_next(self.repo, self.cfg, [task])
            self.assertEqual(result["awaiting_review"], [])
            self.assertEqual(result["in_progress"][0]["dirty"], 1)
        with patch.object(gitops, "uncommitted_entries_and_branch", side_effect=gitops.GitError("status")):
            result = next_cmd.collect_next(self.repo, self.cfg, [task])
            self.assertEqual(result["awaiting_review"], [])
            self.assertIsNone(result["in_progress"][0]["dirty"])
            self.assertIn("状态未知", next_cmd.render_next(result))

    def test_next_does_not_promote_mismatched_branch_or_head_and_standup_handles_target_oserror(self):
        task, tree = self.task(1, "doing")
        self.commit(tree, "feat.py", "work")
        self.git(tree, "switch", "-qc", "other")
        self.assertEqual(next_cmd.collect_next(self.repo, self.cfg, [task])["awaiting_review"], [])
        self.git(tree, "switch", "-q", task.branch)
        with patch.object(
            gitops,
            "uncommitted_entries_and_branch",
            return_value=([], task.branch, "0" * 40),
        ):
            self.assertEqual(next_cmd.collect_next(self.repo, self.cfg, [task])["awaiting_review"], [])

        review_task, review_tree = self.task(2, "review")
        self.commit(review_tree, "ok.py", "ok")
        self.passed(review_task)
        with (
            patch.object(cli, "_branch_snapshot", side_effect=gitops.GitError("snap")),
            patch.object(
                gitops,
                "rev_parse",
                side_effect=lambda ref, cwd=None: (_ for _ in ()).throw(PermissionError("denied"))
                if ref == "refs/heads/main"
                else self.git(self.repo, "rev-parse", ref),
            ),
            patch.object(checks, "compute_conflicts", wraps=checks.compute_conflicts) as conflict_spy,
        ):
            res = standup.collect_standup(self.repo, self.cfg, [review_task], now=self.now)
        self.assertEqual(res["ready"], [])
        self.assertEqual(res["blocked"][0]["blockers"], ["git_error"])
        self.assertTrue(conflict_spy.call_args.kwargs["target_error"])

    def test_gemini_iteration_error_marks_incomplete_and_corrupt_event_merge_preserves_repair(self):
        from agent_taskboard.adapters import gemini_cli

        gem_root = self.root / "gem"
        chats = gem_root / "tmp" / "proj" / "chats"
        chats.mkdir(parents=True)
        payload = json.dumps({"sessionId": "s1", "lastUpdated": self.now.isoformat()})
        f1 = chats / "session-1.json"
        f2 = chats / "session-2.json"
        f1.write_text(payload, encoding="utf-8")
        f2.write_text(json.dumps({"sessionId": "s2", "lastUpdated": self.now.isoformat()}), encoding="utf-8")
        cdir = self.root / "gem-cache"
        store1 = cache.ParseCache(cdir)
        adapter = gemini_cli.GeminiCliAdapter(gem_root)
        list(adapter.sessions(self.now - timedelta(days=2), cache=store1))
        store1.mark_adapter_complete(adapter.name)
        store1.finish()
        self.assertEqual(len(list(cdir.glob("*.json"))), 2)

        real_scandir = os.scandir

        class BrokenIter:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._it = iter(self._inner.__enter__())
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def __iter__(self):
                yield next(self._it)
                raise FileNotFoundError("vanished mid-scan")

        def flaky_scandir(path):
            inner = real_scandir(path)
            if Path(path) == chats:
                return BrokenIter(inner)
            return inner

        store2 = cache.ParseCache(cdir)
        with patch.object(os, "scandir", side_effect=flaky_scandir):
            list(adapter.sessions(self.now - timedelta(days=2), cache=store2))
        store2.mark_adapter_complete(adapter.name)
        store2.finish()
        self.assertEqual(len(list(cdir.glob("*.json"))), 2)

        # Corrupt-events merge check: Writer A repairs events, Writer B writes usage
        # after loading the old corrupt events -> must reread and keep Writer A's repair.
        src = self.root / "merge.jsonl"
        src.write_text("hello\n", encoding="utf-8")
        st = src.stat()
        mdir = self.root / "merge-cache"
        init = cache.ParseCache(mdir)
        rec = init.put("demo", src, st, cache.encode_meta(session_id="demo"))
        init.flush()
        cfile, = mdir.glob("demo__*.json")
        raw = json.loads(cfile.read_text(encoding="utf-8"))
        raw["has_events"] = True
        raw["events"] = [["broken"]]
        cfile.write_text(json.dumps(raw), encoding="utf-8")

        writer_a = cache.ParseCache(mdir)
        writer_b = cache.ParseCache(mdir)
        rec_a = writer_a.get("demo", src, st)
        rec_b = writer_b.get("demo", src, st)
        writer_a.enable_late_flush()
        writer_b.enable_late_flush()
        writer_a.set_events(rec_a, [base.SessionEvent(None, "repaired")])
        writer_b.set_usage(rec_b, {"input": 5, "total": 5})

        verify = cache.ParseCache(mdir)
        final = verify.get("demo", src, st)
        self.assertEqual(final.usage, {"input": 5, "total": 5})
        self.assertEqual(verify.decode_events(final), [base.SessionEvent(None, "repaired")])

    def test_scaling_distinct_worktrees_tips_and_legacy_git(self):
        items = []
        original = gitops._run

        def legacy(args, *args2, **kwargs):
            if args[0] == "for-each-ref" and "ahead-behind:" in args[1]:
                raise gitops.GitError("unknown field name: ahead-behind")
            return original(args, *args2, **kwargs)

        for n in (1, 3, 5):
            for index in range(len(items) + 1, n + 1):
                task, tree = self.task(index, "doing")
                self.commit(tree, f"file-{index}", f"change-{index}")
                items.append(task)

            def collect():
                return standup.collect_standup(self.repo, self.cfg, items, now=self.now)

            with (patch.object(gitops, "uncommitted_entries_and_branch",
                               wraps=gitops.uncommitted_entries_and_branch) as statuses,
                  patch.object(gitops, "merge_tree_pairs", wraps=gitops.merge_tree_pairs) as pairs):
                expected, calls = self.measured(collect)
                self.assert_snapshot_budget(calls, n)
                self.assertEqual((calls["status"], calls["diff"], statuses.call_count), (n, n, n))
                self.assertEqual(len(pairs.call_args.args[0]), n * (n - 1) // 2)
            with patch.object(gitops, "_run", side_effect=legacy) as run:
                self.assertEqual(collect(), expected)
                args = [call.args[0] for call in run.call_args_list]
                self.assertEqual(sum(a[0] == "for-each-ref" for a in args), 2)
                self.assertEqual(sum(a[0] == "rev-list" for a in args), n)
                self.assertEqual(sum(a[0] == "diff" for a in args), n)
                self.assertEqual(sum("status" in a and "--branch" in a for a in args), n)
                self.assertFalse(any(a[0] in ("show-ref", "symbolic-ref") for a in args))

class StartupTests(unittest.TestCase):
    def test_locked_imports(self):
        counts = doctor._startup_modules()
        keys = ("cli_parser", "mcp_server", "mcp_scan", "top_tui", "adapters_load")
        self.assertEqual(tuple(counts[k] for k in keys), (6, 3, 3, 11, 3))
        self.assertIs(counts["sqlite3_loaded"], False)
