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

from agent_taskboard import mcp_server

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


if __name__ == "__main__":
    unittest.main()
