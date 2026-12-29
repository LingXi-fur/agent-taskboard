"""Hardening tests for runner, diffview, top_tui, and session adapters (Iteration 11 Track D-Core)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_taskboard import config, diffview, doctor, gitops, runner, sheet as sheet_mod, top_tui
from agent_taskboard.errors import AtbError, ConfigError
from agent_taskboard.adapters import base as adapter_base
from agent_taskboard.adapters.codex import CodexAdapter
from agent_taskboard.adapters.cursor import CursorAdapter
from agent_taskboard.adapters.windsurf import WindsurfAdapter

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _py_posix() -> str:
    return Path(sys.executable).as_posix()


def _py_cmd() -> str:
    exe = _py_posix()
    return f'"{exe}"' if " " in exe else exe


def _git_env(base: Path) -> dict[str, str]:
    env = gitops.worktree_env()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(base)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _git(cwd: Path, base: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_git_env(base),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _init_started_task(
    base: Path,
    *,
    task_id: str = "T001",
    agent: str = "claude",
    command: str = "",
    timeout: int = 30,
    allow: list[str] | None = None,
    deny: list[str] | None = None,
) -> tuple[Path, Path, config.Config, sheet_mod.Sheet]:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, base, "init", "-q", "-b", "main")
    _git(repo, base, "config", "user.name", "tester")
    _git(repo, base, "config", "user.email", "tester@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    extra_cfg = ""
    if command:
        extra_cfg = f"\n[runners.{agent}]\ncommand = {json.dumps(command)}\ntimeout = {timeout}\n"
    (repo / ".taskboard" / "config.toml").write_text(
        'target = "main"\n'
        'worktree_root = "../wts"\n'
        f'test = "{_py_posix()} -c pass"\n'
        + extra_cfg,
        encoding="utf-8",
    )
    _git(repo, base, "add", "-A")
    _git(repo, base, "commit", "-qm", "init")

    wt = base / "wts" / task_id
    branch = f"{agent}/{task_id.lower()}"
    _git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")

    sheet = sheet_mod.Sheet(
        id=task_id,
        title="Hardening test task",
        agent=agent,
        status="doing",
        branch=branch,
        base="main",
        allow=allow if allow is not None else ["src/**"],
        deny=deny if deny is not None else [],
    )
    (repo / ".taskboard" / "tasks" / f"{task_id}.md").write_text(
        sheet_mod.dump(sheet), encoding="utf-8"
    )
    cfg = config.load_config(repo)
    return repo, wt, cfg, sheet


class RunnerQuoteArgTests(unittest.TestCase):
    def test_cmd_rejects_quoted_command_substitution_and_posix_presets_parse(self) -> None:
        context = {"prompt_file": "a b & c.md"}
        for name, preset in runner.PRESETS.items():
            template = preset["command"]
            with self.subTest(name=name):
                rendered = runner.render_command(template, context, is_windows=False)
                if os.name != "nt":
                    subprocess.run(["/bin/sh", "-n", "-c", rendered], check=True)
                if "$(" in template:
                    with self.assertRaises(ConfigError):
                        runner.render_command(template, context, is_windows=True)
                else:
                    self.assertIn('"a b & c.md"', runner.render_command(
                        template, context, is_windows=True
                    ))
        for template in (
            'custom "$(cat {prompt_file})"',
            'custom "before $(outer $(cat {title})) after"',
            r'custom \"{title}"',
            'custom ^"literal^" "{title}"',
        ):
            with self.subTest(template=template), self.assertRaises(ConfigError):
                runner._validate_placeholder_contexts(template, is_windows=True)
        for key in runner.ALLOWED_PLACEHOLDERS:
            for quote in ("'", '"'):
                for windows in (False, True):
                    with self.subTest(key=key, quote=quote, windows=windows):
                        with self.assertRaises(ConfigError):
                            runner.render_command(
                                f"custom {quote}{{{key}}}{quote}", {}, is_windows=windows
                            )

    def test_nested_command_substitution_after_first_closing_parenthesis(self) -> None:
        for key in ("prompt_file", "worktree", "branch", "id", "title"):
            token = "{" + key + "}"
            quoted = f'custom "$(outer $(inner $(first) "{token}"))"'
            bare = f'custom "$(outer $(inner $(first) {token}))"'
            with self.subTest(key=key, windows=False):
                with self.assertRaisesRegex(ConfigError, "remove surrounding quotes"):
                    runner.render_command(quoted, {}, is_windows=False)
            for template in (
                quoted, bare,
                f'custom "$(outer $(first) "{token}"',
                f'custom "$(outer "(" ) "{token}")"',
            ):
                with self.subTest(template=template, windows=True):
                    with self.assertRaisesRegex(ConfigError, "quoted command substitution"):
                        runner.render_command(template, {}, is_windows=True)
        # A balanced, placeholder-free span must not consume later arguments.
        self.assertEqual(
            runner.render_command('custom "$(a $(b))" {id}', {"id": "T001"}, is_windows=True),
            'custom "$(a $(b))" T001',
        )

    def test_windows_quote_arg_prevents_cmd_injection_and_env_expansion(self) -> None:
        # Plain safe tokens stay clean
        self.assertEqual(runner.quote_arg("T001", is_windows=True), "T001")
        self.assertEqual(runner.quote_arg("", is_windows=True), '""')

        # Command separator / pipe / redirection metacharacters are quoted
        q_amp = runner.quote_arg("Fix & calc.exe", is_windows=True)
        self.assertEqual(q_amp, '"Fix & calc.exe"')

        q_pipe = runner.quote_arg("a|b", is_windows=True)
        self.assertEqual(q_pipe, '"a|b"')

        q_redir = runner.quote_arg("a<b>c^d(e)", is_windows=True)
        self.assertEqual(q_redir, '"a<b>c^d(e)"')

        # Environment variable expansion (%COMSPEC%, !PATH!) is broken & caret-escaped
        q_env = runner.quote_arg("%COMSPEC%", is_windows=True)
        self.assertNotIn("%COMSPEC%", q_env)
        self.assertIn("^%", q_env)

        q_delayed = runner.quote_arg("!PATH!", is_windows=True)
        self.assertNotIn("!PATH!", q_delayed)
        self.assertIn("^!", q_delayed)

        # Embedded double quotes cannot close cmd.exe quote state (BatBadBut defense)
        q_quote = runner.quote_arg('a" & calc.exe & "b', is_windows=True)
        self.assertIn(r'\^"', q_quote)
        self.assertTrue(q_quote.startswith('"a"'))
        self.assertIn('" & calc.exe & "', q_quote)

        # CR/LF/NUL stripped or normalized so single-line cmd.exe safety holds
        q_nl = runner.quote_arg("line1\r\nline2\n& calc.exe\x00", is_windows=True)
        self.assertNotIn("\n", q_nl)
        self.assertNotIn("\r", q_nl)
        self.assertNotIn("\x00", q_nl)

        # POSIX quoting delegates to shlex.quote
        self.assertEqual(
            runner.quote_arg("Fix & calc.exe", is_windows=False),
            "'Fix & calc.exe'",
        )
        # Backward-compatible alias preserved
        self.assertIs(runner._quote_arg, runner.quote_arg)

    def test_quote_arg_roundtrip_under_native_shell(self) -> None:
        # Execute a real shell command with metacharacters in {title} and verify
        # the shell passes the exact literal string without executing injected code.
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "pwned.txt"
            payloads = [
                f"Fix & echo x > {sentinel.as_posix()}",
                "a|b",
                "%COMSPEC%",
                'quote" & echo bad',
            ]
            for value in payloads:
                rendered = runner.render_command(
                    f"{_py_cmd()} -c \"import sys; print(sys.argv[1])\" {{title}}",
                    {"title": value},
                )
                proc = subprocess.run(
                    rendered,
                    shell=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=True,
                )
                self.assertEqual(proc.stdout.rstrip("\r\n"), value)
                self.assertFalse(sentinel.exists(), f"injection executed for {value!r}")

    def test_render_command_rejects_quoted_placeholders_but_allows_presets(self) -> None:
        # Directly or embedded quote-wrapped placeholders must be rejected (B1)
        for bad_template in (
            'program "{title}"',
            "program '{title}'",
            'program "{prompt_file}"',
            "program '{prompt_file}'",
            'program "hello {title}"',
            "program 'hello {branch}'",
            'program --msg="{title}"',
            'claude -p "$(cat "{prompt_file}")"',
        ):
            with self.subTest(bad_template=bad_template):
                with self.assertRaises(AtbError) as ctx:
                    runner.render_command(
                        bad_template,
                        {
                            "title": "Fix $(id) & calc",
                            "prompt_file": "/tmp/p.md",
                            "branch": "claude/t001",
                        },
                    )
                self.assertIsInstance(ctx.exception, ConfigError)
                self.assertIn("shell-quoted automatically", str(ctx.exception))

        # Built-in presets (including $(cat {prompt_file}) inside double quotes) MUST pass
        for name, spec in runner.PRESETS.items():
            with self.subTest(preset=name):
                rendered = runner.render_command(
                    spec["command"],
                    {"prompt_file": "/tmp/my prompt.md"},
                    is_windows=False,
                )
                self.assertIn("'/tmp/my prompt.md'", rendered)

        # Bare placeholders alongside quoted static arguments remain allowed
        rendered_bare = runner.render_command(
            'python3 -c "print(1)" --title {title}',
            {"title": "Fix $(id)"},
            is_windows=False,
        )
        self.assertIn("'Fix $(id)'", rendered_bare)


class RunnerPlanAndExecuteTests(unittest.TestCase):
    def test_windows_preview_and_launch_reject_posix_presets_before_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, cfg, sheet = _init_started_task(Path(tmp))
            with mock.patch.object(runner, "os", wraps=os) as platform:
                platform.name = "nt"
                for action in (runner.plan_run, runner.execute_run):
                    with self.subTest(action=action), self.assertRaises(ConfigError):
                        action(repo, cfg, sheet, cmd_override='custom "$(cat {prompt_file})"')
            self.assertFalse(runner.agent_runs_dir(repo).exists())

    def test_plan_run_is_pure_read_only_and_never_clobbers_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, wt, cfg, sheet = _init_started_task(
                base, command=f"{_py_cmd()} -c pass {{prompt_file}}"
            )
            runs_dir = runner.agent_runs_dir(repo)
            self.assertFalse(runs_dir.exists())

            # Previewing must NOT create .taskboard/agent-runs/ or any prompt file
            plan = runner.plan_run(repo, cfg, sheet)
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["id"], "T001")
            self.assertEqual(plan["agent"], "claude")
            self.assertTrue(plan["worktree_exists"])
            self.assertEqual(plan["prompt_path"], plan["prompt_file"])
            self.assertFalse(runs_dir.exists())

            # Existing prompt file must NOT be overwritten by plan_run or run_agent(dry_run=True)
            runs_dir.mkdir(parents=True)
            existing = runs_dir / "T001-prompt.md"
            existing.write_text("DO NOT OVERWRITE LIVE PROMPT\n", encoding="utf-8")

            plan2 = runner.run_agent(repo, cfg, sheet, dry_run=True)
            self.assertTrue(plan2["dry_run"])
            self.assertEqual(
                existing.read_text(encoding="utf-8"),
                "DO NOT OVERWRITE LIVE PROMPT\n",
            )

            # Worktree override pointing to missing dir reports worktree_exists=False
            missing_wt = base / "nonexistent-wt"
            plan3 = runner.plan_run(repo, cfg, sheet, worktree_override=missing_wt)
            self.assertFalse(plan3["worktree_exists"])
            self.assertEqual(plan3["worktree"], str(missing_wt))

    def test_plan_and_run_use_adopted_external_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo, wt, cfg, sheet = _init_started_task(
                base, command=f'{_py_cmd()} -c "import os; print(os.getcwd())" {{worktree}}'
            )
            adopted = base / "external checkout"
            _git(repo, base, "worktree", "move", str(wt), str(adopted))
            for raw in (str(adopted), "../external checkout"):
                with self.subTest(worktree=raw):
                    sheet.extra["worktree"] = raw
                    plan = runner.plan_run(repo, cfg, sheet)
                    self.assertTrue(plan["worktree_exists"])
                    self.assertEqual(Path(plan["worktree"]), adopted)
                    self.assertIn(str(adopted), plan["command"])
            result = runner.run_agent(repo, cfg, sheet)
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(Path(result["output_tail"].strip()), adopted)

    def test_execute_run_streams_live_log_truncates_stale_and_caps_noisy_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            started_flag = base / "started.flag"
            release_flag = base / "release.flag"
            script = base / "stream_agent.py"
            script.write_text(
                "import sys, time\n"
                "from pathlib import Path\n"
                f"started = Path({started_flag.as_posix()!r})\n"
                f"release = Path({release_flag.as_posix()!r})\n"
                "prompt = Path(sys.argv[1])\n"
                "assert prompt.is_file()\n"
                "print('LIVE_CHUNK_ONE', flush=True)\n"
                "started.write_text('ok', encoding='utf-8')\n"
                "deadline = time.monotonic() + 10.0\n"
                "while not release.exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.02)\n"
                "# Emit > 320 KiB of noisy output to verify 256 KiB cap\n"
                "chunk = ('X' * 1023 + '\\n') * 330\n"
                "sys.stdout.write(chunk)\n"
                "sys.stdout.write('FINAL_TAIL_MARKER\\n')\n"
                "sys.stdout.flush()\n",
                encoding="utf-8",
            )
            cmd = f'{_py_cmd()} "{script.as_posix()}" {{prompt_file}}'
            repo, _wt, cfg, sheet = _init_started_task(base, command=cmd, timeout=30)

            # Seed a stale log from a previous run; execute_run MUST truncate it before spawn
            runs_dir = runner.agent_runs_dir(repo)
            runs_dir.mkdir(parents=True, exist_ok=True)
            log_path = runs_dir / "T001-agent.log"
            log_path.write_text("STALE_PREVIOUS_RUN_LOG\n", encoding="utf-8")

            result_holder: dict = {}

            def _worker() -> None:
                result_holder["res"] = runner.execute_run(repo, cfg, sheet)

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            try:
                deadline = time.monotonic() + 8.0
                while not started_flag.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(started_flag.exists(), "runner failed to start")

                # Poll briefly until live log chunk flushes to disk
                live_info: dict = {}
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    live_info = runner.read_last_run_log(repo, "T001")
                    if "LIVE_CHUNK_ONE" in live_info["log_tail"]:
                        break
                    time.sleep(0.02)

                status = runner.read_run_status(repo, "T001")
                self.assertTrue(status["running"])
                self.assertIsNotNone(status["run_id"])
                self.assertIsInstance(status["pid"], int)
                self.assertIsNotNone(status["elapsed"])

                self.assertTrue(live_info["running"])
                self.assertEqual(live_info["run_id"], status["run_id"])
                self.assertIn("LIVE_CHUNK_ONE", live_info["log_tail"])
                self.assertNotIn("STALE_PREVIOUS_RUN_LOG", live_info["log_tail"])

                release_flag.write_text("go", encoding="utf-8")
                t.join(timeout=15.0)
                self.assertFalse(t.is_alive(), "execute_run did not finish")
            finally:
                release_flag.write_text("cleanup", encoding="utf-8")
                t.join(timeout=5.0)

            res = result_holder["res"]
            self.assertEqual(res["exit_code"], 0)
            self.assertFalse(res["timed_out"])
            self.assertFalse(res["cancelled"])
            self.assertTrue(res["run_id"])
            # Unique per-run prompt file used (not generic T001-prompt.md)
            self.assertIn(res["run_id"], Path(res["prompt_path"]).name)
            self.assertTrue(Path(res["prompt_path"]).is_file())

            # Disk log strictly bounded to _MAX_LOG_BYTES and preserves final tail
            self.assertLessEqual(log_path.stat().st_size, runner._MAX_LOG_BYTES)
            self.assertIn("FINAL_TAIL_MARKER", res["output_tail"])
            final_log = runner.read_last_run_log(repo, "T001")
            self.assertFalse(final_log["running"])
            self.assertIn("FINAL_TAIL_MARKER", final_log["log_tail"])

            # Active file cleaned up automatically
            self.assertFalse((runs_dir / "T001-active.json").exists())

            # Stale dead PID active file is automatically cleaned up by read_run_status
            stale_active = runs_dir / "T001-active.json"
            stale_active.write_text(
                json.dumps({"run_id": "dead-1", "id": "T001", "pid": 99999999}),
                encoding="utf-8",
            )
            cleaned_status = runner.read_run_status(repo, "T001")
            self.assertFalse(cleaned_status["running"])
            self.assertFalse(stale_active.exists())

    @unittest.skipIf(os.name == "nt", "POSIX shell wrapper")
    def test_posix_runner_preserves_shell_output_and_exit_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, cfg, sheet = _init_started_task(Path(tmp))
            for command, code, output in (
                ("printf simple", 0, "simple"),
                ("printf pipe | cat", 0, "pipe"),
                ("true && printf ok", 0, "ok"),
                ("false && printf unreachable", 1, ""),
                ("exit 7", 7, ""),
                ("false # trailing comment", 1, ""),
                ("printf continued\\", 0, "continued"),
            ):
                with self.subTest(command=command):
                    result = runner.execute_run(repo, cfg, sheet, cmd_override=command)
                    self.assertEqual(result["exit_code"], code)
                    self.assertEqual(result["output_tail"], output)
            invalid = runner.execute_run(repo, cfg, sheet, cmd_override="echo (")
            self.assertNotEqual(invalid["exit_code"], 0)

    def test_timeout_kills_process_group_including_child_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            child_pid_file = base / "child.pid"
            script = base / "spawn_child.py"
            script.write_text(
                "import subprocess, sys, time\n"
                "from pathlib import Path\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"Path({child_pid_file.as_posix()!r}).write_text(str(child.pid), encoding='utf-8')\n"
                "print('SPAWNED_CHILD', child.pid, flush=True)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            cmd = f'{_py_cmd()} "{script.as_posix()}"'
            repo, _wt, cfg, sheet = _init_started_task(base, command=cmd, timeout=1)

            res = runner.execute_run(repo, cfg, sheet, timeout=1)
            self.assertTrue(res["timed_out"])
            self.assertFalse(res["cancelled"])
            self.assertEqual(res["exit_code"], 124)
            self.assertIn("timed out", res["output_tail"])
            self.assertFalse((runner.agent_runs_dir(repo) / "T001-active.json").exists())

            self.assertTrue(child_pid_file.is_file(), "child process did not spawn")
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            # Wait briefly for OS process table cleanup
            deadline = time.monotonic() + 3.0
            while runner._pid_alive(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(
                runner._pid_alive(child_pid),
                f"child PID {child_pid} leaked after runner timeout!",
            )

    def test_cancel_run_kills_process_group_and_records_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            child_pid_file = base / "cancel_child.pid"
            script = base / "cancel_agent.py"
            script.write_text(
                "import os, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "print(os.environ['ATB_RUN_ID'], os.environ['ATB_TASK_ID'], flush=True)\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"Path({child_pid_file.as_posix()!r}).write_text(str(child.pid), encoding='utf-8')\n"
                "print('READY_FOR_CANCEL', flush=True)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            cmd = f'{_py_cmd()} "{script.as_posix()}"'
            repo, _wt, cfg, sheet = _init_started_task(base, command=cmd, timeout=30)

            # Cancel when nothing is running returns clean no-op
            idle_cancel = runner.cancel_run(repo, "T001")
            self.assertFalse(idle_cancel["cancelled"])
            self.assertFalse(idle_cancel["was_running"])
            self.assertIsNone(idle_cancel["pid"])

            result_holder: dict = {}

            def _worker() -> None:
                result_holder["res"] = runner.execute_run(repo, cfg, sheet)

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            try:
                deadline = time.monotonic() + 8.0
                while not child_pid_file.is_file() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(child_pid_file.is_file(), "child did not spawn")
                child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

                # Ensure active.json is visible before cancelling
                deadline = time.monotonic() + 5.0
                while runner.read_run_status(repo, "T001")["pid"] is None and time.monotonic() < deadline:
                    time.sleep(0.02)

                active = json.loads(runner._active_path(repo, "T001").read_text(encoding="utf-8"))
                self.assertRegex(active["run_id"], r"^[A-Za-z0-9_-]+$")
                self.assertEqual(active["task_id"], "T001")
                self.assertTrue(active["proc_start"])
                if os.name != "nt":
                    self.assertEqual(active["proc_uid"], os.getuid())
                    self.assertNotIn("proc_args", active)
                    live = runner._process_identity(active["pid"])
                    self.assertIn(f"atb-run-{active['run_id']}", live["proc_args"].split())
                    self.assertEqual(os.getpgid(child_pid), active["pid"])
                cancel_res = runner.cancel_run(repo, "T001")
                self.assertTrue(cancel_res["cancelled"], cancel_res)
                self.assertTrue(cancel_res["was_running"])
                self.assertIsInstance(cancel_res["pid"], int)

                t.join(timeout=8.0)
                self.assertFalse(t.is_alive(), "execute_run did not exit after cancel")
            finally:
                t.join(timeout=3.0)

            res = result_holder["res"]
            self.assertTrue(res["cancelled"])
            self.assertIn(f"{active['run_id']} T001", res["output_tail"])
            self.assertFalse(res["timed_out"])
            self.assertNotEqual(res["exit_code"], 0)
            self.assertIn("cancelled", res["output_tail"])
            self.assertFalse((runner.agent_runs_dir(repo) / "T001-active.json").exists())

            deadline = time.monotonic() + 3.0
            while runner._pid_alive(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(
                runner._pid_alive(child_pid),
                f"child PID {child_pid} leaked after cancel_run!",
            )
            if os.name != "nt":
                self.assertFalse(runner._pid_alive(active["pid"]))
                if runner._pgid_alive(active["pid"]):
                    self.assertTrue(sys.platform.startswith("linux"))
                    self.assertTrue(runner._linux_group_only_zombies(active["pid"]))

    def test_untrusted_active_record_log_file_and_pgid_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _wt, _cfg, _sheet = _init_started_task(
                base, command=f"{_py_cmd()} -c pass"
            )
            outside_secret = base / "outside-secret.txt"
            outside_secret.write_text("TOP_SECRET_OUTSIDE_CONTENT\n", encoding="utf-8")

            runs_dir = runner.agent_runs_dir(repo)
            runs_dir.mkdir(parents=True, exist_ok=True)
            canonical_log = runs_dir / "T001-agent.log"
            canonical_log.write_text("SAFE_CANONICAL_LOG\n", encoding="utf-8")

            # Symlink inside agent-runs escaping outside
            escaping_link = runs_dir / "escaped.log"
            os.symlink(outside_secret, escaping_link)

            # Spawn a real isolated child in its own session to simulate a live PID
            popen_kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if os.name == "nt":
                popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kw["start_new_session"] = True
            sleeper = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                **popen_kw,
            )
            try:
                active_path = runs_dir / "T001-active.json"

                # 1. External log_file and symlink-escaping log_file are both ignored
                for bad_log in (str(outside_secret), str(escaping_link)):
                    active_path.write_text(
                        json.dumps({
                            "run_id": "fake-1",
                            "id": "T001",
                            "agent": "claude",
                            "pid": sleeper.pid,
                            "pgid": sleeper.pid,
                            "log_file": bad_log,
                        }),
                        encoding="utf-8",
                    )
                    status = runner.read_run_status(repo, "T001")
                    self.assertTrue(status["running"])
                    self.assertEqual(Path(status["log_file"]).resolve(), canonical_log.resolve())
                    log_info = runner.read_last_run_log(repo, "T001")
                    self.assertNotIn("TOP_SECRET_OUTSIDE_CONTENT", log_info["log_tail"])
                    self.assertIn("SAFE_CANONICAL_LOG", log_info["log_tail"])

                # 2. Tampered pgid != pid must be refused on POSIX without killing sleeper
                if os.name != "nt":
                    active_path.write_text(
                        json.dumps({
                            "run_id": "fake-2",
                            "id": "T001",
                            "agent": "claude",
                            "pid": sleeper.pid,
                            "pgid": os.getpgrp(),
                        }),
                        encoding="utf-8",
                    )
                    refused = runner.cancel_run(repo, "T001")
                    self.assertFalse(refused["cancelled"])
                    self.assertTrue(runner._pid_alive(sleeper.pid))

                # 3. Own PID and PID 1 must never be killed by cancel_run
                for bad_pid in (os.getpid(), 1, 0, -5):
                    active_path.write_text(
                        json.dumps({
                            "run_id": "fake-3",
                            "id": "T001",
                            "agent": "claude",
                            "pid": bad_pid,
                            "pgid": bad_pid,
                        }),
                        encoding="utf-8",
                    )
                    res_bad = runner.cancel_run(repo, "T001")
                    self.assertFalse(res_bad["cancelled"])
            finally:
                sleeper.kill()
                sleeper.wait(timeout=5)

    def test_exclusive_active_claim_blocks_concurrent_execute_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            started_flag = base / "first-started.flag"
            release_flag = base / "first-release.flag"
            script = base / "hold_runner.py"
            script.write_text(
                "import time\n"
                "from pathlib import Path\n"
                "print('FIRST_RUN_STREAMING', flush=True)\n"
                f"Path({started_flag.as_posix()!r}).write_text('ok', encoding='utf-8')\n"
                f"release = Path({release_flag.as_posix()!r})\n"
                "deadline = time.monotonic() + 10.0\n"
                "while not release.exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.02)\n",
                encoding="utf-8",
            )
            cmd = f'{_py_cmd()} "{script.as_posix()}"'
            repo, _wt, cfg, sheet = _init_started_task(base, command=cmd, timeout=30)

            res_holder: dict = {}
            t = threading.Thread(
                target=lambda: res_holder.__setitem__("res", runner.execute_run(repo, cfg, sheet)),
                daemon=True,
            )
            t.start()
            try:
                deadline = time.monotonic() + 8.0
                while not started_flag.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(started_flag.exists())

                # Wait for first log chunk
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if "FIRST_RUN_STREAMING" in runner.read_last_run_log(repo, "T001")["log_tail"]:
                        break
                    time.sleep(0.02)

                # Second concurrent execute_run must fail immediately WITHOUT truncating log!
                with self.assertRaises(AtbError) as ctx:
                    runner.execute_run(repo, cfg, sheet)
                self.assertIn("already active", str(ctx.exception))
                self.assertIn(
                    "FIRST_RUN_STREAMING",
                    runner.read_last_run_log(repo, "T001")["log_tail"],
                )
            finally:
                release_flag.write_text("go", encoding="utf-8")
                t.join(timeout=10.0)

            self.assertEqual(res_holder["res"]["exit_code"], 0)

    def test_post_spawn_oserror_terminates_child_and_cleans_active_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cmd = f'{_py_cmd()} -c "import time; time.sleep(60)"'
            repo, _wt, cfg, sheet = _init_started_task(base, command=cmd, timeout=30)

            spawned_pids: list[int] = []
            real_popen = subprocess.Popen

            def tracking_popen(*args, **kwargs):
                proc = real_popen(*args, **kwargs)
                if kwargs.get("start_new_session") or kwargs.get("creationflags"):
                    spawned_pids.append(proc.pid)
                return proc

            with (
                mock.patch.object(runner.subprocess, "Popen", side_effect=tracking_popen),
                mock.patch.object(runner, "_write_json_atomic", side_effect=OSError("disk full")),
            ):
                with self.assertRaises(OSError):
                    runner.execute_run(repo, cfg, sheet)

            self.assertEqual(len(spawned_pids), 1)
            deadline = time.monotonic() + 3.0
            while runner._pid_alive(spawned_pids[0]) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(runner._pid_alive(spawned_pids[0]), "post-spawn OSError leaked child process")
            self.assertFalse((runner.agent_runs_dir(repo) / "T001-active.json").exists())

    def test_execute_run_does_not_hang_on_leaked_grandchild_stdout_or_blocking_pipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            grandchild_pid_file = base / "gc.pid"
            script = base / "spawn_detached_gc.py"
            script.write_text(
                "import os, subprocess, sys\n"
                "from pathlib import Path\n"
                "kw = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kw)\n"
                f"Path({grandchild_pid_file.as_posix()!r}).write_text(str(gc.pid), encoding='utf-8')\n"
                "print('PARENT_EXITED_CLEANLY', flush=True)\n",
                encoding="utf-8",
            )
            cmd = f'{_py_cmd()} "{script.as_posix()}"'
            repo, _wt, cfg, sheet = _init_started_task(base, command=cmd, timeout=15)

            t0 = time.monotonic()
            res = runner.execute_run(repo, cfg, sheet, timeout=15)
            elapsed = time.monotonic() - t0
            try:
                self.assertEqual(res["exit_code"], 0)
                self.assertIn("PARENT_EXITED_CLEANLY", res["output_tail"])
                self.assertLess(elapsed, 5.0, f"execute_run hung on leaked grandchild pipe ({elapsed:.2f}s)")
            finally:
                if grandchild_pid_file.is_file():
                    gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
                    try:
                        if os.name == "nt":
                            subprocess.run(["taskkill", "/F", "/PID", str(gc_pid)], check=False)
                        else:
                            os.kill(gc_pid, 9)
                    except OSError:
                        pass

    def test_windows_creation_filetime_uses_both_words_and_closes_handle(self) -> None:
        import ctypes

        kernel = mock.Mock()
        handle = 2**34 + 13
        kernel.OpenProcess.return_value = handle
        kernel.WaitForSingleObject.side_effect = [258, 0]

        def get_times(process, created, *unused):
            self.assertEqual(process, handle)
            created.dwHighDateTime = 2
            created.dwLowDateTime = 3
            return True

        kernel.GetProcessTimes.side_effect = get_times
        with mock.patch.object(ctypes, "WinDLL", return_value=kernel, create=True):
            self.assertEqual(runner._windows_process_start(42424), str((2 << 32) | 3))
            self.assertIsNone(runner._windows_process_start(42424))
        self.assertEqual(kernel.CloseHandle.call_args_list, [mock.call(handle)] * 2)

    def test_windows_cancel_reports_false_when_taskkill_fails_and_pid_stays_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            active = runner._active_path(repo, "T001")
            active.parent.mkdir(parents=True)
            record = {
                "run_id": "win-1", "task_id": "T001", "id": "T001",
                "pid": 42424, "pgid": 42424, "proc_start": "133700000012345678",
            }
            # Mock the runner platform only. The directory lock is native.
            with (
                mock.patch.object(runner, "os", wraps=os) as platform,
                mock.patch.object(runner, "_windows_process_start") as start,
                mock.patch.object(runner.subprocess, "run") as taskkill,
            ):
                platform.name = "nt"
                start.return_value = record["proc_start"]
                for stale in (None, "133700000012345677"):
                    active.write_text(json.dumps({**record, "proc_start": stale}), encoding="utf-8")
                    refused = runner.cancel_run(repo, "T001")
                    self.assertFalse(refused["cancelled"])
                    taskkill.assert_not_called()
                active.write_text(json.dumps(record), encoding="utf-8")
                taskkill.return_value = subprocess.CompletedProcess(["taskkill"], 1)
                res_fail = runner.cancel_run(repo, "T001")
                self.assertFalse(res_fail["cancelled"])
                self.assertTrue(res_fail["was_running"])
                self.assertIn("failed to terminate", res_fail["error"])
                self.assertEqual(taskkill.call_count, 1)

                def successful_taskkill(*args, **kwargs):
                    start.return_value = None  # Process exit confirmed after taskkill.
                    return subprocess.CompletedProcess(["taskkill"], 0)

                taskkill.side_effect = successful_taskkill
                res_ok = runner.cancel_run(repo, "T001")
                self.assertTrue(res_ok["cancelled"])
                self.assertTrue(res_ok["was_running"])
                self.assertEqual(taskkill.call_count, 2)

    @unittest.skipIf(os.name == "nt", "POSIX ps identity")
    def test_cancel_requires_exact_live_marker_even_with_restricted_proc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            active = runner._active_path(repo, "T001")
            active.parent.mkdir(parents=True)
            pid = os.getpid() + 100
            uid = os.getuid()
            start = "Fri Dec 25 14:03:10 2026"
            run_id = "synthetic_123"
            marker = f"atb-run-{run_id}"
            record = {
                "run_id": run_id, "task_id": "T001", "id": "T001", "pid": pid,
                "pgid": pid, "proc_uid": uid, "proc_start": start, "state": "running",
                "proc_marker": marker, "proc_args": f"/bin/sh -c sleep 60 {marker}",
            }
            active.write_text(json.dumps(record), encoding="utf-8")
            with (
                mock.patch.object(runner, "_pid_alive", return_value=True),
                mock.patch.object(os, "getpgid", return_value=pid),
                mock.patch.object(os, "killpg", side_effect=PermissionError) as killpg,
                mock.patch.object(os, "kill", side_effect=PermissionError) as kill,
                mock.patch.object(runner.subprocess, "run") as ps,
                mock.patch.object(Path, "read_bytes", side_effect=PermissionError) as environ,
            ):
                for platform in ("darwin", "linux"):
                    with mock.patch.object(sys, "platform", platform):
                        for args in ("/bin/sleep 60", f"sleep 60 {marker}x", f"sleep 60 x{marker}"):
                            with self.subTest(platform=platform, args=args):
                                ps.return_value = subprocess.CompletedProcess(
                                    ["ps"], 0, f"{uid} {start} {args}\n"
                                )
                                result = runner.cancel_run(repo, "T001")
                                self.assertFalse(result["cancelled"])
                                self.assertIn("identity marker mismatch", result["error"])
                                self.assertFalse(runner._cancel_flag_path(repo, "T001", run_id).exists())
                        ps.return_value.stdout = f"{uid} {start} /bin/sh -c sleep 60 {marker}\n"
                        self.assertIsNone(runner._verify_runner_process(pid, record, "T001"))
                environ.assert_called_once_with()
                killpg.assert_not_called()
                kill.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX ps identity")
    def test_unrelated_group_leader_and_unverifiable_ps_never_signalled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            active = runner._active_path(repo, "T001")
            active.parent.mkdir(parents=True)
            pid = os.getpid() + 100
            uid = os.getuid()
            start = "Mon Jan  1 01:02:03 2024"
            record = {
                "run_id": "run-1", "task_id": "T001", "id": "T001", "pid": pid,
                "pgid": pid, "proc_uid": uid, "proc_start": start,
            }
            with (
                mock.patch.object(runner, "_pid_alive", return_value=True) as alive,
                mock.patch.object(os, "getpgid", return_value=pid),
                mock.patch.object(runner.subprocess, "run") as ps,
                mock.patch.object(runner, "_terminate_process_group") as terminate,
            ):
                args = "/bin/sh -c sleep  60 atb-run-run-1"
                ps.return_value = subprocess.CompletedProcess(["ps"], 0, f"  {uid} {start}   {args}\n")
                self.assertEqual(runner._process_identity(pid), {
                    "proc_uid": uid, "proc_start": "Mon Jan 1 01:02:03 2024",
                    "proc_args": args,
                })
                ps.assert_called_once()
                self.assertIn("uid=,lstart=,args=", ps.call_args.args[0])
                self.assertEqual(ps.call_args.kwargs["env"]["TZ"], "UTC")
                for change in (
                    {"run_id": ""}, {"run_id": "../bad"}, {"task_id": "T002"},
                    {"id": "T002"}, {"pgid": pid + 1}, {"proc_start": None},
                    {"proc_uid": None}, {"proc_uid": uid + 1}, {"proc_start": start + "0"},
                ):
                    with self.subTest(change=change):
                        active.write_text(json.dumps({**record, **change}), encoding="utf-8")
                        refused = runner.cancel_run(repo, "T001")
                        self.assertFalse(refused["cancelled"])
                        self.assertIn("error", refused)
                active.write_text(json.dumps(record), encoding="utf-8")
                with (
                    mock.patch.object(sys, "platform", "linux"),
                    mock.patch.object(Path, "read_bytes") as environ,
                ):
                    for env in (
                        b"ATB_RUN_ID=other\0ATB_TASK_ID=T001\0",
                        b"ATB_RUN_ID=run-1\0ATB_TASK_ID=T002\0",
                    ):
                        environ.return_value = env
                        mismatch = runner.cancel_run(repo, "T001")
                        self.assertIn("environment mismatch", mismatch["error"])
                    environ.return_value = b"ATB_RUN_ID=run-1\0ATB_TASK_ID=T001\0"
                    self.assertIsNone(runner._verify_runner_process(pid, record, "T001"))
                ps.return_value = subprocess.CompletedProcess(["ps"], 1, "")
                self.assertFalse(runner.cancel_run(repo, "T001")["cancelled"])
                alive.side_effect = [True, False]  # PID exited during ps.
                self.assertFalse(runner.cancel_run(repo, "T001")["was_running"])
                self.assertFalse(active.exists())
                self.assertFalse(list(active.parent.glob("*.cancel")))
                terminate.assert_not_called()

    def test_cancel_marker_failure_never_signals_starting_or_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            active = runner._active_path(repo, "T001")
            active.parent.mkdir(parents=True)
            for pid in (None, os.getpid() + 100):
                record = {
                    "run_id": "run-1", "id": "T001", "task_id": "T001",
                    "state": "starting" if pid is None else "running",
                    "launcher_pid": os.getpid(), "pid": pid, "pgid": pid,
                }
                active.write_text(json.dumps(record), encoding="utf-8")
                with (
                    self.subTest(pid=pid),
                    mock.patch.object(runner, "_pid_alive", return_value=True),
                    mock.patch.object(runner, "_verify_runner_process", return_value=None),
                    mock.patch.object(Path, "write_text", side_effect=OSError("disk full")),
                    mock.patch.object(runner, "_terminate_process_group") as terminate,
                ):
                    result = runner.cancel_run(repo, "T001")
                    self.assertFalse(result["cancelled"])
                    self.assertIn("disk full", result["error"])
                    terminate.assert_not_called()

    def test_stale_claim_recovery_has_one_winner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            active = Path(tmp) / "T001-active.json"
            active.write_text(json.dumps({"run_id": "stale", "pid": -1}), encoding="utf-8")
            real_lock = runner.storage._directory_lock
            real_live = runner._active_record_is_live
            inspecting = threading.Event()
            second_at_lock = threading.Event()

            @contextlib.contextmanager
            def observed_lock(directory):
                if inspecting.is_set():
                    second_at_lock.set()
                with real_lock(directory):
                    yield

            def inspect(data):
                if data["run_id"] == "stale":
                    inspecting.set()
                    self.assertTrue(second_at_lock.wait(5))
                return real_live(data)

            def claim(run_id):
                runner._claim_active_file(active, {
                    "run_id": run_id, "pid": None, "state": "starting",
                    "launcher_pid": os.getpid(),
                }, "T001")

            with (
                mock.patch.object(runner.storage, "_directory_lock", observed_lock),
                mock.patch.object(runner, "_active_record_is_live", inspect),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                first = pool.submit(claim, "first")
                self.assertTrue(inspecting.wait(5))
                second = pool.submit(claim, "second")
                first.result(timeout=6)
                with self.assertRaisesRegex(AtbError, "already active"):
                    second.result(timeout=6)
            self.assertEqual(json.loads(active.read_text(encoding="utf-8"))["run_id"], "first")

    def test_exception_after_shell_exit_still_terminates_surviving_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, cfg, sheet = _init_started_task(Path(tmp), command="fake")
            proc = mock.Mock(pid=42424, stdout=None, returncode=0)
            proc.poll.return_value = 0
            with (
                mock.patch.object(runner, "subprocess", wraps=subprocess, Popen=mock.Mock(return_value=proc)),
                mock.patch.object(runner, "_process_identity", return_value={}),
                mock.patch.object(runner, "_write_json_atomic", side_effect=OSError("disk full")),
                mock.patch.object(runner, "_terminate_process_group", return_value=False) as kill,
                self.assertRaisesRegex(OSError, "disk full") as raised,
            ):
                runner.execute_run(repo, cfg, sheet)
            kill.assert_called_once_with(proc.pid, proc.pid, proc=proc)
            self.assertIn("failed to terminate", raised.exception.__notes__[0])

    @unittest.skipIf(os.name == "nt", "POSIX group signals")
    def test_terminated_leader_is_not_proof_of_group_exit(self) -> None:
        proc = mock.Mock(pid=42424)
        proc.poll.return_value = 0
        with (
            mock.patch.object(runner, "_pgid_alive", return_value=True),
            mock.patch.object(os, "killpg", side_effect=PermissionError) as kill,
        ):
            self.assertFalse(runner._terminate_process_group(proc.pid, proc.pid, proc=proc))
            kill.assert_called_once_with(proc.pid, runner.signal.SIGTERM)

    def test_linux_zombie_group_does_not_hide_a_live_child(self) -> None:
        with mock.patch.object(subprocess, "run") as ps:
            ps.return_value = subprocess.CompletedProcess(["ps"], 0, " 100 S\n 200 Z\n 200 Z+\n")
            self.assertTrue(runner._linux_group_only_zombies(200))
            ps.return_value.stdout += " 200 S\n"
            self.assertFalse(runner._linux_group_only_zombies(200))

    def test_failed_termination_surfaces_in_timeout_and_cancel_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, cfg, sheet = _init_started_task(Path(tmp), command="fake")
            proc = mock.Mock(pid=os.getpid() + 100, stdout=None, returncode=None)
            proc.poll.return_value = None
            with (
                mock.patch.object(runner, "subprocess", wraps=subprocess, Popen=mock.Mock(return_value=proc)),
                mock.patch.object(runner, "_process_identity", return_value={}),
                mock.patch.object(runner, "_terminate_process_group", return_value=False) as kill,
                mock.patch.object(runner, "_pid_alive", return_value=True),
                mock.patch.object(runner, "_verify_runner_process", return_value=None),
            ):
                timed_out = runner.execute_run(repo, cfg, sheet, timeout=0)
                self.assertTrue(timed_out["timed_out"])
                self.assertEqual(timed_out["exit_code"], 124)
                self.assertFalse(timed_out["cancelled"])
                self.assertIn("failed to terminate", timed_out["error"])
                self.assertIn(timed_out["error"], timed_out["output_tail"])
                self.assertTrue(runner.read_run_status(repo, "T001")["running"])
                result = runner.cancel_run(repo, "T001")
                self.assertFalse(result["cancelled"])
                self.assertIn("failed to terminate", result["error"])
                self.assertEqual(kill.call_count, 2)

    def test_macos_bundled_codex_dir_aligned_between_doctor_and_runner(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX executable shim test")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundled_dir = base / "bundled-bin"
            bundled_dir.mkdir()
            fake_codex = bundled_dir / "codex"
            fake_codex.write_text(
                "#!/bin/sh\necho BUNDLED_CODEX_EXECUTED\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)

            repo, _wt, cfg, sheet = _init_started_task(
                base, agent="codex", command="codex exec - < {prompt_file}", timeout=15
            )
            real_which = runner.shutil.which

            def fake_which(cmd: str, *args, **kwargs):
                if cmd == "codex":
                    return None
                return real_which(cmd, *args, **kwargs)

            with (
                mock.patch.object(runner.shutil, "which", side_effect=fake_which),
                mock.patch.object(runner, "_MACOS_CODEX_FALLBACKS", (fake_codex,)),
                mock.patch.object(doctor, "_MACOS_CODEX_FALLBACKS", (fake_codex,)),
                mock.patch.object(runner.sys, "platform", "darwin"),
            ):
                self.assertEqual(doctor._find_runner_binary("codex"), str(fake_codex))
                self.assertEqual(runner.find_runner_binary("codex"), str(fake_codex))
                res = runner.execute_run(repo, cfg, sheet)
            self.assertEqual(res["exit_code"], 0)
            self.assertIn("BUNDLED_CODEX_EXECUTED", res["output_tail"])


class DiffviewHardeningTests(unittest.TestCase):
    def test_non_ascii_utf8_filename_scope_classification_and_bounded_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, wt, cfg, sheet = _init_started_task(
                base,
                allow=["src/**"],
                deny=["src/中文/机密.py"],
            )
            (wt / "src" / "中文").mkdir(parents=True)
            (wt / "src" / "中文" / "模块.py").write_text("值 = 1\n", encoding="utf-8")
            (wt / "src" / "中文" / "机密.py").write_text("KEY = 'secret'\n", encoding="utf-8")
            (wt / "docs").mkdir(parents=True)
            (wt / "docs" / "越界说明.md").write_text("# 越界\n", encoding="utf-8")
            _git(wt, base, "add", "-A")
            _git(wt, base, "commit", "-qm", "utf8 files")

            payload = diffview.task_diff(repo, cfg, sheet)
            by_path = {entry["path"]: entry for entry in payload["files"]}
            self.assertIn("src/中文/模块.py", by_path)
            self.assertIn("src/中文/机密.py", by_path)
            self.assertIn("docs/越界说明.md", by_path)
            self.assertEqual(by_path["src/中文/模块.py"]["scope"], "ok")
            self.assertEqual(by_path["src/中文/机密.py"]["scope"], "denied")
            self.assertEqual(by_path["docs/越界说明.md"]["scope"], "outside")

            # Streaming bounded read truncates cleanly without loading entire diff
            (wt / "src" / "big.txt").write_text(("A" * 200 + "\n") * 500, encoding="utf-8")
            _git(wt, base, "add", "-A")
            _git(wt, base, "commit", "-qm", "big file")

            bounded = diffview.task_diff(repo, cfg, sheet, max_bytes=2048)
            self.assertTrue(bounded["truncated"])


class AdapterHardeningTests(unittest.TestCase):
    def test_scan_zstd_enforces_byte_cap_and_kills_early(self) -> None:
        killed = False
        read_total = 0

        class _InfiniteStream:
            def read(self, n: int = -1) -> bytes:
                nonlocal read_total
                size = 65536 if n < 0 else n
                read_total += size
                return (b"0123456789\n" * ((size // 11) + 1))[:size]

            def close(self) -> None:
                pass

        class _FakeProc:
            def __init__(self) -> None:
                self.stdout = _InfiniteStream()

            def kill(self) -> None:
                nonlocal killed
                killed = True

            def wait(self) -> int:
                return -9

        with (
            mock.patch("agent_taskboard.adapters.base.shutil.which", return_value="/usr/bin/zstd"),
            mock.patch("agent_taskboard.adapters.base.subprocess.Popen", return_value=_FakeProc()),
        ):
            head, tail = adapter_base.scan_zstd(
                Path("bomb.jsonl.zst"),
                head_limit=64,
                tail_limit=64,
                line_limit=1024,
                max_bytes=128 * 1024,
                on_raw_line=lambda _b: None,
            )

        self.assertTrue(killed, "zstd was not terminated early on byte cap")
        self.assertEqual(read_total, 128 * 1024)
        self.assertEqual(len(head), 64)
        # Early termination never reached EOF, so tail must stay empty (truthful tail)
        self.assertEqual(tail, "")

    def test_scan_zstd_caps_giant_newline_free_line_and_codex_ignores_truncated_prefix(self) -> None:
        # 1. A >1 MiB newline-free line is discarded in O(1) memory while subsequent lines survive
        giant_blob = (b"A" * (1200 * 1024)) + b"\n" + b'{"ok":true}\n'

        class _BlobProc:
            def __init__(self, data: bytes) -> None:
                self.stdout = io.BytesIO(data)

            def kill(self) -> None:
                pass

            def wait(self) -> int:
                return 0

        seen_lines: list[bytes] = []
        with (
            mock.patch("agent_taskboard.adapters.base.shutil.which", return_value="/usr/bin/zstd"),
            mock.patch("agent_taskboard.adapters.base.subprocess.Popen", return_value=_BlobProc(giant_blob)),
        ):
            _head, tail = adapter_base.scan_zstd(
                Path("giant.jsonl.zst"),
                head_limit=64,
                tail_limit=64,
                line_limit=4 * 1024 * 1024,
                on_raw_line=seen_lines.append,
            )

        self.assertEqual(seen_lines, [b'{"ok":true}'])
        self.assertIn('{"ok":true}', tail)

        # 2. Truncated zstd transcript (empty tail from early stop) is NOT cached or reported by CodexAdapter
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day_dir = root / "sessions" / "2026" / "11" / "19"
            day_dir.mkdir(parents=True)
            zst_file = day_dir / "rollout-2026-11-19-trunc.jsonl.zst"
            zst_file.write_bytes(b"placeholder")
            fake_head = json.dumps({
                "type": "session_meta",
                "timestamp": "2026-11-19T09:00:00Z",
                "payload": {
                    "session_id": "trunc-1",
                    "timestamp": "2026-11-19T09:00:00Z",
                    "cwd": "/repo/trunc",
                },
            }) + "\n"
            fake_cache = mock.MagicMock()
            fake_cache.get.return_value = None
            with mock.patch("agent_taskboard.adapters.codex.scan_zstd", return_value=(fake_head, "")):
                sessions = list(
                    CodexAdapter(root=root).sessions(
                        datetime(2026, 1, 1, tzinfo=timezone.utc),
                        cache=fake_cache,
                    )
                )
            self.assertEqual(sessions, [])
            fake_cache.put.assert_not_called()

    def test_cursor_and_windsurf_sqlite_uri_escapes_hash_and_spaces(self) -> None:
        since = datetime(2026, 6, 1, tzinfo=timezone.utc)
        fresh_ms = int(datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)

        with tempfile.TemporaryDirectory() as tmp:
            special_dir = Path(tmp) / "ws #1 special"
            c_ws = special_dir / "cursor" / "workspaceStorage" / "hash#1"
            c_ws.mkdir(parents=True)
            (c_ws / "workspace.json").write_text(
                json.dumps({"folder": "file:///Users/dev/hash-repo"}),
                encoding="utf-8",
            )
            conn = sqlite3.connect(c_ws / "state.vscdb")
            try:
                conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
                conn.execute(
                    "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                    (
                        "composer.composerData",
                        json.dumps({
                            "allComposers": [{
                                "composerId": "hash-comp-1",
                                "name": "Hash path session",
                                "lastUpdatedAt": fresh_ms,
                            }]
                        }),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            c_sessions = list(CursorAdapter(root=special_dir / "cursor").sessions(since))
            self.assertEqual([s.id for s in c_sessions], ["hash-comp-1"])

            w_ws = special_dir / "windsurf" / "User" / "workspaceStorage" / "hash#2"
            w_ws.mkdir(parents=True)
            (w_ws / "workspace.json").write_text(
                json.dumps({"folder": "file:///Users/dev/hash-ws-repo"}),
                encoding="utf-8",
            )
            conn = sqlite3.connect(w_ws / "state.vscdb")
            try:
                conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
                conn.execute(
                    "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                    (
                        "windsurf.cascadeData",
                        json.dumps({
                            "cascades": [{
                                "cascadeId": "hash-cascade-1",
                                "name": "Hash path cascade",
                                "lastUpdatedAt": fresh_ms,
                            }]
                        }),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            w_sessions = list(WindsurfAdapter(root=special_dir / "windsurf").sessions(since))
            self.assertEqual([s.id for s in w_sessions], ["hash-cascade-1"])

    def test_codex_windows_path_fallback_and_vanished_file_resilience(self) -> None:
        adapter = CodexAdapter()
        # Simulate a truncated session_meta line (incomplete JSON because base instructions exceed head window)
        truncated_head = (
            '{"type":"session_meta","payload":{"session_id":"win-001",'
            '"timestamp":"2026-11-19T09:00:00Z",'
            '"cwd":"C:\\\\Users\\\\dev\\\\my \\"repo\\"",'
            '"originator":"codex-cli","instructions":"' + ("x" * 2048)
        )
        meta = adapter._session_meta(truncated_head)
        self.assertEqual(meta["session_id"], "win-001")
        self.assertEqual(meta["cwd"], 'C:\\Users\\dev\\my "repo"')
        self.assertEqual(meta["originator"], "codex-cli")

        # Vanished rollout file between rglob and stat/open must NOT abort sibling sessions
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day_dir = root / "sessions" / "2026" / "11" / "19"
            day_dir.mkdir(parents=True)
            vanished = day_dir / "rollout-2026-11-19-a.jsonl"
            valid = day_dir / "rollout-2026-11-19-b.jsonl"
            vanished.write_text("", encoding="utf-8")
            valid.write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "timestamp": "2026-11-19T09:00:00Z",
                        "payload": {
                            "session_id": "surviving-1",
                            "timestamp": "2026-11-19T09:00:00Z",
                            "cwd": "/repo/ok",
                        },
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "type": "response_item",
                        "timestamp": "2026-11-19T09:05:00Z",
                        "payload": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Done"}],
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            orig_stat = Path.stat

            def flaky_stat(self_path: Path, *args, **kwargs):
                if self_path == vanished:
                    raise FileNotFoundError("rotated away")
                return orig_stat(self_path, *args, **kwargs)

            with mock.patch.object(Path, "stat", autospec=True, side_effect=flaky_stat):
                sessions = list(
                    CodexAdapter(root=root).sessions(datetime(2026, 1, 1, tzinfo=timezone.utc))
                )
            self.assertEqual([s.id for s in sessions], ["surviving-1"])

    def test_cursor_and_windsurf_wal_and_shm_mtime_detection(self) -> None:
        since = datetime(2026, 6, 1, tzinfo=timezone.utc)
        old_ts = datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp()
        fresh_ts = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc).timestamp()
        fresh_ms = int(fresh_ts * 1000)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Cursor: state.vscdb is old, state.vscdb-wal is fresh
            c_ws = root / "cursor" / "workspaceStorage" / "ws1"
            c_ws.mkdir(parents=True)
            (c_ws / "workspace.json").write_text(
                json.dumps({"folder": "file:///Users/dev/cursor-wal-repo"}),
                encoding="utf-8",
            )
            c_db = c_ws / "state.vscdb"
            conn = sqlite3.connect(c_db)
            try:
                conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
                conn.execute(
                    "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                    (
                        "composer.composerData",
                        json.dumps(
                            {
                                "allComposers": [
                                    {
                                        "composerId": "wal-comp-1",
                                        "name": "WAL active session",
                                        "lastUpdatedAt": fresh_ms,
                                    }
                                ]
                            }
                        ),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
            os.utime(c_db, (old_ts, old_ts))
            c_wal = c_db.with_name(c_db.name + "-wal")
            c_wal.write_bytes(b"")
            os.utime(c_wal, (fresh_ts, fresh_ts))

            c_sessions = list(CursorAdapter(root=root / "cursor").sessions(since))
            self.assertEqual([s.id for s in c_sessions], ["wal-comp-1"])

            # Windsurf: state.vscdb is old, state.vscdb-shm is fresh
            w_ws = root / "windsurf" / "User" / "workspaceStorage" / "ws1"
            w_ws.mkdir(parents=True)
            (w_ws / "workspace.json").write_text(
                json.dumps({"folder": "file:///Users/dev/windsurf-shm-repo"}),
                encoding="utf-8",
            )
            w_db = w_ws / "state.vscdb"
            conn = sqlite3.connect(w_db)
            try:
                conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
                conn.execute(
                    "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                    (
                        "windsurf.cascadeData",
                        json.dumps(
                            {
                                "cascades": [
                                    {
                                        "cascadeId": "shm-cascade-1",
                                        "name": "SHM active session",
                                        "lastUpdatedAt": fresh_ms,
                                    }
                                ]
                            }
                        ),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
            os.utime(w_db, (old_ts, old_ts))
            w_shm = w_db.with_name(w_db.name + "-shm")
            w_shm.write_bytes(b"")
            os.utime(w_shm, (fresh_ts, fresh_ts))

            w_sessions = list(WindsurfAdapter(root=root / "windsurf").sessions(since))
            self.assertEqual([s.id for s in w_sessions], ["shm-cascade-1"])


class TopTuiPinnedSelectionTests(unittest.TestCase):
    def test_run_top_pins_selection_by_task_id_across_resort_and_removal(self) -> None:
        def _make_snap(statuses: list[tuple[str, str]]) -> dict:
            tasks = [
                {
                    "id": tid,
                    "status": st,
                    "agent": "claude",
                    "title": f"Task {tid}",
                    "branch": f"claude/{tid}",
                    "ahead": 1,
                    "behind": 0,
                    "changed_files": 1,
                    "violations": 0,
                    "dirty": 0,
                    "idle_seconds": 10,
                    "last_test": "ok",
                    "ready": True,
                    "blockers": [],
                    "stale": False,
                }
                for tid, st in statuses
            ]
            return {
                "repo_name": "pin-repo",
                "target": "main",
                "upstream": {"target": "main", "upstream": None, "ahead": 0, "behind": 0},
                "summary": {"todo": 0, "doing": 0, "review": 0, "rework": 0, "done": 0, "dropped": 0},
                "tasks": tasks,
                "conflicts": {"conflicts": [], "drift": []},
                "notes_by_id": {},
                "generated_at": "12:00:00",
            }

        # Frame 0: sorted order is [T001(review), T002(doing), T003(todo)]
        # User presses 'j' -> selects T002 (idx 1)
        # User presses 'r' -> snap2: T002 becomes done -> sorted order is [T001(review), T003(review), T002(done)]
        #   Selection MUST follow T002 to idx 2!
        # User presses 'r' -> snap3: T002 removed -> sorted order is [T001(review), T003(review)]
        #   Selection MUST clamp cleanly to idx 1 without crashing!
        snapshots = iter(
            [
                _make_snap([("T001", "review"), ("T002", "doing"), ("T003", "todo")]),
                _make_snap([("T001", "review"), ("T003", "review"), ("T002", "done")]),
                _make_snap([("T001", "review"), ("T003", "review")]),
            ]
        )
        keys = iter(["j", "R", "R", "q"])
        seen_selections: list[tuple[int, str | None]] = []
        orig_render = top_tui.render_frame

        def spy_render(snap, **kwargs):
            ordered = top_tui._sort_tasks(snap.get("tasks") or [], stale_only=kwargs.get("stale_only", False))
            idx = kwargs["selected_idx"]
            tid = ordered[idx]["id"] if ordered else None
            seen_selections.append((idx, tid))
            return orig_render(snap, **kwargs)

        class _FakeTty(io.StringIO):
            def isatty(self) -> bool:
                return True

            def fileno(self) -> int:
                return 0

        patches = [
            mock.patch.object(sys, "stdout", _FakeTty()),
            mock.patch.object(sys, "stdin", _FakeTty()),
            mock.patch.object(top_tui, "collect_snapshot", side_effect=lambda *_a, **_kw: next(snapshots)),
            mock.patch.object(top_tui, "render_frame", side_effect=spy_render),
            mock.patch.object(top_tui, "_read_key_posix", side_effect=lambda _t: next(keys)),
            mock.patch.object(top_tui, "_read_key_windows", side_effect=lambda _t: next(keys)),
        ]
        if os.name != "nt":
            import termios
            import tty

            patches.extend(
                [
                    mock.patch.object(termios, "tcgetattr", return_value=[]),
                    mock.patch.object(termios, "tcsetattr"),
                    mock.patch.object(tty, "setcbreak"),
                ]
            )

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            rc = top_tui.run_top(Path("/tmp/fake"), config.Config(), interval=60.0, color=False)

        self.assertEqual(rc, 0)
        self.assertEqual(
            seen_selections,
            [
                (0, "T001"),  # initial
                (1, "T002"),  # after 'j'
                (2, "T002"),  # after 'r' -> T002 moved from doing(1) to done(2) and stayed selected!
                (1, "T003"),  # after 'r' -> T002 vanished, clamped cleanly to idx 1 (T003)
            ],
        )


if __name__ == "__main__":
    unittest.main()
