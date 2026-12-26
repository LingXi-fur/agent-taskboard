"""Tests for MCP archive management tools and GitHub Issue support on ``atb_new``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from agent_taskboard import issues, mcp_server, sheet as sheet_mod


class McpIssueAndArchiveTests(unittest.TestCase):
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

    def _git_env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        empty = base / "empty"
        empty.mkdir(exist_ok=True)
        for key in self.EMPTY_HOMES:
            env[key] = str(empty)
        return env

    def _git(self, cwd: Path, base: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._git_env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _make_repo(self, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        (base / "empty").mkdir(exist_ok=True)
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        py_test_cmd = f'"{Path(sys.executable).as_posix()}" -c pass'
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\n'
            'worktree_root = "../wts"\n'
            f"test = {json.dumps(py_test_cmd)}\n",
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "base")
        return repo

    def _call_tool(
        self,
        server: mcp_server.McpServer,
        name: str,
        arguments: dict | None = None,
        *,
        req_id: int = 1,
    ) -> dict:
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }
        )
        assert resp is not None
        return resp

    def _parse_ok(self, resp: dict) -> dict:
        self.assertIn("result", resp, resp)
        self.assertFalse(resp["result"]["isError"], resp)
        return json.loads(resp["result"]["content"][0]["text"])

    def _write_sheet(self, repo: Path, sheet: sheet_mod.Sheet) -> None:
        (repo / ".taskboard" / "tasks" / f"{sheet.id}.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8"
        )

    def test_tools_list_counts_and_read_only_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)

            # Write mode exposes 24 tools (15 read-only + 9 write)
            rw_server = mcp_server.McpServer(repo, read_only=False)
            rw_list = rw_server.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert rw_list is not None
            rw_tools = rw_list["result"]["tools"]
            rw_names = {t["name"] for t in rw_tools}
            self.assertEqual(len(rw_tools), 24)
            self.assertTrue({"atb_scan", "atb_handoff"} <= rw_names)
            self.assertIn("atb_archive_list", rw_names)
            self.assertIn("atb_archive_apply", rw_names)
            self.assertIn("atb_new", rw_names)
            self.assertIn("atb_scan", rw_names)
            self.assertIn("atb_edit", rw_names)

            atb_new_schema = next(
                t["inputSchema"] for t in rw_tools if t["name"] == "atb_new"
            )
            self.assertIn("from_issue", atb_new_schema["properties"])
            self.assertIn("issue_repo", atb_new_schema["properties"])
            self.assertNotIn("title", atb_new_schema.get("required", []))

            # Read-only mode exposes 15 read-only tools (including atb_scan & atb_handoff)
            ro_server = mcp_server.McpServer(repo, read_only=True)
            ro_list = ro_server.handle_message(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
            )
            assert ro_list is not None
            ro_tools = ro_list["result"]["tools"]
            ro_names = {t["name"] for t in ro_tools}
            self.assertEqual(len(ro_tools), 15)
            self.assertTrue({"atb_scan", "atb_handoff"} <= ro_names)
            self.assertIn("atb_archive_list", ro_names)
            self.assertIn("atb_scan", ro_names)
            self.assertNotIn("atb_archive_apply", ro_names)
            self.assertNotIn("atb_edit", ro_names)

            # atb_scan works in --read-only mode
            scan_data = self._parse_ok(self._call_tool(ro_server, "atb_scan"))
            self.assertIn("counts", scan_data)

            # atb_edit is blocked in --read-only mode
            blocked_edit = self._call_tool(
                ro_server, "atb_edit", {"id": "T001", "title": "Nope"}
            )
            self.assertTrue(blocked_edit["result"]["isError"])
            self.assertIn("read-only", blocked_edit["result"]["content"][0]["text"].lower())

            # atb_archive_list works in --read-only mode
            list_data = self._parse_ok(self._call_tool(ro_server, "atb_archive_list"))
            self.assertEqual(list_data["candidates"], [])
            self.assertEqual(list_data["skipped"], [])
            self.assertEqual(list_data["archived"], [])
            self.assertEqual(list_data["count"], 0)
            self.assertEqual(list_data["candidate_count"], 0)

            # atb_archive_apply is blocked in --read-only mode
            blocked = self._call_tool(
                ro_server, "atb_archive_apply", {"ids": ["T001"]}
            )
            self.assertTrue(blocked["result"]["isError"])
            self.assertIn("read-only", blocked["result"]["content"][0]["text"].lower())

            blocked_restore = self._call_tool(
                ro_server, "atb_archive_apply", {"restore_id": "T001"}
            )
            self.assertTrue(blocked_restore["result"]["isError"])
            self.assertIn(
                "read-only", blocked_restore["result"]["content"][0]["text"].lower()
            )

    def test_archive_list_apply_and_restore_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            now = datetime.now(timezone.utc)

            # Leftover branch causes T003 to be skipped by archive safety guard.
            self._git(repo, base, "branch", "claude/leftover-t003")

            self._write_sheet(
                repo,
                sheet_mod.Sheet(
                    id="T001",
                    title="Old finished task",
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
                    created=now - timedelta(days=2),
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

            server = mcp_server.McpServer(repo, read_only=False)

            # 1. List without filters: T001 & T002 are candidates, T003 skipped
            listed = self._parse_ok(self._call_tool(server, "atb_archive_list"))
            self.assertEqual({c["id"] for c in listed["candidates"]}, {"T001", "T002"})
            self.assertEqual(listed["candidate_count"], 2)
            self.assertEqual([s["id"] for s in listed["skipped"]], ["T003"])
            self.assertEqual(listed["archived"], [])
            self.assertEqual(listed["count"], 0)

            # 2. Optional filters: older_than_days, keep_recent, before
            older = self._parse_ok(
                self._call_tool(server, "atb_archive_list", {"older_than_days": 7})
            )
            self.assertEqual([c["id"] for c in older["candidates"]], ["T001"])

            kept = self._parse_ok(
                self._call_tool(server, "atb_archive_list", {"keep_recent": 1})
            )
            self.assertEqual([c["id"] for c in kept["candidates"]], ["T001"])

            cutoff = (now - timedelta(days=10)).strftime("%Y-%m-%d")
            before_res = self._parse_ok(
                self._call_tool(server, "atb_archive_list", {"before": cutoff})
            )
            self.assertEqual([c["id"] for c in before_res["candidates"]], ["T001"])

            # 3. Validation guards on bad IDs and filters
            for bad_args in (
                {"ids": ["../T001"]},
                {"ids": [123]},
                {"ids": "T001"},
                {"restore_id": "../T001"},
                {"restore_id": ""},
                {"before": "not-a-date"},
                {"older_than_days": -1},
                {"older_than_days": True},
                {"keep_recent": -2},
            ):
                err_resp = self._call_tool(server, "atb_archive_apply", bad_args)
                self.assertTrue(err_resp["result"]["isError"], f"expected error for {bad_args}")

            # 3b. Explicit ids=[] must NOT archive everything (returns moved=[])
            noop = self._parse_ok(
                self._call_tool(server, "atb_archive_apply", {"ids": []})
            )
            self.assertEqual(
                noop,
                {
                    "applied": True,
                    "moved": [],
                    "candidates": [],
                    "skipped": [],
                    "errors": [],
                },
            )
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())
            self.assertTrue((repo / ".taskboard" / "tasks" / "T002.md").is_file())
            self.assertFalse((repo / ".taskboard" / "archive" / "T001.md").exists())

            # 4. Apply archiving on T001 (explicit ids)
            applied = self._parse_ok(
                self._call_tool(server, "atb_archive_apply", {"ids": ["T001"]})
            )
            self.assertTrue(applied["applied"])
            self.assertEqual([m["id"] for m in applied["moved"]], ["T001"])
            self.assertEqual(applied["errors"], [])
            self.assertFalse((repo / ".taskboard" / "tasks" / "T001.md").exists())
            self.assertTrue((repo / ".taskboard" / "archive" / "T001.md").is_file())
            self.assertTrue((repo / ".taskboard" / "tasks" / "T002.md").is_file())

            # 5. Archive list reflects archived T001 and remaining candidate T002
            after_apply = self._parse_ok(self._call_tool(server, "atb_archive_list"))
            self.assertEqual([a["id"] for a in after_apply["archived"]], ["T001"])
            self.assertEqual(after_apply["count"], 1)
            self.assertEqual([c["id"] for c in after_apply["candidates"]], ["T002"])
            self.assertEqual(after_apply["candidate_count"], 1)

            # 6. Restore T001 via restore_id
            restored = self._parse_ok(
                self._call_tool(server, "atb_archive_apply", {"restore_id": "T001"})
            )
            self.assertTrue(restored["restored"])
            self.assertEqual(restored["id"], "T001")
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())
            self.assertFalse((repo / ".taskboard" / "archive" / "T001.md").exists())

            # 7. Archive list is empty again and T001 is back in candidates
            after_restore = self._parse_ok(self._call_tool(server, "atb_archive_list"))
            self.assertEqual(after_restore["archived"], [])
            self.assertEqual(after_restore["count"], 0)
            self.assertEqual(
                {c["id"] for c in after_restore["candidates"]}, {"T001", "T002"}
            )

    def test_atb_new_from_issue_and_atb_pr_closes_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            server = mcp_server.McpServer(repo, read_only=False)

            fake_issue_json = json.dumps(
                {
                    "number": 42,
                    "title": "Fix OAuth refresh race",
                    "body": (
                        "Tokens occasionally expire during concurrent refresh.\n\n"
                        "- [ ] Add single-flight mutex\n"
                        "- [ ] Add regression test\n"
                    ),
                    "labels": [{"name": "bug"}, {"name": "auth"}],
                    "url": "https://github.com/acme/demo/issues/42",
                    "state": "OPEN",
                }
            )
            seen_calls: list[tuple[list[str], Path | None]] = []

            def _fake_gh(argv: list[str], *, cwd: Path | None = None):
                seen_calls.append((list(argv), cwd))
                return 0, fake_issue_json, ""

            with mock.patch.object(issues, "run_gh", side_effect=_fake_gh):
                created = self._parse_ok(
                    self._call_tool(
                        server,
                        "atb_new",
                        {
                            "from_issue": "#42",
                            "agent": "claude",
                            "allow": ["src/**"],
                        },
                    )
                )

            self.assertEqual(len(seen_calls), 1)
            self.assertIn("42", seen_calls[0][0])
            self.assertEqual(seen_calls[0][1], repo.resolve())

            self.assertEqual(created["task"]["id"], "T001")
            self.assertEqual(created["task"]["title"], "#42 Fix OAuth refresh race")
            self.assertEqual(created["issue"], "#42")
            self.assertEqual(
                created["issue_url"], "https://github.com/acme/demo/issues/42"
            )
            self.assertEqual(created["task"]["issue"], "#42")
            self.assertEqual(
                created["task"]["issue_url"], "https://github.com/acme/demo/issues/42"
            )

            # Verify persisted sheet carries issue metadata and rendered acceptance items
            sheet = sheet_mod.parse(
                (repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8")
            )
            self.assertEqual(sheet.extra.get("issue"), "#42")
            self.assertEqual(
                sheet.extra.get("issue_url"), "https://github.com/acme/demo/issues/42"
            )
            self.assertIn("Add single-flight mutex", sheet.body)
            self.assertIn("Add regression test", sheet.body)

            # Start, commit in worktree, check with tests, and generate PR via MCP atb_pr
            started = self._parse_ok(
                self._call_tool(server, "atb_start", {"id": "T001"})
            )
            self.assertEqual(started["status"], "doing")

            wt = base / "wts" / "T001"
            (wt / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
            self._git(wt, base, "add", "-A")
            self._git(wt, base, "commit", "-qm", "fix oauth race")

            checked = self._parse_ok(
                self._call_tool(
                    server, "atb_check", {"id": "T001", "run_tests": True}
                )
            )
            self.assertTrue(checked["ok"])

            pr_payload = self._parse_ok(
                self._call_tool(server, "atb_pr", {"id": "T001", "lang": "en"})
            )
            self.assertEqual(pr_payload["closes"], "#42")
            self.assertIn("Closes #42", pr_payload["markdown"])

    def test_atb_new_issue_repo_overrides_and_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            server = mcp_server.McpServer(repo, read_only=False)

            # Missing both title and from_issue -> error
            missing = self._call_tool(server, "atb_new", {"agent": "claude"})
            self.assertTrue(missing["result"]["isError"])
            self.assertIn("title", missing["result"]["content"][0]["text"].lower())

            # Existing caller without from_issue stays 100% compatible
            plain = self._parse_ok(
                self._call_tool(
                    server,
                    "atb_new",
                    {"title": "Regular task", "agent": "claude", "allow": ["src/**"]},
                )
            )
            self.assertEqual(plain["task"]["id"], "T001")
            self.assertEqual(plain["task"]["title"], "Regular task")
            self.assertNotIn("issue", plain)
            self.assertNotIn("issue_url", plain)

            # Cross-repo issue_repo + explicit title & body overrides
            fake_issue_json = json.dumps(
                {
                    "number": 99,
                    "title": "Upstream bug",
                    "body": "Upstream description\n",
                    "labels": [],
                    "url": "https://github.com/org/widget/issues/99",
                    "state": "OPEN",
                }
            )
            captured_argv: list[str] = []

            def _fake_gh(argv: list[str], *, cwd: Path | None = None):
                captured_argv.extend(argv)
                return 0, fake_issue_json, ""

            with mock.patch.object(issues, "run_gh", side_effect=_fake_gh):
                created = self._parse_ok(
                    self._call_tool(
                        server,
                        "atb_new",
                        {
                            "from_issue": "99",
                            "issue_repo": "org/widget",
                            "title": "Custom override title",
                            "body": "## Goal\n\nCustom body\n",
                            "agent": "codex",
                            "allow": ["src/**"],
                        },
                    )
                )

            self.assertIn("-R", captured_argv)
            self.assertIn("org/widget", captured_argv)
            self.assertEqual(created["task"]["id"], "T002")
            self.assertEqual(created["task"]["title"], "Custom override title")
            self.assertEqual(created["issue"], "org/widget#99")
            self.assertEqual(
                created["issue_url"], "https://github.com/org/widget/issues/99"
            )
            self.assertIn("Custom body", created["task"]["body"])

            # Start T002 and confirm atb_pr emits cross-repo Closes org/widget#99
            self._parse_ok(self._call_tool(server, "atb_start", {"id": "T002"}))
            pr_payload = self._parse_ok(
                self._call_tool(server, "atb_pr", {"id": "T002"})
            )
            self.assertEqual(pr_payload["closes"], "org/widget#99")
            self.assertIn("Closes org/widget#99", pr_payload["markdown"])

    def test_atb_new_rejects_custom_test_override_but_preserves_template_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            tpl_cmd = f'"{Path(sys.executable).as_posix()}" -c "print(7)"'
            with (repo / ".taskboard" / "config.toml").open("a", encoding="utf-8") as fh:
                fh.write(
                    "\n[templates.fast]\n"
                    'agent = "claude"\n'
                    'allow = ["src/**"]\n'
                    f"test = {json.dumps(tpl_cmd)}\n"
                )
            server = mcp_server.McpServer(repo, read_only=False)

            # Reject caller-supplied "test" standalone
            resp = self._call_tool(
                server,
                "atb_new",
                {"title": "Injected", "agent": "claude", "test": "echo pwned"},
            )
            self.assertTrue(resp["result"]["isError"], resp)
            self.assertIn("not allowed over HTTP/MCP", resp["result"]["content"][0]["text"])

            # Reject caller-supplied "test" with from_issue BEFORE invoking gh
            with mock.patch.object(
                issues,
                "run_gh",
                side_effect=AssertionError("run_gh must not be called when test is supplied"),
            ):
                resp2 = self._call_tool(
                    server,
                    "atb_new",
                    {"from_issue": "#42", "agent": "claude", "test": ""},
                )
            self.assertTrue(resp2["result"]["isError"], resp2)
            self.assertIn("not allowed over HTTP/MCP", resp2["result"]["content"][0]["text"])

            # Named template still inherits trusted test command from config.toml
            created = self._parse_ok(
                self._call_tool(
                    server,
                    "atb_new",
                    {"title": "From template", "template": "fast"},
                )
            )
            self.assertEqual(created["task"]["test"], tpl_cmd)

    def test_atb_new_from_issue_sanitizes_gh_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            server = mcp_server.McpServer(repo, read_only=False)
            cases = [
                (
                    (1, "", "fatal: private-marker-gh-secret /var/private/path"),
                    "failed to fetch GitHub issue via gh CLI",
                    "private-marker-gh-secret",
                ),
                (
                    (1, "", "could not resolve host: internal-secret-host.corp"),
                    "cannot reach GitHub (check your network)",
                    "internal-secret-host",
                ),
                (
                    (0, "not-json-private-body-marker", ""),
                    "gh returned invalid JSON",
                    "not-json-private-body-marker",
                ),
            ]
            for gh_return, expected, forbidden in cases:
                with self.subTest(expected=expected):
                    with mock.patch.object(issues, "run_gh", return_value=gh_return):
                        resp = self._call_tool(
                            server,
                            "atb_new",
                            {"from_issue": "acme/demo#42", "agent": "claude"},
                        )
                    self.assertTrue(resp["result"]["isError"], resp)
                    msg = resp["result"]["content"][0]["text"]
                    self.assertEqual(msg, expected)
                    self.assertNotIn(forbidden, msg)


if __name__ == "__main__":
    unittest.main()
