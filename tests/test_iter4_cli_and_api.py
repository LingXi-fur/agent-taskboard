"""End-to-end integration tests for Iteration 4 CLI, workspace API, and adapters."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from agent_taskboard import serve, workspace as ws_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class Iteration4IntegrationTests(unittest.TestCase):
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

    def _env(self, base: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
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
        if extra:
            env.update(extra)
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

    def _atb(
        self, repo: Path, base: Path, *args: str, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo),
            env=self._env(base, extra_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def _make_repo(self, base: Path, name: str = "repo") -> Path:
        repo = base / name
        repo.mkdir(parents=True, exist_ok=True)
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            f'worktree_root = "../wts-{name}"\n'
            'test = "python3 -c \'pass\'"\n',
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "base")
        return repo

    def test_top_archive_next_id_and_restore_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            # Create and finish T001 cleanly (merge + clean)
            self.assertEqual(
                self._atb(repo, base, "new", "Ship auth", "--agent", "claude", "--allow", "src/**").returncode,
                0,
            )
            self.assertEqual(self._atb(repo, base, "start", "T001").returncode, 0)
            wt = base / "wts-repo" / "T001"
            (wt / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
            self._git(wt, base, "add", "-A")
            self._git(wt, base, "commit", "-qm", "auth")
            self.assertEqual(self._atb(repo, base, "check", "T001", "--test").returncode, 0)
            self.assertEqual(self._atb(repo, base, "review", "T001").returncode, 0)

            # atb top --once works in non-TTY and renders task T001
            top_en = self._atb(repo, base, "top", "--once", "--no-color", "--lang", "en")
            self.assertEqual(top_en.returncode, 0, top_en.stderr)
            self.assertIn("T001", top_en.stdout)
            top_zh = self._atb(repo, base, "top", "--once", "--no-color", "--lang", "zh")
            self.assertEqual(top_zh.returncode, 0, top_zh.stderr)
            self.assertIn("T001", top_zh.stdout)

            # Merge + clean T001 so it is eligible for archiving
            done = self._atb(repo, base, "done", "T001", "--merge", "--clean")
            self.assertEqual(done.returncode, 0, done.stderr)

            # Dry-run archive lists T001 without moving
            dry = self._atb(repo, base, "archive", "--json")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            dry_data = json.loads(dry.stdout)
            self.assertFalse(dry_data["applied"])
            self.assertEqual([c["id"] for c in dry_data["candidates"]], ["T001"])
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())

            # Apply archive moves T001 into .taskboard/archive/
            applied = self._atb(repo, base, "archive", "--apply", "--json")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            app_data = json.loads(applied.stdout)
            self.assertTrue(app_data["applied"])
            self.assertEqual([m["id"] for m in app_data["moved"]], ["T001"])
            self.assertFalse((repo / ".taskboard" / "tasks" / "T001.md").exists())
            self.assertTrue((repo / ".taskboard" / "archive" / "T001.md").is_file())

            # Creating a new task MUST NOT collide with archived T001 (gets T002)
            created = self._atb(repo, base, "new", "Second task", "--agent", "claude", "--json")
            self.assertEqual(created.returncode, 0, created.stderr)
            self.assertEqual(json.loads(created.stdout)["id"], "T002")

            # List and restore T001
            listed = self._atb(repo, base, "archive", "--list", "--json")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(json.loads(listed.stdout)["count"], 1)

            restored = self._atb(repo, base, "archive", "--restore", "T001", "--json")
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertTrue(json.loads(restored.stdout)["restored"])
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())

    def test_workspace_init_status_and_http_attention_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            projects = base / "projects"
            repo_a = self._make_repo(projects, "alpha")
            repo_b = self._make_repo(projects, "beta")

            # Create a ready-for-review task in alpha
            self.assertEqual(
                self._atb(repo_a, base, "new", "Ready work", "--agent", "claude", "--allow", "src/**").returncode,
                0,
            )
            self.assertEqual(self._atb(repo_a, base, "start", "T001").returncode, 0)
            wt_a = projects / "wts-alpha" / "T001"
            (wt_a / "src" / "app.py").write_text("v = 10\n", encoding="utf-8")
            self._git(wt_a, base, "add", "-A")
            self._git(wt_a, base, "commit", "-qm", "ready")
            self.assertEqual(self._atb(repo_a, base, "check", "T001", "--test").returncode, 0)
            self.assertEqual(self._atb(repo_a, base, "review", "T001").returncode, 0)

            ws_file = base / "workspace.toml"
            init_res = self._atb(
                repo_a,
                base,
                "workspace",
                "init",
                str(projects),
                "--out",
                str(ws_file),
                "--json",
            )
            self.assertEqual(init_res.returncode, 0, init_res.stderr)
            init_data = json.loads(init_res.stdout)
            self.assertEqual([r["name"] for r in init_data["repos"]], ["alpha", "beta"])

            status_res = self._atb(
                repo_a,
                base,
                "workspace",
                "status",
                "--file",
                str(ws_file),
                "--json",
            )
            self.assertEqual(status_res.returncode, 0, status_res.stderr)
            status_data = json.loads(status_res.stdout)
            self.assertEqual(status_data["totals"]["repos"], 2)
            self.assertEqual(status_data["totals"]["ready"], 1)
            self.assertTrue(
                any(
                    item["repo"] == "alpha" and item["task"] == "T001" and item["kind"] == "ready"
                    for item in status_data["attention"]
                )
            )

            # Verify HTTP /api/v1/workspace serves the exact cross-repo attention payload
            repos = ws_mod.load_workspace(ws_file)
            saved = {k: os.environ.get(k) for k in self.EMPTY_HOMES}
            empty = base / "empty"
            empty.mkdir(exist_ok=True)
            for k in self.EMPTY_HOMES:
                os.environ[k] = str(empty)
            try:
                server = serve.build_server(
                    repo_a, host="127.0.0.1", port=0, poll=5.0, workspace=repos
                )
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/v1/workspace", timeout=10
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        api_ws = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(api_ws["enabled"])
                    self.assertEqual(api_ws["totals"]["ready"], 1)
                    self.assertEqual(api_ws["attention"][0]["repo"], "alpha")
                    self.assertEqual(api_ws["attention"][0]["task"], "T001")
                finally:
                    server.shutdown()
                    server.server_close()
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_sessions_cli_surfaces_windsurf_and_cline(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

            ws_home = base / "ws-home" / "cascade"
            ws_home.mkdir(parents=True)
            (ws_home / "ws-1.json").write_text(
                json.dumps(
                    {
                        "cascadeId": "ws-1",
                        "title": "Cascade task",
                        "cwd": str(repo),
                        "lastUpdatedAt": now_ms,
                    }
                ),
                encoding="utf-8",
            )
            cl_home = base / "cl-home" / "saoudrizwan.claude-dev" / "tasks" / str(now_ms)
            cl_home.mkdir(parents=True)
            (cl_home / "ui_messages.json").write_text(
                json.dumps([{"ts": now_ms, "type": "say", "say": "task", "text": "Cline work"}]),
                encoding="utf-8",
            )

            res = self._atb(
                repo,
                base,
                "sessions",
                "--since",
                "24h",
                "--json",
                extra_env={
                    "ATB_WINDSURF_HOME": str(base / "ws-home"),
                    "ATB_CLINE_HOME": str(base / "cl-home"),
                },
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            adapters_by_name = {a["name"]: a for a in payload["adapters"]}
            self.assertIn("windsurf", adapters_by_name)
            self.assertIn("cline", adapters_by_name)
            self.assertEqual(adapters_by_name["windsurf"]["count"], 1)
            self.assertEqual(adapters_by_name["cline"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
