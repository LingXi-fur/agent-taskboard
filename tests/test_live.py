"""Live task snapshots: Git changes, deferred adapters and history after cleanup."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import cli, config, demo, doctor, gitops, notes, serve, sessions, sheet, usage
from agent_taskboard.adapters.base import Session
from agent_taskboard.live import LiveSummaries, linked_activity


def wait_for(condition):
    deadline = time.monotonic() + 15
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for background summary")
        time.sleep(0.01)


class LiveSummariesTests(unittest.TestCase):
    def test_task_dates_preserve_recorded_days_and_ignore_invalid_metadata(self):
        for raw, expected in (
            (None, None), ("", None), ("unrecognized", None), ("2026-02-29", None),
            ("2024-02-29", "2024-02-29"),
            ("2025-02-01T22:01:00Z", "2025-02-01T22:01:00+00:00"),
            (datetime(2024, 6, 1, tzinfo=timezone.utc), "2024-06-01T00:00:00+00:00"),
        ):
            with self.subTest(raw=raw):
                task = sheet.Sheet("T100", "Day filter", "todo", created=raw)
                self.assertEqual(serve._progress_rows([task], None)[0]["created_at"], expected)

    def test_slow_result_after_a_remap_never_wins(self):
        cache = LiveSummaries()
        root = Path("a")
        gate = threading.Event()
        entered = threading.Event()
        calls = []

        def blocked():
            calls.append(1)
            entered.set()
            gate.wait(15)
            return {"T001": "old"}

        try:
            self.assertEqual(cache.get(root, "activity", ("a",), blocked), ("pending", {}))
            self.assertTrue(entered.wait(5))
            for _ in range(8):
                self.assertEqual(cache.get(root, "activity", ("a",), blocked), ("pending", {}))
            self.assertEqual(cache.get(root, "activity", ("b",), lambda: {"T001": "new"}), ("pending", {}))
            # Same task ID in another workspace must not wait for this repo.
            cache.get(Path("b"), "activity", ("a",), lambda: {"T001": "other"})
            wait_for(lambda: cache.revision(Path("b")))
            self.assertEqual(cache.revision(root), 0)
        finally:
            gate.set()
        wait_for(lambda: cache.revision(root))
        self.assertEqual(cache.revision(root), 1)
        self.assertEqual(cache.get(root, "activity", ("b",), blocked), ("ready", {"T001": "new"}))
        self.assertEqual(calls, [1])

    def test_error_is_bounded_and_no_error_text_is_returned(self):
        root = Path("a")
        cache = LiveSummaries()

        def fail():
            raise RuntimeError("sensitive session data")

        self.assertEqual(cache.get(root, "usage", (), fail), ("pending", {}))
        wait_for(lambda: cache.revision(root))
        self.assertEqual(cache.get(root, "usage", (), fail), ("unavailable", {}))
        self.assertEqual(cache.revision(root), 1)

    def test_only_explicit_github_pull_request_links_are_displayed(self):
        task = sheet.Sheet(id="T001", title="Review", status="review", agent="team")
        base = "https://github.com"
        for raw in (None, 17, "javascript:run()", base + ".invalid/a/b/pull/2",
                    base + "/a/../pull/2", base + "/a/b/pull/1?key=hidden"):
            task.extra["pr_url"] = raw
            self.assertIsNone(serve._pull_request_url(task))
        task.extra["pr_url"] = base + "/example/a-project/pull/17"
        self.assertEqual(serve._pull_request_url(task), task.extra["pr_url"])

    def test_scan_cap_and_invalid_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entries = [("M", ["../escape", "missing", "ignored"])]
            with patch.object(serve.time, "monotonic", return_value=31):
                self.assertEqual(serve._dirty_stamps(root, entries, limit=2), [None, None, 2])


class LiveBoardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = demo.create_demo_env()
        cls.addClassCleanup(cls.env.cleanup)
        cls.enterClassContext(demo.isolated_git_environment())
        cls.enterClassContext(patch.dict(os.environ, cls.env.sessions_env))
        cls.repo = cls.env.repo_root
        cls.cfg = config.load_config(cls.repo)
        cls.wt = config.resolve_worktree_root(cls.cfg) / "T005"

    def test_paused_board_skips_adapters_and_respects_redaction(self):
        server = serve.build_server(self.repo, port=0, read_only=False)
        server.low_resource = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path):
            with opener.open(f"http://127.0.0.1:{server.server_port}/{path}", timeout=15) as resp:
                return resp.read()

        try:
            with (
                patch.object(serve.budgets, "compute") as budget,
                patch.object(server, "deferred_summary") as deferred,
                patch.object(usage, "task_usage") as usage_scan,
                patch.object(cli, "_session_activity_by_task") as activity,
                patch.object(sessions, "collect_sessions") as scan,
            ):
                self.assertIn(b'name="atb-low-resource"', get(""))
                self.assertEqual(json.loads(get("api/v1/overview?activity=paused"))["budgets"], [])
                notes.append_note(self.repo, "T005", "local note", "test")
                for private in (False, True):
                    server.redact = private
                    data = json.loads(get("api/v1/tasks?activity=paused"))
                    self.assertEqual(data["activity_source"], "none")
                    self.assertEqual(data["activity_state"], "paused")
                    self.assertFalse(any(r["stale"] for r in data["tasks"]))
                    row = next(r for r in data["tasks"] if r["id"] == "T005")
                    self.assertEqual("latest_note" in row, not private)
                    self.assertIsNotNone(datetime.fromisoformat(row["created_at"]))
                server.redact = False
                detail = json.loads(get("api/v1/tasks/T005?activity=paused"))
                self.assertEqual((detail["usage_state"], detail["usage"]), ("paused", {}))
                for adapter in (budget, deferred, usage_scan, activity, scan):
                    adapter.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_first_event_checks_for_saves_since_another_tabs_sample(self):
        server = serve.build_server(self.repo, port=0, read_only=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            notes_dir = notes.storage_root(self.repo) / ".taskboard/notes"
            files = server.files[self.repo]
            files.sample(notes_dir, lambda: b"event: progress\ndata: {}\n\n")
            files._until = float("inf")  # hold this window open on slow runners
            notes.append_note(self.repo, "T005", "saved just before reconnect", "test")
            url = f"http://127.0.0.1:{server.server_port}/api/v1/stream?progress=1"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with patch.object(server, "stream_checksum", return_value="unchanged"):
                with opener.open(url, timeout=8) as response:
                    self.assertEqual(response.readline(), b"event: progress\n")
                    data = json.loads(response.readline().decode().removeprefix("data: "))
                    row = next(r for r in data["tasks"] if r["id"] == "T005")
                    self.assertEqual(row["latest_note"]["text"], "saved just before reconnect")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_compact_note_event_and_history_during_blocked_git(self):
        gate = threading.Event()
        server = serve.build_server(self.repo, port=0, read_only=False, poll=0.1)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}/api/v1/"
        try:
            with (
                patch.object(server, "stream_checksum", side_effect=lambda *a, **kw: gate.wait(15)),
                patch.object(cli, "_review_payload", side_effect=AssertionError("review")),
                patch.object(serve, "_payload_tasks", side_effect=AssertionError("tasks")),
                patch.object(sessions, "collect_sessions", side_effect=AssertionError("sessions")),
                opener.open(base + "stream?progress=1&delta=notes", timeout=8) as stream,
            ):
                def event(kind):
                    self.assertEqual(stream.readline(), f"event: {kind}\n".encode())
                    value = json.loads(stream.readline().removeprefix(b"data: "))
                    self.assertEqual(stream.readline(), b"\n")
                    return value

                self.assertTrue(event("progress")["note_updates"])
                event("refresh")
                text = "增量" * 130
                note = notes.append_note(self.repo, "T005", text, "private author")
                self.assertEqual(event("notes"), {"updates": [{
                    "id": "T005", "latest_note": {"text": text[:160], "timestamp": note["timestamp"]},
                }]})
                with opener.open(base + "tasks/T005/notes", timeout=8) as response:
                    data = json.load(response)
                self.assertEqual(data, {"id": "T005", "notes": notes.load_notes(self.repo, "T005")[-3:]})
                self.assertEqual(data["notes"][-1], note)
                # A second independent write must not be preceded by another refresh.
                notes.append_note(self.repo, "T005", "another save", "tester")
                self.assertEqual(event("notes")["updates"][0]["latest_note"]["text"], "another save")
                for task, code in (("bad!", 400), ("T999", 404)):
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        opener.open(base + f"tasks/{task}/notes", timeout=8)
                    self.assertEqual(error.exception.code, code)
                    error.exception.close()
                with patch.object(cli, "_load_task", return_value=sheet.Sheet("T999", "wrong", "doing")):
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        opener.open(base + "tasks/T005/notes", timeout=8)
                    self.assertEqual(error.exception.code, 404)
                    error.exception.close()
        finally:
            gate.set()
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_sheet_push_precedes_git_and_hides_private_notes(self):
        notes.append_note(self.repo, "T005", "Review complete", "test")
        for read_only, redact in ((False, False), (False, True), (True, False)):
            with self.subTest(read_only=read_only, redact=redact):
                gate = threading.Event()
                server = serve.build_server(
                    self.repo, host="127.0.0.1", port=0, poll=1,
                    read_only=read_only, redact=redact,
                )
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    # Hold back every Git-based refresh. The progress event must
                    # arrive first, without a readiness claim or test output.
                    with patch.object(server, "stream_checksum", side_effect=lambda *args, **kwargs: gate.wait(15)):
                        url = f"http://127.0.0.1:{server.server_port}/api/v1/stream?progress=1"
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        if read_only or redact:
                            url += "&delta=notes"
                            history = f"http://127.0.0.1:{server.server_port}/api/v1/tasks/T005/notes"
                            with self.assertRaises(urllib.error.HTTPError) as error:
                                opener.open(history, timeout=8)
                            self.assertEqual(error.exception.code, 403)
                            error.exception.close()
                        with opener.open(url, timeout=8) as response:
                            self.assertEqual(response.readline(), b"event: progress\n")
                            data = json.loads(response.readline().decode().removeprefix("data: "))
                            row = next(item for item in data["tasks"] if item["id"] == "T005")
                            self.assertNotIn("ready", row)
                            self.assertNotIn("body", row)
                            self.assertIsNotNone(datetime.fromisoformat(row["created_at"]))
                            if read_only or redact:
                                self.assertFalse(data["note_updates"])
                                self.assertIsNone(row["latest_note"])
                            else:
                                self.assertEqual(row["latest_note"]["text"], "Review complete")
                                notes.append_note(self.repo, "T005", "Second update", "test")
                                # The first checksum is still blocked. The next
                                # progress event must not queue behind that call.
                                for _ in range(8):
                                    if response.readline() == b"event: progress\n":
                                        break
                                data = json.loads(response.readline().decode().removeprefix("data: "))
                                row = next(item for item in data["tasks"] if item["id"] == "T005")
                                self.assertEqual(row["latest_note"]["text"], "Second update")
                            gate.set()
                finally:
                    gate.set()
                    server.shutdown()
                    server.server_close()
                    thread.join(5)

    def test_saver_probe_tracks_edits_saves_and_staging(self):
        path = self.wt / "tests" / "quiet_probe.py"
        self.assertFalse(path.exists())
        rows = [s for s in serve._sheets(self.repo) if s.id == "T005"]
        self.assertEqual(len(rows), 1)
        quiet = serve.QuietCheckouts(self.repo)

        def probe():
            result = serve._worktree_checksum(self.repo, self.cfg, rows, quiet=quiet)
            self.assertEqual(result, serve._worktree_checksum(self.repo, self.cfg, rows))
            return result

        initial = probe()
        self.assertEqual(initial, probe())
        try:
            path.write_bytes(b"value = 1\n")
            os.utime(path, (1600000000, 1600000000))
            edited = probe()
            self.assertNotEqual(initial, edited)
            path.write_bytes(b"value = 2\n")
            os.utime(path, (1600000001, 1600000001))
            saved = probe()
            self.assertNotEqual(edited, saved)
            gitops._run(["add", "--", "tests/quiet_probe.py"], cwd=self.wt)
            self.assertNotEqual(saved, probe())
        finally:
            gitops._run(["restore", "--staged", "--", "tests/quiet_probe.py"], cwd=self.wt, check=False)
            path.unlink(missing_ok=True)
        self.assertEqual(initial, probe())

    def test_same_modified_path_with_same_size_still_refreshes(self):
        file = self.wt / "src/cache/store.py"
        before = file.read_bytes()
        st = file.stat()
        try:
            file.write_bytes(b"value = 1\n")
            os.utime(file, (1600000000, 1600000000))
            entries = gitops.uncommitted_entries(self.wt)
            checksum = serve._worktree_checksum(self.repo, self.cfg)
            file.write_bytes(b"value = 2\n")
            os.utime(file, (1600000001, 1600000001))
            self.assertEqual(gitops.uncommitted_entries(self.wt), entries)
            self.assertNotEqual(serve._worktree_checksum(self.repo, self.cfg), checksum)
        finally:
            file.write_bytes(before)
            os.utime(file, ns=(st.st_atime_ns, st.st_mtime_ns))

    def test_live_activity_uses_direct_evidence_without_reading_transcripts(self):
        moment = datetime.now(timezone.utc)

        def unexpected():
            raise AssertionError("live refresh tried to read full history")

        sheets = serve._sheets(self.repo)
        branch = next(item.branch for item in sheets if item.id == "T005")
        items = [
            Session("test", "other", cwd=str(self.repo), last_active_at=moment, events_loader=unexpected),
            Session("test", "local", cwd=str(self.wt), last_active_at=moment, usage_loader=unexpected,
                    events_loader=unexpected, last_message="secret?", last_message_role="assistant"),
            Session("test", "older", branch=branch, last_active_at=moment.replace(year=2020)),
        ]
        with patch.object(sessions, "collect_sessions", return_value=(items, [])):
            result = linked_activity(self.cfg, sheets)
        self.assertEqual(result, {"T005": {"end": moment, "last_message_role": "assistant", "last_message": "?"}})

    def test_unregistered_checkout_changes_count_without_inventing_a_task(self):
        sheets = serve._sheets(self.repo)
        count = serve._other_worktree_count(self.repo, self.cfg, sheets)
        before = serve._worktree_checksum(self.repo, self.cfg)
        other = self.env.root / "another checkout"
        gitops.worktree_add(other, "independent", self.cfg.target, cwd=self.repo)
        try:
            self.assertEqual(serve._other_worktree_count(self.repo, self.cfg, sheets), count + 1)
            self.assertNotEqual(before, serve._worktree_checksum(self.repo, self.cfg))
            self.assertEqual(serve._sheets(self.repo), sheets)
        finally:
            gitops.worktree_remove(other, cwd=self.repo)

    def test_history_survives_branch_cleanup_and_never_shows_unrelated_diff(self):
        # The demo's completed T007 has a historical branch, no local ref,
        # a successful test and a real merge event. Also check an empty ref.
        for tid in ("T007", "T009"):
            new = self.repo / ".taskboard/tasks/T009.md"
            if tid == "T009":
                new.write_text(sheet.dump(sheet.Sheet(id=tid, title="Review", status="done")), encoding="utf-8")
            try:
                with patch.object(cli, "_structured_diffstat", side_effect=AssertionError):
                    detail = serve._payload_task(self.repo, self.cfg, tid, usage_data={})
                self.assertTrue(detail["history_only"])
                self.assertFalse(detail["ready"])
                self.assertIn("missing_branch", {item["code"] for item in detail["blockers"]})
                self.assertEqual(detail["diffstat"]["files"], [])
                if tid == "T007":
                    self.assertEqual(detail["test"]["result"], "ok")
                    self.assertTrue(any(item["kind"] == "merge" for item in detail["events"]))
            finally:
                if tid == "T009":
                    new.unlink()

    def test_blocked_sessions_never_hold_up_tasks_detail_or_note_updates(self):
        gate = threading.Event()
        moment = datetime.now(timezone.utc).replace(microsecond=0)
        calls = []

        def activity(*args):
            calls.append("activity")
            gate.wait(60)
            return {"T005": {"end": moment, "last_message": "private message?"}}

        def totals(*args):
            calls.append("usage")
            gate.wait(60)
            return {"T005": {"sessions": 1, "total": 12}}

        server = serve.build_server(self.repo, host="127.0.0.1", port=0, poll=0.2, read_only=False)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path=""):
            url = f"http://127.0.0.1:{server.server_port}/api/v1/tasks{path}?activity=deferred"
            with opener.open(url, timeout=15) as response:
                return json.load(response)

        def row(data):
            return next(item for item in data["tasks"] if item["id"] == "T005")

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                patch.object(serve, "linked_activity", activity),
                patch.object(cli, "_session_activity_by_task", side_effect=AssertionError),
                patch.object(usage, "task_usage", totals),
                patch.object(doctor, "_check_gc_leftovers", side_effect=AssertionError),
                patch.object(doctor, "_check_adapters", side_effect=AssertionError),
            ):
                first = get()
                self.assertEqual(first["activity_state"], "pending")
                self.assertEqual(first["activity_source"], "worktree_or_branch")
                self.assertFalse(row(first)["stale"])
                notes.append_note(self.repo, "T005", "Review <tag> & next step", "test")
                self.assertEqual(row(get())["latest_note"]["text"], "Review <tag> & next step")
                server.redact = True
                self.assertNotIn("latest_note", row(get()))
                server.redact = False
                detail = get("/T005")
                self.assertEqual(detail["usage_state"], "pending")
                self.assertEqual(detail["usage"], {})
                initial = server.stream_checksum(self.repo)
                gate.set()
                wait_for(lambda: server.summaries.revision(self.repo) == 2)
                self.assertNotEqual(server.stream_checksum(self.repo), initial)
                final = get()
                self.assertEqual(final["activity_state"], "ready")
                self.assertEqual(row(final)["session_activity_at"], moment.strftime("%Y-%m-%dT%H:%M:%SZ"))
                self.assertNotIn("private message", json.dumps(final))
                self.assertEqual(get("/T005")["usage"]["total"], 12)
                self.assertCountEqual(calls, ["activity", "usage"])
        finally:
            gate.set()
            server.shutdown()
            server.server_close()
            thread.join(5)
