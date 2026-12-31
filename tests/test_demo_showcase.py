"""Tests for upgraded ``atb serve --demo`` showcase environment."""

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
from unittest.mock import patch

from agent_taskboard import archive, checks, cli, config, demo, gitops, serve


class DemoIsolationTests(unittest.TestCase):
    def test_cli_demo_uses_private_git_state_and_restores_environment_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            caller = Path(tmp).resolve()
            overrides = {
                "GIT_DIR": str(caller / "caller.git"),
                "GIT_WORK_TREE": str(caller),
                "GIT_INDEX_FILE": str(caller / "caller.index"),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "Outside",
                "ATB_CODEX_HOME": str(caller),
            }
            seen = []

            def inspect(repo, **kwargs):
                seen.append(repo)
                self.assertTrue(kwargs["demo"])
                self.assertNotIn("GIT_DIR", os.environ)
                self.assertNotIn("GIT_INDEX_FILE", os.environ)
                self.assertNotIn("GIT_CONFIG_COUNT", os.environ)
                self.assertNotEqual(os.environ["ATB_CODEX_HOME"], str(caller))
                self.assertEqual(len(gitops.worktree_list(repo)), 6)
                self.assertTrue((repo / ".taskboard/notes/T002.jsonl").exists())
                marker = repo / ".git" / "read-only-fixture"
                marker.write_bytes(b"fixture")
                marker.chmod(0o444)
                raise RuntimeError("stop demo")

            args = cli.build_parser().parse_args(["serve", "--demo"])
            with patch.dict(os.environ, overrides), patch.object(serve, "run", side_effect=inspect):
                with self.assertRaisesRegex(RuntimeError, "stop demo"):
                    cli.cmd_serve(args)
                for key, value in overrides.items():
                    self.assertEqual(os.environ.get(key), value)
            self.assertEqual(list(caller.iterdir()), [])
            self.assertFalse(seen[0].exists())
            self.assertFalse(seen[0].parent.exists())

    def test_interrupted_setup_removes_partial_demo(self):
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "partial"
            partial.mkdir()
            marker = partial / "read-only-fixture"
            marker.write_bytes(b"fixture")
            marker.chmod(0o444)
            with patch.object(demo.tempfile, "mkdtemp", return_value=str(partial)), \
                    patch.object(demo, "_git", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    demo.create_demo_env()
            self.assertFalse(partial.exists())


class DemoShowcaseTests(unittest.TestCase):
    EXPECTED_ISSUE_URL = "https://github.com/LingXi-fur/agent-taskboard/issues/42"

    def setUp(self) -> None:
        self.demo_env = demo.create_demo_env()
        self._saved_env = {
            key: os.environ.get(key) for key in self.demo_env.sessions_env
        }
        os.environ.update(self.demo_env.sessions_env)
        self.server = serve.build_server(
            self.demo_env.repo_root,
            host="127.0.0.1",
            port=0,
            poll=1.0,
            read_only=False,
            demo=True,
        )
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.demo_env.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        token: str | None = None,
    ) -> tuple[int, dict | str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Host": f"127.0.0.1:{self.port}"}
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

    def _csrf_token(self) -> str:
        status, html_text = self._req("GET", "/")
        self.assertEqual(status, 200)
        match = re.search(
            r'<meta name="atb-token" content="([0-9a-f]+)">', str(html_text)
        )
        self.assertIsNotNone(match)
        assert match is not None
        return match.group(1)

    def test_t002_github_issue_bridge_and_pr_closes(self) -> None:
        status, tasks_payload = self._req("GET", "/api/v1/tasks")
        self.assertEqual(status, 200, tasks_payload)
        by_id = {row["id"]: row for row in tasks_payload["tasks"]}
        self.assertEqual(by_id["T002"]["issue"], "#42")
        self.assertEqual(by_id["T002"]["issue_url"], self.EXPECTED_ISSUE_URL)

        status, detail = self._req("GET", "/api/v1/tasks/T002")
        self.assertEqual(status, 200, detail)
        self.assertEqual(detail["issue"], "#42")
        self.assertEqual(detail["issue_url"], self.EXPECTED_ISSUE_URL)
        self.assertTrue(detail["has_runner"])

        status, pr_payload = self._req("GET", "/api/v1/tasks/T002/pr")
        self.assertEqual(status, 200, pr_payload)
        self.assertEqual(pr_payload["closes"], "#42")
        self.assertIn("Closes #42", pr_payload["markdown"])

    def test_runners_configured_and_demo_run_preview_vs_live_block(self) -> None:
        status, runners_payload = self._req("GET", "/api/v1/runners")
        self.assertEqual(status, 200, runners_payload)
        by_agent = {
            entry["agent"]: entry for entry in runners_payload["configured"]
        }
        self.assertIn("claude", by_agent)
        self.assertIn("opencode", by_agent)
        self.assertTrue(by_agent["claude"]["has_command"])
        self.assertTrue(by_agent["opencode"]["has_command"])
        self.assertEqual(by_agent["claude"]["timeout"], 600)
        self.assertEqual(by_agent["opencode"]["timeout"], 600)

        token = self._csrf_token()

        status, preview = self._req(
            "POST",
            "/api/v1/tasks/T002/run",
            body={"dry_run": True},
            token=token,
        )
        self.assertEqual(status, 200, preview)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["id"], "T002")
        self.assertEqual(preview["agent"], "opencode")
        self.assertTrue(preview["worktree_exists"])
        self.assertIn("opencode", preview["command"])
        self.assertIn("T002-prompt.md", preview["command"])
        self.assertIsInstance(preview["prompt_file"], str)
        self.assertTrue(preview["prompt_file"].strip())
        self.assertFalse(Path(preview["prompt_file"]).exists())

        status, blocked = self._req(
            "POST",
            "/api/v1/tasks/T002/run",
            body={"dry_run": False},
            token=token,
        )
        self.assertEqual(status, 400, blocked)
        self.assertEqual(
            blocked["error"],
            "live runner execution is disabled in --demo mode; use dry_run=true to preview",
        )

    def test_archive_candidates_and_dependency_protected_t001(self) -> None:
        status, archive_payload = self._req("GET", "/api/v1/archive")
        self.assertEqual(status, 200, archive_payload)

        candidate_ids = [item["id"] for item in archive_payload["candidates"]]
        self.assertIn("T007", candidate_ids)
        t007_candidate = next(
            item for item in archive_payload["candidates"] if item["id"] == "T007"
        )
        self.assertEqual(t007_candidate["status"], "done")
        self.assertEqual(t007_candidate["agent"], "claude")

        skipped_by_id = {item["id"]: item for item in archive_payload["skipped"]}
        self.assertIn("T001", skipped_by_id)
        self.assertEqual(skipped_by_id["T001"]["status"], "done")
        self.assertEqual(
            skipped_by_id["T001"]["reason"],
            archive.REASON_ACTIVE_DEPENDENCY,
        )

        # Verify T007 has clean merged artifacts, passing test record, and no leftover worktree
        cfg = config.load_config(self.demo_env.repo_root)
        wt_root = config.resolve_worktree_root(cfg, repo_root=self.demo_env.repo_root)
        self.assertFalse((wt_root / "T007").exists())
        self.assertEqual(checks.last_test_result(self.demo_env.repo_root, "T007"), "ok")
        self.assertTrue((self.demo_env.repo_root / "src" / "api" / "health.py").is_file())

        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=str(self.demo_env.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_existing_task_states_readiness_stale_and_conflicts_preserved(self) -> None:
        status, tasks_payload = self._req("GET", "/api/v1/tasks")
        self.assertEqual(status, 200, tasks_payload)

        by_id = {row["id"]: row for row in tasks_payload["tasks"]}
        self.assertEqual(by_id["T001"]["status"], "done")
        self.assertEqual(by_id["T002"]["status"], "review")
        self.assertEqual(by_id["T003"]["status"], "review")
        self.assertEqual(by_id["T004"]["status"], "doing")
        self.assertEqual(by_id["T005"]["status"], "doing")
        self.assertEqual(by_id["T006"]["status"], "rework")
        self.assertEqual(by_id["T007"]["status"], "done")
        self.assertEqual(by_id["T008"]["status"], "todo")

        self.assertTrue(by_id["T002"]["ready"])
        self.assertFalse(by_id["T003"]["ready"])
        self.assertTrue(by_id["T005"]["stale"])

        conflicts = tasks_payload["conflicts"]["conflicts"]
        self.assertTrue(conflicts)
        pairs = {frozenset((item["a"], item["b"])) for item in conflicts}
        self.assertIn(frozenset(("T003", "T004")), pairs)

        summary = tasks_payload["summary"]
        for expected_status in ("todo", "doing", "review", "rework", "done"):
            self.assertGreaterEqual(summary[expected_status], 1)


if __name__ == "__main__":
    unittest.main()
