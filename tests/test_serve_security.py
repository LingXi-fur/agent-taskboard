"""Security tests for ``atb serve`` (#91 fixes 1-3).

Covers:
1. Task path traversal (``../``, absolute ``//tmp/...``), symlink reading,
   directory-shaped ``.md``, corrupt sheet & 500 error path redaction, and
   non-echoing 404 routes.
2. Security response headers (CORP, CSP, X-Content-Type-Options,
   Referrer-Policy), Server header fingerprint hiding, strict Origin scheme +
   netloc checks, ``Sec-Fetch-Site: cross-site`` rejection, and pre-dispatch
   Host validation for non-GET methods.
3. Resource bounds: ``events?days=`` bounds, total request header size limit,
   socket read timeout on slow connections, concurrent connection cap (503),
   SSE connection cap (503), and graceful SSE thread exit on server close.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import cli, errors, serve, sheet as sheet_mod

EXPECTED_SECURITY_HEADERS = {
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class ServeSecurityTests(unittest.TestCase):
    EMPTY_HOMES = (
        "ATB_ANTIGRAVITY_DIR",
        "ATB_CLAUDE_HOME",
        "ATB_CLINE_HOME",
        "ATB_CODEX_HOME",
        "ATB_CURSOR_HOME",
        "ATB_GEMINI_HOME",
        "ATB_OPENCODE_HOME",
        "ATB_WINDSURF_HOME",
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls.base = Path(tempfile.mkdtemp(prefix="atb-serve-sec-"))
        empty = cls.base / "empty-home"
        empty.mkdir()
        cls._saved_homes = {}
        for var in cls.EMPTY_HOMES:
            cls._saved_homes[var] = os.environ.get(var)
            os.environ[var] = str(empty)

        cls.repo = cls._setup_repo(cls.base)
        # Outside secret task sheet used to verify traversal and symlink blocks.
        cls.outside_secret = "EXT999_LEAKED_OUTSIDE_SHEET_SECRET"
        cls.outside_sheet = cls.base / "outside_sheet.md"
        cls.outside_sheet.write_text(
            '+++\nid = "EXT999"\ntitle = "Outside"\nstatus = "doing"\n'
            'branch = "secret/branch"\n+++\n\n'
            f"## Body\n\n{cls.outside_secret}\n",
            encoding="utf-8",
        )

        # Symlink inside .taskboard/tasks/ pointing outside the repository.
        cls.symlink_outside = cls.repo / ".taskboard" / "tasks" / "T999.md"
        os.symlink(cls.outside_sheet, cls.symlink_outside)

        # Symlink inside .taskboard/tasks/ pointing to another task inside tasks/.
        cls.symlink_inside = cls.repo / ".taskboard" / "tasks" / "T998.md"
        os.symlink(
            cls.repo / ".taskboard" / "tasks" / "T001.md",
            cls.symlink_inside,
        )

        # Directory named like a task sheet (previously leaked Errno 21 + abs path).
        cls.dir_sheet = cls.repo / ".taskboard" / "tasks" / "T997.md"
        cls.dir_sheet.mkdir()

        # Unreadable / invalid UTF-8 sheet.
        cls.corrupt_sheet = cls.repo / ".taskboard" / "tasks" / "T996.md"
        cls.corrupt_sheet.write_bytes(b'+++\nid = "T996"\n\xff\xfe\x00\n+++\n')

        cls.server = serve.build_server(
            cls.repo, host="127.0.0.1", port=0, poll=0.2
        )
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        for var, saved in cls._saved_homes.items():
            if saved is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = saved
        shutil.rmtree(cls.base, ignore_errors=True)

    @classmethod
    def _setup_repo(cls, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)

        def git(*args: str) -> None:
            subprocess.run(
                ["git", *args],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )

        git("init", "-q", "-b", "main")
        git("config", "user.name", "t")
        git("config", "user.email", "t@t")
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "base")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'worktree_root = "../wts"\n', encoding="utf-8"
        )
        sheet = sheet_mod.Sheet(
            id="T001",
            title="Legitimate task",
            agent="gemini",
            status="todo",
            body="\n## 验收\n\n- [ ] ok\n",
        )
        (repo / ".taskboard" / "tasks" / "T001.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8"
        )
        git("add", ".taskboard")
        git("commit", "-qm", "add T001")
        return repo

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        port: int | None = None,
        headers: dict[str, str] | None = None,
        include_default_host: bool = True,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], str]:
        target_port = self.port if port is None else port
        conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True)
            req_headers = dict(headers or {})
            if include_default_host and not any(
                k.lower() == "host" for k in req_headers
            ):
                req_headers["Host"] = f"127.0.0.1:{target_port}"
            if body is not None:
                req_headers.setdefault("Content-Length", str(len(body)))
            for name, value in req_headers.items():
                conn.putheader(name, value)
            conn.endheaders(body)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            resp_headers = {k: v for k, v in resp.getheaders()}
            return resp.status, resp_headers, raw
        finally:
            conn.close()

    def _assert_security_headers(self, headers: dict[str, str], label: str) -> None:
        lower = {k.lower(): v for k, v in headers.items()}
        for name, expected in EXPECTED_SECURITY_HEADERS.items():
            self.assertEqual(
                lower.get(name.lower()), expected, f"{label}: missing/wrong {name}"
            )
        server_hdr = lower.get("server", "")
        self.assertEqual(server_hdr, "atb-serve", f"{label}: unexpected Server header")
        self.assertNotIn("Python", server_hdr)
        self.assertNotIn("BaseHTTP", server_hdr)

    # ------------------------------------------------------------------ #
    # Fix 1: path traversal, symlinks, absolute path leak
    # ------------------------------------------------------------------ #

    def test_fix1_relative_path_traversal_blocked(self):
        for path in (
            "/api/v1/tasks/../../../outside_sheet",
            "/api/v1/tasks/../../../outside_sheet/prompt",
            "/api/v1/tasks/%2e%2e/%2e%2e/outside_sheet",
            "/api/v1/tasks/..%5coutside_sheet",
            "/api/v1/tasks/",
            "/api/v1/tasks//prompt",
            "/api/v1/tasks/T001/extra",
            "/api/v1/events?task=../../../outside_sheet",
        ):
            status, headers, body = self._raw_request("GET", path)
            self.assertEqual(status, 400, f"{path}: {body}")
            self.assertNotIn(self.outside_secret, body, path)
            self.assertNotIn(str(self.base), body, path)
            self.assertNotIn(str(self.repo), body, path)
            self._assert_security_headers(headers, path)

    def test_fix1_absolute_path_injection_blocked(self):
        abs_no_ext = str(self.outside_sheet.with_suffix(""))
        for path in (
            f"/api/v1/tasks//{abs_no_ext.lstrip('/')}",
            f"/api/v1/tasks//{abs_no_ext.lstrip('/')}/prompt",
            "/api/v1/tasks//tmp/outside_sheet",
            "/api/v1/tasks//tmp/outside_sheet/prompt",
        ):
            status, headers, body = self._raw_request("GET", path)
            self.assertEqual(status, 400, f"{path}: {body}")
            self.assertNotIn(self.outside_secret, body, path)
            self.assertNotIn(str(self.base), body, path)
            self._assert_security_headers(headers, path)

    def test_fix1_symlink_task_sheets_blocked(self):
        # Symlink pointing outside repo and symlink pointing inside tasks/
        for task_id in ("T999", "T998"):
            for suffix in ("", "/prompt"):
                path = f"/api/v1/tasks/{task_id}{suffix}"
                status, _, body = self._raw_request("GET", path)
                self.assertEqual(status, 404, f"{path}: {body}")
                self.assertNotIn(self.outside_secret, body, path)
                self.assertNotIn(str(self.base), body, path)
                self.assertNotIn(str(self.repo), body, path)

        # Listing tasks must skip symlinks too
        status, _, body = self._raw_request("GET", "/api/v1/tasks")
        self.assertEqual(status, 200)
        ids = {row["id"] for row in json.loads(body)["tasks"]}
        self.assertIn("T001", ids)
        self.assertNotIn("T999", ids)
        self.assertNotIn("T998", ids)
        self.assertNotIn("EXT999", ids)
        self.assertNotIn(self.outside_secret, body)

        # Direct CLI helper calls must also refuse symlinks and traversal
        with self.assertRaises(errors.AtbError):
            cli._load_task(self.repo, "T999")
        with self.assertRaises(errors.AtbError):
            cli._load_task(self.repo, "T998")
        with self.assertRaises(errors.AtbError):
            cli._load_task(self.repo, "../../../outside_sheet")
        with self.assertRaises(errors.AtbError):
            cli._load_task(self.repo, str(self.outside_sheet.with_suffix("")))
        loaded_ids = {s.id for s in cli._load_tasks(self.repo)}
        self.assertEqual(loaded_ids, {"T001"})

    def test_fix1_directory_and_corrupt_sheet_do_not_leak_paths(self):
        for task_id in ("T997", "T996"):
            path = f"/api/v1/tasks/{task_id}"
            status, _, body = self._raw_request("GET", path)
            self.assertIn(status, (400, 404), f"{path}: {body}")
            self.assertNotIn(str(self.base), body, path)
            self.assertNotIn(str(self.repo), body, path)
            self.assertNotIn("Errno", body, path)
            self.assertNotIn("Is a directory", body, path)

        with self.assertRaises(errors.AtbError) as ctx_dir:
            cli._load_task(self.repo, "T997")
        self.assertNotIn(str(self.repo), str(ctx_dir.exception))

        with self.assertRaises(errors.SheetError) as ctx_bad:
            cli._load_task(self.repo, "T996")
        self.assertNotIn(str(self.repo), str(ctx_bad.exception))

    def test_fix1_500_exception_hides_paths_and_exception_text(self):
        secret_path = "/srv/secret/private/boom.py"
        with mock.patch.object(
            serve,
            "_payload_overview",
            side_effect=RuntimeError(f"failed reading {secret_path}"),
        ):
            status, headers, body = self._raw_request("GET", "/api/v1/overview")
        self.assertEqual(status, 500)
        payload = json.loads(body)
        self.assertEqual(payload, {"error": "internal server error"})
        self.assertNotIn(secret_path, body)
        self.assertNotIn("RuntimeError", body)
        self._assert_security_headers(headers, "500 overview")

        with mock.patch.object(
            serve,
            "_payload_overview",
            side_effect=OSError(13, "Permission denied", secret_path),
        ):
            status, _, body = self._raw_request("GET", "/api/v1/overview")
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"error": "internal server error"})
        self.assertNotIn(secret_path, body)
        self.assertNotIn("Permission denied", body)

    def test_fix1_unknown_route_does_not_echo_long_path(self):
        long_path = "/api/v1/" + "x" * 2048
        status, _, body = self._raw_request("GET", long_path)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "not found"})
        self.assertLess(len(body), 100)

    # ------------------------------------------------------------------ #
    # Fix 2: security headers, Origin, Sec-Fetch-Site, Server, Host+method
    # ------------------------------------------------------------------ #

    def test_static_revalidation_does_not_cover_dynamic_responses(self):
        code, meta, source = self._raw_request("GET", "/app.js")
        self.assertEqual(code, 200)
        self.assertIn("EventSource", source)
        self.assertEqual(meta["Cache-Control"], "private, no-cache")
        self.assertIn("Accept-Encoding", meta["Vary"])
        check = {"If-None-Match": meta["ETag"]}
        code, headers, body = self._raw_request("GET", "/app.js", headers=check)
        self.assertEqual((code, body), (304, ""))
        self.assertEqual(headers["ETag"], meta["ETag"])
        self.assertNotIn("Content-Length", headers)
        self._assert_security_headers(headers, "asset revalidation")
        cross = dict(check, Origin="https://example.invalid")
        self.assertEqual(self._raw_request("GET", "/app.js", headers=cross)[0], 403)
        for path in ("/", "/api/v1/workspace", "/api/v1/tasks?activity=paused"):
            headers = {"If-None-Match": "*", "Accept-Encoding": "gzip"}
            code, meta, body = self._raw_request("GET", path, headers=headers)
            self.assertEqual(code, 200, path)
            self.assertEqual(meta["Cache-Control"], "no-store", path)
            self.assertNotIn("ETag", meta)
            self.assertNotIn("Content-Encoding", meta)
            self.assertTrue(body)
            self._assert_security_headers(meta, path)

    def test_fix2_security_headers_and_server_on_all_endpoints(self):
        for path in ("/", "/app.js", "/api/v1/overview", "/api/v1/unknown"):
            status, headers, _ = self._raw_request("GET", path)
            self.assertIn(status, (200, 404), path)
            self._assert_security_headers(headers, path)

        # SSE stream must also emit all 4 security headers + Server: atb-serve
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/api/v1/stream")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            headers = {k: v for k, v in resp.getheaders()}
            self._assert_security_headers(headers, "/api/v1/stream")
        finally:
            conn.close()

    def test_fix2_strict_origin_validation(self):
        bad_origins = (
            f"https://127.0.0.1:{self.port}",
            f"https://localhost:{self.port}",
            f"evil://127.0.0.1:{self.port}",
            f"http://127.0.0.1:{self.port}/path",
            f"http://user@127.0.0.1:{self.port}",
            "null",
            "http://evil.example",
            "",
        )
        for origin in bad_origins:
            status, headers, _ = self._raw_request(
                "GET", "/api/v1/overview", headers={"Origin": origin}
            )
            self.assertEqual(status, 403, f"Origin {origin!r} must be 403")
            self._assert_security_headers(headers, f"Origin {origin!r}")

        for good_origin in (
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        ):
            status, _, _ = self._raw_request(
                "GET", "/api/v1/overview", headers={"Origin": good_origin}
            )
            self.assertEqual(status, 200, f"Origin {good_origin!r} must be 200")

    def test_fix2_sec_fetch_site_cross_site_rejected(self):
        for path in ("/", "/app.js", "/api/v1/overview"):
            for value in ("cross-site", "CROSS-SITE", " cross-site "):
                status, headers, _ = self._raw_request(
                    "GET", path, headers={"Sec-Fetch-Site": value}
                )
                self.assertEqual(
                    status, 403, f"{path} with Sec-Fetch-Site={value!r}"
                )
                self._assert_security_headers(headers, f"cross-site {path}")

        for allowed in ("same-origin", "same-site", "none"):
            status, _, _ = self._raw_request(
                "GET", "/api/v1/overview", headers={"Sec-Fetch-Site": allowed}
            )
            self.assertEqual(status, 200, f"Sec-Fetch-Site={allowed!r}")

    def test_fix2_invalid_host_rejected_for_all_methods(self):
        for method in ("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"):
            status, headers, _ = self._raw_request(
                method,
                "/api/v1/tasks/T001",
                headers={"Host": "evil.example:8766"},
            )
            self.assertEqual(
                status, 403, f"{method} with invalid Host must be 403, not 501"
            )
            self._assert_security_headers(headers, f"{method} invalid host")

        # HTTP/1.0 request without Host header must also get 403
        status, headers, _ = self._raw_request(
            "GET", "/api/v1/overview", include_default_host=False
        )
        self.assertEqual(status, 403)
        self._assert_security_headers(headers, "missing host")

        # Valid Host + unsupported method returns 501 with security headers
        status, headers, _ = self._raw_request("POST", "/api/v1/tasks/T001")
        self.assertEqual(status, 501)
        self._assert_security_headers(headers, "POST valid host 501")

    # ------------------------------------------------------------------ #
    # Fix 3: days bounds, header size, slow socket timeout, conn & SSE caps
    # ------------------------------------------------------------------ #

    def test_fix3_events_days_bounds(self):
        for bad in ("0", "-1", "-100", "3651", "9999999999", "notanumber"):
            status, headers, body = self._raw_request(
                "GET", f"/api/v1/events?days={bad}"
            )
            self.assertEqual(status, 400, f"days={bad}: {body}")
            self._assert_security_headers(headers, f"days={bad}")

        for good in ("1", "7", "3650"):
            status, _, _ = self._raw_request("GET", f"/api/v1/events?days={good}")
            self.assertEqual(status, 200, f"days={good}")

        with self.assertRaises(ValueError):
            serve._payload_events(
                self.repo,
                serve.config.load_config(self.repo),
                [],
                day=None,
                days=0,
                task_id=None,
            )
        with self.assertRaises(ValueError):
            serve._payload_events(
                self.repo,
                serve.config.load_config(self.repo),
                [],
                day=None,
                days=3651,
                task_id=None,
            )

    def test_fix3_total_request_header_size_limit(self):
        # 4 headers x 20KB = 80KB > 64KB default limit (each < 64KB single-line cap)
        headers = {
            f"X-Pad-{i}": "a" * 20_000 for i in range(4)
        }
        status, resp_headers, _ = self._raw_request(
            "GET", "/api/v1/overview", headers=headers
        )
        self.assertEqual(status, 431)
        self._assert_security_headers(resp_headers, "431 large headers")

    def test_fix3_slow_socket_times_out_and_closes(self):
        server = serve.build_server(
            self.repo, host="127.0.0.1", port=0, poll=0.2, request_timeout=0.3
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                sock.sendall(b"GET /api/v1/overview HTTP/1.1\r\n")
                sock.settimeout(3.0)
                started = time.monotonic()
                data = sock.recv(1024)
                elapsed = time.monotonic() - started
                self.assertEqual(data, b"", "server must close stalled socket")
                self.assertLess(elapsed, 2.5)
            finally:
                sock.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_fix3_max_concurrent_connections_returns_503(self):
        server = serve.build_server(
            self.repo,
            host="127.0.0.1",
            port=0,
            poll=0.2,
            max_connections=2,
            request_timeout=3.0,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        held: list[socket.socket] = []
        try:
            for _ in range(2):
                sock = socket.create_connection(("127.0.0.1", port), timeout=5)
                sock.sendall(b"GET /api/v1/overview HTTP/1.1\r\n")
                held.append(sock)

            # Wait briefly until both slots are occupied by worker threads
            deadline = time.monotonic() + 2.0
            while server._conn_sem._value > 0 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(server._conn_sem._value, 0)

            status, headers, body = self._raw_request(
                "GET", "/api/v1/overview", port=port
            )
            self.assertEqual(status, 503, body)
            self.assertIn("too many connections", body)
            self._assert_security_headers(headers, "503 max connections")

            # Releasing held sockets frees capacity for normal requests
            for sock in held:
                sock.close()
            held.clear()

            deadline = time.monotonic() + 2.0
            while server._conn_sem._value < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            status, _, _ = self._raw_request(
                "GET", "/api/v1/overview", port=port
            )
            self.assertEqual(status, 200)
        finally:
            for sock in held:
                sock.close()
            server.shutdown()
            server.server_close()

    def test_fix3_max_sse_connections_returns_503_and_releases(self):
        server = serve.build_server(
            self.repo,
            host="127.0.0.1",
            port=0,
            poll=0.1,
            max_connections=8,
            max_sse_connections=2,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conns: list[tuple[http.client.HTTPConnection, http.client.HTTPResponse]] = []
        try:
            for _ in range(2):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/v1/stream")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                # Read initial refresh frame so we know the SSE handler holds a slot
                buf = b""
                while b"\n\n" not in buf:
                    chunk = resp.read(1)
                    if not chunk:
                        self.fail("SSE closed prematurely")
                    buf += chunk
                # Keep resp alive alongside conn: HTTP/1.0 SSE sets will_close=True,
                # so letting resp be GC'd on the next loop iteration sends TCP FIN.
                conns.append((conn, resp))

            # 3rd SSE connection must be rejected with 503
            status, headers, body = self._raw_request(
                "GET", "/api/v1/stream", port=port
            )
            self.assertEqual(status, 503, body)
            self.assertIn("too many stream connections", body)
            self._assert_security_headers(headers, "503 max SSE")

            # Normal API requests still work while SSE slots are full
            status, _, _ = self._raw_request(
                "GET", "/api/v1/overview", port=port
            )
            self.assertEqual(status, 200)

            # Closing one SSE client frees its slot on the next poll tick
            old_conn, old_resp = conns.pop()
            old_resp.close()
            old_conn.close()
            deadline = time.monotonic() + 2.0
            while server._sse_sem._value == 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreater(server._sse_sem._value, 0)

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/v1/stream")
            resp = conn.getresponse()
            conns.append((conn, resp))
            self.assertEqual(resp.status, 200)
        finally:
            for conn, resp in conns:
                resp.close()
                conn.close()
            server.shutdown()
            server.server_close()

    def test_fix3_sse_graceful_exit_on_server_close(self):
        # Long poll interval proves stop_event wakes _serve_stream immediately
        server = serve.build_server(
            self.repo, host="127.0.0.1", port=0, poll=30.0
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/v1/stream")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            buf = b""
            while b"\n\n" not in buf:
                chunk = resp.read(1)
                if not chunk:
                    self.fail("SSE closed before initial event")
                buf += chunk

            started = time.monotonic()
            server.shutdown()
            server.server_close()
            tail = resp.read()
            elapsed = time.monotonic() - started
            self.assertEqual(tail, b"")
            self.assertLess(elapsed, 3.0)
            # SSE semaphore must be released cleanly
            self.assertEqual(server._sse_sem._value, server.max_sse_connections)
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # Review hardening: encoded/backslash traversal, symlinked dirs,
    # duplicate headers, oversized URI, default loopback binding
    # ------------------------------------------------------------------ #

    def _raw_tcp_request(self, raw_request: bytes) -> tuple[int, dict[str, str], str]:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw_request)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        head, _, body = raw.partition("\r\n\r\n")
        lines = head.split("\r\n")
        status = int(lines[0].split()[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip()] = v.strip()
        return status, headers, body

    def test_review_double_encoding_raw_backslash_null_and_static_traversal(self):
        api_paths = (
            "/api/v1/tasks/%2e%2e%2f%2e%2e%2f%2e%2e%2foutside_sheet",
            "/api/v1/tasks/%252e%252e%252f%252e%252e%252foutside_sheet",
            "/api/v1/tasks/%252e%252e%252foutside_sheet/prompt",
            r"/api/v1/tasks/..\..\..\outside_sheet",
            r"/api/v1/tasks/..\outside_sheet/prompt",
            "/api/v1/tasks/T001%00",
            "/api/v1/tasks/;../outside_sheet",
        )
        for path in api_paths:
            raw = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n"
            status, headers, body = self._raw_tcp_request(raw.encode("latin-1"))
            self.assertEqual(status, 400, f"{path}: {body}")
            self.assertNotIn(self.outside_secret, body, path)
            self.assertNotIn(str(self.base), body, path)
            self._assert_security_headers(headers, path)

        for static_path in (
            "/../etc/passwd",
            "/%2e%2e/etc/passwd",
            "/locales/%252e%252e/%252e%252e/etc/passwd",
        ):
            raw = f"GET {static_path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n"
            status, headers, body = self._raw_tcp_request(raw.encode("latin-1"))
            self.assertEqual(status, 404, f"{static_path}: {body}")
            self._assert_security_headers(headers, static_path)

    def test_review_symlinked_taskboard_and_tasks_dirs_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside_board = root / "outside_board"
            (outside_board / "tasks").mkdir(parents=True)
            (outside_board / "tasks" / "T777.md").write_text(
                '+++\nid = "T777"\ntitle = "ext"\nstatus = "doing"\n+++\nSECRET\n',
                encoding="utf-8",
            )

            # Case 1: .taskboard itself is a symlink outside repo
            repo_symlink_board = root / "repo_board"
            repo_symlink_board.mkdir()
            os.symlink(outside_board, repo_symlink_board / ".taskboard")
            with self.assertRaises(errors.AtbError):
                cli._load_task(repo_symlink_board, "T777")
            self.assertEqual(cli._load_tasks(repo_symlink_board), [])

            # Case 2: .taskboard/tasks is a symlink outside repo
            repo_symlink_tasks = root / "repo_tasks"
            (repo_symlink_tasks / ".taskboard").mkdir(parents=True)
            os.symlink(
                outside_board / "tasks",
                repo_symlink_tasks / ".taskboard" / "tasks",
            )
            with self.assertRaises(errors.AtbError):
                cli._load_task(repo_symlink_tasks, "T777")
            self.assertEqual(cli._load_tasks(repo_symlink_tasks), [])

    def test_review_duplicate_headers_and_origin_delimiters_rejected(self):
        raw_cases = (
            (
                "dual Host",
                f"GET /api/v1/overview HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Host: evil.example\r\n\r\n",
            ),
            (
                "dual Origin",
                f"GET /api/v1/overview HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\n"
                f"Origin: https://evil.example\r\n\r\n",
            ),
            (
                "dual Sec-Fetch-Site",
                f"GET /api/v1/overview HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Sec-Fetch-Site: same-origin\r\n"
                f"Sec-Fetch-Site: cross-site\r\n\r\n",
            ),
            (
                "Origin trailing ?",
                f"GET /api/v1/overview HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}?\r\n\r\n",
            ),
            (
                "Origin trailing #",
                f"GET /api/v1/overview HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}#\r\n\r\n",
            ),
        )
        for label, req in raw_cases:
            status, headers, _ = self._raw_tcp_request(req.encode("latin-1"))
            self.assertEqual(status, 403, f"{label} must be 403")
            self._assert_security_headers(headers, label)

    def test_review_oversized_uri_414_and_default_loopback_host(self):
        raw = f"GET /api/v1/{'a' * 70000} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n"
        status, headers, body = self._raw_tcp_request(raw.encode("latin-1"))
        self.assertEqual(status, 414, body)
        self.assertNotIn("Traceback", body)
        self._assert_security_headers(headers, "414 URI too long")

        parser = cli.build_parser()
        parsed = parser.parse_args(["serve"])
        self.assertEqual(parsed.host, "127.0.0.1")
        self.assertIsNone(serve.nonlocal_host_warning("127.0.0.1"))
        self.assertIsNotNone(serve.nonlocal_host_warning("0.0.0.0"))


if __name__ == "__main__":
    unittest.main()
