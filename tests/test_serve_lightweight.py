"""Tests for Iteration 15 lightweight runtime: gzip, ETag/304, single-pass doctor, lazy CLI."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard.web_assets import etag_matches
from agent_taskboard import cli, doctor, serve


def _git_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(home)
    return env


def _init_repo(root: Path) -> Path:
    env = _git_env(root)
    repo = root / "repo"
    repo.mkdir()
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.com"),
    ):
        subprocess.run(["git", *args], cwd=str(repo), env=env, check=True, capture_output=True)
    (repo / "README.md").write_text("# lightweight\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(repo), env=env, check=True, capture_output=True)
    prev = Path.cwd()
    try:
        os.chdir(repo)
        cli.main(["init", "--target", "main"])
    finally:
        os.chdir(prev)
    return repo


class ServeLightweightRuntimeTests(unittest.TestCase):
    def _start_server(
        self, repo: Path | None, *, read_only: bool = False, observe: bool = False
    ) -> tuple[serve._ServeServer, int]:
        server = serve.build_server(
            repo,
            host="127.0.0.1",
            port=0,
            poll=0.5,
            read_only=read_only,
            observe=observe,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, server.server_address[1]

    def _raw_get(
        self, port: int, path: str, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            req_headers = {"Host": f"127.0.0.1:{port}"}
            if headers:
                req_headers.update(headers)
            conn.request("GET", path, headers=req_headers)
            resp = conn.getresponse()
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, body
        finally:
            conn.close()

    def test_accepts_gzip_and_etag_helpers(self):
        self.assertTrue(serve._accepts_gzip("gzip"))
        self.assertTrue(serve._accepts_gzip("br, gzip;q=0.8, deflate"))
        self.assertTrue(serve._accepts_gzip("x-gzip"))
        self.assertTrue(serve._accepts_gzip("*;q=1, identity;q=0"))
        self.assertFalse(serve._accepts_gzip(None))
        self.assertFalse(serve._accepts_gzip("deflate, br"))
        self.assertFalse(serve._accepts_gzip("gzip;q=0"))
        self.assertFalse(serve._accepts_gzip("gzip;q=0.0, br"))
        self.assertFalse(serve._accepts_gzip("gzip;q=0, *;q=1"))
        self.assertFalse(serve._accepts_gzip("*;q=0"))
        for bad in ("gzip;q=invalid", "gzip;q=NaN", "gzip;q=Inf", "gzip;q=2", "gzip;q=0.0001"):
            self.assertFalse(serve._accepts_gzip(bad), bad)

        etag = '"abcdef0123456789"'
        self.assertTrue(etag_matches(etag, etag))
        self.assertTrue(etag_matches(f"W/{etag}", etag))
        self.assertTrue(etag_matches(f'"other", {etag}', etag))
        self.assertTrue(etag_matches("*", etag))
        self.assertFalse(etag_matches('"a,*,b"', etag))
        self.assertFalse(etag_matches('"mismatch"', etag))
        self.assertFalse(etag_matches(None, etag))

    def test_static_gzip_etag_304_and_index_no_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
            server, port = self._start_server(repo)

            # 1. Static assets: distinct strong ETags per representation (RFC 9110 §8.8.3.3),
            #    >55% size reduction, and representation-scoped 304 validation
            for asset in sorted(set(serve.STATIC_FILES) - {"/"}):
                st_raw, hdr_raw, body_raw = self._raw_get(port, asset)
                self.assertEqual(st_raw, 200, asset)
                self.assertNotIn("content-encoding", hdr_raw)
                self.assertEqual(hdr_raw.get("cache-control"), "private, no-cache")
                self.assertEqual(hdr_raw.get("vary"), "Accept-Encoding")
                etag_raw = hdr_raw.get("etag")
                self.assertTrue(etag_raw and etag_raw.startswith('"') and etag_raw.endswith('"'), hdr_raw)

                st_gz, hdr_gz, body_gz = self._raw_get(
                    port, asset, {"Accept-Encoding": "gzip, deflate"}
                )
                self.assertEqual(st_gz, 200, asset)
                self.assertEqual(hdr_gz.get("content-encoding"), "gzip")
                etag_gz = hdr_gz.get("etag")
                self.assertTrue(etag_gz and etag_gz.endswith('-gzip"'), hdr_gz)
                self.assertNotEqual(etag_gz, etag_raw)
                self.assertLess(len(body_gz), len(body_raw) * 0.45, asset)
                self.assertEqual(gzip.decompress(body_gz), body_raw)

                # Identity ETag submitted on a gzip request MUST return 200 (not 304)
                st_cross, hdr_cross, body_cross = self._raw_get(
                    port, asset, {"If-None-Match": etag_raw, "Accept-Encoding": "gzip"}
                )
                self.assertEqual(st_cross, 200)
                self.assertEqual(hdr_cross.get("etag"), etag_gz)
                self.assertEqual(gzip.decompress(body_cross), body_raw)

                # Explicit gzip;q=0 must NOT compress
                st_q0, hdr_q0, body_q0 = self._raw_get(
                    port, asset, {"Accept-Encoding": "gzip;q=0"}
                )
                self.assertEqual(st_q0, 200)
                self.assertNotIn("content-encoding", hdr_q0)
                self.assertEqual(hdr_q0.get("etag"), etag_raw)
                self.assertEqual(body_q0, body_raw)

                # Matching gzip ETag on gzip request -> 304 Not Modified with 0 bytes & security headers
                st_304, hdr_304, body_304 = self._raw_get(
                    port, asset, {"If-None-Match": etag_gz, "Accept-Encoding": "gzip"}
                )
                self.assertEqual(st_304, 304)
                self.assertEqual(body_304, b"")
                self.assertEqual(hdr_304.get("etag"), etag_gz)
                self.assertEqual(hdr_304.get("cache-control"), "private, no-cache")
                self.assertIn("content-security-policy", hdr_304)

                # Matching identity ETag (weak form) on identity request -> 304
                st_w304, hdr_w304, body_w304 = self._raw_get(
                    port, asset, {"If-None-Match": f"W/{etag_raw}"}
                )
                self.assertEqual(st_w304, 304)
                self.assertEqual(hdr_w304.get("etag"), etag_raw)
                self.assertEqual(body_w304, b"")

                # Opaque tag containing '*' must NOT match as wildcard
                st_opaque, _, _ = self._raw_get(port, asset, {"If-None-Match": '"a,*,b"'})
                self.assertEqual(st_opaque, 200)

                # Mismatched ETag yields 200
                st_miss, _, _ = self._raw_get(port, asset, {"If-None-Match": '"stale"'})
                self.assertEqual(st_miss, 200)

            # 2. '/' HTML embeds per-run CSRF token: MUST stay Cache-Control: no-store with NO ETag,
            #    while still compressing cleanly when Accept-Encoding: gzip is advertised.
            st_idx, hdr_idx, body_idx = self._raw_get(port, "/", {"Accept-Encoding": "gzip"})
            self.assertEqual(st_idx, 200)
            self.assertEqual(hdr_idx.get("cache-control"), "no-store")
            self.assertNotIn("etag", hdr_idx)
            self.assertEqual(hdr_idx.get("content-encoding"), "gzip")
            html = gzip.decompress(body_idx).decode("utf-8")
            self.assertIn(server.csrf_token, html)
            self.assertNotIn("index.html", server.assets._cache)
            self.assertEqual(set(server.assets._cache),
                             {name for name, _ in serve.STATIC_FILES.values()} - {"index.html"})

    def test_json_api_gzip_and_single_pass_doctor(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
            _server, port = self._start_server(repo)

            # Single-pass doctor: _check_config & _check_sheets called ONCE per GET /api/v1/doctor
            with (
                mock.patch.object(doctor, "_check_config", wraps=doctor._check_config) as spy_cfg,
                mock.patch.object(doctor, "_check_sheets", wraps=doctor._check_sheets) as spy_sheets,
            ):
                st, hdr, body = self._raw_get(
                    port, "/api/v1/doctor", {"Accept-Encoding": "gzip"}
                )
            self.assertEqual(st, 200)
            self.assertEqual(spy_cfg.call_count, 1)
            self.assertEqual(spy_sheets.call_count, 1)
            self.assertEqual(hdr.get("vary"), "Accept-Encoding")
            self.assertEqual(hdr.get("content-encoding"), "gzip")
            parsed = json.loads(gzip.decompress(body).decode("utf-8"))
            self.assertIn("checks", parsed)
            self.assertEqual(len(parsed["adapters"]), 8)

            # Error responses must NOT be compressed
            st_err, hdr_err, body_err = self._raw_get(
                port, "/api/v1/does-not-exist", {"Accept-Encoding": "gzip"}
            )
            self.assertEqual(st_err, 404)
            self.assertNotIn("content-encoding", hdr_err)
            self.assertIn("error", json.loads(body_err.decode("utf-8")))

    def test_cli_defers_completion_import(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, agent_taskboard.cli as cli; "
                    "cli.build_parser(); "
                    "print('agent_taskboard.completion' in sys.modules)"
                ),
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "False")
        from agent_taskboard import completion

        parser = cli.build_parser()
        sub = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
        comp_parser = sub.choices["completion"]
        shell_action = next(a for a in comp_parser._actions if a.dest == "shell")
        self.assertEqual(set(shell_action.choices), set(completion.SUPPORTED_SHELLS))

    def test_early_reject_post_drains_small_body_safely(self):
        import io
        from email.message import Message

        # Unit check on _drain_small_body: small bodies are drained completely;
        # oversized / chunked / duplicate Content-Length never read and close socket.
        def _fake_handler(headers_pairs: list[tuple[str, str]], payload: bytes):
            handler = serve._RequestHandler.__new__(serve._RequestHandler)
            msg = Message()
            for k, v in headers_pairs:
                msg[k] = v
            handler.headers = msg
            handler.rfile = io.BytesIO(payload)
            handler.close_connection = False
            return handler

        h_small = _fake_handler([("Content-Length", "11")], b'{"ok":true}')
        h_small._drain_small_body()
        self.assertEqual(h_small.rfile.read(), b"")
        self.assertFalse(h_small.close_connection)

        h_big = _fake_handler(
            [("Content-Length", str(serve._MAX_POST_BODY_BYTES + 1))], b"abcdef"
        )
        h_big._drain_small_body()
        self.assertEqual(h_big.rfile.read(), b"abcdef")
        self.assertTrue(h_big.close_connection)

        h_dup = _fake_handler(
            [("Content-Length", "4"), ("Content-Length", "4")], b"abcd"
        )
        h_dup._drain_small_body()
        self.assertEqual(h_dup.rfile.read(), b"abcd")
        self.assertTrue(h_dup.close_connection)

        h_chunked = _fake_handler(
            [("Transfer-Encoding", "chunked"), ("Content-Length", "4")], b"abcd"
        )
        h_chunked._drain_small_body()
        self.assertEqual(h_chunked.rfile.read(), b"abcd")
        self.assertTrue(h_chunked.close_connection)

        # Live HTTP check: early-reject POST (missing CSRF 403, read-only 501,
        # observe 404) returns JSON cleanly with a non-empty POST payload.
        payload = json.dumps({"title": "test", "pad": "x" * 2048}).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
            _, port_rw = self._start_server(repo)
            conn = http.client.HTTPConnection("127.0.0.1", port_rw, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/v1/tasks",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 403)
                self.assertIn("token", body.get("error", "").lower())
            finally:
                conn.close()

            _, port_ro = self._start_server(repo, read_only=True)
            conn_ro = http.client.HTTPConnection("127.0.0.1", port_ro, timeout=5)
            try:
                conn_ro.request(
                    "POST",
                    "/api/v1/adopt",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                resp_ro = conn_ro.getresponse()
                body_ro = json.loads(resp_ro.read().decode("utf-8"))
                self.assertEqual(resp_ro.status, 501)
                self.assertIn("read-only", body_ro.get("error", "").lower())
            finally:
                conn_ro.close()

            _, port_obs = self._start_server(None, observe=True)
            conn_obs = http.client.HTTPConnection("127.0.0.1", port_obs, timeout=5)
            try:
                conn_obs.request(
                    "POST",
                    "/api/v1/adopt",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                resp_obs = conn_obs.getresponse()
                body_obs = json.loads(resp_obs.read().decode("utf-8"))
                self.assertEqual(resp_obs.status, 404)
                self.assertIn("observe", body_obs.get("error", "").lower())
            finally:
                conn_obs.close()


if __name__ == "__main__":
    unittest.main()
