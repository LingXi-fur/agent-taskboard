"""T068: cross-platform path helpers for recorded tool data."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_taskboard import paths, sessions
from agent_taskboard.adapters import gemini_cli


class PathsHelperTests(unittest.TestCase):
    def test_is_abs_any_both_platforms(self):
        for value in (
            r"C:\x", "c:/x", r"\\server\share\x", "/workspace/x",
        ):
            with self.subTest(value=value):
                self.assertTrue(paths.is_abs_any(value))
        for value in ("relative/x", "x", "", "../x"):
            with self.subTest(value=value):
                self.assertFalse(paths.is_abs_any(value))

    def test_basename_any_both_platforms(self):
        cases = {
            r"C:\work\proj": "proj",
            "C:/work/proj/": "proj",
            r"\\server\share\proj": "proj",
            "/workspace/proj": "proj",
            "rel/proj": "proj",
            "": "",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(expected, paths.basename_any(value))

    def test_gemini_projects_uses_windows_basename(self):
        mapping = {r"C:\work\proj": "demo"}
        self.assertEqual(r"C:\work\proj", gemini_cli._cwd_from_projects("proj", mapping))
        self.assertEqual("", gemini_cli._cwd_from_projects("missing", mapping))
        # absolute POSIX projects still work
        self.assertEqual("/workspace/demo", gemini_cli._cwd_from_projects(
            "demo", {"/workspace/demo": None}))

    def test_map_session_to_task_skips_foreign_absolute_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp).resolve() / "repo"
            worktree.mkdir()
            session = type("S", (), {"cwd": r"C:\work\repo", "branch": ""})()
            self.assertIsNone(sessions.map_session_to_task(
                session, [(worktree, "T001")], {}))
            session.cwd = "relative/repo"
            self.assertIsNone(sessions.map_session_to_task(
                session, [(worktree, "T001")], {}))
            session.cwd = str(worktree)
            self.assertEqual("T001", sessions.map_session_to_task(
                session, [(worktree, "T001")], {}))

    def test_evidence_paths_keeps_windows_absolute(self):
        values = list(sessions._evidence_paths(
            r"read_file C:\work\proj\app.py and file:///D:/data/x.py"))
        self.assertIn(r"C:\work\proj\app.py".split(" and ")[0], values)
        self.assertTrue(any(v.startswith("D:/") or v.startswith("D:\\") for v in values))


if __name__ == "__main__":
    unittest.main()
