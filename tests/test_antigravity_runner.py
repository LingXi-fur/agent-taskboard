"""Exercise the opt-in Antigravity bridge without a client, network, or account."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import config, gitops, runner, serve, sheet
from agent_taskboard.errors import AtbError


class AntigravityRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "test space"
        self.cfg = config.Config(repo_root=self.root, worktree_root="wts")
        self.wt = config.resolve_worktree_root(self.cfg) / "T001"
        self.root.mkdir()
        for args in (
            ["init", "-q", "-b", "main"],
            ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "--allow-empty", "-qm", "initial"],
            ["worktree", "add", "-qb", "worker/test", str(self.wt)],
        ):
            subprocess.run(["git", *args], cwd=self.root, check=True,
                           env={**gitops.worktree_env(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        self.sheet = sheet.Sheet(
            id="T001", title="Review 中文", agent="antigravity", status="doing",
            branch="worker/test", base="base",
            body="\nKeep this private.\n/usage\n$(echo unsafe)\n",
        )

    def invoke(self, **kwargs):
        return runner.run_agent(self.root, self.cfg, self.sheet, **kwargs)

    def fake_client(self, body):
        """Run a local Python client with the actual agy arguments and stdin."""
        script = self.root / "fake client.py"
        script.write_text(
            "import json, sys, time\n"
            "from pathlib import Path\n"
            "event = sys.stdin.buffer.read().decode('utf-8')\n"
            "Path('request.json').write_text(json.dumps([sys.argv[1:], event]), encoding='utf-8')\n"
            + body, encoding="utf-8",
        )
        argv = runner._agy_argv
        return patch.object(
            runner, "_agy_argv", side_effect=lambda cmd: [sys.executable, str(script), *argv(cmd)]
        )

    def test_presets_stay_opt_in_and_dry_run_never_spawns(self):
        self.sheet.agent = "codex"
        with patch.object(runner.subprocess, "run", side_effect=AssertionError):
            with self.assertRaises(AtbError):
                self.invoke()
            pv = self.invoke(preset="antigravity", dry_run=True)
            self.assertEqual(pv["agent"], "antigravity")
            self.assertEqual(self.sheet.agent, "codex")
            self.assertTrue(pv["command"].startswith("agy "))
            self.assertIn("--mode plan", pv["command"])
            self.assertIn("--input-format stream-json", pv["command"])
            self.assertNotIn("private", pv["command"])
            self.assertNotIn("skip-permissions", pv["command"])
            self.assertFalse(Path(pv["log_file"]).exists())
            with self.assertRaises(AtbError):
                self.invoke(preset="antigravity", cmd_override="echo bypass")
        self.assertEqual(self.cfg.extra, {})
        self.assertEqual(runner.PRESETS["gemini"]["command"].split()[0], "gemini")

    def test_web_preview_displays_input_without_writing_or_running(self):
        self.cfg.extra["runners"] = {"antigravity": runner.PRESETS["antigravity"]}
        configured = serve._payload_runners(self.cfg)["configured"]
        self.assertEqual(configured[0]["protocol"], "agy")
        self.assertNotIn("command", configured[0])
        for started in (False, True):
            self.sheet.branch = "worker/test" if started else ""
            with (
                patch.object(serve._cli(), "_load_task", return_value=self.sheet),
                patch.object(runner.subprocess, "run", side_effect=AssertionError),
                serve.build_server(self.root, port=0, read_only=False) as server,
            ):
                status, preview = serve._action_run_task(
                    server, self.root, self.cfg, "T001", {"dry_run": True, "lang": "zh"},
                )
            self.assertEqual(status, 200)
            self.assertEqual(preview["worktree_exists"], started)
            self.assertIn("$(echo unsafe)", preview["prompt_preview"])
            self.assertNotIn("private", preview["command"])
            self.assertFalse(Path(preview["prompt_file"]).exists())
        local = self.invoke(lang="zh", dry_run=True)
        self.assertEqual(preview["prompt_preview"], Path(local["prompt_file"]).read_text(encoding="utf-8"))

    def test_linked_prompt_and_log_are_not_read_or_overwritten(self):
        store = runner.agent_runs_dir(self.root)
        store.mkdir(parents=True)
        target = self.root / "other"
        target.write_text("private", encoding="utf-8")
        try:
            (store / "T001-prompt.md").symlink_to(target)
            (store / "T001-agent.log").symlink_to(target)
        except OSError:
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(AtbError):
            self.invoke(preset="antigravity", dry_run=True)
        serve._record_runner_error(self.root, self.sheet, AtbError("blocked"))
        self.assertEqual(runner.read_last_run_log(self.root, "T001")["log_tail"], "")
        self.assertEqual(target.read_text(encoding="utf-8"), "private")

    def test_stdin_one_event_only_final_answer_in_logs(self):
        self.cfg.extra = tomllib.loads("""
            [runners.antigravity]
            command = "agy --mode plan --model my-gemini"
            protocol = "agy"
        """)
        stream = "\n".join([
            '{"event":"init","init":{"cwd":"not-for-display"}}',
            '{"event":"step_update","step_update":{"output":"not-for-display"}}',
            '{"event":"result","result":{"status":"SUCCESS","response":"reviewed"}}',
        ])
        with (
            self.fake_client(
                "print('not-for-display', file=sys.stderr)\n"
                "print('private' * 50000)\n"
                f"print({stream!r})\n"
            ),
            patch.object(runner.subprocess, "Popen", wraps=runner.subprocess.Popen) as spawn,
        ):
            reply = self.invoke(lang="zh")
        self.assertEqual(reply["exit_code"], 0)
        launch, = [call for call in spawn.call_args_list if "shell" in call.kwargs]
        self.assertIs(launch.kwargs["shell"], False)
        self.assertEqual(Path(launch.kwargs["cwd"]), self.wt)
        self.assertNotIn("Keep this private", repr(launch.args))
        argv, event = json.loads((self.wt / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(argv, [
            "agy", "--mode", "plan", "--model", "my-gemini",
            "--input-format", "stream-json", "--output-format", "stream-json",
        ])
        self.assertNotIn("private", repr(argv))
        self.assertEqual(len(event.splitlines()), 1)
        obj = json.loads(event)
        self.assertEqual(obj["event"], "user")
        self.assertIn("$(echo unsafe)", obj["message"]["content"])
        self.assertIn("中文", obj["message"]["content"])
        self.assertEqual(Path(reply["log_file"]).read_text(encoding="utf-8"), "reviewed")
        self.assertEqual(reply["output_tail"], "reviewed")
        self.assertNotIn("not-for-display", str(runner.read_last_run_log(self.root, "T001")))

    def test_standalone_running_identity_and_live_cancel(self):
        active_path = runner.agent_runs_dir(self.root) / "T001-active.json"
        ready = self.wt / "ready"
        result = {}

        def launch():
            result.update(self.invoke(preset="antigravity", timeout=30))

        with self.fake_client(
            "print('private step', flush=True)\n"
            "print('private diagnostic', file=sys.stderr, flush=True)\n"
            "Path('ready').touch()\n"
            "time.sleep(60)\n"
        ):
            thread = threading.Thread(target=launch)
            thread.start()
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if ready.exists() and runner.read_run_status(self.root, "T001")["pid"]:
                        break
                    time.sleep(0.02)
                else:
                    self.fail("standalone agy never published a running PID")
                active = json.loads(active_path.read_text(encoding="utf-8"))
                self.assertEqual(active["state"], "running")
                pid = active["pid"]
                self.assertGreater(pid, 1)
                self.assertEqual(active["pgid"], pid)
                self.assertTrue(active["proc_start"])
                if os.name != "nt":
                    self.assertEqual(os.getpgid(pid), pid)
                    marker = f"atb-run-{active['run_id']}"
                    self.assertIn(marker, runner._process_identity(pid)["proc_args"].split())
                self.assertEqual(runner.read_last_run_log(self.root, "T001")["log_tail"], "")
                cancel = runner.cancel_run(self.root, "T001")
                self.assertTrue(cancel["cancelled"], cancel)
                self.assertEqual(cancel["pid"], pid)
            finally:
                with suppress(Exception):
                    runner.cancel_run(self.root, "T001")
                thread.join(timeout=10)
                if thread.is_alive():
                    # Cancellation can itself fail. Allow the run timeout to
                    # finish before the temporary checkout is removed.
                    thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["timed_out"])
        self.assertFalse(active_path.exists())
        self.assertFalse(runner._pid_alive(pid))
        self.assertIn("cancelled", result["output_tail"])
        saved = runner.read_last_run_log(self.root, "T001")
        self.assertNotIn("private step", str(saved))
        self.assertNotIn("private diagnostic", str(saved))

    def test_failure_timeout_or_missing_client_does_not_publish_raw_output(self):
        rc, text = runner._agy_result(
            '{"event":"result","result":{"status":"SUCCESS","response":"private"}}', 7,
        )
        self.assertEqual(rc, 7)
        self.assertNotIn("private", text)
        for data in (
            'not JSON', 'null', '{"event":"result","result":{"status":"FAIL","response":"private"}}',
            '{"event":"result","result":{"status":"SUCCESS","response":""}}',
        ):
            rc, text = runner._agy_result(data, 0)
            self.assertNotEqual(rc, 0)
            self.assertNotIn("private", text)
        with self.fake_client("print('private intermediate data', flush=True)\ntime.sleep(10)\n"):
            reply = self.invoke(preset="antigravity", timeout=1)
            self.assertTrue(reply["timed_out"])
            self.assertEqual(reply["exit_code"], 124)
            self.assertNotIn("private", Path(reply["log_file"]).read_text(encoding="utf-8"))
        with patch.object(runner, "_agy_argv", return_value=[str(self.root / "missing" / "agy")]):
            with self.assertRaisesRegex(AtbError, "on PATH"):
                self.invoke(preset="antigravity")

    def test_wrong_transport_and_malformed_command_rejected(self):
        for command in ("gemini -p", "agy --print 'bad'", "agy {prompt_file}", "agy '"):
            runners, errors = runner.parse_runners({"x": {"command": command, "protocol": "agy"}})
            self.assertEqual(runners, {})
            self.assertTrue(errors)
        _, errors = runner.parse_runners({"x": {"command": "agy", "protocol": "unknown"}})
        self.assertTrue(errors)

    def test_process_override_is_for_single_writable_loopback_only(self):
        for settings in [
            {"read_only": True}, {"read_only": False, "demo": True},
            {"read_only": False, "host": "0.0.0.0"},
            {"read_only": False, "observe": True},
        ]:
            with self.subTest(settings=settings), self.assertRaises(AtbError):
                serve.run(self.root, enable_antigravity=True, **settings)
