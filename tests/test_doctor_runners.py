"""Tests for read-only ``[runners.*]`` diagnostics in ``atb doctor``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import config, demo, doctor

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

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


def _py_posix() -> str:
    return Path(sys.executable).as_posix()


def _py_token() -> str:
    exe = _py_posix()
    return f'"{exe}"' if " " in exe else exe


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


def _init_repo(base: Path, *, extra_config: str = "") -> tuple[Path, dict[str, str]]:
    home = base / "home"
    home.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    for var in EMPTY_ADAPTER_ENV:
        env[var] = str(home / "empty-store")

    repo = base / "repo"
    repo.mkdir()
    _git(repo, env, "init", "-q", "-b", "main")
    _git(repo, env, "config", "user.name", "t")
    _git(repo, env, "config", "user.email", "t@t")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    (repo / ".gitignore").write_text(
        ".taskboard/notes/\n.taskboard/runs/\n.taskboard/agent-runs/\n",
        encoding="utf-8",
    )
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    (repo / ".taskboard" / "config.toml").write_text(
        'target = "main"\n'
        'worktree_root = "../repo-tasks"\n'
        + extra_config,
        encoding="utf-8",
    )
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-qm", "init")
    return repo, env


class DoctorRunnersTests(unittest.TestCase):
    def _run_doctor(self, repo: Path, env: dict[str, str]) -> tuple[dict, int]:
        with mock.patch.dict(os.environ, env, clear=True):
            return doctor.run_doctor(repo)

    @staticmethod
    def _by_name(payload: dict) -> dict[str, dict]:
        return {item["name"]: item for item in payload["checks"]}

    def test_unconfigured_runners_emits_no_runners_check(self) -> None:
        self.assertEqual(doctor._check_runners(None), [])
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp))
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            self.assertNotIn("runners", self._by_name(payload))

            # Empty [runners] table also stays silent
            cfg = config.Config(extra={"runners": {}})
            self.assertEqual(doctor._check_runners(cfg), [])

    def test_valid_runner_on_path_reports_ok(self) -> None:
        cmd = f"{_py_token()} -c pass {{prompt_file}}"
        extra = f"\n[runners.claude]\ncommand = {json.dumps(cmd)}\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            by_name = self._by_name(payload)
            self.assertIn("runners", by_name)
            chk = by_name["runners"]
            self.assertEqual(chk["status"], "OK")
            self.assertIn("claude", chk["message"])
            self.assertIsNone(chk["hint"])

    def test_missing_runner_binary_reports_info_with_zero_warns_and_fails(self) -> None:
        missing_bin = "__atb_missing_binary_xyz__"
        extra = (
            "\n[runners.claude]\n"
            f'command = "{missing_bin} -p {{prompt_file}}"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            warns = [c for c in payload["checks"] if c["status"] == "WARN"]
            fails = [c for c in payload["checks"] if c["status"] == "FAIL"]
            self.assertEqual(warns, [])
            self.assertEqual(fails, [])

            chk = self._by_name(payload)["runners"]
            self.assertEqual(chk["status"], "INFO")
            self.assertIn("claude", chk["message"])
            self.assertIn(missing_bin, chk["message"])
            self.assertIn("PATH", chk["message"])
            self.assertIsNotNone(chk["hint"])

    def test_mixed_ready_and_missing_runners_reports_info(self) -> None:
        missing_bin = "__atb_missing_binary_xyz__"
        ready_cmd = f"{_py_token()} -c pass"
        extra = (
            "\n[runners.claude]\n"
            f"command = {json.dumps(ready_cmd)}\n"
            "\n[runners.opencode]\n"
            f'command = "{missing_bin} run {{prompt_file}}"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            chk = self._by_name(payload)["runners"]
            self.assertEqual(chk["status"], "INFO")
            self.assertIn("claude", chk["message"])
            self.assertIn("opencode", chk["message"])
            self.assertIn(missing_bin, chk["message"])

    def test_invalid_runner_unknown_placeholder_warns(self) -> None:
        cmd = f"{_py_token()} -c pass {{bogus}}"
        extra = f"\n[runners.claude]\ncommand = {json.dumps(cmd)}\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "WARN")
            chk = self._by_name(payload)["runners"]
            self.assertEqual(chk["status"], "WARN")
            self.assertIn("bogus", chk["message"])
            self.assertIn("atb run --list-presets", chk["hint"] or "")

    def test_invalid_runner_missing_command_and_bad_timeout_warns(self) -> None:
        extra = (
            "\n[runners.claude]\n"
            "timeout = 60\n"
            "\n[runners.codex]\n"
            f"command = {json.dumps(_py_token() + ' -c pass')}\n"
            "timeout = -5\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "WARN")
            chk = self._by_name(payload)["runners"]
            self.assertEqual(chk["status"], "WARN")
            self.assertIn("runners.claude.command", chk["message"])
            self.assertIn("runners.codex.timeout", chk["message"])
            self.assertIn("atb run --list-presets", chk["hint"] or "")

    def test_invalid_runner_unbalanced_quotes_warns(self) -> None:
        extra = '\n[runners.claude]\ncommand = \'claude -p "unclosed\'\n'
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "WARN")
            chk = self._by_name(payload)["runners"]
            self.assertEqual(chk["status"], "WARN")
            self.assertIn("runners.claude", chk["message"])
            self.assertIn("atb run --list-presets", chk["hint"] or "")

    def test_env_var_prefixed_command_resolves_executable_and_reports_ok(self) -> None:
        cmd = f"FOO=1 BAR=hello {_py_token()} -c pass"
        extra = f"\n[runners.claude]\ncommand = {json.dumps(cmd)}\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            payload, code = self._run_doctor(repo, env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            chk = self._by_name(payload)["runners"]
            self.assertEqual(chk["status"], "OK")
            self.assertIn("claude", chk["message"])

    def test_quoted_executable_path_and_non_posix_quote_stripping(self) -> None:
        # Quoted sys.executable works end-to-end on both POSIX and Windows
        quoted_cmd = f'"{_py_posix()}" -c pass'
        cfg = config.Config(extra={"runners": {"claude": {"command": quoted_cmd}}})
        items = doctor._check_runners(cfg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "OK")

        # Explicit non-POSIX (Windows) quote stripping + env-var skipping
        self.assertEqual(
            doctor._extract_runner_binary(
                '"C:/Program Files/Python311/python.exe" -c pass', posix=False
            ),
            "C:/Program Files/Python311/python.exe",
        )
        self.assertEqual(
            doctor._extract_runner_binary(
                'FOO=1 "C:/Program Files/Python311/python.exe" -c pass', posix=False
            ),
            "C:/Program Files/Python311/python.exe",
        )
        self.assertEqual(
            doctor._extract_runner_binary(
                "'C:/Tools/agent.exe' --flag", posix=False
            ),
            "C:/Tools/agent.exe",
        )
        with self.assertRaises(ValueError):
            doctor._extract_runner_binary("FOO=1 BAR=2", posix=True)
        with self.assertRaises(ValueError):
            doctor._extract_runner_binary('"" -c pass', posix=False)

    def test_env_wrapper_command_extracts_wrapped_binary(self) -> None:
        self.assertEqual(
            doctor._extract_runner_binary(
                "env CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 claude -p {prompt_file}",
                posix=True,
            ),
            "claude",
        )
        self.assertEqual(
            doctor._extract_runner_binary(
                "/usr/bin/env -u CLAUDECODE -i FOO=bar codex exec -",
                posix=True,
            ),
            "codex",
        )
        self.assertEqual(
            doctor._extract_runner_binary(
                "FOO=1 env -- BAR=2 gemini -p {prompt_file}",
                posix=True,
            ),
            "gemini",
        )
        self.assertEqual(
            doctor._extract_runner_binary(
                'env FOO=1 "C:/Program Files/Python311/python.exe" -c pass',
                posix=False,
            ),
            "C:/Program Files/Python311/python.exe",
        )
        with self.assertRaises(ValueError):
            doctor._extract_runner_binary("env", posix=True)
        with self.assertRaises(ValueError):
            doctor._extract_runner_binary("env FOO=1 BAR=2", posix=True)

        # End-to-end check: env wrapper pointing to a missing binary reports INFO (not OK for 'env')
        missing_bin = "__atb_wrapped_missing_claude__"
        cfg_missing = config.Config(
            extra={"runners": {"claude": {"command": f"env FOO=1 {missing_bin} -p {{prompt_file}}"}}}
        )
        items_missing = doctor._check_runners(cfg_missing)
        self.assertEqual(len(items_missing), 1)
        self.assertEqual(items_missing[0]["status"], "INFO")
        self.assertIn(missing_bin, items_missing[0]["message"])

        # End-to-end check: env wrapper pointing to python reports OK
        cfg_ok = config.Config(
            extra={"runners": {"claude": {"command": f"env FOO=1 {_py_token()} -c pass"}}}
        )
        items_ok = doctor._check_runners(cfg_ok)
        self.assertEqual(len(items_ok), 1)
        self.assertEqual(items_ok[0]["status"], "OK")

    def test_macos_chatgpt_app_bundled_codex_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_codex = Path(tmp) / "codex"
            fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            if os.name != "nt":
                fake_codex.chmod(0o755)

            with (
                mock.patch.object(doctor.shutil, "which", return_value=None),
                mock.patch.object(doctor, "_MACOS_CODEX_FALLBACKS", (fake_codex,)),
                mock.patch.object(doctor.sys, "platform", "darwin"),
                mock.patch.object(doctor.os, "access", return_value=True),
            ):
                found = doctor._find_runner_binary("codex")
                self.assertEqual(found, str(fake_codex))

                cfg = config.Config(
                    extra={"runners": {"codex": {"command": "codex exec - < {prompt_file}"}}}
                )
                items = doctor._check_runners(cfg)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["status"], "OK")
                self.assertIn("codex", items[0]["message"])

                # Non-codex binary does NOT use the ChatGPT.app codex fallback
                self.assertIsNone(doctor._find_runner_binary("claude"))

            # Non-macOS platforms do NOT use the macOS ChatGPT.app fallback
            with (
                mock.patch.object(doctor.shutil, "which", return_value=None),
                mock.patch.object(doctor, "_MACOS_CODEX_FALLBACKS", (fake_codex,)),
                mock.patch.object(doctor.sys, "platform", "linux"),
            ):
                self.assertIsNone(doctor._find_runner_binary("codex"))

    def test_check_runners_is_strictly_read_only_never_executes_command(self) -> None:
        cfg = config.Config(
            extra={"runners": {"claude": {"command": f"{_py_token()} -c 'raise SystemExit(99)'"}}}
        )
        with (
            mock.patch("subprocess.run", side_effect=AssertionError("must not execute")),
            mock.patch("subprocess.Popen", side_effect=AssertionError("must not execute")),
        ):
            items = doctor._check_runners(cfg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "runners")
        self.assertEqual(items[0]["status"], "OK")

    def test_demo_repo_doctor_stays_ok_when_runner_binaries_absent(self) -> None:
        demo_env = demo.create_demo_env()
        try:
            real_which = doctor.shutil.which

            def fake_which(cmd: str, *args, **kwargs):
                if cmd in ("claude", "opencode"):
                    return None
                return real_which(cmd, *args, **kwargs)

            with (
                mock.patch.dict(os.environ, demo_env.sessions_env, clear=False),
                mock.patch.object(doctor.shutil, "which", side_effect=fake_which),
            ):
                payload, code = doctor.run_doctor(demo_env.repo_root)

            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "OK")
            warns = [c for c in payload["checks"] if c["status"] == "WARN"]
            fails = [c for c in payload["checks"] if c["status"] == "FAIL"]
            self.assertEqual(warns, [])
            self.assertEqual(fails, [])
            chk = self._by_name(payload)["runners"]
            self.assertEqual(chk["status"], "INFO")
            self.assertIn("claude", chk["message"])
            self.assertIn("opencode", chk["message"])
        finally:
            demo_env.cleanup()

    def test_cli_doctor_json_and_text_with_configured_runner(self) -> None:
        cmd = f"FOO=1 {_py_token()} -c pass"
        extra = f"\n[runners.claude]\ncommand = {json.dumps(cmd)}\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, env = _init_repo(Path(tmp), extra_config=extra)
            proc_json = subprocess.run(
                [sys.executable, "-m", "agent_taskboard", "doctor", "--json"],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
            payload = json.loads(proc_json.stdout)
            self.assertEqual(payload["status"], "OK")
            chk = self._by_name(payload)["runners"]
            self.assertEqual(set(chk.keys()), {"name", "status", "message", "hint"})
            self.assertEqual(chk["status"], "OK")

            proc_text = subprocess.run(
                [sys.executable, "-m", "agent_taskboard", "doctor"],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc_text.returncode, 0, proc_text.stderr)
            self.assertIn("runners:", proc_text.stdout)


if __name__ == "__main__":
    unittest.main()
