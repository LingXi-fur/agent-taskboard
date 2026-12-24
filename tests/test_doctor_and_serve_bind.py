"""Tests for ``serve`` port-bind error handling and new ``doctor`` health checks."""

from __future__ import annotations

import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import doctor, errors, serve, sheet as sheet_mod

EMPTY_ADAPTER_ENV = (
    "ATB_ANTIGRAVITY_DIR",
    "ATB_CLAUDE_HOME",
    "ATB_CLINE_HOME",
    "ATB_CODEX_HOME",
    "ATB_CURSOR_HOME",
    "ATB_GEMINI_HOME",
    "ATB_OPENCODE_HOME",
    "ATB_WINDSURF_HOME",
)


def _git(cwd: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_repo(base: Path, *, gitignore: str = ".taskboard/notes/\n.taskboard/runs/\n") -> tuple[Path, dict[str, str]]:
    home = base / "home"
    home.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(home)
    for var in EMPTY_ADAPTER_ENV:
        env[var] = str(home / "empty-store")

    repo = base / "repo"
    repo.mkdir()
    _git(repo, env, "init", "-q", "-b", "main")
    _git(repo, env, "config", "user.name", "t")
    _git(repo, env, "config", "user.email", "t@t")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    (repo / ".taskboard" / "config.toml").write_text(
        'target = "main"\nworktree_root = "../repo-tasks"\n',
        encoding="utf-8",
    )
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-qm", "init")
    return repo, env


class ServeBindFailureTests(unittest.TestCase):
    def test_bind_failure_raises_oserror_not_attribute_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _env = _init_repo(Path(tmp))
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen(1)
                port = occupied.getsockname()[1]

                with self.assertRaises(OSError) as ctx:
                    serve.build_server(repo, host="127.0.0.1", port=port, poll=1.0)
                self.assertNotIsInstance(ctx.exception, AttributeError)

    def test_serve_run_wraps_bind_oserror_as_atb_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _env = _init_repo(Path(tmp))
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen(1)
                port = occupied.getsockname()[1]

                with self.assertRaises(errors.AtbError) as ctx:
                    serve.run(repo, host="127.0.0.1", port=port, poll=1.0)
                msg = str(ctx.exception)
                self.assertEqual(ctx.exception.exit_code, 2)
                self.assertIn(f"127.0.0.1:{port}", msg)
                self.assertIn("--port", msg)

    def test_server_close_is_defensive_when_partially_initialized(self):
        partial = serve._ServeServer.__new__(serve._ServeServer)
        # Must not raise AttributeError even when __init__ never completed.
        partial.server_close()


class DoctorAgentRunsAndArchiveTests(unittest.TestCase):
    def _run_doctor(self, repo: Path, env: dict[str, str]) -> tuple[dict, int]:
        with mock.patch.dict(os.environ, env, clear=True):
            return doctor.run_doctor(repo)

    @staticmethod
    def _by_name(payload: dict) -> dict[str, dict]:
        return {item["name"]: item for item in payload["checks"]}

    def test_agent_runs_absent_emits_no_noise(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), gitignore=".taskboard/notes/\n")
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            by_name = self._by_name(payload)
            self.assertNotIn("agent-runs", by_name)
            self.assertNotIn("archive", by_name)

    def test_agent_runs_present_and_unignored_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), gitignore=".taskboard/notes/\n")
            runs_dir = repo / ".taskboard" / "agent-runs"
            runs_dir.mkdir(parents=True)
            (runs_dir / "T001.log").write_text("log\n", encoding="utf-8")

            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "WARN")
            by_name = self._by_name(payload)
            self.assertIn("agent-runs", by_name)
            chk = by_name["agent-runs"]
            self.assertEqual(chk["status"], "WARN")
            combined = f"{chk['message']} {chk.get('hint') or ''}"
            self.assertIn("agent-runs", combined)
            self.assertIn(".gitignore", combined)

    def test_agent_runs_present_and_gitignored_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(
                Path(tmp),
                gitignore=".taskboard/notes/\n.taskboard/agent-runs/\n",
            )
            runs_dir = repo / ".taskboard" / "agent-runs"
            runs_dir.mkdir(parents=True)
            (runs_dir / "T001.log").write_text("log\n", encoding="utf-8")

            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            by_name = self._by_name(payload)
            self.assertIn("agent-runs", by_name)
            self.assertEqual(by_name["agent-runs"]["status"], "OK")

    def test_runners_configured_without_dir_warns_not_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), gitignore=".taskboard/notes/\n")
            (repo / ".taskboard" / "config.toml").write_text(
                'target = "main"\n'
                'worktree_root = "../repo-tasks"\n\n'
                '[runners.claude]\n'
                'command = "claude -p {prompt_file}"\n',
                encoding="utf-8",
            )
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "WARN")
            chk = self._by_name(payload)["agent-runs"]
            self.assertEqual(chk["status"], "WARN")
            self.assertIn(".gitignore", chk.get("hint") or "")

    def test_archive_dir_with_sheets_reports_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp))
            arch_dir = repo / ".taskboard" / "archive"
            arch_dir.mkdir(parents=True)
            s1 = sheet_mod.Sheet(id="T001", title="Archived one", agent="claude", status="done")
            s2 = sheet_mod.Sheet(id="T002", title="Archived two", agent="gemini", status="dropped")
            (arch_dir / "T001.md").write_text(sheet_mod.dump(s1), encoding="utf-8")
            (arch_dir / "T002.md").write_text(sheet_mod.dump(s2), encoding="utf-8")

            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            by_name = self._by_name(payload)
            self.assertIn("archive", by_name)
            chk = by_name["archive"]
            self.assertIn(chk["status"], ("OK", "INFO"))
            self.assertIn("2", chk["message"])

    def test_archive_dir_empty_reports_zero_without_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp))
            (repo / ".taskboard" / "archive").mkdir(parents=True)

            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            chk = self._by_name(payload)["archive"]
            self.assertIn(chk["status"], ("OK", "INFO"))
            self.assertIn("0", chk["message"])

    def test_archive_symlink_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, env = _init_repo(base)
            outside = base / "outside-archive"
            outside.mkdir()
            arch_link = repo / ".taskboard" / "archive"
            try:
                os.symlink(outside, arch_link)
            except OSError as exc:
                self.skipTest(f"symlinks not supported in this environment: {exc}")

            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 1)
            self.assertEqual(payload["status"], "FAIL")
            by_name = self._by_name(payload)
            self.assertIn("archive", by_name)
            self.assertEqual(by_name["archive"]["status"], "FAIL")
            self.assertIn("symlink", by_name["archive"]["message"].lower())

    def test_archive_regular_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp))
            (repo / ".taskboard" / "archive").write_text("not a dir\n", encoding="utf-8")

            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 1)
            self.assertEqual(payload["status"], "FAIL")
            chk = self._by_name(payload)["archive"]
            self.assertEqual(chk["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
