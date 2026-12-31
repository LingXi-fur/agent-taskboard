"""Tests for POST /api/v1/issues/preview and optional issue metadata on POST /api/v1/tasks."""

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
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import issues, serve, workspace
from agent_taskboard import sheet as sheet_mod
from agent_taskboard.errors import AtbError


class ServeIssueImportTests(unittest.TestCase):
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
        self.base = Path(tempfile.mkdtemp(prefix="atb-serve-issue-import-"))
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

    def _make_repo(self, name: str) -> Path:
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
            f"test = {json.dumps(py_test_cmd)}\n",
            encoding="utf-8",
        )
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "init")
        return repo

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
    # 1. POST /api/v1/issues/preview security & mode boundaries
    # ------------------------------------------------------------------ #

    def test_preview_observe_readonly_csrf_and_demo_guards(self):
        repo = self._make_repo("guard-repo")

        # Observe mode -> 404 ("observe mode")
        obs_server, obs_port, _ = self._start_server(None, observe=True)
        try:
            status, payload = self._req(
                obs_port, "POST", "/api/v1/issues/preview", body={"ref": "#42"}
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
                ro_port, "POST", "/api/v1/issues/preview", body={"ref": "#42"}
            )
            self.assertEqual(status, 501, payload)
            self.assertIn("read-only", payload["error"].lower())
        finally:
            ro_server.shutdown()
            ro_server.server_close()

        # Demo mode -> 400 and NEVER calls issues.fetch_issue / gh
        demo_server, demo_port, _ = self._start_server(
            repo, read_only=False, demo=True
        )
        try:
            demo_token = self._csrf_token(demo_port)
            with mock.patch.object(
                issues,
                "fetch_issue",
                side_effect=AssertionError("fetch_issue must not be called in --demo mode"),
            ) as mocked_fetch:
                status, payload = self._req(
                    demo_port,
                    "POST",
                    "/api/v1/issues/preview",
                    body={"ref": "#42"},
                    token=demo_token,
                )
            self.assertEqual(status, 400, payload)
            self.assertEqual(
                payload["error"],
                "GitHub Issue import via gh CLI is disabled in --demo mode",
            )
            mocked_fetch.assert_not_called()
        finally:
            demo_server.shutdown()
            demo_server.server_close()

        # Interactive mode: CSRF missing/wrong -> 403; input validation -> 400
        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            status, err = self._req(
                port, "POST", "/api/v1/issues/preview", body={"ref": "#42"}
            )
            self.assertEqual(status, 403, err)

            status, err = self._req(
                port,
                "POST",
                "/api/v1/issues/preview",
                body={"ref": "#42"},
                token="wrong-token",
            )
            self.assertEqual(status, 403, err)

            # Missing / empty / whitespace ref -> 400 "ref is required"
            for bad_body in ({}, {"ref": ""}, {"ref": "   "}, {"ref": None}):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview",
                    body=bad_body,
                    token=token,
                )
                self.assertEqual(status, 400, f"{bad_body}: {err}")
                self.assertEqual(err["error"], "ref is required")

            # Non-string ref -> 400
            for bad_ref in (42, True, ["#42"], {"id": 42}):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview",
                    body={"ref": bad_ref},
                    token=token,
                )
                self.assertEqual(status, 400, f"{bad_ref!r}: {err}")

            # Non-string issue_repo -> 400
            for bad_repo in (123, True, ["org/widget"]):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview",
                    body={"ref": "#42", "issue_repo": bad_repo},
                    token=token,
                )
                self.assertEqual(status, 400, f"{bad_repo!r}: {err}")
        finally:
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------------ #
    # 2. POST /api/v1/issues/preview success, sanitization, errors & workspace
    # ------------------------------------------------------------------ #

    def test_preview_success_sanitization_and_errors(self):
        repo = self._make_repo("preview-repo")
        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            gh_payload = {
                "number": 42,
                "title": "Fix login timeout",
                "body": "Users see timeout on slow links.\n\n- [ ] Add retry\n- [ ] Add unit test\n",
                "labels": [{"name": "bug"}, {"name": "priority"}],
                "url": "https://github.com/org/widget/issues/42",
                "state": "OPEN",
            }
            captured_calls: list[tuple[list[str], Path | None]] = []

            def fake_run_gh(args: list[str], *, cwd: Path | None = None):
                captured_calls.append((list(args), cwd))
                return 0, json.dumps(gh_payload), ""

            with mock.patch.object(issues, "run_gh", side_effect=fake_run_gh):
                status, preview = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview",
                    body={"ref": "#42", "issue_repo": "org/widget"},
                    token=token,
                )

            self.assertEqual(status, 200, preview)
            self.assertEqual(len(captured_calls), 1)
            gh_args, gh_cwd = captured_calls[0]
            self.assertEqual(gh_cwd, repo)
            self.assertIn("42", gh_args)
            self.assertIn("-R", gh_args)
            self.assertIn("org/widget", gh_args)

            self.assertEqual(preview["issue"], "org/widget#42")
            self.assertEqual(
                preview["issue_url"], "https://github.com/org/widget/issues/42"
            )
            self.assertEqual(preview["number"], 42)
            self.assertEqual(preview["title"], "Fix login timeout")
            self.assertEqual(preview["suggested_title"], "#42 Fix login timeout")
            self.assertEqual(preview["labels"], ["bug", "priority"])
            self.assertEqual(preview["state"], "OPEN")
            self.assertIn("## Context", preview["body"])
            self.assertIn("## Acceptance", preview["body"])
            self.assertIn("- [ ] Add retry", preview["body"])
            self.assertIn("- [ ] Add unit test", preview["body"])

            # Malicious / non-GitHub issue_url returned by gh is sanitized to None
            xss_payload = dict(gh_payload, url="javascript:alert(1)")
            with mock.patch.object(
                issues,
                "run_gh",
                return_value=(0, json.dumps(xss_payload), ""),
            ):
                status, sanitized = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview",
                    body={"ref": "#42"},
                    token=token,
                )
            self.assertEqual(status, 200, sanitized)
            self.assertEqual(sanitized["issue"], "#42")
            self.assertIsNone(sanitized["issue_url"])
            self.assertNotIn("javascript:", sanitized["body"])

            # Mocked issues.fetch_issue raising AtbError (e.g. gh not installed) -> 400
            missing_msg = (
                "gh CLI not found; install GitHub CLI (https://cli.github.com/) first"
            )
            with mock.patch.object(
                issues, "fetch_issue", side_effect=AtbError(missing_msg)
            ):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview",
                    body={"ref": "#42"},
                    token=token,
                )
            self.assertEqual(status, 400, err)
            self.assertEqual(err["error"], missing_msg)

            # ValueError from fetch_issue also maps to 400
            with mock.patch.object(
                issues, "fetch_issue", side_effect=ValueError("bad value")
            ):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview",
                    body={"ref": "#42"},
                    token=token,
                )
            self.assertEqual(status, 400, err)
            self.assertEqual(err["error"], "bad value")
        finally:
            server.shutdown()
            server.server_close()

    def test_preview_respects_workspace_repo_query_param(self):
        repo_a = self._make_repo("repo-a")
        repo_b = self._make_repo("repo-b")
        ws_file = self.base / "workspace.toml"
        ws_file.write_text(
            f'[[repos]]\nname = "alpha"\npath = {json.dumps(str(repo_a))}\n\n'
            f'[[repos]]\nname = "beta"\npath = {json.dumps(str(repo_b))}\n',
            encoding="utf-8",
        )
        ws_repos = workspace.load_workspace(ws_file)

        server, port, _ = self._start_server(
            None, read_only=False, ws_repos=ws_repos
        )
        try:
            token = self._csrf_token(port)
            seen_cwds: list[Path | None] = []

            def fake_fetch(ref: str, *, repo: str | None = None, cwd: Path | None = None):
                seen_cwds.append(cwd)
                return {
                    "number": 7,
                    "ref": "#7",
                    "title": "Workspace issue",
                    "body": "- [ ] Done",
                    "labels": ["chore"],
                    "url": "https://github.com/acme/repo-b/issues/7",
                    "state": "OPEN",
                    "repo": None,
                }

            with mock.patch.object(issues, "fetch_issue", side_effect=fake_fetch):
                status, payload = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview?repo=beta",
                    body={"ref": "#7"},
                    token=token,
                )
            self.assertEqual(status, 200, payload)
            self.assertEqual(seen_cwds, [repo_b.resolve()])
            self.assertEqual(payload["issue"], "#7")
            self.assertEqual(payload["suggested_title"], "#7 Workspace issue")

            # Unknown workspace repo rejected before calling fetch_issue
            with mock.patch.object(
                issues,
                "fetch_issue",
                side_effect=AssertionError("fetch_issue must not be called for unknown repo"),
            ):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/issues/preview?repo=../../../etc",
                    body={"ref": "#7"},
                    token=token,
                )
            self.assertEqual(status, 400, err)
            self.assertIn("unknown workspace repository", err["error"])
        finally:
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------------ #
    # 3. POST /api/v1/tasks with optional issue & issue_url + security
    # ------------------------------------------------------------------ #

    def test_create_task_persists_issue_metadata_and_pr_emits_closes(self):
        repo = self._make_repo("create-issue-repo")
        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            # 1. Create task with valid issue & issue_url
            status, created = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={
                    "title": "#42 Fix login timeout",
                    "agent": "claude",
                    "allow": ["src/**"],
                    "body": "## Context\n\nFix timeout.\n\n## Acceptance\n\n- [ ] Pass tests\n",
                    "issue": " #42 ",
                    "issue_url": " https://github.com/acme/demo/issues/42 ",
                },
                token=token,
            )
            self.assertEqual(status, 201, created)
            task = created["task"]
            task_id = task["id"]
            self.assertEqual(task_id, "T001")
            self.assertEqual(task["issue"], "#42")
            self.assertEqual(
                task["issue_url"], "https://github.com/acme/demo/issues/42"
            )
            self.assertTrue(created["lint"]["ok"])

            # Verify persisted on disk in sheet.extra
            sheet_path = repo / ".taskboard" / "tasks" / f"{task_id}.md"
            self.assertTrue(sheet_path.is_file())
            parsed = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed.extra.get("issue"), "#42")
            self.assertEqual(
                parsed.extra.get("issue_url"),
                "https://github.com/acme/demo/issues/42",
            )

            # Verify GET /api/v1/tasks/{id} returns issue & issue_url
            status, detail = self._req(port, "GET", f"/api/v1/tasks/{task_id}")
            self.assertEqual(status, 200, detail)
            self.assertEqual(detail["issue"], "#42")
            self.assertEqual(
                detail["issue_url"], "https://github.com/acme/demo/issues/42"
            )

            # Start task and verify GET /api/v1/tasks/{id}/pr emits Closes #42
            status, started = self._req(
                port, "POST", f"/api/v1/tasks/{task_id}/start", body={}, token=token
            )
            self.assertEqual(status, 200, started)

            status, pr_payload = self._req(port, "GET", f"/api/v1/tasks/{task_id}/pr")
            self.assertEqual(status, 200, pr_payload)
            self.assertEqual(pr_payload["closes"], "#42")
            self.assertIn("Closes #42", pr_payload["markdown"])

            # Verify omitting issue & issue_url stays 100% unchanged
            status, plain = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={"title": "Plain task", "agent": "codex", "allow": ["src/**"]},
                token=token,
            )
            self.assertEqual(status, 201, plain)
            self.assertNotIn("issue", plain["task"])
            self.assertNotIn("issue_url", plain["task"])

            # Verify /api/v1/overview keeps its exact 10-key contract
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
        finally:
            server.shutdown()
            server.server_close()

    def test_create_task_rejects_invalid_issue_and_issue_url_without_writing_file(self):
        repo = self._make_repo("invalid-issue-repo")
        tasks_dir = repo / ".taskboard" / "tasks"
        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)
            expected_url_err = (
                "issue_url must be a valid "
                "https://github.com/<owner>/<repo>/issues/<n> URL"
            )

            bad_urls = (
                "javascript:alert(1)",
                "https://evil.example/issues/1",
                "http://github.com/a/b/issues/1",
                "https://github.com/a/b/issues/0",
                "https://github.com/a/b/pull/1",
                "https://github.com/../b/issues/1",
                "https://github.com/a/./issues/1",
                "https://github.com/a/b/issues/1?tab=1",
                "https://github.com/a/b/issues/1#issuecomment-9",
            )
            for bad_url in bad_urls:
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/tasks",
                    body={
                        "title": "Blocked issue URL task",
                        "agent": "claude",
                        "issue": "#1",
                        "issue_url": bad_url,
                    },
                    token=token,
                )
                self.assertEqual(status, 400, f"{bad_url}: {err}")
                self.assertEqual(err["error"], expected_url_err, f"{bad_url}: {err}")

            # Wrong types / bounds for issue & issue_url
            for bad_extra in (
                {"issue": 42},
                {"issue": True},
                {"issue": ["#42"]},
                {"issue": "x" * 121},
                {"issue": "#42\nevil"},
                {"issue_url": 42},
                {"issue_url": True},
                {"issue_url": ["https://github.com/a/b/issues/1"]},
            ):
                body = {"title": "Bad metadata", "agent": "claude", **bad_extra}
                status, err = self._req(
                    port, "POST", "/api/v1/tasks", body=body, token=token
                )
                self.assertEqual(status, 400, f"{bad_extra}: {err}")

            # Reject caller-supplied test command even when issue metadata is valid
            status, test_err = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={
                    "title": "Blocked test override",
                    "agent": "claude",
                    "issue": "#42",
                    "issue_url": "https://github.com/acme/demo/issues/42",
                    "test": "echo pwned",
                },
                token=token,
            )
            self.assertEqual(status, 400, test_err)
            self.assertEqual(
                test_err["error"],
                "custom test commands are not allowed over HTTP/MCP; "
                "configure test in .taskboard/config.toml or a named [templates.<name>]",
            )

            # Confirm NO task sheet file was created for any rejected request
            self.assertEqual(list(tasks_dir.glob("*.md")), [])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
