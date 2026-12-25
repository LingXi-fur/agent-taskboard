"""Tests for interactive ``atb serve`` actions, workspace switching, and demo env."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from agent_taskboard import demo, serve, workspace
from agent_taskboard import sheet as sheet_mod


class ServeActionsAndWorkspaceTests(unittest.TestCase):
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

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="atb-actions-"))
        empty = self.base / "empty-home"
        empty.mkdir()
        self._saved = {k: os.environ.get(k) for k in self.EMPTY_HOMES}
        for k in self.EMPTY_HOMES:
            os.environ[k] = str(empty)

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.base, ignore_errors=True)

    def _make_repo(self, name: str) -> Path:
        repo = self.base / name
        repo.mkdir(parents=True)
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(self.base)

        def git(*args: str, cwd: Path = repo) -> None:
            subprocess.run(
                ["git", *args], cwd=str(cwd), env=env, check=True,
                capture_output=True, text=True,
            )

        git("init", "-q", "-b", "main")
        git("config", "user.name", "tester")
        git("config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../{repo}-tasks"\n'
            'test = "python3 -c \'pass\'"\n',
            encoding="utf-8",
        )
        git("add", "-A")
        git("commit", "-qm", "init")
        return repo

    def _req(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        token: str | None = None,
    ) -> tuple[int, dict | str]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            headers = {"Host": f"127.0.0.1:{port}"}
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
                headers["Content-Length"] = str(len(raw))
            if token is not None:
                headers["X-ATB-Token"] = token
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(text)
            except json.JSONDecodeError:
                return resp.status, text
        finally:
            conn.close()

    def test_interactive_lifecycle_and_csrf_guard(self):
        repo = self._make_repo("app-one")
        server = serve.build_server(repo, host="127.0.0.1", port=0, poll=0.5, read_only=False)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Token is delivered in same-origin HTML meta tag
            status, html_text = self._req(port, "GET", "/")
            self.assertEqual(status, 200)
            match = re.search(r'<meta name="atb-token" content="([0-9a-f]+)">', str(html_text))
            self.assertIsNotNone(match)
            token = match.group(1)

            # 2. Missing/bad token rejected with 403
            status, err = self._req(port, "POST", "/api/v1/tasks", body={"title": "x", "agent": "claude"})
            self.assertEqual(status, 403, err)
            status, err = self._req(port, "POST", "/api/v1/tasks", body={"title": "x", "agent": "claude"}, token="wrong")
            self.assertEqual(status, 403, err)

            # 3. Create task
            status, created = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={
                    "title": "Update app value",
                    "agent": "claude",
                    "allow": ["src/**"],
                    "deny": ["README.md"],
                },
                token=token,
            )
            self.assertEqual(status, 201, created)
            task_id = created["task"]["id"]
            self.assertEqual(task_id, "T001")

            # 4. Start worktree
            status, started = self._req(port, "POST", f"/api/v1/tasks/{task_id}/start", body={}, token=token)
            self.assertEqual(status, 200, started)
            self.assertEqual(started["status"], "doing")

            # 5. Edit file & commit inside worktree, then run check --test via API
            wt = self.base / "app-one-tasks" / task_id
            (wt / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
            subprocess.run(["git", "add", "-A"], cwd=str(wt), env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "feat: set x=2"], cwd=str(wt), env=env, check=True)

            status, checked = self._req(
                port, "POST", f"/api/v1/tasks/{task_id}/check", body={"run_tests": True}, token=token
            )
            self.assertEqual(status, 200, checked)
            self.assertTrue(checked["ok"])
            self.assertEqual(checked["test"]["exit_code"], 0)

            # 6. Add progress note
            status, noted = self._req(
                port, "POST", f"/api/v1/tasks/{task_id}/note", body={"text": "Tests green"}, token=token
            )
            self.assertEqual(status, 201, noted)
            self.assertEqual(noted["note"]["text"], "Tests green")

            # 7. Move to review
            status, reviewed = self._req(port, "POST", f"/api/v1/tasks/{task_id}/review", body={}, token=token)
            self.assertEqual(status, 200, reviewed)
            self.assertEqual(reviewed["status"], "review")
            self.assertTrue(reviewed["ready"])

            # 8. Rework and resume
            status, rw = self._req(
                port, "POST", f"/api/v1/tasks/{task_id}/rework", body={"note": "Check edge case"}, token=token
            )
            self.assertEqual(status, 200, rw)
            self.assertEqual(rw["status"], "rework")
            status, resumed = self._req(port, "POST", f"/api/v1/tasks/{task_id}/start", body={}, token=token)
            self.assertEqual(status, 200, resumed)
            status, reviewed2 = self._req(port, "POST", f"/api/v1/tasks/{task_id}/review", body={}, token=token)
            self.assertEqual(status, 200, reviewed2)

            # 9. Conflicts endpoint works
            status, conf = self._req(port, "GET", "/api/v1/conflicts")
            self.assertEqual(status, 200, conf)
            self.assertEqual(conf["conflicts"], [])

            # 9b. Diff, stats, run-log, edit, and sync endpoints work
            status, diff_payload = self._req(port, "GET", f"/api/v1/tasks/{task_id}/diff?file=src/app.py")
            self.assertEqual(status, 200, diff_payload)
            self.assertEqual(diff_payload["files"][0]["additions"], 1)
            self.assertEqual(diff_payload["files"][0]["deletions"], 1)

            status, bad_diff = self._req(port, "GET", f"/api/v1/tasks/{task_id}/diff?file=../secret")
            self.assertEqual(status, 400, bad_diff)

            status, stats_payload = self._req(port, "GET", "/api/v1/stats")
            self.assertEqual(status, 200, stats_payload)
            self.assertEqual(stats_payload["agents"][0]["agent"], "claude")

            status, run_log = self._req(port, "GET", f"/api/v1/tasks/{task_id}/run-log")
            self.assertEqual(status, 200, run_log)
            self.assertFalse(run_log["has_run"])

            status, edited = self._req(
                port,
                "POST",
                f"/api/v1/tasks/{task_id}/edit",
                body={"title": "Updated app value title", "allow": ["src/**"], "deny": ["README.md", "LICENSE"]},
                token=token,
            )
            self.assertEqual(status, 200, edited)
            self.assertEqual(edited["task"]["title"], "Updated app value title")
            self.assertIn("LICENSE", edited["task"]["deny"])

            # Advance main by 1 non-conflicting commit so sync dry-run + actual rebase run
            (repo / "README.md").write_text("# demo\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(repo), env=env, check=True)
            subprocess.run(["git", "commit", "-qm", "docs: add readme"], cwd=str(repo), env=env, check=True)

            status, dry_sync = self._req(
                port,
                "POST",
                f"/api/v1/tasks/{task_id}/sync",
                body={"mode": "rebase", "dry_run": True},
                token=token,
            )
            self.assertEqual(status, 200, dry_sync)
            self.assertTrue(dry_sync["clean"])
            self.assertEqual(dry_sync["behind"], 1)

            status, synced = self._req(
                port,
                "POST",
                f"/api/v1/tasks/{task_id}/sync",
                body={"mode": "rebase", "dry_run": False},
                token=token,
            )
            self.assertEqual(status, 200, synced)
            self.assertTrue(synced["synced"])

            # 10a. Done --merge right after rebase is refused (409) because test evidence is stale
            status, stale_done = self._req(
                port,
                "POST",
                f"/api/v1/tasks/{task_id}/done",
                body={"merge": True, "clean": True},
                token=token,
            )
            self.assertEqual(status, 409, stale_done)
            blocker_codes = {b.get("code") for b in stale_done.get("blockers", [])}
            self.assertIn("test_not_passed", blocker_codes, stale_done)

            # 10b. Re-run check --test on the rebased HEAD, then done --merge --clean succeeds
            status, rechecked = self._req(
                port,
                "POST",
                f"/api/v1/tasks/{task_id}/check",
                body={"run_tests": True},
                token=token,
            )
            self.assertEqual(status, 200, rechecked)
            self.assertTrue(rechecked["ok"], rechecked)

            status, done = self._req(
                port,
                "POST",
                f"/api/v1/tasks/{task_id}/done",
                body={"merge": True, "clean": True},
                token=token,
            )
            self.assertEqual(status, 200, done)
            self.assertTrue(done["merged"])
            self.assertTrue(done["cleaned"])
            self.assertEqual((repo / "src" / "app.py").read_text(encoding="utf-8"), "x = 2\n")

            # Editing a done task is refused cleanly
            status, edit_done = self._req(
                port,
                "POST",
                f"/api/v1/tasks/{task_id}/edit",
                body={"title": "Should fail"},
                token=token,
            )
            self.assertEqual(status, 400, edit_done)
        finally:
            server.shutdown()
            server.server_close()

    def test_non_loopback_forces_read_only(self):
        repo = self._make_repo("lan-repo")
        server = serve.build_server(repo, host="0.0.0.0", port=0, poll=1.0, read_only=False)
        try:
            self.assertTrue(server.read_only)
            self.assertEqual(server.csrf_token, "")
        finally:
            server.server_close()

    def test_multi_repo_workspace_switching(self):
        repo_a = self._make_repo("repo-a")
        repo_b = self._make_repo("repo-b")
        (repo_b / ".taskboard" / "tasks" / "T001.md").write_text(
            sheet_mod.dump(sheet_mod.Sheet(id="T001", title="Repo B task", agent="codex", status="todo")),
            encoding="utf-8",
        )
        ws_file = self.base / "workspace.toml"
        ws_file.write_text(
            f'[[repos]]\nname = "alpha"\npath = {json.dumps(str(repo_a))}\n\n'
            f'[[repos]]\nname = "beta"\npath = {json.dumps(str(repo_b))}\n',
            encoding="utf-8",
        )
        repos = workspace.load_workspace(ws_file)
        server = serve.build_server(None, host="127.0.0.1", port=0, poll=1.0, workspace=repos)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, ws_payload = self._req(port, "GET", "/api/v1/workspace")
            self.assertEqual(status, 200, ws_payload)
            self.assertTrue(ws_payload["enabled"])
            self.assertEqual([r["name"] for r in ws_payload["repos"]], ["alpha", "beta"])

            status, tasks_a = self._req(port, "GET", "/api/v1/tasks?repo=alpha")
            self.assertEqual(status, 200)
            self.assertEqual(len(tasks_a["tasks"]), 0)

            status, tasks_b = self._req(port, "GET", "/api/v1/tasks?repo=beta")
            self.assertEqual(status, 200)
            self.assertEqual(len(tasks_b["tasks"]), 1)
            self.assertEqual(tasks_b["tasks"][0]["title"], "Repo B task")

            # Unknown repo name rejected cleanly (never accepts arbitrary paths)
            status, err = self._req(port, "GET", "/api/v1/tasks?repo=../../../etc")
            self.assertEqual(status, 404, err)
        finally:
            server.shutdown()
            server.server_close()

    def test_demo_env_has_ready_blocked_stale_and_conflict(self):
        env = demo.create_demo_env()
        try:
            for k, v in env.sessions_env.items():
                os.environ[k] = v
            server = serve.build_server(env.repo_root, host="127.0.0.1", port=0, poll=1.0, demo=True)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                status, tasks_payload = self._req(port, "GET", "/api/v1/tasks")
                self.assertEqual(status, 200)
                by_id = {row["id"]: row for row in tasks_payload["tasks"]}
                self.assertTrue(by_id["T002"]["ready"])
                self.assertFalse(by_id["T003"]["ready"])
                self.assertTrue(by_id["T005"]["stale"])
                self.assertTrue(tasks_payload["conflicts"]["conflicts"])
            finally:
                server.shutdown()
                server.server_close()
        finally:
            env.cleanup()


if __name__ == "__main__":
    unittest.main()
