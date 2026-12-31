"""Tests for dynamic shell completion and fast ``__complete-ids`` lookup."""

from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_taskboard import cli, completion  # noqa: E402


def _subcommand_names(parser: argparse.ArgumentParser) -> list[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return [name for name in action.choices if not name.startswith("__")]
    return []


def _write_sheet(
    tasks_dir: Path,
    task_id: str,
    status: str,
    title: str,
    *,
    body: str = "\n## 背景\n\nbody\n",
    crlf: bool = False,
    bom: bool = False,
    raw_header: str | None = None,
) -> Path:
    if raw_header is not None:
        text = f"+++\n{raw_header}\n+++\n{body}"
    else:
        escaped_title = title.replace("\\", "\\\\").replace('"', '\\"')
        text = (
            "+++\n"
            f'id = "{task_id}"\n'
            f'title = "{escaped_title}"\n'
            'agent = "codex"\n'
            f'status = "{status}"\n'
            "+++\n"
            f"{body}"
        )
    if crlf:
        text = text.replace("\n", "\r\n")
    if bom:
        text = "\ufeff" + text
    path = tasks_dir / f"{task_id}.md"
    # Bytes, not write_text: text mode on Windows would turn the \r\n above
    # into \r\r\n and test a file no editor ever writes.
    path.write_bytes(text.encode("utf-8"))
    return path


class CompletionGenerationTests(unittest.TestCase):
    def test_all_subcommands_present_in_all_three_shells(self):
        parser = cli.build_parser()
        names = _subcommand_names(parser)
        self.assertIn("completion", names)
        self.assertGreaterEqual(len(names), 20)

        for shell in ("zsh", "bash", "fish"):
            script = completion.generate_completion(shell, parser)
            for name in names:
                with self.subTest(shell=shell, subcommand=name):
                    self.assertIn(name, script)

    def test_dynamic_fake_subcommand_and_option_appear_in_all_shells(self):
        parser = cli.build_parser()
        sub = next(
            a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
        )
        p_fake = sub.add_parser(
            "zfake-report",
            help="synthetic subcommand for dynamic completion test",
        )
        p_fake.add_argument("id", help="task id, e.g. T001")
        p_fake.add_argument(
            "--zfake-copy", action="store_true", help="copy output"
        )
        p_fake.add_argument(
            "--zfake-stale", choices=["soft", "hard"], help="stale mode"
        )

        for shell in ("zsh", "bash", "fish"):
            script = completion.generate_completion(shell, parser)
            with self.subTest(shell=shell):
                self.assertIn("zfake-report", script)
                self.assertIn("zfake-copy", script)
                self.assertIn("zfake-stale", script)
                self.assertIn("soft", script)
                self.assertIn("hard", script)
                # Positional `id` must wire into live task-id completion.
                self.assertIn("complete_ids", script)

    def test_subcommand_without_help_still_appears_dynamically(self):
        parser = cli.build_parser()
        sub = next(
            a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
        )
        sub.add_parser("znohelp-cmd")

        for shell in ("zsh", "bash", "fish"):
            script = completion.generate_completion(shell, parser)
            with self.subTest(shell=shell):
                self.assertIn("znohelp-cmd", script)

    def test_status_filters_wired_in_scripts(self):
        parser = cli.build_parser()
        for shell in ("zsh", "bash", "fish"):
            script = completion.generate_completion(shell, parser)
            with self.subTest(shell=shell):
                # start -> todo only
                self.assertIn("--status todo", script)
                # review / done -> prefer review,doing
                self.assertIn("--status review,doing --fallback", script)
                # live helper invoked
                self.assertIn("__complete-ids", script)

    def test_unsupported_shell_raises(self):
        with self.assertRaises(ValueError):
            completion.generate_completion("unknown", cli.build_parser())


class ShellSyntaxTests(unittest.TestCase):
    def _check_shell_syntax(self, shell: str, check_argv: list[str]) -> None:
        exe = shutil.which(shell)
        if exe is None:
            self.skipTest(f"{shell} is not installed on this machine")
        script = completion.generate_completion(shell, cli.build_parser())
        proc = subprocess.run(
            [exe, *check_argv],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"{shell} syntax check failed:\n{proc.stderr}",
        )

    def test_zsh_syntax(self):
        self._check_shell_syntax("zsh", ["-n"])

    def test_bash_syntax(self):
        self._check_shell_syntax("bash", ["-n"])

    def test_fish_syntax(self):
        self._check_shell_syntax("fish", ["--no-execute"])


class CompleteIdsTests(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _run_atb(self, cwd: Path, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *argv],
            cwd=str(cwd),
            env=self._env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def test_complete_ids_hidden_from_help(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run_atb(Path(tmp), "--help")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("__complete-ids", proc.stdout)
            self.assertNotIn("__complete-ids", proc.stderr)
            self.assertIn("completion", proc.stdout)

    def test_no_taskboard_dir_returns_empty_and_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proc = self._run_atb(tmp_path, "__complete-ids")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, "")

            # Even inside an uninitialized git repo (has .git, no .taskboard/)
            (tmp_path / ".git").mkdir()
            proc = self._run_atb(tmp_path, "__complete-ids", "--status", "todo")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, "")

    def test_nested_git_repo_does_not_inherit_parent_taskboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            _write_sheet(tasks, "T001", "todo", "Parent task")

            # Regular subdirectory finds parent's .taskboard/tasks
            sub = root / "src" / "pkg"
            sub.mkdir(parents=True)
            self.assertEqual(
                completion.complete_task_ids(sub),
                [("T001", "Parent task")],
            )

            # Nested unrelated git repo stops before parent
            nested = root / "other_repo"
            (nested / ".git").mkdir(parents=True)
            self.assertEqual(completion.complete_task_ids(nested), [])

    def test_status_filtering_ordering_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            _write_sheet(tasks, "T001", "done", "Finished task")
            _write_sheet(tasks, "T002", "todo", "Ready to start")
            _write_sheet(tasks, "T010", "todo", "Tenth task")
            _write_sheet(tasks, "T003", "doing", "In progress")
            _write_sheet(tasks, "T004", "review", "Waiting for review")
            _write_sheet(tasks, "T005", "rework", "Needs rework")

            # No filter -> all tasks in natural ID order (T002 before T010)
            all_ids = [tid for tid, _ in completion.complete_task_ids(root)]
            self.assertEqual(
                all_ids, ["T001", "T002", "T003", "T004", "T005", "T010"]
            )

            # start -> todo only
            todo_items = completion.complete_task_ids(root, statuses=["todo"])
            self.assertEqual(
                todo_items,
                [("T002", "Ready to start"), ("T010", "Tenth task")],
            )

            # review / done -> review prioritized ahead of doing
            rev_items = completion.complete_task_ids(
                root, statuses=["review", "doing"], fallback=True
            )
            self.assertEqual(
                rev_items,
                [("T004", "Waiting for review"), ("T003", "In progress")],
            )

            # Strict filter with no matching status -> empty
            self.assertEqual(
                completion.complete_task_ids(root, statuses=["dropped"]),
                [],
            )

            # Fallback when no matching status -> all tasks
            fb_ids = [
                tid
                for tid, _ in completion.complete_task_ids(
                    root, statuses=["dropped"], fallback=True
                )
            ]
            self.assertEqual(
                fb_ids, ["T001", "T002", "T003", "T004", "T005", "T010"]
            )

    def test_complete_ids_stdout_uses_lf_even_on_crlf_platforms(self):
        # Simulate Windows: a text stdout that would translate \n to \r\n.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            _write_sheet(tasks, "T001", "todo", "first")
            _write_sheet(tasks, "T002", "todo", "second")
            raw = io.BytesIO()
            fake = io.TextIOWrapper(raw, encoding="cp1252", newline="\r\n")
            with mock.patch.object(sys, "stdout", fake):
                code = completion.main_complete_ids([], start=root)
                fake.flush()
            self.assertEqual(0, code)
            data = raw.getvalue()
            self.assertIn(b"T001", data)
            self.assertNotIn(b"\r", data)

    def test_cli_complete_ids_formats_and_resilience(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            _write_sheet(tasks, "T001", "todo", "普通标题", bom=True, crlf=True)
            _write_sheet(
                tasks,
                "T002",
                "review",
                'Escaped "quoted" title',
            )
            # Corrupt sheet and non-markdown file must be ignored silently
            (tasks / "T999.md").write_text("not a valid sheet", encoding="utf-8")
            (tasks / "README.txt").write_text("ignore me", encoding="utf-8")

            # Default TSV output (ID\tTITLE)
            proc = self._run_atb(root, "__complete-ids")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                proc.stdout.splitlines(),
                [
                    "T001\t普通标题",
                    'T002\tEscaped "quoted" title',
                ],
            )

            # --plain output (IDs only)
            proc_plain = self._run_atb(root, "__complete-ids", "--plain")
            self.assertEqual(proc_plain.returncode, 0, proc_plain.stderr)
            self.assertEqual(proc_plain.stdout.splitlines(), ["T001", "T002"])

            # --status=todo
            proc_todo = self._run_atb(root, "__complete-ids", "--status=todo")
            self.assertEqual(proc_todo.returncode, 0, proc_todo.stderr)
            self.assertEqual(proc_todo.stdout.splitlines(), ["T001\t普通标题"])

    def test_cli_completion_command_outputs_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            for shell in ("zsh", "bash", "fish"):
                proc = self._run_atb(Path(tmp), "completion", shell)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("__complete-ids", proc.stdout)
                self.assertIn("completion", proc.stdout)

    def test_bash_live_completion_behavior(self):
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash is not installed on this machine")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            _write_sheet(tasks, "T001", "todo", "First")
            _write_sheet(tasks, "T002", "doing", "Second")
            _write_sheet(tasks, "T003", "review", "Third")
            _write_sheet(tasks, "T004", "done", "Fourth")

            atb_bin = root / "atb"
            atb_bin.write_text(
                "#!/bin/sh\n"
                f'PYTHONPATH="{SRC}" exec "{sys.executable}" -m agent_taskboard "$@"\n',
                encoding="utf-8",
            )
            atb_bin.chmod(0o755)

            env = self._env()
            env["PATH"] = f"{root}{os.pathsep}{env.get('PATH', '')}"
            bash_script = (
                'eval "$(atb completion bash)"\n'
                'COMP_WORDS=(atb start ""); COMP_CWORD=2; _atb_completions; echo "start:${COMPREPLY[*]}"\n'
                'COMP_WORDS=(atb review ""); COMP_CWORD=2; _atb_completions; echo "review:${COMPREPLY[*]}"\n'
                'COMP_WORDS=(atb show ""); COMP_CWORD=2; _atb_completions; echo "show:${COMPREPLY[*]}"\n'
                'COMP_WORDS=(atb completion ""); COMP_CWORD=2; _atb_completions; echo "comp:${COMPREPLY[*]}"\n'
            )
            proc = subprocess.run(
                [bash, "-c", bash_script],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = dict(line.split(":", 1) for line in proc.stdout.strip().splitlines())
            self.assertEqual(lines["start"], "T001")
            self.assertEqual(set(lines["review"].split()), {"T002", "T003"})
            self.assertEqual(
                set(lines["show"].split()), {"T001", "T002", "T003", "T004"}
            )
            self.assertEqual(set(lines["comp"].split()), {"zsh", "bash", "fish", "powershell"})

    def test_complete_ids_silent_on_getcwd_oserror(self):
        buf = io.StringIO()
        with mock.patch("agent_taskboard.completion.os.getcwd", side_effect=OSError("deleted cwd")):
            rc = completion.main_complete_ids([], stdout=buf)
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), "")

    def test_special_characters_in_titles_safe_in_zsh_and_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            nasty_title = (
                'a:b [x] (y) \'sq\' "dq" `id` $(touch PWNED) \\back\\slash %s $HOME'
            )
            _write_sheet(tasks, "T001", "todo", nasty_title)
            _write_sheet(tasks, "T002", "review", "中文：冒号\\反斜杠")

            atb_bin = root / "atb"
            atb_bin.write_text(
                "#!/bin/sh\n"
                f'PYTHONPATH="{SRC}" exec "{sys.executable}" -m agent_taskboard "$@"\n',
                encoding="utf-8",
            )
            atb_bin.chmod(0o755)
            env = self._env()
            env["PATH"] = f"{root}{os.pathsep}{env.get('PATH', '')}"

            zsh = shutil.which("zsh")
            if zsh is not None:
                # Must load cleanly even when compinit has not been run.
                zsh_script = (
                    'eval "$(atb completion zsh)"\n'
                    "_describe() {\n"
                    '  local arr_name="${@[-1]}"\n'
                    '  for x in "${(@P)arr_name}"; do print -r -- "$x"; done\n'
                    "}\n"
                    "_atb_complete_ids --status todo\n"
                )
                proc = subprocess.run(
                    [zsh, "-c", zsh_script],
                    cwd=str(root),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                # Backslashes in title must be escaped for zsh _describe.
                self.assertIn("\\\\back\\\\slash", proc.stdout)
                self.assertIn("$(touch PWNED)", proc.stdout)
                self.assertFalse((root / "PWNED").exists())

            bash = shutil.which("bash")
            if bash is not None:
                bash_script = (
                    'eval "$(atb completion bash)"\n'
                    'COMP_WORDS=(atb start ""); COMP_CWORD=2; _atb_completions; echo "${COMPREPLY[*]}"\n'
                )
                proc = subprocess.run(
                    [bash, "-c", bash_script],
                    cwd=str(root),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "T001")
                self.assertFalse((root / "PWNED").exists())


if __name__ == "__main__":
    unittest.main()
