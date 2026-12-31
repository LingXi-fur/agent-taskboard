"""Iteration 37 regression tests: serve/MCP integrity & hot-path caching, sessions CLI, top TUI, sheet/CLI/config/verdict."""

from __future__ import annotations

import contextlib
import datetime as dt_mod
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from agent_taskboard import (
    budgets,
    checks,
    cli,
    config,
    doctor,
    gitops,
    mcp_server,
    review_verdict,
    serve,
    sheet as sheet_mod,
    storage,
    top_tui,
)
from agent_taskboard.errors import AtbError, CheckError, ConfigError


def _clean_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") and not k.startswith("ATB_")
    }
    env.update(
        {
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.com",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.com",
        }
    )
    return env


def _git(cwd: Path, home: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_clean_env(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=check,
    )


def _init_repo(base: Path, name: str = "repo", *, test_cmd: str | None = None) -> Path:
    repo = base / name
    repo.mkdir()
    _git(repo, base, "init", "-q", "-b", "main")
    _git(repo, base, "config", "core.autocrlf", "false")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    cmd = test_cmd if test_cmd is not None else f'"{sys.executable}" -c "print(123)"'
    cfg_lines = [
        'target = "main"',
        f'worktree_root = "../{name}-wt"',
        f"test = {json.dumps(cmd)}",
        "sessions = false",
        "isolate_home = false",
    ]
    (repo / ".taskboard" / "config.toml").write_text("\n".join(cfg_lines) + "\n", encoding="utf-8")
    _git(repo, base, "add", ".")
    _git(repo, base, "commit", "-qm", "init")
    return repo


class Iter37ServeMcpHardeningTests(unittest.TestCase):
    def test_action_check_verifies_worktree_branch_identity_and_strict_missing_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            _, created = serve._action_create_task(
                repo, cfg, {"title": "Check guard", "agent": "codex", "allow": ["src/**"]}
            )
            tid = created["task"]["id"]
            serve._action_start_task(repo, cfg, tid, {})
            task = cli._load_task(repo, tid)
            wt = checks.resolve_worktree(cfg, task, repo_root=repo)

            # 1. Wrong branch checked out inside task worktree MUST be rejected on run_tests=True.
            _git(wt, base, "checkout", "-qb", "wrong-branch")
            with self.assertRaises(gitops.GitError):
                serve._action_check_task(repo, cfg, tid, {"run_tests": True})
            _git(wt, base, "checkout", "-q", task.branch)

            # 2. Valid worktree passes repo_root/expected_branch/expected_head even with hostile GIT_DIR.
            expected_head = gitops.rev_parse(f"refs/heads/{task.branch}", cwd=repo)
            with mock.patch.dict(os.environ, {"GIT_DIR": str(base / "bogus.git")}), \
                    mock.patch.object(cli, "_run_test", wraps=cli._run_test) as run_spy:
                status, payload = serve._action_check_task(repo, cfg, tid, {"run_tests": True})
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            self.assertEqual(run_spy.call_args.kwargs["repo_root"], repo)
            self.assertEqual(run_spy.call_args.kwargs["expected_branch"], task.branch)
            self.assertEqual(run_spy.call_args.kwargs["expected_head"], expected_head)

            # 3. Missing worktree with strict=True MUST fail ok=False and set missing_worktree=True.
            gitops.worktree_remove(wt, cwd=repo)
            status_s, payload_s = serve._action_check_task(repo, cfg, tid, {"strict": True})
            self.assertEqual(status_s, 200)
            self.assertFalse(payload_s["ok"])
            self.assertTrue(payload_s.get("missing_worktree"))

    def test_action_done_writes_done_at_and_guards_clean_worktree_before_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)

            # Non-merge done writes done_at.
            _, c1 = serve._action_create_task(
                repo, cfg, {"title": "No merge done", "agent": "codex", "allow": ["src/**"]}
            )
            tid1 = c1["task"]["id"]
            serve._action_start_task(repo, cfg, tid1, {})
            serve._action_check_task(repo, cfg, tid1, {"run_tests": True})
            serve._action_review_task(repo, cfg, tid1)
            with mock.patch.dict(os.environ, {"GIT_DIR": str(base / "bogus.git")}):
                st1, res1 = serve._action_done_task(repo, cfg, tid1, {"merge": False})
            self.assertEqual(st1, 200, res1)
            done1 = cli._load_task(repo, tid1)
            self.assertIn("done_at", done1.extra)

            # clean=True refuses missing worktree AND repo_root itself BEFORE merge_no_ff runs!
            _, c2 = serve._action_create_task(
                repo, cfg, {"title": "Clean guard", "agent": "codex", "allow": ["src/**"]}
            )
            tid2 = c2["task"]["id"]
            serve._action_start_task(repo, cfg, tid2, {})
            t2 = cli._load_task(repo, tid2)
            wt2 = checks.resolve_worktree(cfg, t2, repo_root=repo)
            (wt2 / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt2, base, "add", "src/app.py")
            _git(wt2, base, "commit", "-qm", "t2 change")
            serve._action_check_task(repo, cfg, tid2, {"run_tests": True})
            serve._action_review_task(repo, cfg, tid2)

            # Pointing worktree at repo_root must fail before merge_no_ff (even with force=True)!
            with mock.patch.object(checks, "resolve_worktree", return_value=repo), \
                    mock.patch.object(gitops, "merge_no_ff", side_effect=AssertionError("must not merge")):
                with self.assertRaisesRegex(AtbError, "refusing to remove"):
                    serve._action_done_task(repo, cfg, tid2, {"merge": True, "clean": True, "force": True})

            # Missing worktree with clean=True must fail before merge_no_ff (even with force=True)!
            with mock.patch.object(checks, "resolve_worktree", return_value=base / "missing-wt"), \
                    mock.patch.object(gitops, "merge_no_ff", side_effect=AssertionError("must not merge")):
                with self.assertRaisesRegex(AtbError, "does not exist"):
                    serve._action_done_task(repo, cfg, tid2, {"merge": True, "clean": True, "force": True})

            # Normal merge+clean writes done_at too.
            st2, res2 = serve._action_done_task(repo, cfg, tid2, {"merge": True, "clean": True})
            self.assertEqual(st2, 200, res2)
            self.assertTrue(res2["merged"])
            self.assertTrue(res2["cleaned"])
            self.assertIn("done_at", cli._load_task(repo, tid2).extra)

    def test_http_read_json_body_rejects_smuggling_oversize_truncated_and_deep_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            server = serve.build_server(repo, port=0, read_only=False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_port
            token = server.csrf_token

            def raw_send(raw_req: bytes) -> tuple[int, bytes]:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(raw_req)
                    sock.shutdown(socket.SHUT_WR)
                    chunks = []
                    while True:
                        try:
                            data = sock.recv(4096)
                        except (ConnectionResetError, ConnectionAbortedError):
                            if chunks:
                                break
                            raise
                        if not data:
                            break
                        chunks.append(data)
                resp = b"".join(chunks)
                head = resp.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
                code = int(head.split()[1])
                return code, resp

            try:
                base_hdr = (
                    f"POST /api/v1/tasks HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Origin: http://127.0.0.1:{port}\r\n"
                    f"X-ATB-Token: {token}\r\n"
                    f"Content-Type: application/json\r\n"
                )
                # 1. Transfer-Encoding: chunked AND empty first TE header rejected with 400.
                code, _ = raw_send((base_hdr + "Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n").encode("ascii"))
                self.assertEqual(code, 400)
                code, _ = raw_send(
                    (base_hdr + "Transfer-Encoding: \r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n").encode("ascii")
                )
                self.assertEqual(code, 400)

                # 1b. Unauthenticated POST with 5000-digit Content-Length does not crash _drain_small_body.
                unauth_hdr = (
                    f"POST /api/v1/tasks HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Origin: http://127.0.0.1:{port}\r\n"
                    f"Content-Length: {'9' * 5000}\r\n\r\n"
                )
                code, _ = raw_send(unauth_hdr.encode("ascii"))
                self.assertEqual(code, 403)

                # 2. Duplicate Content-Length rejected with 400.
                code, _ = raw_send((base_hdr + "Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}").encode("ascii"))
                self.assertEqual(code, 400)

                # 3. Signed / non-ASCII Content-Length rejected with 400.
                code, _ = raw_send((base_hdr + "Content-Length: +2\r\n\r\n{}").encode("ascii"))
                self.assertEqual(code, 400)

                # 4. Huge Content-Length rejected with 413 without allocating huge int.
                code, _ = raw_send((base_hdr + "Content-Length: 99999999999999999999\r\n\r\n").encode("ascii"))
                self.assertEqual(code, 413)

                # 5. Truncated body rejected with 400.
                code, _ = raw_send((base_hdr + "Content-Length: 20\r\n\r\n{\"a\"").encode("ascii"))
                self.assertEqual(code, 400)

                # 6. Deeply nested JSON (<64 KiB) returns 400, NOT 500!
                depth = 1500
                deep = ("{\"a\":" * depth + "1" + "}" * depth).encode("ascii")
                self.assertLess(len(deep), 64 * 1024)
                code, resp = raw_send((base_hdr + f"Content-Length: {len(deep)}\r\n\r\n").encode("ascii") + deep)
                self.assertEqual(code, 400, resp)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)

    def test_mcp_stdio_broken_pipe_duplicate_content_length_and_strict_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)

            # 1. Duplicate Content-Length raises fatal _FrameError.
            dup_raw = io.BytesIO(b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}")
            with self.assertRaises(mcp_server._FrameError) as ctx:
                mcp_server._read_framed_message(dup_raw)
            self.assertTrue(ctx.exception.fatal)

            # 2. BrokenPipeError on stdout exits cleanly with 0 instead of raising traceback.
            req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8") + b"\n"

            class _BrokenOut(io.BytesIO):
                def write(self, b):
                    raise BrokenPipeError("client disconnected")

            rc = mcp_server.serve_stdio(repo, stdin=io.BytesIO(req), stdout=_BrokenOut())
            self.assertEqual(rc, 0)

            # 3. Strict boolean & list validation for atb_status, atb_pr, atb_lint.
            srv = mcp_server.McpServer(repo)
            with self.assertRaisesRegex(AtbError, "stale_only must be a boolean"):
                srv._call_tool("atb_status", {"stale_only": "false"})
            with self.assertRaisesRegex(AtbError, "include_notes must be a boolean"):
                srv._call_tool("atb_pr", {"id": "T001", "include_notes": None})
            with self.assertRaisesRegex(AtbError, "ids must be a list"):
                srv._call_tool("atb_lint", {"ids": "T001"})


