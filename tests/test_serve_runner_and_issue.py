"""Tests for Web Runner execution (POST /api/v1/tasks/{id}/run) and GitHub Issue metadata."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import runner, serve, workspace
from agent_taskboard import sheet as sheet_mod


class ServeRunnerAndIssueTests(unittest.TestCase):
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
        self.base = Path(tempfile.mkdtemp(prefix="atb-serve-runner-"))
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

    def _git_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(self.base)
        return env

    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._git_env(),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return proc.stdout.strip()

    def _make_repo(self, name: str, *, extra_config: str = "") -> Path:
        repo = self.base / name
        repo.mkdir(parents=True)
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "tester")
        self._git(repo, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        py_test_cmd = f'"{Path(sys.executable).as_posix()}" -c pass'
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../{repo}-tasks"\n'
            f"test = {json.dumps(py_test_cmd)}\n"
            + extra_config,
            encoding="utf-8",
        )
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "init")
        return repo

    def _write_sheet(self, repo: Path, sheet: sheet_mod.Sheet) -> sheet_mod.Sheet:
        (repo / ".taskboard" / "tasks" / f"{sheet.id}.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8"
        )
        return sheet

    def _start_server(
        self,
        repo: Path | None,
        *,
        read_only: bool = False,
        observe: bool = False,
        demo: bool = False,
        ws_repos: list[workspace.WorkspaceRepo] | None = None,
    ) -> tuple[serve._ServeServer, int, threading.Thread]:
        server = serve.build_server(
            repo,
            host="127.0.0.1",
            port=0,
            poll=0.5,
            read_only=read_only,
            observe=observe,
            demo=demo,
            workspace=ws_repos,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, port, thread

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

    def _csrf_token(self, port: int) -> str:
        status, html_text = self._req(port, "GET", "/")
        self.assertEqual(status, 200)
        match = re.search(
            r'<meta name="atb-token" content="([0-9a-f]+)">', str(html_text)
        )
        self.assertIsNotNone(match)
        assert match is not None
        return match.group(1)

    # ------------------------------------------------------------------ #
    # 1. GitHub Issue metadata exposure and URL sanitization
    # ------------------------------------------------------------------ #

    def test_issue_metadata_exposed_and_sanitized_in_tasks_and_detail(self):
        repo = self._make_repo("issue-repo")

        # Valid GitHub issue URL (no trailing slash)
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T001",
                title="Valid issue link",
                agent="claude",
                status="todo",
                extra={
                    "issue": "#42",
                    "issue_url": "https://github.com/acme/demo/issues/42",
                },
            ),
        )
        # Valid GitHub issue URL with trailing slash and dots/hyphens/underscores
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T002",
                title="Valid issue link trailing slash",
                agent="codex",
                status="todo",
                extra={
                    "issue": "my-org/my_repo.v2#99",
                    "issue_url": "https://github.com/my-org/my_repo.v2/issues/99/",
                },
            ),
        )
        # Malicious XSS javascript: URL must be sanitized to None
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T003",
                title="XSS issue URL",
                agent="claude",
                status="todo",
                extra={
                    "issue": "#7",
                    "issue_url": "javascript:alert(1)",
                },
            ),
        )
        # Arbitrary external domain must be sanitized to None
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T004",
                title="Evil domain issue URL",
                agent="claude",
                status="todo",
                extra={
                    "issue": "#8",
                    "issue_url": "https://evil.example/issues/1",
                },
            ),
        )
        # Other invalid URLs (http, issue #0, query string, PR path, dot segment)
        bad_urls = (
            ("T005", "http://github.com/acme/demo/issues/5"),
            ("T006", "https://github.com/acme/demo/issues/0"),
            ("T007", "https://github.com/acme/demo/issues/12?tab=1"),
            ("T008", "https://github.com/acme/demo/pull/12"),
            ("T009", "https://github.com/../demo/issues/12"),
        )
        for tid, bad_url in bad_urls:
            self._write_sheet(
                repo,
                sheet_mod.Sheet(
                    id=tid,
                    title=f"Bad URL {tid}",
                    agent="claude",
                    status="todo",
                    extra={"issue": "#1", "issue_url": bad_url},
                ),
            )
        # Task without issue metadata
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T010",
                title="No issue metadata",
                agent="gemini",
                status="todo",
            ),
        )

        server, port, _ = self._start_server(repo, read_only=True)
        try:
            # Verify /api/v1/overview keeps its exact 10 keys unchanged
            status, overview = self._req(port, "GET", "/api/v1/overview")
            self.assertEqual(status, 200, overview)
            self.assertEqual(
                set(overview),
                {
                    "mode",
                    "target",
                    "repo_root",
                    "upstream",
                    "summary",
                    "active",
                    "awaiting_review",
                    "merged_today",
                    "budgets",
                    "generated_at",
                },
            )

            # List payload (/api/v1/tasks)
            status, tasks_payload = self._req(port, "GET", "/api/v1/tasks")
            self.assertEqual(status, 200, tasks_payload)
            by_id = {row["id"]: row for row in tasks_payload["tasks"]}

            self.assertEqual(by_id["T001"]["issue"], "#42")
            self.assertEqual(
                by_id["T001"]["issue_url"], "https://github.com/acme/demo/issues/42"
            )
            self.assertEqual(by_id["T002"]["issue"], "my-org/my_repo.v2#99")
            self.assertEqual(
                by_id["T002"]["issue_url"],
                "https://github.com/my-org/my_repo.v2/issues/99/",
            )

            # Malicious/invalid URLs sanitized to None in list payload
            self.assertEqual(by_id["T003"]["issue"], "#7")
            self.assertIsNone(by_id["T003"]["issue_url"])
            self.assertEqual(by_id["T004"]["issue"], "#8")
            self.assertIsNone(by_id["T004"]["issue_url"])
            for tid, _ in bad_urls:
                self.assertIsNone(by_id[tid]["issue_url"], f"{tid} should be None")
            self.assertIsNone(by_id["T010"]["issue"])
            self.assertIsNone(by_id["T010"]["issue_url"])

            # Detail payload (/api/v1/tasks/{id})
            status, d1 = self._req(port, "GET", "/api/v1/tasks/T001")
            self.assertEqual(status, 200, d1)
            self.assertEqual(d1["issue"], "#42")
            self.assertEqual(d1["issue_url"], "https://github.com/acme/demo/issues/42")

            status, d3 = self._req(port, "GET", "/api/v1/tasks/T003")
            self.assertEqual(status, 200, d3)
            self.assertEqual(d3["issue"], "#7")
            self.assertIsNone(d3["issue_url"])

            status, d4 = self._req(port, "GET", "/api/v1/tasks/T004")
            self.assertEqual(status, 200, d4)
            self.assertEqual(d4["issue"], "#8")
            self.assertIsNone(d4["issue_url"])

            status, d10 = self._req(port, "GET", "/api/v1/tasks/T010")
            self.assertEqual(status, 200, d10)
            self.assertIsNone(d10["issue"])
            self.assertIsNone(d10["issue_url"])
        finally:
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------------ #
    # 2. Security boundaries on POST /api/v1/tasks/{id}/run
    # ------------------------------------------------------------------ #

    def test_run_endpoint_security_boundaries_and_dry_run(self):
        sentinel = self.base / "must-not-execute.txt"
        script = self.base / "write_sentinel.py"
        script.write_text(
            "from pathlib import Path\n"
            f"Path({sentinel.as_posix()!r}).write_text('ran', encoding='utf-8')\n",
            encoding="utf-8",
        )
        py_exe = subprocess.list2cmdline([sys.executable]) if os.name == "nt" else f'"{sys.executable}"'
        script_arg = subprocess.list2cmdline([str(script)]) if os.name == "nt" else f'"{script.as_posix()}"'
        cmd = f"{py_exe} {script_arg} {{prompt_file}}"
        extra_cfg = (
            "\n[runners.claude]\n"
            f"command = {json.dumps(cmd)}\n"
            "timeout = 60\n"
        )
        repo = self._make_repo("sec-run-repo", extra_config=extra_cfg)
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T001",
                title="Configured agent task",
                agent="claude",
                status="todo",
            ),
        )
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T002",
                title="Unconfigured agent task",
                agent="codex",
                status="todo",
            ),
        )

        # Observe mode -> 404
        obs_server, obs_port, _ = self._start_server(None, observe=True)
        try:
            status, payload = self._req(
                obs_port, "POST", "/api/v1/tasks/T001/run", body={"dry_run": True}
            )
            self.assertEqual(status, 404, payload)
            self.assertIn("observe mode", payload["error"])
        finally:
            obs_server.shutdown()
            obs_server.server_close()

        # Read-only mode -> 501
        ro_server, ro_port, _ = self._start_server(repo, read_only=True)
        try:
            status, payload = self._req(
                ro_port, "POST", "/api/v1/tasks/T001/run", body={"dry_run": True}
            )
            self.assertEqual(status, 501, payload)
            self.assertIn("read-only", payload["error"].lower())
        finally:
            ro_server.shutdown()
            ro_server.server_close()

        # Demo mode: live run rejected (400), dry_run allowed (200), never executes
        demo_server, demo_port, _ = self._start_server(
            repo, read_only=False, demo=True
        )
        try:
            demo_token = self._csrf_token(demo_port)
            status, err = self._req(
                demo_port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"dry_run": False},
                token=demo_token,
            )
            self.assertEqual(status, 400, err)
            self.assertEqual(
                err["error"],
                "live runner execution is disabled in --demo mode; use dry_run=true to preview",
            )
            self.assertFalse(sentinel.exists())

            status, preview = self._req(
                demo_port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"dry_run": True},
                token=demo_token,
            )
            self.assertEqual(status, 200, preview)
            self.assertTrue(preview["dry_run"])
            self.assertEqual(preview["id"], "T001")
            self.assertEqual(preview["agent"], "claude")
            self.assertIn("write_sentinel.py", preview["command"])
            self.assertFalse(sentinel.exists())
        finally:
            demo_server.shutdown()
            demo_server.server_close()

        # Interactive mode: CSRF, traversal ID, cmd/command override, unconfigured agent, dry_run
        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            # Missing or bad CSRF token -> 403
            status, err = self._req(
                port, "POST", "/api/v1/tasks/T001/run", body={"dry_run": True}
            )
            self.assertEqual(status, 403, err)
            status, err = self._req(
                port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"dry_run": True},
                token="bad-token",
            )
            self.assertEqual(status, 403, err)

            # Path traversal / invalid task IDs -> 400 "invalid task id"
            for bad_path in (
                "/api/v1/tasks/../../../outside/run",
                "/api/v1/tasks/..%2FT001/run",
                "/api/v1/tasks//run",
                "/api/v1/tasks/T001;rm/run",
            ):
                status, err = self._req(
                    port, "POST", bad_path, body={"dry_run": True}, token=token
                )
                self.assertEqual(status, 400, f"{bad_path}: {err}")
                self.assertEqual(err["error"], "invalid task id", f"{bad_path}: {err}")

            # cmd / command override rejected immediately -> 400
            expected_override_err = (
                "custom command overrides are not allowed over HTTP; "
                "configure [runners.<agent>] in .taskboard/config.toml"
            )
            for bad_body in (
                {"cmd": "echo pwned"},
                {"command": "echo pwned"},
                {"cmd": "", "dry_run": True},
                {"command": None, "dry_run": False},
                {"preset": "antigravity"},
                {"protocol": "agy"},
            ):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/tasks/T001/run",
                    body=bad_body,
                    token=token,
                )
                self.assertEqual(status, 400, f"{bad_body}: {err}")
                self.assertEqual(err["error"], expected_override_err)

            # Unconfigured agent -> 400
            status, err = self._req(
                port,
                "POST",
                "/api/v1/tasks/T002/run",
                body={"dry_run": True},
                token=token,
            )
            self.assertEqual(status, 400, err)
            self.assertEqual(
                err["error"],
                "no [runners.codex] configured in .taskboard/config.toml",
            )

            # Unknown task -> 404
            status, err = self._req(
                port,
                "POST",
                "/api/v1/tasks/T999/run",
                body={"dry_run": True},
                token=token,
            )
            self.assertEqual(status, 404, err)

            # Default body {} defaults to dry_run=True and never executes or starts worktree
            status, preview_unstarted = self._req(
                port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"start": True},
                token=token,
            )
            self.assertEqual(status, 200, preview_unstarted)
            self.assertTrue(preview_unstarted["dry_run"])
            self.assertEqual(preview_unstarted["id"], "T001")
            self.assertEqual(preview_unstarted["agent"], "claude")
            self.assertIn("command", preview_unstarted)
            self.assertIn("worktree", preview_unstarted)
            self.assertFalse(preview_unstarted["worktree_exists"])
            self.assertFalse(sentinel.exists())

            # Start T001 worktree, then verify dry_run=True still never executes
            status, started = self._req(
                port, "POST", "/api/v1/tasks/T001/start", body={}, token=token
            )
            self.assertEqual(status, 200, started)

            status, preview_started = self._req(
                port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"dry_run": True, "lang": "zh"},
                token=token,
            )
            self.assertEqual(status, 200, preview_started)
            self.assertTrue(preview_started["dry_run"])
            self.assertTrue(preview_started["worktree_exists"])
            self.assertIn("write_sentinel.py", preview_started["command"])
            self.assertIn("T001", preview_started["worktree"])
            self.assertIn("prompt_path", preview_unstarted)
            self.assertIn("prompt_path", preview_started)
            self.assertEqual(set(preview_unstarted.keys()), set(preview_started.keys()))
            self.assertFalse(sentinel.exists())
        finally:
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------------ #
    # 3. Live background execution, /run-log running state & 409 lock
    # ------------------------------------------------------------------ #

    def test_live_run_tracks_active_state_blocks_concurrent_and_completes(self):
        started_flag = self.base / "runner-started.flag"
        release_flag = self.base / "runner-release.flag"
        done_flag = self.base / "runner-done.flag"
        script = self.base / "gated_runner.py"
        script.write_text(
            "import sys, time\n"
            "from pathlib import Path\n"
            f"started = Path({started_flag.as_posix()!r})\n"
            f"release = Path({release_flag.as_posix()!r})\n"
            f"done = Path({done_flag.as_posix()!r})\n"
            "prompt_file = Path(sys.argv[1])\n"
            "assert prompt_file.is_file(), f'missing prompt: {prompt_file}'\n"
            "print('RUNNER_LIVE_OK', flush=True)\n"
            "started.write_text('started', encoding='utf-8')\n"
            "deadline = time.monotonic() + 10.0\n"
            "while not release.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "done.write_text(Path.cwd().name, encoding='utf-8')\n",
            encoding="utf-8",
        )
        py_exe = subprocess.list2cmdline([sys.executable]) if os.name == "nt" else f'"{sys.executable}"'
        script_arg = subprocess.list2cmdline([str(script)]) if os.name == "nt" else f'"{script.as_posix()}"'
        cmd = f"{py_exe} {script_arg} {{prompt_file}}"
        extra_cfg = (
            "\n[runners.claude]\n"
            f"command = {json.dumps(cmd)}\n"
            "timeout = 30\n"
        )
        repo = self._make_repo("live-run-repo", extra_config=extra_cfg)
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T001",
                title="Live runner task",
                agent="claude",
                status="todo",
            ),
        )
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T002",
                title="Auto-start runner task",
                agent="claude",
                status="todo",
            ),
        )

        # Direct backward-compatible call to _payload_run_log defaults running=False
        direct = serve._payload_run_log(repo, "T001")
        self.assertIn("running", direct)
        self.assertFalse(direct["running"])

        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            # Live run without start=True on unstarted task returns 400
            status, err = self._req(
                port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"dry_run": False},
                token=token,
            )
            self.assertEqual(status, 400, err)

            # Start T001 worktree first
            status, s1 = self._req(
                port, "POST", "/api/v1/tasks/T001/start", body={}, token=token
            )
            self.assertEqual(status, 200, s1)

            # Before running, /run-log reports running=False
            status, before_log = self._req(port, "GET", "/api/v1/tasks/T001/run-log")
            self.assertEqual(status, 200, before_log)
            self.assertFalse(before_log["running"])
            self.assertFalse(before_log["has_run"])

            # Launch live background run
            status, launched = self._req(
                port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"dry_run": False},
                token=token,
            )
            self.assertEqual(status, 200, launched)
            self.assertEqual(launched["id"], "T001")
            self.assertEqual(launched["agent"], "claude")
            self.assertTrue(launched["started"])
            self.assertTrue(launched["running"])

            # Wait until subprocess confirms it is executing
            deadline = time.monotonic() + 8.0
            while not started_flag.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(started_flag.exists(), "runner process did not start")

            # While active: /run-log reports running=True
            status, active_log = self._req(port, "GET", "/api/v1/tasks/T001/run-log")
            self.assertEqual(status, 200, active_log)
            self.assertTrue(active_log["running"])
            status, board = self._req(port, "GET", "/api/v1/tasks?activity=deferred")
            active = next(row for row in board["tasks"] if row["id"] == "T001")
            self.assertTrue(active["runner_active"])
            self.assertFalse(active["stale"])

            # Concurrent 2nd live trigger is rejected with 409
            status, conflict = self._req(
                port,
                "POST",
                "/api/v1/tasks/T001/run",
                body={"dry_run": False},
                token=token,
            )
            self.assertEqual(status, 409, conflict)
            self.assertEqual(conflict["error"], "runner already active for T001")

            # Release the gated runner so it completes
            release_flag.write_text("go", encoding="utf-8")

            # Poll /run-log until running transitions back to False
            final_log: dict = {}
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                status, final_log = self._req(port, "GET", "/api/v1/tasks/T001/run-log")
                self.assertEqual(status, 200, final_log)
                if not final_log["running"]:
                    break
                time.sleep(0.03)

            self.assertFalse(final_log["running"], "runner did not finish in time")
            self.assertTrue(final_log["has_run"])
            self.assertIsNotNone(final_log["last_run"])
            self.assertEqual(final_log["last_run"]["exit_code"], 0)
            self.assertIn("RUNNER_LIVE_OK", final_log["log_tail"])
            status, board = self._req(port, "GET", "/api/v1/tasks?activity=deferred")
            finished = next(row for row in board["tasks"] if row["id"] == "T001")
            self.assertNotIn("runner_active", finished)
            self.assertEqual(finished["runner_exit"], 0)
            self.assertNotIn("RUNNER_LIVE_OK", str(finished))
            self.assertTrue(done_flag.exists())
            self.assertEqual(done_flag.read_text(encoding="utf-8"), "T001")

            # Verify start=True on unstarted T002 creates worktree and runs cleanly
            done_flag.unlink()
            status, auto_run = self._req(
                port,
                "POST",
                "/api/v1/tasks/T002/run",
                body={"dry_run": False, "start": True},
                token=token,
            )
            self.assertEqual(status, 200, auto_run)
            self.assertTrue(auto_run["started"])
            self.assertTrue(auto_run["running"])
            self.assertTrue(auto_run["worktree_started"])

            t2_log: dict = {}
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                status, t2_log = self._req(port, "GET", "/api/v1/tasks/T002/run-log")
                self.assertEqual(status, 200, t2_log)
                if not t2_log["running"] and t2_log["has_run"]:
                    break
                time.sleep(0.03)

            self.assertFalse(t2_log["running"])
            self.assertTrue(t2_log["has_run"])
            self.assertEqual(t2_log["last_run"]["exit_code"], 0)
            self.assertEqual(done_flag.read_text(encoding="utf-8"), "T002")
        finally:
            release_flag.write_text("cleanup", encoding="utf-8")
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------------ #
    # 4. POST /api/v1/tasks/{id}/run/cancel & clean shutdown
    # ------------------------------------------------------------------ #

    def test_run_cancel_endpoint_guards_multi_repo_and_shutdown(self):
        repo_a = self._make_repo("cancel-repo-a")
        repo_b = self._make_repo("cancel-repo-b")
        self._write_sheet(
            repo_a,
            sheet_mod.Sheet(id="T001", title="Cancel task A", agent="claude", status="doing"),
        )
        self._write_sheet(
            repo_b,
            sheet_mod.Sheet(id="T001", title="Cancel task B", agent="codex", status="doing"),
        )

        # Observe mode -> 404
        obs_server, obs_port, _ = self._start_server(None, observe=True)
        try:
            status, payload = self._req(obs_port, "POST", "/api/v1/tasks/T001/run/cancel", body={})
            self.assertEqual(status, 404, payload)
            self.assertIn("observe mode", payload["error"])
        finally:
            obs_server.shutdown()
            obs_server.server_close()

        # Read-only mode -> 501
        ro_server, ro_port, _ = self._start_server(repo_a, read_only=True)
        try:
            status, payload = self._req(ro_port, "POST", "/api/v1/tasks/T001/run/cancel", body={})
            self.assertEqual(status, 501, payload)
            self.assertIn("read-only", payload["error"].lower())
        finally:
            ro_server.shutdown()
            ro_server.server_close()

        # Interactive multi-repo workspace server
        ws_file = self.base / "cancel-ws.toml"
        ws_file.write_text(
            f'[[repos]]\nname = "alpha"\npath = {json.dumps(str(repo_a))}\n\n'
            f'[[repos]]\nname = "beta"\npath = {json.dumps(str(repo_b))}\n',
            encoding="utf-8",
        )
        ws_repos = workspace.load_workspace(ws_file)
        server, port, _ = self._start_server(None, read_only=False, ws_repos=ws_repos)
        try:
            token = self._csrf_token(port)

            # Missing / wrong CSRF token -> 403
            status, err = self._req(port, "POST", "/api/v1/tasks/T001/run/cancel", body={})
            self.assertEqual(status, 403, err)
            status, err = self._req(
                port, "POST", "/api/v1/tasks/T001/run/cancel", body={}, token="bad-token"
            )
            self.assertEqual(status, 403, err)

            # Traversal / bad task ID -> 400
            status, err = self._req(
                port, "POST", "/api/v1/tasks/../../etc/run/cancel", body={}, token=token
            )
            self.assertEqual(status, 400, err)
            self.assertEqual(err["error"], "invalid task id")

            # Unknown task -> 404
            status, err = self._req(
                port, "POST", "/api/v1/tasks/T999/run/cancel", body={}, token=token
            )
            self.assertEqual(status, 404, err)

            # No active run (cancel_run absent or returning cancelled=False) -> 409
            with mock.patch.object(runner, "cancel_run", None, create=True):
                status, no_run = self._req(
                    port, "POST", "/api/v1/tasks/T001/run/cancel?repo=alpha", body={}, token=token
                )
            self.assertEqual(status, 409, no_run)

            with mock.patch.object(
                runner,
                "cancel_run",
                return_value={"id": "T001", "cancelled": False, "reason": "not running"},
                create=True,
            ):
                status, no_run2 = self._req(
                    port, "POST", "/api/v1/tasks/T001/run/cancel?repo=alpha", body={}, token=token
                )
            self.assertEqual(status, 409, no_run2)

            # Cooperative cancel with ?repo=beta -> 200 and routes to repo_b
            seen: list[tuple[Path, str]] = []

            def fake_cancel(r_root: Path, tid: str) -> dict:
                seen.append((r_root, tid))
                return {"id": tid, "cancelled": True, "pid": 12345}

            with mock.patch.object(runner, "cancel_run", side_effect=fake_cancel, create=True):
                status, ok_resp = self._req(
                    port,
                    "POST",
                    "/api/v1/tasks/T001/run/cancel?repo=beta",
                    body={},
                    token=token,
                )
            self.assertEqual(status, 200, ok_resp)
            self.assertTrue(ok_resp["cancelled"])
            self.assertEqual(ok_resp["id"], "T001")
            self.assertEqual(seen, [(repo_b.resolve(), "T001")])

            # Clean shutdown cancels any tracked active runs via runner.cancel_run
            shutdown_calls: list[tuple[Path, str]] = []

            def fake_shutdown_cancel(r_root: Path, tid: str) -> dict:
                shutdown_calls.append((r_root, tid))
                return {"id": tid, "cancelled": True}

            with server._runner_lock:
                server._active_runs[server._run_key(repo_a, "T001")] = {"id": "T001"}
            with mock.patch.object(
                runner, "cancel_run", side_effect=fake_shutdown_cancel, create=True
            ):
                server.shutdown()
                server.server_close()
            self.assertEqual(shutdown_calls, [(repo_a.resolve(), "T001")])
        finally:
            server.shutdown()
            server.server_close()

    def test_http_respects_cross_process_cli_run_and_shutdown_cancel_event(self):
        py_exe = subprocess.list2cmdline([sys.executable]) if os.name == "nt" else f'"{sys.executable}"'
        extra_cfg = (
            "\n[runners.claude]\n"
            f'command = {json.dumps(py_exe + " -c pass {prompt_file}")}\n'
            "timeout = 30\n"
        )
        repo = self._make_repo("cli-coord-repo", extra_config=extra_cfg)
        self._write_sheet(
            repo,
            sheet_mod.Sheet(id="T001", title="Cross-process runner", agent="claude", status="todo"),
        )
        server, port, _ = self._start_server(repo, read_only=False)
        sleeper = None
        try:
            token = self._csrf_token(port)
            status, started = self._req(
                port, "POST", "/api/v1/tasks/T001/start", body={}, token=token
            )
            self.assertEqual(status, 200, started)

            # Simulate an active CLI run (not in server._active_runs, only on disk)
            popen_kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if os.name == "nt":
                popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kw["start_new_session"] = True
            sleeper = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                **popen_kw,
            )
            runs_dir = runner.agent_runs_dir(repo)
            runs_dir.mkdir(parents=True, exist_ok=True)
            (runs_dir / "T001-agent.log").write_text("CLI_LIVE_LOG\n", encoding="utf-8")
            (runs_dir / "T001-active.json").write_text(
                json.dumps({
                    "run_id": "cli-run-1",
                    "id": "T001",
                    "agent": "claude",
                    "pid": sleeper.pid,
                    "pgid": sleeper.pid,
                    "state": "running",
                    "log_file": str(runs_dir / "T001-agent.log"),
                }),
                encoding="utf-8",
            )

            # GET /run-log MUST report running=True (must NOT overwrite with False!)
            status, run_log = self._req(port, "GET", "/api/v1/tasks/T001/run-log")
            self.assertEqual(status, 200, run_log)
            self.assertTrue(run_log["running"], run_log)
            self.assertIn("CLI_LIVE_LOG", run_log["log_tail"])

            # POST /run MUST return 409 because the CLI run is active!
            status, conflict = self._req(
                port, "POST", "/api/v1/tasks/T001/run", body={"dry_run": False}, token=token
            )
            self.assertEqual(status, 409, conflict)
            self.assertIn("already active", conflict["error"])

            # Verify shutdown triggers cancel_event + cancel hook even before active.json exists
            ev = threading.Event()
            hook_called: list[bool] = []
            with server._runner_lock:
                server._active_runs[server._run_key(repo, "T002")] = {
                    "id": "T002",
                    "cancel_event": ev,
                    "cancel": lambda: hook_called.append(True),
                }
            server.shutdown()
            server.server_close()
            self.assertTrue(ev.is_set())
            self.assertEqual(hook_called, [True])
        finally:
            if sleeper is not None:
                sleeper.kill()
                sleeper.wait(timeout=5)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
