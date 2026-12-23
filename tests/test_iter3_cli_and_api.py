"""End-to-end integration tests for Iteration 3 CLI, HTTP API, and MCP features."""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from agent_taskboard import mcp_server, serve, sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class Iteration3IntegrationTests(unittest.TestCase):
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

    def _make_repo(self, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("val = 1\n", encoding="utf-8")
        (repo / "README.md").write_text("# demo\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../wts"\n'
            'test = "python3 -c \'pass\'"\n'
            "\n"
            "[templates.bugfix]\n"
            'agent = "claude"\n'
            'allow = ["src/**"]\n'
            'deny = ["README.md"]\n'
            'body = "## Context\\n\\nReproduce and fix.\\n\\n## Acceptance\\n\\n- [ ] Regression test passes\\n"\n',
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "base")
        return repo

    def test_templates_diff_pr_hooks_and_batch_check_sync_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            # 1. atb new --list-templates & --template bugfix
            listed = self._atb(repo, base, "new", "--list-templates", "--json")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            tpl_data = json.loads(listed.stdout)
            self.assertEqual([t["name"] for t in tpl_data["templates"]], ["bugfix"])

            created = self._atb(
                repo, base, "new", "Fix edge case", "--template", "bugfix", "--json"
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            created_data = json.loads(created.stdout)
            self.assertEqual(created_data["id"], "T001")
            self.assertEqual(created_data["template"], "bugfix")

            self.assertEqual(self._atb(repo, base, "start", "T001").returncode, 0)
            wt = base / "wts" / "T001"
            (wt / "src" / "app.py").write_text("val = 2\n", encoding="utf-8")
            self._git(wt, base, "add", "-A")
            self._git(wt, base, "commit", "-qm", "fix: set val = 2")

            # 2. atb check --all --test --json
            batch_check = self._atb(repo, base, "check", "--all", "--test", "--json")
            self.assertEqual(batch_check.returncode, 0, batch_check.stderr)
            bc_data = json.loads(batch_check.stdout)
            self.assertTrue(bc_data["ok"])
            self.assertEqual(len(bc_data["tasks"]), 1)

            # 3. atb diff T001 --stat & --json
            diff_stat = self._atb(repo, base, "diff", "T001", "--stat", "--no-color")
            self.assertEqual(diff_stat.returncode, 0, diff_stat.stderr)
            self.assertIn("src/app.py", diff_stat.stdout)
            self.assertIn("[ok]", diff_stat.stdout)

            diff_json = self._atb(repo, base, "diff", "T001", "--json")
            self.assertEqual(diff_json.returncode, 0, diff_json.stderr)
            self.assertEqual(json.loads(diff_json.stdout)["files"][0]["scope"], "ok")

            # 4. atb pr T001 --json & --out
            pr_file = base / "pr.md"
            pr_proc = self._atb(repo, base, "pr", "T001", "--out", str(pr_file), "--json")
            self.assertEqual(pr_proc.returncode, 0, pr_proc.stderr)
            pr_data = json.loads(pr_proc.stdout)
            self.assertTrue(pr_data["ready"])
            self.assertIn("## Summary", pr_data["markdown"])
            self.assertTrue(pr_file.is_file())

            # 5. Advance main and run atb sync --all --dry-run --json
            (repo / "CHANGELOG.md").write_text("# log\n", encoding="utf-8")
            self._git(repo, base, "add", "CHANGELOG.md")
            self._git(repo, base, "commit", "-qm", "docs: changelog")
            batch_sync = self._atb(repo, base, "sync", "--all", "--dry-run", "--json")
            self.assertEqual(batch_sync.returncode, 0, batch_sync.stderr)
            bs_data = json.loads(batch_sync.stdout)
            self.assertTrue(bs_data["ok"])
            self.assertEqual(bs_data["tasks"][0]["behind"], 1)

            # 6. atb hooks install / status / doctor / uninstall
            inst = self._atb(repo, base, "hooks", "install", "--json")
            self.assertEqual(inst.returncode, 0, inst.stderr)
            self.assertIn("pre-commit", json.loads(inst.stdout)["installed"])

            st = self._atb(repo, base, "hooks", "status", "--json")
            self.assertEqual(st.returncode, 0, st.stderr)
            self.assertEqual(json.loads(st.stdout)["installed_count"], 2)

            doc = self._atb(repo, base, "doctor", "--json")
            checks_by_name = {c["name"]: c for c in json.loads(doc.stdout)["checks"]}
            self.assertEqual(checks_by_name["templates"]["status"], "OK")
            self.assertEqual(checks_by_name["hooks"]["status"], "OK")

            uninst = self._atb(repo, base, "hooks", "uninstall", "--json")
            self.assertEqual(uninst.returncode, 0, uninst.stderr)
            self.assertIn("pre-commit", json.loads(uninst.stdout)["removed"])

    def test_serve_pr_templates_and_mcp_pr_and_note_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            # MCP atb_new with template, atb_start, atb_note list (load_notes fix), atb_pr
            server_mcp = mcp_server.McpServer(repo, read_only=False)
            new_resp = server_mcp.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "atb_new", "arguments": {"title": "Template via MCP", "template": "bugfix"}},
            })
            created = json.loads(new_resp["result"]["content"][0]["text"])
            self.assertEqual(created["task"]["agent"], "claude")
            self.assertEqual(created["task"]["allow"], ["src/**"])

            server_mcp.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "atb_start", "arguments": {"id": "T001"}},
            })
            server_mcp.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "atb_note", "arguments": {"id": "T001", "text": "Ready for PR"}},
            })
            # List notes via atb_note with no text (regression test for notes.load_notes)
            list_notes_resp = server_mcp.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "atb_note", "arguments": {"id": "T001"}},
            })
            self.assertFalse(list_notes_resp["result"]["isError"], list_notes_resp)
            listed_notes = json.loads(list_notes_resp["result"]["content"][0]["text"])
            self.assertEqual(listed_notes["notes"][0]["text"], "Ready for PR")

            pr_resp = server_mcp.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "atb_pr", "arguments": {"id": "T001", "lang": "en"}},
            })
            self.assertFalse(pr_resp["result"]["isError"], pr_resp)
            pr_mcp = json.loads(pr_resp["result"]["content"][0]["text"])
            self.assertIn("## Summary", pr_mcp["markdown"])

            # HTTP API: /api/v1/templates and /api/v1/tasks/T001/pr
            saved = {k: os.environ.get(k) for k in self.EMPTY_HOMES}
            for k in self.EMPTY_HOMES:
                os.environ[k] = str(base / "empty")
            srv = serve.build_server(repo, host="127.0.0.1", port=0, poll=1.0, read_only=False)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/api/v1/templates", headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                tpl_payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(tpl_payload["templates"][0]["name"], "bugfix")
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/api/v1/tasks/T001/pr?lang=zh", headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                pr_http = json.loads(resp.read().decode("utf-8"))
                self.assertIn("## 变更摘要", pr_http["markdown"])
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
