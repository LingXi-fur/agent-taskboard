"""Regression tests for Iter 43 hardening:

1. Safe atomic CLI ``--out``/``--html`` writers and bounded ``O_NONBLOCK`` input readers.
2. Worktree isolation across ``_done_blockers``, ``serve``, ``checks``, ``next_cmd``, ``peer_review``.
3. Strict test-evidence ``bool``/``float`` checks and ``atb watch`` ``test_fail``/``stall`` fixes.
4. ``serve.py`` & ``live.py`` SSE framing, ``day`` validation, ``_clean_str_list``, symlink-root stamps.
5. Terminal escape, BiDi, and Markdown/prompt sanitization across ``prompts``, ``peer_review``, ``watch``, ``next_cmd``.
6. ``handoff`` stale ``id`` eviction, ``_fingerprint`` ``.DS_Store``/reparse handling, ``clipboard`` & ``demo`` safety.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import (
    _fingerprint,
    checks,
    cli,
    clipboard,
    config,
    demo,
    gitops,
    handoff,
    live,
    next_cmd,
    peer_review,
    prompts,
    review_verdict,
    runner,
    serve,
    sheet as sheet_mod,
    watch,
)
from agent_taskboard.errors import AtbError


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def _init_repo(base: Path, *, name: str = "repo", target: str = "main", test: str = "") -> Path:
    repo = base / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-qm", "init")
    board = repo / ".taskboard"
    (board / "tasks").mkdir(parents=True)
    (board / "config.toml").write_text(
        f'target = "{target}"\nworktree_root = "../wts"\ntest = "{test}"\n',
        encoding="utf-8",
    )
    return repo


def _create_started_task(
    base: Path,
    repo: Path,
    *,
    tid: str = "T001",
    status: str = "doing",
    branch: str = "feat/t001",
    allow: list[str] | None = None,
) -> tuple[sheet_mod.Sheet, Path]:
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    wt = base / "wts" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", branch, str(wt), "main")
    (wt / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(wt, "add", "src/app.py")
    _git(wt, "commit", "-qm", f"{tid} change")
    task = sheet_mod.Sheet(
        id=tid,
        title=f"Task {tid}",
        status=status,
        agent="codex",
        branch=branch,
        base=base_sha,
        allow=allow if allow is not None else ["src/**"],
        deny=[],
        depends=[],
        body="## Goal\nShip it.\n",
    )
    (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
        sheet_mod.dump(task), encoding="utf-8"
    )
    return task, wt


class TestIter43WritersAndReaders(unittest.TestCase):
    def test_cli_out_and_html_reject_symlinks_and_missing_parents_without_status_flip(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            _create_started_task(base, repo, tid="T001", status="doing")
            outside = base / "outside.txt"
            outside.write_text("KEEP_ME", encoding="utf-8")
            missing_out = base / "missing_dir" / "out.md"

            with contextlib.chdir(repo):
                # Missing parent on review --out MUST fail BEFORE flipping status to review.
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(["review", "T001", "--out", str(missing_out)])
                self.assertEqual(rc, 2)
                self.assertIn("cannot write review output", err.getvalue())
                self.assertFalse(missing_out.parent.exists())
                reloaded = sheet_mod.parse(
                    (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8")
                )
                self.assertEqual(reloaded.status, "doing")

                # Missing parent on board --html and pr --out must not create parent dirs.
                for argv, needle in (
                    (["board", "--html", str(missing_out)], "cannot write board"),
                    (["pr", "T001", "--out", str(missing_out)], "cannot write PR output"),
                    (["review", "--peer", "T001", "--out", str(missing_out)], "cannot write"),
                ):
                    o, e = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                        code = cli.main(argv)
                    self.assertEqual(code, 2, argv)
                    self.assertIn(needle, e.getvalue(), argv)
                    self.assertFalse(missing_out.parent.exists())

                if os.name != "nt":
                    link = base / "link.out"
                    link.symlink_to(outside)
                    for argv, needle in (
                        (["review", "T001", "--out", str(link)], "cannot write review output"),
                        (["review", "--peer", "T001", "--out", str(link)], "cannot write"),
                        (["board", "--html", str(link)], "cannot write board"),
                        (["pr", "T001", "--out", str(link)], "cannot write PR output"),
                    ):
                        o, e = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                            code = cli.main(argv)
                        self.assertEqual(code, 2, argv)
                        self.assertIn(needle, e.getvalue(), argv)
                        self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP_ME")
                    reloaded2 = sheet_mod.parse(
                        (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8")
                    )
                    self.assertEqual(reloaded2.status, "doing")

                    # Read-only parent directory MUST fail review --out BEFORE flipping status.
                    if os.geteuid() != 0:
                        ro_dir = base / "ro_dir"
                        ro_dir.mkdir()
                        ro_dir.chmod(0o555)
                        try:
                            o, e = io.StringIO(), io.StringIO()
                            with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                                code = cli.main(["review", "T001", "--out", str(ro_dir / "out.md")])
                            self.assertEqual(code, 2)
                            self.assertIn("cannot write review output", e.getvalue())
                            reloaded_ro = sheet_mod.parse(
                                (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8")
                            )
                            self.assertEqual(reloaded_ro.status, "doing")
                        finally:
                            ro_dir.chmod(0o755)

                # NUL-byte output path raises AtbError (rc=2), never raw ValueError.
                o, e = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                    rc_nul = cli.main(["review", "T001", "--out", "bad\x00out.md"])
                self.assertEqual(rc_nul, 2)
                self.assertIn("cannot write review output", e.getvalue())

                # Valid target succeeds atomically and flips status for single review.
                good = base / "ok_review.md"
                o, e = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                    self.assertEqual(cli.main(["review", "T001", "--out", str(good)]), 0)
                self.assertTrue(good.is_file())
                reloaded3 = sheet_mod.parse(
                    (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8")
                )
                self.assertEqual(reloaded3.status, "review")

    def test_bounded_verdict_body_and_rework_readers(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            big_verdict = base / "big_verdict.md"
            big_verdict.write_bytes(b"a" * (review_verdict._MAX_VERDICT_BYTES + 1))
            with self.assertRaises(AtbError) as ctx:
                review_verdict.parse_verdict_file(big_verdict, "T001")
            self.assertIn("too large", str(ctx.exception))

            with self.assertRaises(AtbError) as ctx_miss:
                review_verdict.parse_verdict_file(base / "absent.md", "T001")
            self.assertIn("verdict file not found", str(ctx_miss.exception))

            big_body = base / "big_body.md"
            big_body.write_bytes(b"b" * (cli._MAX_BODY_BYTES + 1))
            with self.assertRaises(AtbError) as ctx_body:
                cli._read_body_argument(f"@{big_body}")
            self.assertIn("too large", str(ctx_body.exception))

            with self.assertRaises(AtbError) as ctx_dir:
                cli._read_body_argument(f"@{base}")
            self.assertIn("body file", str(ctx_dir.exception))

            # Empty path and NUL-byte paths raise AtbError, never ValueError.
            with self.assertRaises(AtbError):
                cli._read_body_argument("@")
            with self.assertRaises(AtbError):
                cli._read_body_argument("@bad\x00body.md")
            with self.assertRaises(AtbError):
                review_verdict.parse_verdict_file("", "T001")
            with self.assertRaises(AtbError):
                review_verdict.parse_verdict_file("bad\x00verdict.md", "T001")

            # Unsearchable parent dir (chmod 0000) raises AtbError, never raw PermissionError.
            if os.name != "nt" and os.geteuid() != 0:
                locked = base / "no_search"
                locked.mkdir()
                secret = locked / "file.md"
                secret.write_text("hi", encoding="utf-8")
                locked.chmod(0o000)
                try:
                    with self.assertRaises(AtbError):
                        cli._read_body_argument(f"@{secret}")
                    with self.assertRaises(AtbError):
                        review_verdict.parse_verdict_file(secret, "T001")
                finally:
                    locked.chmod(0o755)

            # Bounded stdin for binary buffer and text-only stream.
            fake_stdin_bin = mock.Mock()
            fake_stdin_bin.buffer = io.BytesIO(b"x" * (cli._MAX_BODY_BYTES + 1))
            with mock.patch.object(cli.sys, "stdin", fake_stdin_bin):
                with self.assertRaises(AtbError) as ctx_sb:
                    cli._read_body_argument("-")
                self.assertIn("too large", str(ctx_sb.exception))

            fake_stdin_txt = io.StringIO("y" * (cli._MAX_BODY_BYTES + 1))
            with mock.patch.object(cli.sys, "stdin", fake_stdin_txt):
                with self.assertRaises(AtbError) as ctx_st:
                    cli._read_body_argument("-")
                self.assertIn("too large", str(ctx_st.exception))

            # Oversize rework note file fails cleanly.
            repo = _init_repo(base)
            _create_started_task(base, repo, tid="T001", status="review")
            big_note = base / "big_note.md"
            big_note.write_bytes(b"n" * (cli._MAX_REWORK_NOTE_BYTES + 1))
            with contextlib.chdir(repo):
                o, e = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                    rc = cli.main(["rework", "T001", "--note", f"@{big_note}"])
                self.assertEqual(rc, 2)
                self.assertIn("too large", e.getvalue())

            # Non-blocking rejection of FIFOs (must not hang with no writer).
            if hasattr(os, "mkfifo"):
                fifo = base / "pipe.md"
                os.mkfifo(fifo)
                with self.assertRaises(AtbError) as ctx_fv:
                    review_verdict.parse_verdict_file(fifo, "T001")
                self.assertIn("not a file", str(ctx_fv.exception))
                with self.assertRaises(AtbError) as ctx_fb:
                    cli._read_body_argument(f"@{fifo}")
                self.assertIn("not a regular file", str(ctx_fb.exception))


class TestIter43WorktreeIsolationAndRefs(unittest.TestCase):
    def test_done_blockers_rejects_plain_dir_and_wrong_branch_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            task, wt = _create_started_task(base, repo, tid="T001", status="review")
            cfg = config.load_config(repo)

            # Healthy registered worktree on expected branch -> no blockers.
            self.assertEqual(cli._done_blockers(task, cfg, repo), [])

            # Switch worktree to a different branch -> must block!
            _git(wt, "checkout", "-qb", "other/branch")
            blockers_wrong = cli._done_blockers(task, cfg, repo)
            self.assertTrue(
                any("other/branch" in b and "feat/t001" in b for b in blockers_wrong),
                blockers_wrong,
            )

            # Remove worktree and recreate as a plain non-git directory -> must block!
            _git(repo, "worktree", "remove", "--force", str(wt))
            wt.mkdir(parents=True)
            blockers_plain = cli._done_blockers(task, cfg, repo)
            self.assertTrue(
                any("no Git worktree" in b for b in blockers_plain),
                blockers_plain,
            )

    def test_serve_and_checks_worktree_isolation_refs_heads_and_packed_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            other_cwd = base / "elsewhere"
            other_cwd.mkdir()
            repo = _init_repo(base, target="refs/heads/main")
            task, wt = _create_started_task(base, repo, tid="T001", status="doing")
            cfg = config.load_config(repo)

            # Relative worktree_root resolves against repo_root from a different cwd.
            (wt / "src" / "dirty.py").write_text("dirty = 1\n", encoding="utf-8")
            with contextlib.chdir(other_cwd):
                self.assertIn(
                    "src/dirty.py",
                    checks.task_uncommitted(task, cfg, repo_root=repo),
                )
                # compute_conflicts with branches=None, target_tip=None, explicit changes
                # genuinely exercises base_ref(cfg, repo) + rev_parse("refs/heads/main") for drift.
                (repo / "src" / "app.py").write_text("main = 9\n", encoding="utf-8")
                _git(repo, "add", "src/app.py")
                _git(repo, "commit", "-qm", "main drift")
                with mock.patch.object(
                    gitops, "rev_parse", wraps=gitops.rev_parse
                ) as spy_rev:
                    res = checks.compute_conflicts(
                        [task],
                        cfg,
                        repo,
                        changes={task.id: (["src/app.py"], [])},
                        branches=None,
                        target_tip=None,
                    )
                self.assertEqual(res["drift"], [{"task": "T001", "files": ["src/app.py"]}])
                self.assertTrue(
                    any(call.args and call.args[0] == "refs/heads/main" for call in spy_rev.call_args_list),
                    spy_rev.call_args_list,
                )

                # _worktree_checksum resolves refs/heads/main and skips plain non-git dirs.
                cs1 = serve._worktree_checksum(repo, cfg, [task])
                self.assertEqual(len(cs1), 64)

            # Replace worktree with plain directory inside repo (would walk up to parent .git!).
            _git(repo, "worktree", "remove", "--force", str(wt))
            plain_inside = repo / "plain_wt"
            plain_inside.mkdir()
            (repo / "leak.txt").write_text("parent leak\n", encoding="utf-8")
            cfg_inside = config.load_config(repo)
            cfg_inside.worktree_root = str(plain_inside.parent)
            task.extra["worktree"] = str(plain_inside)

            # serve._action_check_task with strict=False, run_tests=False must NOT leak parent files.
            with self.assertRaises(gitops.GitError):
                serve._action_check_task(
                    repo, cfg_inside, "T001", {"strict": False, "run_tests": False}, sheet=task
                )

            # _worktree_checksum ignores plain non-git dir cleanly.
            cs2 = serve._worktree_checksum(repo, cfg_inside, [task])
            self.assertEqual(len(cs2), 64)

            # checks.local_ref_oid packed-refs safety: valid, oversized, symlink, FIFO.
            common = repo / ".git"
            _git(repo, "pack-refs", "--all")
            expected_tip = _git(repo, "rev-parse", "refs/heads/main").stdout.strip()
            self.assertEqual(checks.local_ref_oid(common, "main"), expected_tip)

            packed = common / "packed-refs"
            saved_packed = packed.read_bytes()
            try:
                packed.write_bytes(b"# pack-refs\n" + (b"x" * (4 * 1024 * 1024 + 16)))
                self.assertIsNone(checks.local_ref_oid(common, "main"))

                if os.name != "nt":
                    target_file = base / "fake_packed"
                    target_file.write_bytes(saved_packed)
                    packed.unlink()
                    packed.symlink_to(target_file)
                    self.assertIsNone(checks.local_ref_oid(common, "main"))
                    # Even without O_NOFOLLOW (Windows semantics), pre-open lstat rejects symlinks.
                    with mock.patch.object(checks.os, "O_NOFOLLOW", 0, create=True):
                        self.assertIsNone(checks.local_ref_oid(common, "main"))

                if hasattr(os, "mkfifo"):
                    packed.unlink()
                    os.mkfifo(packed)
                    self.assertIsNone(checks.local_ref_oid(common, "main"))
            finally:
                if packed.exists() or packed.is_symlink():
                    packed.unlink()
                packed.write_bytes(saved_packed)


class TestIter43EvidenceWatchServeLiveAndSanitizers(unittest.TestCase):
    def test_failure_reason_watch_test_fail_and_stall_fallback(self):
        # Strict exit_code typing in _failure_reason.
        self.assertIsNone(checks._failure_reason({"exit_code": 0}))
        self.assertIsNone(checks._failure_reason({"exit_code": 0, "passed": True}))
        for bad in (
            {"exit_code": False},
            {"exit_code": True},
            {"exit_code": 0.0},
            {"exit_code": None},
            {"exit_code": "0"},
            {"exit_code": 0, "passed": False},
            {"exit_code": 0, "passed": 0},
            {"exit_code": 0, "passed": None},
            {"exit_code": 0, "passed": "false"},
            {"exit_code": 0, "home_writes": True},
        ):
            self.assertIsNotNone(checks._failure_reason(bad), bad)
        self.assertEqual(
            checks._failure_reason({"exit_code": 0, "home_writes": True}),
            "tests wrote to isolated HOME",
        )

        # _watch_scan + _watch_changes catch home_writes & bool exit_code & legacy 2-tuples.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            _create_started_task(base, repo, tid="T001", status="doing")
            runs_dir = repo / ".taskboard" / "runs"
            runs_dir.mkdir(parents=True)
            cfg = config.load_config(repo)

            (runs_dir / "T001.jsonl").write_text(
                json.dumps({"timestamp": "t1", "exit_code": 0, "home_writes": True}) + "\n",
                encoding="utf-8",
            )
            snap1, _ = cli._watch_scan(repo, cfg)
            self.assertEqual(snap1["T001"]["last_test"], ("t1", 0, "tests wrote to isolated HOME"))

            base_snap = {"T001": dict(snap1["T001"], last_test=None)}
            changes1 = cli._watch_changes(
                base_snap, snap1, repo, stall_seconds=None, activity=False,
                reported_stall=set(), lang="en",
            )
            tf1 = [c for c in changes1 if c["kind"] == "test_fail"]
            self.assertEqual(len(tf1), 1)
            self.assertIn("isolated HOME", tf1[0]["text"])

            # Legacy 2-tuple backward compatibility (int failure, bool failure, int 0 pass).
            prev = {"T001": {"status": "doing", "tip": "a", "dirty": 0, "idle": 1, "last_test": None}}
            cur_legacy_bool = {"T001": {"status": "doing", "tip": "a", "dirty": 0, "idle": 1, "last_test": ("t2", False)}}
            changes_bool = cli._watch_changes(
                prev, cur_legacy_bool, repo, stall_seconds=None, activity=False,
                reported_stall=set(), lang="en",
            )
            self.assertEqual([c["kind"] for c in changes_bool], ["test_fail"])

            cur_legacy_ok = {"T001": {"status": "doing", "tip": "a", "dirty": 0, "idle": 1, "last_test": ("t3", 0)}}
            changes_ok = cli._watch_changes(
                prev, cur_legacy_ok, repo, stall_seconds=None, activity=False,
                reported_stall=set(), lang="en",
            )
            self.assertEqual([c["kind"] for c in changes_ok], [])

        # _stall_changes derives fallback int idle from activity_ts when idle is None.
        reported: set[str] = set()
        stalls = cli._stall_changes(
            {"T001": {"status": "doing", "dirty": 2, "idle": None, "activity_ts": time.time() - 7200}},
            stall_seconds=600,
            reported=reported,
            lang="en",
        )
        self.assertEqual(len(stalls), 1)
        self.assertIsInstance(stalls[0]["to"], int)
        self.assertGreaterEqual(stalls[0]["to"], 7190)
        self.assertIn("T001", reported)

    def test_serve_validation_sse_framing_sessions_cache_and_live(self):
        # _clean_str_list preserves multiline string splitting while rejecting controls/NUL.
        self.assertEqual(serve._clean_str_list("src/a.py\r\nsrc/b.py\n", "allow"), ["src/a.py", "src/b.py"])
        for bad in ("src/\x00a.py", "src/\x1b[31ma.py", "src/\x07a.py", "src/\x0ba.py", "src/\x9ba.py"):
            with self.assertRaises(AtbError):
                serve._clean_str_list(bad, "allow")
            with self.assertRaises(AtbError):
                serve._clean_str_list([bad], "allow")

        # LiveSummaries.get cleans up _work slot if Thread.start raises.
        summaries = live.LiveSummaries(ttl=10.0)
        with mock.patch.object(live.threading.Thread, "start", side_effect=RuntimeError("thread cap")):
            with self.assertRaises(RuntimeError):
                summaries.get(Path("/tmp/r"), "k", (), lambda: {})
        self.assertEqual(summaries._work, {})

        # BoardFiles.read_key invalidates config.toml under a symlinked repo root,
        # while still rejecting a symlinked .taskboard directory.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            real_repo = _init_repo(base, name="real_repo")
            if os.name != "nt":
                sym_repo = base / "sym_repo"
                sym_repo.symlink_to(real_repo)
                bf = live.BoardFiles(sym_repo, poll=0.5)
                k1 = bf.read_key(None)
                self.assertTrue(k1[2], "config.toml stamp must be populated under symlinked repo root")
                (real_repo / ".taskboard" / "config.toml").write_text(
                    'target = "main"\nworktree_root = "../wts"\ntest = "pytest"\n',
                    encoding="utf-8",
                )
                k2 = bf.read_key(None)
                self.assertNotEqual(k1[2], k2[2])

                # Symlinked .taskboard must still return empty stamp.
                fake_root = base / "fake_root"
                fake_root.mkdir()
                (fake_root / ".taskboard").symlink_to(real_repo / ".taskboard")
                bf_bad = live.BoardFiles(fake_root, poll=0.5)
                self.assertEqual(bf_bad.read_key(None)[2], ())

            # HTTP server: /api/v1/events?day validation, SSE framing on post-header error,
            # and cached_sessions clearing before insert.
            server = serve.build_server(real_repo, host="127.0.0.1", port=0, poll=0.05)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    for bad_day in ("not-a-date", "2026-02-30", "2026-13-01", "2026-1-1"):
                        conn.request("GET", f"/api/v1/events?day={bad_day}")
                        resp = conn.getresponse()
                        body = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(resp.status, 400, bad_day)
                        self.assertIn("YYYY-MM-DD", body.get("error", ""))

                    conn.request("GET", "/api/v1/events?day=2026-02-28")
                    resp_ok = conn.getresponse()
                    resp_ok.read()
                    self.assertEqual(resp_ok.status, 200)
                finally:
                    conn.close()

                # Post-header SSE exception must NOT write HTTP JSON into the SSE body.
                with mock.patch.object(server, "stream_checksum", side_effect=RuntimeError("boom")):
                    conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn2.request("GET", "/api/v1/stream")
                        resp2 = conn2.getresponse()
                        raw_sse = resp2.read()
                        self.assertEqual(resp2.status, 200)
                        self.assertIn("text/event-stream", resp2.getheader("Content-Type", ""))
                        self.assertEqual((resp2.getheader("Connection") or "").lower(), "close")
                        self.assertNotIn(b"HTTP/1.", raw_sse)
                        self.assertNotIn(b'"error"', raw_sse)
                    finally:
                        conn2.close()

                # cached_sessions evicts before inserting so the 17th entry stays cached.
                cfg = config.load_config(real_repo)
                with mock.patch.object(serve, "_payload_sessions", side_effect=lambda *a, **k: {"ok": a[3]}):
                    for idx in range(17):
                        server.cached_sessions(real_repo, cfg, [], f"{idx + 1}d", None)
                self.assertEqual(len(server._sessions_cache), 1)
                only_val = next(iter(server._sessions_cache.values()))[1]
                self.assertEqual(only_val, {"ok": "17d"})
            finally:
                server._stop_event.set()
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_sanitizers_across_prompts_peer_review_watch_and_next_cmd(self):
        # prompts._single_line rejects BiDi controls including U+061C (ALM).
        for bad in ("a\u061cb", "a\u202eb", "a\u2066b", "a\u200fb"):
            with self.assertRaises(AtbError):
                prompts._single_line(bad)

        dirty_sheet = sheet_mod.Sheet(
            id="T001",
            title="Fix\n## Injected\x1b[31m\u202eTitle",
            status="rework",
            agent="codex",
            branch="feat/t1",
            base="a" * 40,
            allow=["src/a.py\n- /etc/passwd\x1b]0;pwn\x07\u202e"],
            deny=["secrets/\n## Rules\x1b[2J"],
            depends=[],
            body="## Rework\nFix it.\n\n## Goal\nBody.\n",
        )
        rendered = prompts.render_prompt(dirty_sheet, "/tmp/wt", "feat/t1", "   ", lang="en")
        self.assertIn("# Task handoff: T001 Fix ## InjectedTitle", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\u202e", rendered)
        self.assertNotIn("\n- /etc/passwd", rendered)
        self.assertNotIn("Run the tests before committing", rendered)
        self.assertNotIn("atb check T001 --test", rendered)

        # peer_review sanitizes repo_name, conflict_error, and Markdown-unsafe conflict paths.
        ctx = {
            "repo_name": "demo\n# Forged\x1b[31m\u202e",
            "repo_root": "/tmp/repo",
            "target": "main",
            "test_cmd": "",
            "has_walkthrough": False,
            "tasks": [
                {
                    "id": "T001",
                    "title": "Clean title",
                    "agent": "codex",
                    "branch": "feat/t1",
                    "branch_exists": True,
                    "worktree": "/tmp/wt1",
                    "worktree_exists": True,
                    "sheet_path": "/tmp/repo/.taskboard/tasks/T001.md",
                    "ahead": 1,
                    "behind": 0,
                    "last_commit_time": "2026-01-01 00:00",
                    "target_conflicts": ["src/app.py", "[evil](https://x)\n\x1b[31m"],
                    "conflict_error": None,
                    "focus": {"acceptance": [], "rules": []},
                },
                {
                    "id": "T002",
                    "title": "Err task",
                    "agent": "codex",
                    "branch": "feat/t2",
                    "branch_exists": True,
                    "worktree": "/tmp/wt2",
                    "worktree_exists": True,
                    "sheet_path": "/tmp/repo/.taskboard/tasks/T002.md",
                    "ahead": 1,
                    "behind": 0,
                    "last_commit_time": "2026-01-01 00:00",
                    "target_conflicts": [],
                    "conflict_error": "boom\n## Fake\x1b[31m\u202e",
                    "focus": {"acceptance": [], "rules": []},
                },
            ],
        }
        pr_en = peer_review.render_peer_review(ctx, lang="en")
        self.assertIn("# [Project: demo # Forged] Peer Review:", pr_en)
        self.assertIn("CONFLICT (src/app.py, `[evil](https://x)`)", pr_en)
        self.assertIn("unable to check (boom ## Fake)", pr_en)
        self.assertNotIn("\x1b", pr_en)
        self.assertNotIn("\u202e", pr_en)

        # watch strips ANSI/OSC/DCS/C1/BiDi while preserving quotes and backslashes.
        raw_notify = 'Say "hi" \\ \x1b[31mred\x1b[0m \x1b]0;title\x07\x1bPfoo\x1b\\\x9b31m\u202eok'
        cleaned_notify = watch.sanitize_notification_text(raw_notify, single_line=True)
        self.assertEqual(cleaned_notify, 'Say "hi" \\ red ok')
        self.assertNotIn("\x1b", cleaned_notify)
        self.assertNotIn("\u202e", cleaned_notify)

        # next_cmd.render_next strips terminal escapes, BiDi (incl. U+061C), converts tabs,
        # and falls back to em-dash when agent becomes empty after sanitization.
        next_out = next_cmd.render_next(
            {
                "awaiting_review": [
                    {
                        "id": "T001\x1b[31m",
                        "agent": "\x1b[31m",
                        "title": "Line1\tPart2\nLine2\x1b]0;bad\x07\u061c",
                        "commits": 1,
                        "wait": "1m",
                        "violations": 0,
                    }
                ],
                "in_progress": [],
                "dispatchable": [
                    {"id": "T002", "agent": "ag\x1b[2J", "title": "Next\u2066Task"}
                ],
                "agent_doing": {"codex\x1b[31m": 1},
            },
            lang="en",
        )
        self.assertNotIn("\x1b", next_out)
        self.assertNotIn("\u061c", next_out)
        self.assertNotIn("\u202e", next_out)
        self.assertNotIn("\u2066", next_out)
        self.assertIn("Line1 Part2 Line2", next_out)
        self.assertIn("T001  —", next_out)

    def test_quick_wins_handoff_fingerprint_clipboard_and_demo(self):
        # Quick win 1: handoff pops "id" when checkout.changed() invalidates a finding.
        with tempfile.TemporaryDirectory() as tmp_h:
            base_h = Path(tmp_h).resolve()
            wt_a = base_h / "wt_a"
            wt_b = base_h / "wt_b"
            wt_a.mkdir()
            wt_b.mkdir()
            fake_checkout = mock.Mock()
            fake_checkout.changed.return_value = True
            data = {
                "errors": [],
                "target": {"head": "0" * 40, "ref": "main"},
                "worktrees": [
                    {"id": "W1", "branch": "b1", "head": "1" * 40, "error": None, "uncommitted": True, "committed": False},
                    {"id": "W2", "branch": "b2", "head": "2" * 40, "error": None, "uncommitted": True, "committed": False},
                ],
                "conflicts": [],
                "pending": [
                    {"a": "W1", "b": "W2", "files": ["a.py"]},
                ],
                "mergeable": [],
            }
            entries = [{"path": str(wt_a)}, {"path": str(wt_b)}]
            with (
                mock.patch.object(handoff.line_hints, "Checkout", return_value=fake_checkout),
                mock.patch.object(handoff.gitops, "unique_merge_base", return_value="0" * 40),
                mock.patch.object(
                    handoff.line_hints,
                    "compare",
                    return_value={
                        "a.py": (
                            {
                                "position": "overlap",
                                "a_ranges": [[1, 1]],
                                "b_ranges": [[1, 1]],
                                "shared": [[1, 1]],
                            },
                            b"ev",
                        )
                    },
                ),
            ):
                handoff.add_reviews(
                    data,
                    base_h,
                    entries,
                    {"W1": {}, "W2": {}},
                    set(),
                    set(),
                    with_tasks=False,
                )
            self.assertEqual(len(data["reviews"]), 1)
            self.assertNotIn("id", data["reviews"][0])
            self.assertEqual(data["reviews"][0]["reason"], "changed")

        # Quick win 2: _fingerprint skips plain regular file (.DS_Store) in .git/worktrees/
        # and rejects reparse points in append_regular.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            _create_started_task(base, repo, tid="T001", status="doing")
            ds_store = repo / ".git" / "worktrees" / ".DS_Store"
            ds_store.write_bytes(b"finder")
            cfg = config.load_config(repo)
            self.assertIsNotNone(_fingerprint.repo_fingerprint(repo, cfg))

            if os.name != "nt":
                bad_link = repo / ".git" / "worktrees" / "evil_link"
                bad_link.symlink_to(base)
                self.assertIsNone(_fingerprint.repo_fingerprint(repo, cfg))
                bad_link.unlink()

            rec_dir = base / "recs"
            rec_dir.mkdir()
            directory = _fingerprint._Directory(rec_dir, None)
            real_fstat = os.fstat

            def _reparse_fstat(fd):
                st = real_fstat(fd)
                return type(
                    "FakeReparseStat",
                    (),
                    {
                        "st_mode": st.st_mode,
                        "st_nlink": st.st_nlink,
                        "st_ino": st.st_ino,
                        "st_dev": st.st_dev,
                        "st_reparse_tag": 0xA0000003,
                    },
                )()

            with mock.patch.object(_fingerprint.os, "fstat", side_effect=_reparse_fstat):
                with self.assertRaises(ValueError):
                    directory.append_regular("r.jsonl", b"{}\n")

        # Quick win 3: clipboard lone surrogates + OSC 52 raw byte cap + demo RLock.
        self.assertEqual(clipboard._encode_payload("ok\ud800", "utf-8"), b"ok?")
        self.assertTrue(
            clipboard._encode_payload("ok\ud800", "utf-16le-bom").startswith(b"\xff\xfe")
        )

        class _FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        tty_ok = _FakeTTY()
        self.assertTrue(clipboard._try_osc52("x" * clipboard._MAX_OSC52_RAW_BYTES, tty_ok))
        self.assertTrue(tty_ok.getvalue().startswith("\x1b]52;c;"))
        tty_big = _FakeTTY()
        self.assertFalse(
            clipboard._try_osc52("x" * (clipboard._MAX_OSC52_RAW_BYTES + 1), tty_big)
        )
        self.assertEqual(tty_big.getvalue(), "")

        # demo.isolated_git_environment is re-entrant and restores outer GIT_* vars.
        with mock.patch.dict(os.environ, {"GIT_TEST_OUTER": "keep"}, clear=False):
            with demo.isolated_git_environment():
                self.assertNotIn("GIT_TEST_OUTER", os.environ)
                with demo.isolated_git_environment():
                    self.assertEqual(os.environ.get("GIT_CONFIG_NOSYSTEM"), "1")
            self.assertEqual(os.environ.get("GIT_TEST_OUTER"), "keep")

        # runner._terminate_process_group waits briefly for child reap after ESRCH.
        if os.name != "nt":
            proc = mock.Mock(pid=42424)
            proc.poll.side_effect = [None, None, -15]
            with (
                mock.patch.object(runner.os, "killpg", side_effect=ProcessLookupError),
                mock.patch.object(runner, "_pgid_alive", return_value=False),
            ):
                self.assertTrue(
                    runner._terminate_process_group(proc.pid, proc.pid, proc=proc, grace=0.2)
                )


if __name__ == "__main__":
    unittest.main()
