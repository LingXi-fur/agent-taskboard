"""End-to-end integration tests for Iteration 5 (atb standup, init --hooks, HTTP & MCP)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from agent_taskboard import mcp_server, serve

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class Iteration5IntegrationTests(unittest.TestCase):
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

    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        empty = base / "empty"
        empty.mkdir(exist_ok=True)
        for key in self.EMPTY_HOMES:
            env[key] = str(empty)
        return env

    def _git(self, cwd: Path, base: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _atb(self, repo: Path, base: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo),
            env=self._env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def test_init_with_hooks_and_standup_cli_http_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self._git(repo, base, "init", "-q", "-b", "main")
            self._git(repo, base, "config", "user.name", "tester")
            self._git(repo, base, "config", "user.email", "tester@example.com")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
            self._git(repo, base, "add", "-A")
            self._git(repo, base, "commit", "-qm", "base")

            # 1. One-command onboarding: atb init --agent-rules --hooks --json
            init_res = self._atb(
                repo, base, "init", "--agent-rules", "--hooks", "--test", "python3 -c 'pass'", "--json"
            )
            self.assertEqual(init_res.returncode, 0, init_res.stderr)
            init_data = json.loads(init_res.stdout)
            self.assertTrue(init_data["initialized"])
            self.assertEqual(init_data["agent_rules"]["action"], "created")
            self.assertIn("pre-commit", init_data["hooks"]["installed"])
            self.assertIn("pre-push", init_data["hooks"]["installed"])

            # Create and ready T001
            self.assertEqual(
                self._atb(repo, base, "new", "Daily digest test", "--agent", "claude", "--allow", "src/**").returncode,
                0,
            )
            self.assertEqual(self._atb(repo, base, "start", "T001").returncode, 0)
            wt = base / "repo-tasks" / "T001"
            (wt / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
            self._git(wt, base, "add", "-A")
            self._git(wt, base, "commit", "-qm", "change")
            self.assertEqual(self._atb(repo, base, "check", "T001", "--test").returncode, 0)
            self.assertEqual(self._atb(repo, base, "review", "T001").returncode, 0)

            # 2. CLI atb standup (--json, --format markdown --lang zh)
            st_json = self._atb(repo, base, "standup", "--since", "24h", "--json")
            self.assertEqual(st_json.returncode, 0, st_json.stderr)
            st_data = json.loads(st_json.stdout)
            self.assertEqual(st_data["summary"]["ready"], 1)
            self.assertIn("## Daily Agent Standup", st_data["markdown"])
            self.assertIn("T001", st_data["markdown"])

            st_zh = self._atb(repo, base, "standup", "--format", "markdown", "--lang", "zh")
            self.assertEqual(st_zh.returncode, 0, st_zh.stderr)
            self.assertIn("每日 Agent 进展简报", st_zh.stdout)
            self.assertIn("T001", st_zh.stdout)

            # 3. HTTP GET /api/v1/standup
            saved = {k: os.environ.get(k) for k in self.EMPTY_HOMES}
            empty = base / "empty"
            for k in self.EMPTY_HOMES:
                os.environ[k] = str(empty)
            try:
                server = serve.build_server(repo, host="127.0.0.1", port=0, poll=5.0)
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/v1/standup?since=24h&lang=zh", timeout=10
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        api_st = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(api_st["summary"]["ready"], 1)
                    self.assertIn("每日 Agent 进展简报", api_st["markdown"])
                finally:
                    server.shutdown()
                    server.server_close()

                # 4. MCP atb_standup tool & atb://standup resource
                srv = mcp_server.McpServer(repo, read_only=True)
                tools_resp = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
                self.assertIn("atb_standup", tool_names)

                call_resp = srv.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "atb_standup", "arguments": {"since": "24h", "lang": "en"}},
                    }
                )
                call_data = json.loads(call_resp["result"]["content"][0]["text"])
                self.assertEqual(call_data["summary"]["ready"], 1)
                self.assertIn("T001", call_data["markdown"])

                res_resp = srv.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "resources/read",
                        "params": {"uri": "atb://standup"},
                    }
                )
                res_data = json.loads(res_resp["result"]["contents"][0]["text"])
                self.assertEqual(res_data["summary"]["ready"], 1)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
