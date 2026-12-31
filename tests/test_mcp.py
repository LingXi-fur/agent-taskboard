"""Tests for the zero-dependency stdio MCP server (``atb mcp``)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import mcp_server, serve

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class McpServerTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        for key in (
            "ATB_ANTIGRAVITY_DIR",
            "ATB_CLAUDE_HOME",
            "ATB_CLINE_HOME",
            "ATB_CODEX_HOME",
            "ATB_CURSOR_HOME",
            "ATB_GEMINI_HOME",
            "ATB_OPENCODE_HOME",
            "ATB_WINDSURF_HOME",
        ):
            env[key] = str(base / "empty")
        return env

    def _make_repo(self, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        (base / "empty").mkdir(exist_ok=True)
        env = self._env(base)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), env=env, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), env=env, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(repo), env=env, check=True)
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\nworktree_root = "../wts"\ntest = "python3 -c \'pass\'"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "-A"], cwd=str(repo), env=env, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=str(repo), env=env, check=True)
        return repo

    def test_stdio_newline_jsonrpc_full_tool_and_resource_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "atb_new",
                        "arguments": {
                            "title": "MCP created task",
                            "agent": "claude",
                            "allow": ["src/**"],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "atb_start", "arguments": {"id": "T001"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "atb_note", "arguments": {"id": "T001", "text": "MCP note"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "atb_next", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "resources/list",
                },
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "resources/read",
                    "params": {"uri": "atb://tasks/T001"},
                },
            ]
            stdin_data = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "agent_taskboard", "mcp", "--repo", str(repo)],
                input=stdin_data,
                env=self._env(base),
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            lines = [
                json.loads(line)
                for line in proc.stdout.decode("utf-8").splitlines()
                if line.strip()
            ]
            by_id = {item["id"]: item for item in lines}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "agent-taskboard")
            tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
            self.assertIn("atb_status", tool_names)
            self.assertIn("atb_new", tool_names)
            self.assertIn("atb_check", tool_names)

            created = json.loads(by_id[3]["result"]["content"][0]["text"])
            self.assertEqual(created["task"]["id"], "T001")
            started = json.loads(by_id[4]["result"]["content"][0]["text"])
            self.assertEqual(started["status"], "doing")
            noted = json.loads(by_id[5]["result"]["content"][0]["text"])
            self.assertEqual(noted["note"]["text"], "MCP note")
            triage = json.loads(by_id[6]["result"]["content"][0]["text"])
            self.assertIn("in_progress", triage)
            uris = {r["uri"] for r in by_id[7]["result"]["resources"]}
            self.assertIn("atb://status", uris)
            self.assertIn("atb://tasks/T001", uris)
            res_body = json.loads(by_id[8]["result"]["contents"][0]["text"])
            self.assertEqual(res_body["id"], "T001")

    def test_content_length_framing_and_read_only_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            def frame(obj: dict) -> bytes:
                raw = json.dumps(obj).encode("utf-8")
                return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw

            in_buf = io.BytesIO(
                frame({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                + frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "atb_new",
                            "arguments": {"title": "Denied", "agent": "claude"},
                        },
                    }
                )
            )
            out_buf = io.BytesIO()
            rc = mcp_server.serve_stdio(repo, read_only=True, stdin=in_buf, stdout=out_buf)
            self.assertEqual(rc, 0)
            out_buf.seek(0)
            resp1, framing1 = mcp_server._read_framed_message(out_buf)
            resp2, framing2 = mcp_server._read_framed_message(out_buf)
            self.assertEqual(framing1, "header")
            self.assertEqual(framing2, "header")
            names = {t["name"] for t in resp1["result"]["tools"]}
            self.assertIn("atb_status", names)
            self.assertNotIn("atb_new", names)
            self.assertTrue(resp2["result"]["isError"])
            self.assertIn("read-only", resp2["result"]["content"][0]["text"])

    def test_print_config_and_new_tools_diff_stats_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            # --print-config outputs ready-to-paste client configs without running stdio loop
            for client, marker in (
                ("claude", "mcpServers"),
                ("cursor", ".cursor/mcp.json"),
                ("codex", "[mcp_servers.agent-taskboard]"),
                ("opencode", '"type": "local"'),
                ("all", "Antigravity"),
            ):
                proc = subprocess.run(
                    [
                        sys.executable, "-m", "agent_taskboard",
                        "mcp", "--repo", str(repo), "--print-config", client,
                    ],
                    env=self._env(base),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(marker, proc.stdout)

            # Test atb_diff, atb_stats, atb_sync, and atb://stats resource
            server = mcp_server.McpServer(repo, read_only=False)
            server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "atb_new",
                    "arguments": {"title": "Diff & sync task", "agent": "claude", "allow": ["src/**"]},
                },
            })
            server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "atb_start", "arguments": {"id": "T001"}},
            })
            wt = base / "wts" / "T001"
            (wt / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
            env = self._env(base)
            subprocess.run(["git", "add", "-A"], cwd=str(wt), env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "update v"], cwd=str(wt), env=env, check=True)

            diff_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "atb_diff", "arguments": {"id": "T001", "file": "src/app.py"}},
            })
            diff_data = json.loads(diff_resp["result"]["content"][0]["text"])
            self.assertEqual(diff_data["files"][0]["additions"], 1)

            stats_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "atb_stats", "arguments": {}},
            })
            stats_data = json.loads(stats_resp["result"]["content"][0]["text"])
            self.assertEqual(stats_data["agents"][0]["agent"], "claude")

            sync_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "atb_sync", "arguments": {"id": "T001", "dry_run": True}},
            })
            sync_data = json.loads(sync_resp["result"]["content"][0]["text"])
            self.assertTrue(sync_data["up_to_date"])

            res_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "resources/read",
                "params": {"uri": "atb://stats"},
            })
            self.assertIn("agents", json.loads(res_resp["result"]["contents"][0]["text"]))

    def test_stdio_framing_hardening_rejects_bad_length_huge_length_and_bad_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            def frame(obj: dict) -> bytes:
                raw = json.dumps(obj).encode("utf-8")
                return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw

            bad_utf8_body = b'{"jsonrpc":"2.0","id":9,"method":"\xff\xfe"}'
            stream_bytes = (
                b"Content-Length: notanint\r\n\r\n"
                + b"Content-Length: -5\r\n\r\n"
                + b"Content-Length: 0\r\n\r\n"
                + b"X-Other: 1\r\n\r\n"
                + f"Content-Length: {len(bad_utf8_body)}\r\n\r\n".encode("ascii")
                + bad_utf8_body
                + b'{"jsonrpc":"2.0","id":10,"method":"\xff"}\n'
                + frame({"jsonrpc": "2.0", "id": 99, "method": "ping"})
            )
            in_buf = io.BytesIO(stream_bytes)
            out_buf = io.BytesIO()
            rc = mcp_server.serve_stdio(repo, read_only=True, stdin=in_buf, stdout=out_buf)
            self.assertEqual(rc, 0)

            out_buf.seek(0)
            responses: list[dict] = []
            while True:
                msg, _framing = mcp_server._read_framed_message(out_buf)
                if msg is mcp_server._EOF:
                    break
                responses.append(msg)

            # 6 recoverable malformed frames -> 6 JSON-RPC -32700 Parse errors, followed by valid ping
            self.assertEqual(len(responses), 7, responses)
            for err in responses[:6]:
                self.assertIn("error", err, err)
                self.assertEqual(err["error"]["code"], -32700, err)
            self.assertEqual(responses[6], {"jsonrpc": "2.0", "id": 99, "result": {}})

            # Oversized Content-Length emits -32700 AND stops reading so the body
            # cannot be dispatched as a subsequent JSON-RPC request!
            smuggled = b'{"jsonrpc":"2.0","id":77,"method":"ping"}\n'
            oversized_stream = (
                f"Content-Length: {mcp_server._MAX_MESSAGE_BYTES + 1}\r\n\r\n".encode("ascii")
                + smuggled
            )
            in_over = io.BytesIO(oversized_stream)
            out_over = io.BytesIO()
            rc_over = mcp_server.serve_stdio(repo, read_only=True, stdin=in_over, stdout=out_over)
            self.assertEqual(rc_over, 0)
            out_over.seek(0)
            over_responses: list[dict] = []
            while True:
                msg, _framing = mcp_server._read_framed_message(out_over)
                if msg is mcp_server._EOF:
                    break
                over_responses.append(msg)
            self.assertEqual(len(over_responses), 1, over_responses)
            self.assertEqual(over_responses[0]["error"]["code"], -32700)

    def test_stdio_framing_null_deep_nesting_and_lone_surrogate(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            def frame_raw(raw: bytes) -> bytes:
                return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw

            deep_json = ("[" * 5000 + "]" * 5000).encode("ascii")
            surrogate_req = b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}'
            surrogate_method = b'{"jsonrpc":"2.0","id":2,"method":"\\ud800"}'
            ping_req = b'{"jsonrpc":"2.0","id":3,"method":"ping"}'

            stream = (
                frame_raw(b"null")
                + frame_raw(deep_json)
                + frame_raw(surrogate_req)
                + frame_raw(surrogate_method)
                + frame_raw(ping_req)
            )
            in_buf = io.BytesIO(stream)
            out_buf = io.BytesIO()
            rc = mcp_server.serve_stdio(repo, read_only=True, stdin=in_buf, stdout=out_buf)
            self.assertEqual(rc, 0)

            out_buf.seek(0)
            responses: list[dict] = []
            while True:
                msg, framing = mcp_server._read_framed_message(out_buf)
                if msg is mcp_server._EOF:
                    break
                self.assertEqual(framing, "header")
                responses.append(msg)

            self.assertEqual(len(responses), 5, responses)
            # 1. Header-framed JSON null -> -32600 Invalid Request (NOT EOF!)
            self.assertEqual(responses[0]["error"]["code"], -32600)
            # 2. Deeply nested JSON -> -32700 (Python 3.11 RecursionError) or -32600 (Python 3.12+ iterative parser -> non-object list)
            self.assertIn(responses[1]["error"]["code"], (-32700, -32600))
            # 3. Escaped lone surrogate in id -> valid response (NO UnicodeEncodeError!)
            self.assertEqual(responses[2]["id"], "\ud800")
            self.assertEqual(responses[2]["result"], {})
            # 4. Escaped lone surrogate in unknown method -> -32601 (NO UnicodeEncodeError!)
            self.assertEqual(responses[3]["id"], 2)
            self.assertEqual(responses[3]["error"]["code"], -32601)
            # 5. Server stays alive and processes final ping cleanly
            self.assertEqual(responses[4], {"jsonrpc": "2.0", "id": 3, "result": {}})

            # Also verify line-framed deeply nested JSON returns -32700 or -32600 cleanly
            in_line = io.BytesIO(deep_json + b"\n" + ping_req + b"\n")
            out_line = io.BytesIO()
            self.assertEqual(
                mcp_server.serve_stdio(repo, read_only=True, stdin=in_line, stdout=out_line),
                0,
            )
            line_resps = [
                json.loads(line)
                for line in out_line.getvalue().decode("utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(line_resps), 2, line_resps)
            self.assertIn(line_resps[0]["error"]["code"], (-32700, -32600))
            self.assertEqual(line_resps[1], {"jsonrpc": "2.0", "id": 3, "result": {}})

            # Guarantee RecursionError inside json.loads always produces -32700 on all Python versions
            with mock.patch.object(
                mcp_server.json, "loads", side_effect=RecursionError("max depth")
            ):
                in_rec = io.BytesIO(frame_raw(b"{}"))
                out_rec = io.BytesIO()
                self.assertEqual(
                    mcp_server.serve_stdio(repo, read_only=True, stdin=in_rec, stdout=out_rec),
                    0,
                )
            out_rec.seek(0)
            rec_msg, _ = mcp_server._read_framed_message(out_rec)
            self.assertEqual(rec_msg["error"]["code"], -32700)

    def test_notifications_without_id_keyerror_and_action_400_propagation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            server = mcp_server.McpServer(repo, read_only=False)

            # Per JSON-RPC 2.0, any message without "id" is a notification (no response)
            for notif in (
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "method": "ping"},
                {"jsonrpc": "2.0", "method": "tools/list"},
                {"jsonrpc": "2.0", "method": "custom/event", "params": {"x": 1}},
            ):
                self.assertIsNone(server.handle_message(notif), notif)

            # Verify stdio loop emits zero bytes for notifications without "id"
            in_buf = io.BytesIO(
                (
                    json.dumps({"jsonrpc": "2.0", "method": "ping"})
                    + "\n"
                    + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
                    + "\n"
                ).encode("utf-8")
            )
            out_buf = io.BytesIO()
            self.assertEqual(mcp_server.serve_stdio(repo, stdin=in_buf, stdout=out_buf), 0)
            out_lines = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
            self.assertEqual(out_lines, [{"jsonrpc": "2.0", "id": 1, "result": {}}])

            # Unknown tool returns -32601 in both RW and RO modes
            unknown_rw = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "atb_nonexistent", "arguments": {}},
            })
            self.assertEqual(unknown_rw["error"]["code"], -32601)
            ro_server = mcp_server.McpServer(repo, read_only=True)
            unknown_ro = ro_server.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "atb_nonexistent", "arguments": {}},
            })
            self.assertEqual(unknown_ro["error"]["code"], -32601)

            # Internal KeyError inside a tool must be -32603 Internal error, NOT -32601,
            # and must NOT leak raw internal exception text!
            with mock.patch.object(serve, "_payload_tasks", side_effect=KeyError("PRIVATE_SECRET_MARKER")):
                internal_err = server.handle_message({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "atb_status", "arguments": {}},
                })
            self.assertEqual(internal_err["error"]["code"], -32603)
            self.assertEqual(internal_err["error"]["message"], "internal server error")
            self.assertNotIn("PRIVATE_SECRET_MARKER", internal_err["error"]["message"])

            # serve._action_create_task returning 400 must set isError=True (never False)
            bad_url_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {
                    "name": "atb_new",
                    "arguments": {
                        "title": "Bad URL",
                        "agent": "claude",
                        "issue_url": "javascript:alert(1)",
                    },
                },
            })
            self.assertTrue(bad_url_resp["result"]["isError"], bad_url_resp)
            self.assertIn("issue_url", bad_url_resp["result"]["content"][0]["text"])

    def test_atb_scan_and_atb_edit_parity_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            rw_server = mcp_server.McpServer(repo, read_only=False)
            ro_server = mcp_server.McpServer(repo, read_only=True)

            # Create and start T001
            created_resp = rw_server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "atb_new",
                    "arguments": {"title": "Initial title", "agent": "claude", "allow": ["src/**"]},
                },
            })
            self.assertFalse(created_resp["result"]["isError"], created_resp)
            rw_server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "atb_start", "arguments": {"id": "T001"}},
            })

            # atb_scan works in --read-only mode (counts-only by default, detailed worktrees with details=True)
            scan_resp = ro_server.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "atb_scan", "arguments": {}},
            })
            self.assertFalse(scan_resp["result"]["isError"], scan_resp)
            scan_data = json.loads(scan_resp["result"]["content"][0]["text"])
            self.assertEqual(scan_data["counts"]["worktrees"], 2)
            self.assertEqual(scan_data["counts"]["conflicting_pairs"], 0)
            detail_resp = ro_server.handle_message({
                "jsonrpc": "2.0", "id": 30, "method": "tools/call",
                "params": {"name": "atb_scan", "arguments": {"details": True}},
            })
            self.assertFalse(detail_resp["result"]["isError"], detail_resp)
            detail_data = json.loads(detail_resp["result"]["content"][0]["text"])
            self.assertGreaterEqual(len(detail_data["worktrees"]), 1)
            self.assertEqual(detail_data["findings"], [])

            # atb_edit updates fields cleanly in write mode
            edit_resp = rw_server.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "atb_edit",
                    "arguments": {
                        "id": "T001",
                        "title": "Edited title",
                        "agent": "codex",
                        "allow": ["src/**", "tests/**"],
                        "deny": ["README.md"],
                        "body": "## Context\n\nUpdated body\n",
                    },
                },
            })
            self.assertFalse(edit_resp["result"]["isError"], edit_resp)
            edited = json.loads(edit_resp["result"]["content"][0]["text"])
            self.assertEqual(edited["task"]["title"], "Edited title")
            self.assertEqual(edited["task"]["agent"], "codex")
            self.assertEqual(edited["task"]["allow"], ["src/**", "tests/**"])
            self.assertEqual(edited["task"]["deny"], ["README.md"])

            # atb_edit rejects custom test override with isError=True
            bad_edit = rw_server.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {
                    "name": "atb_edit",
                    "arguments": {"id": "T001", "test": "echo pwned"},
                },
            })
            self.assertTrue(bad_edit["result"]["isError"], bad_edit)
            self.assertIn("not allowed over HTTP/MCP", bad_edit["result"]["content"][0]["text"])

            # atb_edit is blocked in --read-only mode
            ro_edit = ro_server.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "atb_edit", "arguments": {"id": "T001", "title": "Nope"}},
            })
            self.assertTrue(ro_edit["result"]["isError"], ro_edit)
            self.assertIn("read-only", ro_edit["result"]["content"][0]["text"].lower())

    def test_atb_new_from_issue_writes_atomically_via_storage_once(self):
        from agent_taskboard import issues, storage

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            server = mcp_server.McpServer(repo, read_only=False)
            fake_issue = {
                "number": 55,
                "ref": "acme/repo#55",
                "title": "Atomic issue creation",
                "body": "- [ ] Single write\n",
                "labels": ["bug"],
                "url": "https://github.com/acme/repo/issues/55",
                "state": "OPEN",
                "repo": "acme/repo",
            }
            with (
                mock.patch.object(issues, "fetch_issue", return_value=fake_issue),
                mock.patch.object(
                    storage, "create_task_sheet", wraps=storage.create_task_sheet
                ) as spy_create,
                mock.patch.object(
                    storage, "update_task_sheet", wraps=storage.update_task_sheet
                ) as spy_update,
            ):
                resp = server.handle_message({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "atb_new",
                        "arguments": {
                            "from_issue": "acme/repo#55",
                            "agent": "claude",
                            "allow": ["src/**"],
                        },
                    },
                })
            self.assertFalse(resp["result"]["isError"], resp)
            spy_create.assert_called_once()
            spy_update.assert_not_called()
            created = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(created["issue"], "acme/repo#55")
            self.assertEqual(created["issue_url"], "https://github.com/acme/repo/issues/55")
            self.assertEqual(created["task"]["issue"], "acme/repo#55")
            self.assertEqual(created["task"]["issue_url"], "https://github.com/acme/repo/issues/55")

    def test_stdio_huge_digit_content_length_is_fatal_without_body_desync(self):
        """A 5,000-digit numeric Content-Length must abort fatally and never dispatch the body."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            smuggled = b'{"jsonrpc":"2.0","id":88,"method":"ping"}\n'
            for raw_len in ("9" * 5000, "+" + ("9" * 5000), "9999999999"):
                with self.subTest(digits=len(raw_len)):
                    stream = (
                        f"Content-Length: {raw_len}\r\n\r\n".encode("ascii")
                        + smuggled
                    )
                    in_buf = io.BytesIO(stream)
                    out_buf = io.BytesIO()
                    rc = mcp_server.serve_stdio(
                        repo, read_only=True, stdin=in_buf, stdout=out_buf
                    )
                    self.assertEqual(rc, 0)
                    out_buf.seek(0)
                    responses: list[dict] = []
                    while True:
                        msg, _framing = mcp_server._read_framed_message(out_buf)
                        if msg is mcp_server._EOF:
                            break
                        responses.append(msg)
                    self.assertEqual(len(responses), 1, responses)
                    self.assertEqual(responses[0]["error"]["code"], -32700)


if __name__ == "__main__":
    unittest.main()
