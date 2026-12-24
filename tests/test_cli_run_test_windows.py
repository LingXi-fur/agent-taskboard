"""Unit tests for Windows-safe test command tokenization and ``cli._run_test``."""

from __future__ import annotations

import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import cli


class SplitTestCommandWindowsTests(unittest.TestCase):
    def test_unquoted_windows_backslash_path(self) -> None:
        cmd = r"C:\Users\dev\.venv\Scripts\python.exe -m pytest"
        self.assertEqual(
            cli._split_test_command(cmd, is_windows=True),
            [r"C:\Users\dev\.venv\Scripts\python.exe", "-m", "pytest"],
        )

    def test_quoted_windows_path_with_spaces(self) -> None:
        cmd = r'"C:\Program Files\Python313\python.exe" -m unittest discover -s tests'
        self.assertEqual(
            cli._split_test_command(cmd, is_windows=True),
            [
                r"C:\Program Files\Python313\python.exe",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
            ],
        )

    def test_inline_python_with_inner_single_quotes(self) -> None:
        cmd = (
            r'"C:\Python313\python.exe" -c '
            "\"from pathlib import Path; Path('x/y').write_text('ran')\""
        )
        self.assertEqual(
            cli._split_test_command(cmd, is_windows=True),
            [
                r"C:\Python313\python.exe",
                "-c",
                "from pathlib import Path; Path('x/y').write_text('ran')",
            ],
        )

    def test_escaped_double_quotes_inside_double_quotes(self) -> None:
        self.assertEqual(
            cli._split_test_command(r'python -c "print(\"hi\")"', is_windows=True),
            ["python", "-c", 'print("hi")'],
        )
        self.assertEqual(
            cli._split_test_command(
                r'python -c "print(\"hello world\")"', is_windows=True
            ),
            ["python", "-c", 'print("hello world")'],
        )

    def test_forward_slash_windows_path(self) -> None:
        self.assertEqual(
            cli._split_test_command(
                r'"C:/Python313/python.exe" -c pass', is_windows=True
            ),
            ["C:/Python313/python.exe", "-c", "pass"],
        )

    def test_single_quoted_argument(self) -> None:
        self.assertEqual(
            cli._split_test_command(r"python -c 'pass'", is_windows=True),
            ["python", "-c", "pass"],
        )
        self.assertEqual(
            cli._split_test_command(
                r"""python -c 'print("C:\Users\dev")'""", is_windows=True
            ),
            ["python", "-c", r'print("C:\Users\dev")'],
        )

    def test_pytest_keyword_and_embedded_quoted_flag(self) -> None:
        self.assertEqual(
            cli._split_test_command(
                r'python -m pytest -k "test_a or test_b"', is_windows=True
            ),
            ["python", "-m", "pytest", "-k", "test_a or test_b"],
        )
        self.assertEqual(
            cli._split_test_command(
                r'python -m pytest --rootdir="C:\My Repo\app"', is_windows=True
            ),
            ["python", "-m", "pytest", r"--rootdir=C:\My Repo\app"],
        )

    def test_unc_path_and_trailing_escaped_backslash(self) -> None:
        self.assertEqual(
            cli._split_test_command(
                r'"\\server\share\python.exe" -m pytest', is_windows=True
            ),
            [r"\\server\share\python.exe", "-m", "pytest"],
        )
        self.assertEqual(
            cli._split_test_command(r'"C:\Program Files\\" -v', is_windows=True),
            ["C:\\Program Files\\", "-v"],
        )

    def test_empty_and_whitespace_strings(self) -> None:
        self.assertEqual(cli._split_test_command("", is_windows=True), [])
        self.assertEqual(cli._split_test_command("   \t\r\n  ", is_windows=True), [])
        self.assertEqual(
            cli._split_test_command('python -c ""', is_windows=True),
            ["python", "-c", ""],
        )
        self.assertEqual(
            cli._split_test_command("python -c ''", is_windows=True),
            ["python", "-c", ""],
        )

    def test_windows_roundtrip_with_list2cmdline(self) -> None:
        cases = [
            [r"C:\Users\dev\.venv\Scripts\python.exe", "-m", "pytest"],
            [
                r"C:\Program Files\Python313\python.exe",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
            ],
            [
                r"C:\Python313\python.exe",
                "-c",
                "from pathlib import Path; Path('x/y').write_text('ran')",
            ],
            ["python", "-c", 'print("hi")'],
            ["python", "-c", 'print("hello world")'],
            [r"\\server\share\python.exe", "-c", "pass"],
            ["C:\\Program Files\\", "-v"],
            ["python", "-c", ""],
        ]
        for argv in cases:
            cmd = subprocess.list2cmdline(argv)
            self.assertEqual(
                cli._split_test_command(cmd, is_windows=True),
                argv,
                msg=f"Failed round-trip for {cmd!r}",
            )

    def test_unbalanced_quotes_raise_value_error(self) -> None:
        for bad in (
            'python -c "unterminated',
            "python -c 'unterminated",
            r'python -c "trailing\"',
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad!r}"):
                cli._split_test_command(bad, is_windows=True)

    def test_posix_mode_preserves_shlex_behavior_verbatim(self) -> None:
        cases = [
            "python3 -m pytest -k 'test_a or test_b'",
            r'python3 -c "print(\"hi\")"',
            r"/usr/local/bin/python\ 3 -m unittest",
            "pytest --opt='foo bar' --flag=\"baz qux\"",
            "",
            "   \t\n  ",
        ]
        for cmd in cases:
            self.assertEqual(
                cli._split_test_command(cmd, is_windows=False),
                shlex.split(cmd, posix=True),
                msg=f"POSIX mismatch for {cmd!r}",
            )

    def test_default_is_windows_follows_os_name(self) -> None:
        cmd = r"C:\Users\dev\.venv\Scripts\python.exe -m pytest"
        with mock.patch.object(cli.os, "name", "nt"):
            self.assertEqual(
                cli._split_test_command(cmd),
                [r"C:\Users\dev\.venv\Scripts\python.exe", "-m", "pytest"],
            )
        with mock.patch.object(cli.os, "name", "posix"):
            self.assertEqual(
                cli._split_test_command(cmd),
                shlex.split(cmd, posix=True),
            )


class RunTestCommandTests(unittest.TestCase):
    def test_run_test_unbalanced_quote_returns_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory(prefix="atb-run-test-") as td:
            worktree = Path(td)
            for os_name in ("posix", "nt"):
                with mock.patch.object(cli.os, "name", os_name):
                    result = cli._run_test(
                        'python -c "unterminated', worktree, timeout=10
                    )
                self.assertEqual(result["exit_code"], 2)
                self.assertEqual(result["duration"], 0.0)
                self.assertIn("invalid test command:", result["output"])

    def test_run_test_empty_command_returns_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory(prefix="atb-run-test-") as td:
            result = cli._run_test("   ", Path(td), timeout=10)
            self.assertEqual(result["exit_code"], 2)
            self.assertEqual(result["duration"], 0.0)
            self.assertEqual(result["output"], "(empty test command)")

    def test_run_test_with_real_python_executable_succeeds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="atb-run-test-") as td:
            worktree = Path(td)
            sentinel = worktree / "sentinel.txt"
            cmd = (
                f'"{sys.executable}" -c '
                f'"from pathlib import Path; '
                f'Path({sentinel.as_posix()!r}).write_text(\'ok\', encoding=\'utf-8\'); '
                f'print(\'hello\')"'
            )
            result = cli._run_test(cmd, worktree, timeout=30)
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(result["output"].strip(), "hello")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "ok")


if __name__ == "__main__":
    unittest.main()
