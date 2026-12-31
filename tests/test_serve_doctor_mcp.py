"""HTTP API and security tests for /api/v1/doctor and /api/v1/mcp-config."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from agent_taskboard import cli, demo, serve


def _git_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(home)
    return env


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(root: Path) -> Path:
    env = _git_env(root)
    repo = root / "repo"
    repo.mkdir()
    _git(repo, env, "init", "-b", "main")
    _git(repo, env, "config", "user.name", "Tester")
    _git(repo, env, "config", "user.email", "tester@example.com")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-qm", "init")
    prev = Path.cwd()
    try:
        os.chdir(repo)
        cli.main(["init", "--target", "main"])
    finally:
        os.chdir(prev)
    return repo


class ServeDoctorAndMcpConfigTests(unittest.TestCase):
    def _start_server(
        self,
        repo: Path | None,
        *,
        read_only: bool = False,
        observe: bool = False,
        demo_mode: bool = False,
    ) -> tuple[serve.TaskboardServer, str]:
        server = serve.build_server(
            repo,
            host="127.0.0.1",
            port=0,
            poll=0.5,
            read_only=read_only,
            observe=observe,
            demo=demo_mode,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def _get(self, url: str) -> tuple[int, dict]:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_doctor_endpoint_structure_and_path_sanitization(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root)
            empty_home = root / "empty-adapters"
            empty_home.mkdir()
            env_patch = {
                "ATB_ANTIGRAVITY_DIR": str(empty_home),
                "ATB_CLAUDE_HOME": str(empty_home),
                "ATB_CLINE_HOME": str(empty_home),
                "ATB_CODEX_HOME": str(empty_home),
                "ATB_CURSOR_HOME": str(empty_home),
                "ATB_GEMINI_HOME": str(empty_home),
                "ATB_OPENCODE_HOME": str(empty_home),
                "ATB_WINDSURF_HOME": str(empty_home),
            }
            with mock.patch.dict(os.environ, env_patch):
                _srv, base = self._start_server(repo)
                status, payload = self._get(f"{base}/api/v1/doctor")

            self.assertEqual(status, 200, payload)
            self.assertIn(payload["status"], ("OK", "WARN", "FAIL"))
            self.assertFalse(payload["demo"])
            counts = payload["counts"]
            self.assertEqual(
                counts["total"],
                counts["ok"] + counts["info"] + counts["warn"] + counts["fail"],
            )
            self.assertTrue(payload["checks"])
            self.assertEqual(len(payload["adapters"]), 8)
            self.assertTrue(all(not a["name"].startswith("adapter:") for a in payload["adapters"]))
            raw_json = json.dumps(payload)
            self.assertNotIn(str(repo.resolve()), raw_json)
            self.assertNotIn(str(empty_home.resolve()), raw_json)

    def test_mcp_config_clients_modes_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root)
            _srv, base = self._start_server(repo)

            # Default client (claude), full mode: 24 tools + 1 prompt, portable (no raw repo path)
            st, data = self._get(f"{base}/api/v1/mcp-config")
            self.assertEqual(st, 200, data)
            self.assertEqual(data["client"], "claude")
            self.assertEqual(data["tool_count"], 24)
            self.assertEqual(data["prompt_count"], 1)
            self.assertFalse(data["read_only"])
            self.assertFalse(data["scan_only"])
            self.assertIn("claude mcp add agent-taskboard", data["snippet"])
            self.assertNotIn(str(repo.resolve()), data["snippet"])

            # Every supported client renders cleanly
            for client_name, expected_marker in (
                ("codex", "[mcp_servers.agent-taskboard]"),
                ("cursor", ".cursor/mcp.json"),
                ("antigravity", "Antigravity MCP config"),
                ("opencode", '"servers"'),
                ("opencode-v1", '"agent-taskboard"'),
            ):
                cst, cdata = self._get(f"{base}/api/v1/mcp-config?client={client_name}")
                self.assertEqual(cst, 200, (client_name, cdata))
                self.assertEqual(cdata["client"], client_name)
                self.assertIn(expected_marker, cdata["snippet"])

            # Read-only mode -> 15 tools + --read-only flag
            rst, rdata = self._get(f"{base}/api/v1/mcp-config?client=codex&read_only=1")
            self.assertEqual(rst, 200, rdata)
            self.assertTrue(rdata["read_only"])
            self.assertEqual(rdata["tool_count"], 15)
            self.assertIn("--read-only", rdata["snippet"])

            # Scan-only mode -> 2 tools + --scan-only flag
            sst, sdata = self._get(f"{base}/api/v1/mcp-config?client=cursor&scan_only=1")
            self.assertEqual(sst, 200, sdata)
            self.assertTrue(sdata["scan_only"])
            self.assertEqual(sdata["tool_count"], 2)
            self.assertIn("--scan-only", sdata["snippet"])

            # Validation guards -> 400 (including blank and duplicate params)
            for bad_qs in (
                "client=evil",
                "client=all",
                "client=",
                "client=claude&client=codex",
                "read_only=true",
                "read_only=",
                "read_only=0&read_only=1",
                "scan_only=2",
                "scan_only=",
                "scan_only=0&scan_only=1",
            ):
                bst, _ = self._get(f"{base}/api/v1/mcp-config?{bad_qs}")
                self.assertEqual(bst, 400, bad_qs)

    def test_doctor_refuses_symlinks_redacts_custom_worktree_and_handles_broken_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root)
            secret = root / "host-secret.txt"
            secret.write_text("TOP_SECRET_MARKER\n", encoding="utf-8")

            # 1. Symlinked task sheet pointing outside repo must be refused without reading secret
            tasks_dir = repo / ".taskboard" / "tasks"
            tasks_dir.mkdir(parents=True, exist_ok=True)
            link_path = tasks_dir / "T099.md"
            try:
                link_path.symlink_to(secret)
            except OSError:
                self.skipTest("symlinks unavailable on this platform")

            # 2. Task sheet with custom external worktree override must never leak raw host path
            custom_wt = root / "external-secret-wt"
            (tasks_dir / "T001.md").write_text(
                "---\n"
                "id: T001\n"
                "title: Custom worktree task\n"
                "status: doing\n"
                "agent: codex\n"
                "branch: codex/custom-wt\n"
                f"worktree: {custom_wt.as_posix()}\n"
                "allow:\n  - src/**\n"
                "---\n\nbody\n",
                encoding="utf-8",
            )

            _srv, base = self._start_server(repo)
            st, payload = self._get(f"{base}/api/v1/doctor")
            self.assertEqual(st, 200, payload)
            self.assertEqual(payload["status"], "FAIL")
            raw = json.dumps(payload)
            self.assertNotIn("TOP_SECRET_MARKER", raw)
            self.assertNotIn(str(custom_wt), raw)
            self.assertNotIn(custom_wt.as_posix(), raw)
            self.assertNotIn(str(root.resolve()), raw)
            sheets_check = next(c for c in payload["checks"] if c["name"] == "sheets")
            self.assertEqual(sheets_check["status"], "FAIL")
            self.assertIn("symlink", sheets_check["message"])

            # 3. Broken config.toml (syntax error AND invalid UTF-8) returns structured 200 FAIL instead of 500
            (repo / ".taskboard" / "config.toml").write_text("target = [broken\n", encoding="utf-8")
            st2, payload2 = self._get(f"{base}/api/v1/doctor")
            self.assertEqual(st2, 200, payload2)
            self.assertEqual(payload2["status"], "FAIL")
            cfg_check = next(c for c in payload2["checks"] if c["name"] == "config")
            self.assertEqual(cfg_check["status"], "FAIL")
            self.assertNotIn(str(root.resolve()), json.dumps(payload2))

            (repo / ".taskboard" / "config.toml").write_bytes(b"\xff\xfeinvalid-utf8\n")
            st3, payload3 = self._get(f"{base}/api/v1/doctor")
            self.assertEqual(st3, 200, payload3)
            self.assertEqual(payload3["status"], "FAIL")
            cfg_check3 = next(c for c in payload3["checks"] if c["name"] == "config")
            self.assertEqual(cfg_check3["status"], "FAIL")

            # 4. Symlinked config.toml pointing outside repo must be refused without reading secret
            cfg_path = repo / ".taskboard" / "config.toml"
            cfg_path.unlink()
            cfg_path.symlink_to(secret)
            st4, payload4 = self._get(f"{base}/api/v1/doctor")
            self.assertEqual(st4, 200, payload4)
            self.assertEqual(payload4["status"], "FAIL")
            self.assertNotIn("TOP_SECRET_MARKER", json.dumps(payload4))
            cfg_check4 = next(c for c in payload4["checks"] if c["name"] == "config")
            self.assertIn("symlink", cfg_check4["message"])

            # 5. Fallback redaction scrubs Unicode POSIX & Windows UNC paths without corrupting branch hints
            self.assertEqual(
                serve._sanitize_doctor_text("missing worktree '/私密/项目' and '\\\\srv\\share\\wt'", []),
                "missing worktree '<path>' and '<path>'",
            )
            branch_hint = "git branch --set-upstream-to='origin/开发/fix' '开发/fix' 'topic(Foo)/bar'"
            self.assertEqual(serve._sanitize_doctor_text(branch_hint, []), branch_hint)

            # /api/v1/mcp-config also stays usable when config.toml is broken/symlinked
            mst, mdata = self._get(f"{base}/api/v1/mcp-config?client=claude")
            self.assertEqual(mst, 200, mdata)

    def test_read_only_observe_and_demo_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root)

            # --read-only allows both endpoints
            _srv_ro, base_ro = self._start_server(repo, read_only=True)
            self.assertEqual(self._get(f"{base_ro}/api/v1/doctor")[0], 200)
            self.assertEqual(self._get(f"{base_ro}/api/v1/mcp-config?client=claude")[0], 200)

            # --observe blocks both with 404
            _srv_obs, base_obs = self._start_server(None, observe=True)
            self.assertEqual(self._get(f"{base_obs}/api/v1/doctor")[0], 404)
            self.assertEqual(self._get(f"{base_obs}/api/v1/mcp-config")[0], 404)

        # --demo uses atb mcp --demo (2 scan-only tools) and leaks no temp paths
        env = demo.create_demo_env()
        self.addCleanup(env.cleanup)
        with demo.isolated_git_environment(), mock.patch.dict(os.environ, env.sessions_env):
            _srv_d, base_d = self._start_server(env.repo_root, demo_mode=True)
            dst, ddata = self._get(f"{base_d}/api/v1/doctor")
            self.assertEqual(dst, 200, ddata)
            self.assertTrue(ddata["demo"])
            self.assertNotIn(str(env.root.resolve()), json.dumps(ddata))

            mst, mdata = self._get(f"{base_d}/api/v1/mcp-config?client=claude")
            self.assertEqual(mst, 200, mdata)
            self.assertTrue(mdata["demo"])
            self.assertEqual(mdata["tool_count"], 2)
            self.assertIn("--demo", mdata["snippet"])


if __name__ == "__main__":
    unittest.main()