class Iter37ServeHotPathTests(unittest.TestCase):
    def test_state_checksum_zero_fork_loose_head_and_ignores_streaming_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)

            # 1. Loose HEAD resolves with 0 Git forks.
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GIT_DIR", None)
                os.environ.pop("GIT_WORK_TREE", None)
                with mock.patch.object(gitops, "rev_parse", side_effect=AssertionError("must not fork")):
                    c1 = serve._state_checksum(repo)
                    # Streaming agent-runs/*.log must NOT churn checksum.
                    runs_dir = repo / ".taskboard" / "agent-runs"
                    runs_dir.mkdir(parents=True, exist_ok=True)
                    (runs_dir / "T001.run1.log").write_text("line 1\n", encoding="utf-8")
                    c2 = serve._state_checksum(repo)
                    self.assertEqual(c1, c2)
                    # Structured .jsonl metadata DOES change checksum.
                    (runs_dir / "T001.jsonl").write_text('{"id":"run1"}\n', encoding="utf-8")
                    c3 = serve._state_checksum(repo)
                    self.assertNotEqual(c1, c3)

            # 2. When GIT_DIR / GIT_COMMON_DIR / GIT_NAMESPACE is set, falls back to gitops.rev_parse.
            for env_key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_NAMESPACE"):
                with mock.patch.dict(os.environ, {env_key: str(repo / ".git")}):
                    self.assertIsNone(serve._fast_loose_ref_oid(repo, "HEAD"))

            # 3. Non-ASCII ref target and Windows drive-colon ref never resolve to wrong branch/path.
            self.assertIsNone(serve._fast_loose_ref_oid(repo, "refs/heads/C:"))
            head_file = repo / ".git" / "HEAD"
            orig_head = head_file.read_bytes()
            try:
                head_file.write_bytes("ref: refs/heads/main功能\n".encode("utf-8"))
                self.assertIsNone(serve._fast_loose_ref_oid(repo, "HEAD"))
                head_file.write_bytes(b"\xff\xfe\n")
                self.assertIsNone(serve._fast_loose_ref_oid(repo, "HEAD"))
            finally:
                head_file.write_bytes(orig_head)

    def test_overview_caches_budgets_and_merged_today_and_invalidates_on_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            # Configure a budget so cached_budgets actually exercises the cache path.
            cfg_path = repo / ".taskboard" / "config.toml"
            cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8").replace("sessions = false", "sessions = true")
                + "\n[budgets.codex]\ntokens_per_day = 100000\n",
                encoding="utf-8",
            )
            server = serve.build_server(repo, port=0, read_only=True, sessions_ttl=60.0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def get_overview() -> dict:
                with opener.open(f"http://127.0.0.1:{server.server_port}/api/v1/overview", timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                with mock.patch.object(serve.budgets, "compute", return_value=[{"agent": "codex"}]) as b_spy, \
                        mock.patch.object(serve, "_merged_today", wraps=serve._merged_today) as m_spy:
                    d1 = get_overview()
                    d2 = get_overview()
                    self.assertEqual(d1["budgets"], [{"agent": "codex"}])
                    self.assertEqual(d2["budgets"], [{"agent": "codex"}])
                    self.assertEqual(b_spy.call_count, 1)
                    self.assertEqual(m_spy.call_count, 1)

                    # Advancing main invalidates cached_merged_today immediately!
                    _git(repo, base, "commit", "--allow-empty", "-qm", "Merge agent/t001 (T001: Ship)")
                    d3 = get_overview()
                    self.assertEqual(d3["merged_today"], 1)
                    self.assertEqual(m_spy.call_count, 2)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)

    def test_merged_today_passes_devnull_timeout_and_end_of_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            fake_cp = subprocess.CompletedProcess(["git"], 0, "Merge b (T001: ok)\n", "")
            with mock.patch.object(subprocess, "run", return_value=fake_cp) as run_spy:
                count = serve._merged_today(repo, cfg)
            self.assertEqual(count, 1)
            self.assertEqual(run_spy.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(run_spy.call_args.kwargs["timeout"], 10)
            self.assertIn("--end-of-options", run_spy.call_args.args[0])


class Iter37SessionsCliTests(unittest.TestCase):
    def test_fmt_session_tokens_no_double_count_and_handles_none_bool(self):
        # Exact fixture from adapters/base.py finish_usage(): total=11040 MUST format as 11k, not 22k!
        usage = {"input": 1200, "output": 340, "cache_read": 8000, "cache_write": 1500, "total": 11040}
        self.assertEqual(cli._fmt_session_tokens(usage), "11k")
        # Without total, sums component keys only.
        self.assertEqual(cli._fmt_session_tokens({"input": 500, "output": 250, "cache_read": None}), "750")
        # All None / bool / non-finite values return em-dash instead of crashing.
        self.assertEqual(cli._fmt_session_tokens({"input": None, "total": None}), "—")
        self.assertEqual(cli._fmt_session_tokens({"total": True}), "—")
        self.assertEqual(cli._fmt_session_tokens({"total": float("nan")}), "—")
        self.assertEqual(cli._fmt_session_tokens({"total": float("inf")}), "—")

    def test_parse_sessions_since_overflow_naive_age_and_cjk_table_alignment(self):
        for bad_since in ("9999999999d", "99999999999h", "9" * 5000 + "d"):
            with self.assertRaises(AtbError):
                cli._parse_sessions_since(bad_since)

        # Naive datetime must not raise TypeError.
        naive = dt_mod.datetime.now().replace(tzinfo=None) - dt_mod.timedelta(minutes=5)
        self.assertRegex(cli._fmt_session_age(naive), r"^\d+m$")

        # CJK table rendering aligns by display width and flattens newlines in summary.
        now_iso = dt_mod.datetime.now(dt_mod.timezone.utc).isoformat()
        rows = [
            {
                "adapter": "claude",
                "state": "working",
                "task": "T001",
                "last_active_at": now_iso,
                "model": "claude-opus",
                "usage": {"input": 1000, "output": 500, "total": 1500},
                "last_message": "第一行\n第二行\t控制符",
                "mapped": True,
            },
            {
                "adapter": "codex",
                "state": "idle",
                "task": None,
                "last_active_at": now_iso,
                "model": "gpt-5",
                "usage": {"input": 100, "output": 50, "total": 150},
                "last_message": "ok",
                "mapped": False,
            },
        ]
        rendered = cli._render_sessions(rows, [], lang="zh", spec="24h", redact=False)
        self.assertIn("第一行 第二行 控制符", rendered)
        self.assertIn("2k", rendered)
        self.assertNotIn("3k", rendered)
        table_lines = [ln for ln in rendered.splitlines()[1:4]]
        # Header and both rows must have equal display width across aligned columns!
        widths = [cli._display_width(ln) for ln in table_lines]
        self.assertEqual(len(set(widths)), 1, f"misaligned CJK columns: {widths}\n{rendered}")


class Iter37TopTuiTests(unittest.TestCase):
    def test_read_key_posix_eof_and_csi_ss3_drain(self):
        if os.name == "nt":
            self.skipTest("POSIX tty key reader only")

        def run_bytes(payload: bytes) -> list[str | None]:
            r_fd, w_fd = os.pipe()
            try:
                if payload:
                    os.write(w_fd, payload)
                os.close(w_fd)
                w_fd = -1
                out: list[str | None] = []
                fake_stdin = mock.MagicMock()
                fake_stdin.fileno.return_value = r_fd
                with mock.patch.object(top_tui.sys, "stdin", fake_stdin):
                    for _ in range(5):
                        k = top_tui._read_key_posix(0.05)
                        out.append(k)
                        if k == "EOF":
                            break
                return out
            finally:
                if w_fd >= 0:
                    os.close(w_fd)
                os.close(r_fd)

        # 1. Closed stdin returns EOF immediately (never "").
        self.assertEqual(run_bytes(b""), ["EOF"])
        # 2. Arrow keys (CSI & SS3) map cleanly.
        self.assertEqual(run_bytes(b"\x1b[A\x1b[B\x1bOA\x1bOB"), ["UP", "DOWN", "UP", "DOWN", "EOF"])
        # 3. Multi-byte CSI (Ctrl+Up, SGR mouse, focus) drains completely with NO leaked tail keys!
        self.assertEqual(run_bytes(b"\x1b[1;5A\x1b[<0;10;20M\x1b[Iq"), [None, None, None, "q", "EOF"])

    def test_run_top_exits_on_eof_and_survives_transient_refresh_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            calls = 0

            def flaky_snapshot(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise AtbError("transient concurrent write")
                return {
                    "target": "main",
                    "repo_root": str(repo),
                    "generated_at": "2026-01-01T00:00:00Z",
                    "counts": {s: 0 for s in sheet_mod.STATUSES},
                    "tasks": [],
                }

            keys = iter(["R", "u", "EOF"])
            fake_out = io.StringIO()
            fake_out.isatty = lambda: True  # type: ignore[method-assign]
            fake_in = mock.MagicMock()
            fake_in.isatty.return_value = True
            fake_in.fileno.return_value = 0

            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(top_tui.sys, "stdout", fake_out))
                stack.enter_context(mock.patch.object(top_tui.sys, "stdin", fake_in))
                stack.enter_context(mock.patch.object(top_tui, "collect_snapshot", side_effect=flaky_snapshot))
                stack.enter_context(
                    mock.patch.object(top_tui, "_collect_standup_payload", side_effect=AtbError("transient standup"))
                )
                stack.enter_context(mock.patch.object(top_tui, "_read_key_posix", side_effect=lambda _t: next(keys)))
                stack.enter_context(mock.patch.object(top_tui, "_read_key_windows", side_effect=lambda _t: next(keys)))
                if os.name != "nt":
                    import termios

                    stack.enter_context(mock.patch("termios.tcgetattr", return_value=[]))
                    stack.enter_context(
                        mock.patch("termios.tcsetattr", side_effect=termios.error(5, "EIO"))
                    )
                    stack.enter_context(mock.patch("tty.setcbreak"))
                rc = top_tui.run_top(repo, cfg, interval=0.1, once=False)
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 2)


class Iter37SheetCliConfigVerdictTests(unittest.TestCase):
    def test_sheet_toml_date_time_and_nested_datetime_roundtrip_and_json(self):
        raw = (
            "+++\n"
            'id = "T001"\n'
            'title = "Dates"\n'
            'status = "todo"\n'
            "due = 2026-06-01\n"
            "cutoff = 18:30:00\n"
            "milestones = [2026-06-01, 2026-06-02T12:00:00Z]\n"
            'meta = { day = 2026-06-03, at = 09:15:00, ts = 2026-06-03T09:15:00Z }\n'
            "+++\n\nBody\n"
        )
        parsed = sheet_mod.parse(raw)
        dumped = sheet_mod.dump(parsed)
        reparsed = sheet_mod.parse(dumped)
        self.assertEqual(reparsed, parsed)
        as_dict = sheet_mod.to_dict(parsed)
        encoded = json.dumps(as_dict)
        decoded = json.loads(encoded)
        self.assertEqual(decoded["due"], "2026-06-01")
        self.assertEqual(decoded["cutoff"], "18:30:00")
        self.assertEqual(decoded["milestones"], ["2026-06-01", "2026-06-02T12:00:00Z"])
        self.assertEqual(decoded["meta"]["day"], "2026-06-03")
        self.assertEqual(decoded["meta"]["at"], "09:15:00")
        self.assertEqual(decoded["meta"]["ts"], "2026-06-03T09:15:00Z")
        # TZ-aware datetime.time is forbidden by TOML 1.0 local time; dump() rejects it cleanly.
        parsed.extra["tz_time"] = dt_mod.time(18, 30, tzinfo=dt_mod.timezone.utc)
        with self.assertRaises(sheet_mod.SheetError):
            sheet_mod.dump(parsed)

    def test_start_task_rollback_edit_title_revision_and_rework_note_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            _, created = serve._action_create_task(
                repo, cfg, {"title": "Start rollback", "agent": "codex", "allow": ["src/**"]}
            )
            tid = created["task"]["id"]
            task, rev = cli._load_task_with_revision(repo, tid)
            wt = checks.resolve_worktree(cfg, task, repo_root=repo)

            # 1. _start_task rolls back worktree & branch when update_task_sheet fails!
            with mock.patch.object(
                storage, "update_task_sheet", side_effect=storage.RevisionConflictError("conflict")
            ):
                with self.assertRaises(storage.RevisionConflictError):
                    cli._start_task(repo, cfg, task, expected_revision=rev)
            self.assertFalse(wt.exists())
            self.assertFalse(gitops.branch_exists(task.branch, cwd=repo))

            # 2. cmd_edit rejects empty --title and passes expected_revision.
            with contextlib.chdir(repo):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as sysex:
                    cli.main(["edit", tid, "--title", "   "])
                self.assertEqual(sysex.exception.code, 2)
                self.assertIn("must not be empty", err.getvalue())
                with mock.patch.object(storage, "update_task_sheet", wraps=storage.update_task_sheet) as upd_spy:
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc_ok = cli.main(["edit", tid, "--title", "Updated title"])
                self.assertEqual(rc_ok, 0)
                self.assertTrue(upd_spy.call_args.kwargs.get("expected_revision"))

            # 3. cmd_rework rejects directory @path, bad UTF-8 @path, and blank notes cleanly as AtbError.
            serve._action_start_task(repo, cfg, tid, {})
            bad_utf8 = base / "bad.bin"
            bad_utf8.write_bytes(b"\xff\xfe\xfd")
            blank_file = base / "blank.txt"
            blank_file.write_text("   \n\t\n", encoding="utf-8")
            with contextlib.chdir(repo):
                for bad_arg in (f"@{base}", f"@{bad_utf8}", f"@{blank_file}", "   "):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = cli.main(["rework", tid, "--note", bad_arg])
                    self.assertEqual(rc, 2, f"expected exit 2 for {bad_arg!r}, stderr={err.getvalue()!r}")

    def test_config_rejects_bool_as_int_and_invalid_timeout_stale_hours(self):
        root = Path("/tmp/dummy-repo")
        for bad in (
            b"test_timeout = true\n",
            b"test_timeout = false\n",
            b"stale_hours = true\n",
            b"stale_hours = false\n",
            b"test_timeout = 0\n",
            b"test_timeout = -5\n",
            b"stale_hours = -1\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    config.parse_config(root, bad)
        # Valid boundary values still accepted.
        cfg_ok = config.parse_config(root, b"test_timeout = 1\nstale_hours = 0\n")
        self.assertEqual((cfg_ok.test_timeout, cfg_ok.stale_hours), (1, 0))

    def test_review_verdict_truncates_custom_prefix_plain_headers(self):
        doc = (
            "BUG_001: First bug\n"
            "Verdict: needs rework\n"
            "BUG_002: Second bug\n"
            "Verdict: ready to merge\n"
        )
        section = review_verdict.extract_task_section(doc, "BUG_001")
        self.assertIsNotNone(section)
        _, text = section
        self.assertIn("needs rework", text)
        self.assertNotIn("ready to merge", text)
        self.assertNotIn("BUG_002", text)

    def test_startup_import_budgets_locked(self):
        mods = doctor._startup_modules()
        self.assertEqual(mods["cli_parser"], 6)
        self.assertEqual(mods["mcp_server"], 3)
        self.assertEqual(mods["mcp_scan"], 3)
        self.assertLessEqual(mods["top_tui"], 13)
        self.assertLessEqual(mods["adapters_load"], 4)
        self.assertFalse(mods["sqlite3_loaded"])


if __name__ == "__main__":
    unittest.main()
