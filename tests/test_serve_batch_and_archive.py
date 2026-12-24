"""End-to-end tests for archive, batch check, sync-preview, and runners HTTP APIs."""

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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_taskboard import runner, serve, workspace
from agent_taskboard import sheet as sheet_mod


class ServeBatchAndArchiveTests(unittest.TestCase):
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
        self.base = Path(tempfile.mkdtemp(prefix="atb-batch-archive-"))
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
        (repo / "src" / "other.py").write_text("other = 1\n", encoding="utf-8")
        (repo / "docs").mkdir()
        (repo / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
        (repo / "SECRET.txt").write_text("keep out\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../{repo}-tasks"\n'
            'test = "python3 -c \'pass\'"\n'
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
        ws: list[workspace.WorkspaceRepo] | None = None,
    ) -> tuple[serve._ServeServer, int, threading.Thread]:
        server = serve.build_server(
            repo,
            host="127.0.0.1",
            port=0,
            poll=0.5,
            read_only=read_only,
            observe=observe,
            workspace=ws,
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
    # Archive endpoints: GET /api/v1/archive, POST /api/v1/archive,
    #                    POST /api/v1/archive/restore
    # ------------------------------------------------------------------ #

    def test_archive_list_apply_restore_and_security(self):
        repo = self._make_repo("arch-repo")
        now = datetime.now(timezone.utc)

        # Leftover branch makes T003 skipped by archive safety guard.
        self._git(repo, "branch", "claude/leftover-t003")

        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T001",
                title="Old done task",
                agent="claude",
                status="done",
                created=now - timedelta(days=30),
            ),
        )
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T002",
                title="Recent dropped task",
                agent="codex",
                status="dropped",
                created=now - timedelta(days=1),
            ),
        )
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T003",
                title="Done with leftover branch",
                agent="claude",
                status="done",
                branch="claude/leftover-t003",
                created=now - timedelta(days=20),
            ),
        )
        self._write_sheet(
            repo,
            sheet_mod.Sheet(
                id="T004",
                title="Active todo task",
                agent="gemini",
                status="todo",
                created=now - timedelta(days=15),
            ),
        )

        # 1. Verify read-only server allows GET /api/v1/archive and blocks POSTs
        ro_server, ro_port, _ = self._start_server(repo, read_only=True)
        try:
            status, payload = self._req(ro_port, "GET", "/api/v1/archive")
            self.assertEqual(status, 200, payload)
            self.assertEqual(
                {c["id"] for c in payload["candidates"]}, {"T001", "T002"}
            )
            self.assertEqual(payload["candidate_count"], 2)
            self.assertEqual(payload["archived"], [])
            self.assertEqual(payload["count"], 0)
            self.assertEqual([s["id"] for s in payload["skipped"]], ["T003"])

            # POST /api/v1/archive and /restore blocked in --read-only (501 per serve.py invariant)
            status, err = self._req(ro_port, "POST", "/api/v1/archive", body={"ids": ["T001"]})
            self.assertEqual(status, 501, err)
            self.assertIn("read-only", err["error"].lower())
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())

            status, err = self._req(
                ro_port, "POST", "/api/v1/archive/restore", body={"id": "T001"}
            )
            self.assertEqual(status, 501, err)
            self.assertIn("read-only", err["error"].lower())
        finally:
            ro_server.shutdown()
            ro_server.server_close()

        # 2. Interactive server: CSRF, validation, apply, list, restore
        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            # Missing or bad CSRF token -> 403
            status, err = self._req(port, "POST", "/api/v1/archive", body={"ids": ["T001"]})
            self.assertEqual(status, 403, err)
            status, err = self._req(
                port, "POST", "/api/v1/archive", body={"ids": ["T001"]}, token="wrong"
            )
            self.assertEqual(status, 403, err)
            status, err = self._req(
                port, "POST", "/api/v1/archive/restore", body={"id": "T001"}
            )
            self.assertEqual(status, 403, err)

            # Body validation on POST /api/v1/archive
            for bad_body in (
                {"ids": "T001"},
                {"ids": [123]},
                {"ids": ["../T001"]},
                {"older_than_days": -1},
                {"older_than_days": True},
                {"older_than_days": "7"},
                {"keep_recent": -2},
                {"keep_recent": False},
            ):
                status, err = self._req(
                    port, "POST", "/api/v1/archive", body=bad_body, token=token
                )
                self.assertEqual(status, 400, f"{bad_body}: {err}")

            # Apply with older_than_days=7 moves only T001 (leaves recent T002)
            status, applied = self._req(
                port,
                "POST",
                "/api/v1/archive",
                body={"older_than_days": 7, "keep_recent": 0},
                token=token,
            )
            self.assertEqual(status, 200, applied)
            self.assertTrue(applied["applied"])
            self.assertEqual([m["id"] for m in applied["moved"]], ["T001"])
            self.assertFalse((repo / ".taskboard" / "tasks" / "T001.md").exists())
            self.assertTrue((repo / ".taskboard" / "archive" / "T001.md").is_file())
            self.assertTrue((repo / ".taskboard" / "tasks" / "T002.md").is_file())

            # GET /api/v1/archive now shows T001 archived and T002 as candidate
            status, listed = self._req(port, "GET", "/api/v1/archive")
            self.assertEqual(status, 200, listed)
            self.assertEqual([a["id"] for a in listed["archived"]], ["T001"])
            self.assertEqual(listed["count"], 1)
            self.assertEqual([c["id"] for c in listed["candidates"]], ["T002"])
            self.assertEqual(listed["candidate_count"], 1)

            # Restore rejects traversal / malformed IDs with 400 "invalid task id"
            for bad_id in ("../T001", "T001/../../etc", "", None, 42, ".hidden"):
                status, err = self._req(
                    port,
                    "POST",
                    "/api/v1/archive/restore",
                    body={"id": bad_id},
                    token=token,
                )
                self.assertEqual(status, 400, f"{bad_id!r}: {err}")
                self.assertEqual(err["error"], "invalid task id", f"{bad_id!r}: {err}")

            # Restore nonexistent archived task -> 404
            status, err = self._req(
                port, "POST", "/api/v1/archive/restore", body={"id": "T999"}, token=token
            )
            self.assertEqual(status, 404, err)

            # Restore T001 succeeds and moves sheet back into .taskboard/tasks/
            status, restored = self._req(
                port, "POST", "/api/v1/archive/restore", body={"id": "T001"}, token=token
            )
            self.assertEqual(status, 200, restored)
            self.assertTrue(restored["restored"])
            self.assertEqual(restored["id"], "T001")
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())
            self.assertFalse((repo / ".taskboard" / "archive" / "T001.md").exists())
        finally:
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------------ #
    # POST /api/v1/batch/check
    # ------------------------------------------------------------------ #

    def test_batch_check_reports_ok_and_scope_violations(self):
        sentinel = self.base / "test-ran-sentinel.txt"
        test_cmd = (
            f'"{sys.executable}" -c "from pathlib import Path; '
            f'Path({sentinel.as_posix()!r}).write_text(\'ran\')"'
        )
        repo = self._make_repo("batch-check-repo")
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../{repo}-tasks"\n'
            f"test = {json.dumps(test_cmd)}\n",
            encoding="utf-8",
        )
        self._git(repo, "add", ".taskboard/config.toml")
        self._git(repo, "commit", "-qm", "set test cmd")

        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            # T001: doing, clean within allow=["src/**"]
            status, c1 = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={"title": "Clean task", "agent": "claude", "allow": ["src/**"]},
                token=token,
            )
            self.assertEqual(status, 201, c1)
            status, s1 = self._req(port, "POST", "/api/v1/tasks/T001/start", body={}, token=token)
            self.assertEqual(status, 200, s1)
            wt1 = self.base / "batch-check-repo-tasks" / "T001"
            (wt1 / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            self._git(wt1, "add", "-A")
            self._git(wt1, "commit", "-qm", "clean edit")

            # T002: review, violates allow (docs/guide.md) AND deny (SECRET.txt)
            status, c2 = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={
                    "title": "Violating task",
                    "agent": "codex",
                    "allow": ["src/**"],
                    "deny": ["SECRET.txt"],
                },
                token=token,
            )
            self.assertEqual(status, 201, c2)
            status, s2 = self._req(port, "POST", "/api/v1/tasks/T002/start", body={}, token=token)
            self.assertEqual(status, 200, s2)
            wt2 = self.base / "batch-check-repo-tasks" / "T002"
            (wt2 / "docs" / "guide.md").write_text("# modified outside\n", encoding="utf-8")
            (wt2 / "SECRET.txt").write_text("leaked\n", encoding="utf-8")
            self._git(wt2, "add", "-A")
            self._git(wt2, "commit", "-qm", "out of scope")
            status, r2 = self._req(port, "POST", "/api/v1/tasks/T002/review", body={}, token=token)
            self.assertEqual(status, 200, r2)

            # T003: rework, uncommitted change within allow
            status, c3 = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={"title": "Dirty rework task", "agent": "gemini", "allow": ["src/**"]},
                token=token,
            )
            self.assertEqual(status, 201, c3)
            status, s3 = self._req(port, "POST", "/api/v1/tasks/T003/start", body={}, token=token)
            self.assertEqual(status, 200, s3)
            status, rw3 = self._req(
                port, "POST", "/api/v1/tasks/T003/rework", body={"note": "fix"}, token=token
            )
            self.assertEqual(status, 200, rw3)
            wt3 = self.base / "batch-check-repo-tasks" / "T003"
            (wt3 / "src" / "other.py").write_text("other = 99\n", encoding="utf-8")

            # T004: inactive todo task (must not appear in batch check)
            status, c4 = self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={"title": "Inactive todo", "agent": "claude"},
                token=token,
            )
            self.assertEqual(status, 201, c4)

            # Missing CSRF token rejected with 403
            status, err = self._req(port, "POST", "/api/v1/batch/check", body={})
            self.assertEqual(status, 403, err)

            # Default batch check: fast scope & dirty check (does NOT run tests)
            status, res = self._req(port, "POST", "/api/v1/batch/check", body={}, token=token)
            self.assertEqual(status, 200, res)
            self.assertFalse(sentinel.exists(), "default batch check must not execute tests")
            self.assertEqual(res["total"], 3)
            self.assertEqual(res["ok"], 2)
            self.assertEqual(res["failed"], 1)

            by_id = {item["id"]: item for item in res["results"]}
            self.assertEqual(set(by_id), {"T001", "T002", "T003"})

            self.assertTrue(by_id["T001"]["ok"])
            self.assertEqual(by_id["T001"]["status"], "doing")
            self.assertEqual(by_id["T001"]["denied"], [])
            self.assertEqual(by_id["T001"]["outside"], [])
            self.assertEqual(by_id["T001"]["uncommitted"], [])
            self.assertIsNone(by_id["T001"]["error"])

            self.assertFalse(by_id["T002"]["ok"])
            self.assertEqual(by_id["T002"]["status"], "review")
            self.assertEqual(by_id["T002"]["denied"], ["SECRET.txt"])
            self.assertEqual(by_id["T002"]["outside"], ["docs/guide.md"])
            self.assertIsNone(by_id["T002"]["error"])

            self.assertTrue(by_id["T003"]["ok"])
            self.assertEqual(by_id["T003"]["status"], "rework")
            self.assertEqual(by_id["T003"]["uncommitted"], ["src/other.py"])
            self.assertIsNone(by_id["T003"]["error"])

            # Strict mode fails dirty T003 as well
            status, strict_res = self._req(
                port, "POST", "/api/v1/batch/check", body={"strict": True}, token=token
            )
            self.assertEqual(status, 200, strict_res)
            self.assertEqual(strict_res["ok"], 1)
            self.assertEqual(strict_res["failed"], 2)

            # Explicit run_tests=True executes tests
            status, tested_res = self._req(
                port, "POST", "/api/v1/batch/check", body={"run_tests": True}, token=token
            )
            self.assertEqual(status, 200, tested_res)
            self.assertTrue(sentinel.exists(), "run_tests=True should run tests")
        finally:
            server.shutdown()
            server.server_close()

        # Verify blocked in --read-only mode
        ro_server, ro_port, _ = self._start_server(repo, read_only=True)
        try:
            status, err = self._req(ro_port, "POST", "/api/v1/batch/check", body={})
            self.assertEqual(status, 501, err)
            self.assertIn("read-only", err["error"].lower())
        finally:
            ro_server.shutdown()
            ro_server.server_close()

    # ------------------------------------------------------------------ #
    # GET /api/v1/batch/sync-preview
    # ------------------------------------------------------------------ #

    def test_batch_sync_preview_predicts_states_without_mutating_worktrees(self):
        repo = self._make_repo("sync-preview-repo")
        server, port, _ = self._start_server(repo, read_only=False)
        try:
            token = self._csrf_token(port)

            # T001: clean behind (edits src/other.py while main edits src/app.py)
            self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={"title": "Clean branch", "agent": "claude", "allow": ["src/**"]},
                token=token,
            )
            self._req(port, "POST", "/api/v1/tasks/T001/start", body={}, token=token)
            wt1 = self.base / "sync-preview-repo-tasks" / "T001"
            (wt1 / "src" / "other.py").write_text("other = 2\n", encoding="utf-8")
            self._git(wt1, "add", "-A")
            self._git(wt1, "commit", "-qm", "edit other.py")

            # T002: conflicting behind (edits src/app.py same line as main)
            self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={"title": "Conflict branch", "agent": "codex", "allow": ["src/**"]},
                token=token,
            )
            self._req(port, "POST", "/api/v1/tasks/T002/start", body={}, token=token)
            wt2 = self.base / "sync-preview-repo-tasks" / "T002"
            (wt2 / "src" / "app.py").write_text("value = 200\n", encoding="utf-8")
            self._git(wt2, "add", "-A")
            self._git(wt2, "commit", "-qm", "conflict app.py")

            # Advance main on src/app.py so T001 is clean-behind and T002 conflicts
            (repo / "src" / "app.py").write_text("value = 999\n", encoding="utf-8")
            self._git(repo, "add", "src/app.py")
            self._git(repo, "commit", "-qm", "main changes app.py")

            # T003: started after main advanced -> up_to_date (behind == 0)
            self._req(
                port,
                "POST",
                "/api/v1/tasks",
                body={"title": "Fresh branch", "agent": "gemini", "allow": ["docs/**"]},
                token=token,
            )
            self._req(port, "POST", "/api/v1/tasks/T003/start", body={}, token=token)
            wt3 = self.base / "sync-preview-repo-tasks" / "T003"
            (wt3 / "docs" / "guide.md").write_text("# updated\n", encoding="utf-8")
            self._git(wt3, "add", "-A")
            self._git(wt3, "commit", "-qm", "docs update")

            # T004: active task with missing local branch
            self._write_sheet(
                repo,
                sheet_mod.Sheet(
                    id="T004",
                    title="Missing branch task",
                    agent="opencode",
                    status="doing",
                    branch="opencode/does-not-exist",
                    base=self._git(repo, "rev-parse", "main"),
                ),
            )
        finally:
            server.shutdown()
            server.server_close()

        # Record worktree HEADs & dirty status before calling read-only sync-preview
        wt1 = self.base / "sync-preview-repo-tasks" / "T001"
        wt2 = self.base / "sync-preview-repo-tasks" / "T002"
        wt3 = self.base / "sync-preview-repo-tasks" / "T003"
        (wt1 / "UNTRACKED.tmp").write_text("keep me\n", encoding="utf-8")
        before_heads = {
            "T001": self._git(wt1, "rev-parse", "HEAD"),
            "T002": self._git(wt2, "rev-parse", "HEAD"),
            "T003": self._git(wt3, "rev-parse", "HEAD"),
        }

        # Must work in strictly --read-only mode!
        ro_server, ro_port, _ = self._start_server(repo, read_only=True)
        try:
            status, preview = self._req(ro_port, "GET", "/api/v1/batch/sync-preview")
            self.assertEqual(status, 200, preview)
            self.assertEqual(preview["target"], "main")
            self.assertEqual(preview["total"], 4)
            self.assertEqual(preview["clean"], 1)
            self.assertEqual(preview["conflicts"], 1)
            self.assertEqual(preview["up_to_date"], 1)

            by_id = {r["id"]: r for r in preview["results"]}
            self.assertEqual(by_id["T001"]["state"], "clean")
            self.assertEqual(by_id["T001"]["ahead"], 1)
            self.assertEqual(by_id["T001"]["behind"], 1)
            self.assertEqual(by_id["T001"]["conflicts"], [])

            self.assertEqual(by_id["T002"]["state"], "conflict")
            self.assertEqual(by_id["T002"]["ahead"], 1)
            self.assertEqual(by_id["T002"]["behind"], 1)
            self.assertEqual(by_id["T002"]["conflicts"], ["src/app.py"])

            self.assertEqual(by_id["T003"]["state"], "up_to_date")
            self.assertEqual(by_id["T003"]["ahead"], 1)
            self.assertEqual(by_id["T003"]["behind"], 0)
            self.assertEqual(by_id["T003"]["conflicts"], [])

            self.assertEqual(by_id["T004"]["state"], "missing")
            self.assertEqual(by_id["T004"]["conflicts"], [])
        finally:
            ro_server.shutdown()
            ro_server.server_close()

        # Verify zero mutation on all worktrees
        self.assertEqual(self._git(wt1, "rev-parse", "HEAD"), before_heads["T001"])
        self.assertEqual(self._git(wt2, "rev-parse", "HEAD"), before_heads["T002"])
        self.assertEqual(self._git(wt3, "rev-parse", "HEAD"), before_heads["T003"])
        self.assertTrue((wt1 / "UNTRACKED.tmp").is_file())
        self.assertEqual((wt2 / "src" / "app.py").read_text(encoding="utf-8"), "value = 200\n")

    # ------------------------------------------------------------------ #
    # GET /api/v1/runners
    # ------------------------------------------------------------------ #

    def test_runners_endpoint_exposes_metadata_without_secrets(self):
        secret = "SUPER_SECRET_API_KEY_DO_NOT_LEAK"
        extra_cfg = (
            "\n[runners.claude]\n"
            f'command = "ANTHROPIC_API_KEY={secret} claude -p {{prompt_file}}"\n'
            "timeout = 900\n"
            "\n[runners.codex]\n"
            'command = "codex exec - < {prompt_file}"\n'
        )
        repo = self._make_repo("runners-repo", extra_config=extra_cfg)
        ro_server, ro_port, _ = self._start_server(repo, read_only=True)
        try:
            status, payload = self._req(ro_port, "GET", "/api/v1/runners")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["presets"], sorted(runner.PRESETS.keys()))
            self.assertEqual(
                payload["configured"],
                [
                    {"agent": "claude", "timeout": 900, "has_command": True},
                    {"agent": "codex", "timeout": 1800, "has_command": True},
                ],
            )
            # Raw command / embedded secrets must NEVER leak
            raw_json = json.dumps(payload)
            self.assertNotIn(secret, raw_json)
            self.assertNotIn("ANTHROPIC_API_KEY", raw_json)
            for item in payload["configured"]:
                self.assertNotIn("command", item)
        finally:
            ro_server.shutdown()
            ro_server.server_close()

    # ------------------------------------------------------------------ #
    # Observe mode (all 6 endpoints) & multi-repo ?repo=<name> support
    # ------------------------------------------------------------------ #

    def test_observe_mode_rejects_all_new_get_and_post_endpoints(self):
        obs_server, obs_port, _ = self._start_server(None, observe=True)
        try:
            for method, path in (
                ("GET", "/api/v1/archive"),
                ("POST", "/api/v1/archive"),
                ("POST", "/api/v1/archive/restore"),
                ("POST", "/api/v1/batch/check"),
                ("GET", "/api/v1/batch/sync-preview"),
                ("GET", "/api/v1/runners"),
            ):
                body = {} if method == "POST" else None
                status, payload = self._req(obs_port, method, path, body=body)
                self.assertEqual(status, 404, f"{method} {path}: {payload}")
                self.assertIn("observe mode", payload["error"], f"{method} {path}")
        finally:
            obs_server.shutdown()
            obs_server.server_close()

    def test_multi_repo_query_parameter_support(self):
        repo_a = self._make_repo("ws-alpha")
        repo_b = self._make_repo(
            "ws-beta",
            extra_config='\n[runners.gemini]\ncommand = "gemini -p {prompt_file}"\ntimeout = 600\n',
        )
        self._write_sheet(
            repo_b,
            sheet_mod.Sheet(
                id="T001",
                title="Beta done task",
                agent="gemini",
                status="done",
                created=datetime.now(timezone.utc) - timedelta(days=5),
            ),
        )
        ws_file = self.base / "workspace.toml"
        ws_file.write_text(
            f'[[repos]]\nname = "alpha"\npath = {json.dumps(str(repo_a))}\n\n'
            f'[[repos]]\nname = "beta"\npath = {json.dumps(str(repo_b))}\n',
            encoding="utf-8",
        )
        repos = workspace.load_workspace(ws_file)
        server, port, _ = self._start_server(None, read_only=False, ws=repos)
        try:
            token = self._csrf_token(port)

            status, runners_a = self._req(port, "GET", "/api/v1/runners?repo=alpha")
            self.assertEqual(status, 200, runners_a)
            self.assertEqual(runners_a["configured"], [])

            status, runners_b = self._req(port, "GET", "/api/v1/runners?repo=beta")
            self.assertEqual(status, 200, runners_b)
            self.assertEqual(
                runners_b["configured"],
                [{"agent": "gemini", "timeout": 600, "has_command": True}],
            )

            status, arch_b = self._req(port, "GET", "/api/v1/archive?repo=beta")
            self.assertEqual(status, 200, arch_b)
            self.assertEqual([c["id"] for c in arch_b["candidates"]], ["T001"])

            status, moved_b = self._req(
                port, "POST", "/api/v1/archive?repo=beta", body={"ids": ["T001"]}, token=token
            )
            self.assertEqual(status, 200, moved_b)
            self.assertTrue((repo_b / ".taskboard" / "archive" / "T001.md").is_file())
            self.assertFalse((repo_a / ".taskboard" / "archive").exists())

            status, restored_b = self._req(
                port,
                "POST",
                "/api/v1/archive/restore?repo=beta",
                body={"id": "T001"},
                token=token,
            )
            self.assertEqual(status, 200, restored_b)
            self.assertTrue((repo_b / ".taskboard" / "tasks" / "T001.md").is_file())

            status, preview_b = self._req(
                port, "GET", "/api/v1/batch/sync-preview?repo=beta"
            )
            self.assertEqual(status, 200, preview_b)
            self.assertEqual(preview_b["total"], 0)

            status, check_b = self._req(
                port, "POST", "/api/v1/batch/check?repo=beta", body={}, token=token
            )
            self.assertEqual(status, 200, check_b)
            self.assertEqual(check_b["total"], 0)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
