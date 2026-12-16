"""T068: cross-platform path helpers for recorded tool data."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

from agent_taskboard import paths, sessions
from agent_taskboard.adapters import gemini_cli
from agent_taskboard.adapters.base import Session, SessionEvent


class PathsHelperTests(unittest.TestCase):
    def test_is_abs_any_both_platforms(self):
        for value in (
            str(PureWindowsPath(r"C:\x")),
            "c:/x",
            str(PureWindowsPath(r"\\server\share\x")),
            str(PurePosixPath("/workspace/x")),
        ):
            with self.subTest(value=value):
                self.assertTrue(paths.is_abs_any(value))
        for value in (
            str(PurePosixPath("relative/x")),
            str(PureWindowsPath(r"relative\x")),
            "x",
            "",
            "../x",
        ):
            with self.subTest(value=value):
                self.assertFalse(paths.is_abs_any(value))

    def test_is_host_abs_matches_host_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(paths.is_host_abs(str(Path(tmp).resolve())))
        self.assertFalse(paths.is_host_abs(""))
        self.assertFalse(paths.is_host_abs("relative/x"))
        foreign = (
            str(PurePosixPath("/workspace/x"))
            if os.name == "nt"
            else str(PureWindowsPath(r"C:\x"))
        )
        self.assertFalse(paths.is_host_abs(foreign))

    def test_basename_any_both_platforms(self):
        cases = {
            str(PureWindowsPath(r"C:\work\proj")): "proj",
            "c:/work/proj/": "proj",
            str(PureWindowsPath(r"\\server\share\proj")): "proj",
            str(PurePosixPath("/workspace/proj")): "proj",
            "rel/proj": "proj",
            "": "",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(expected, paths.basename_any(value))

    def test_parent_any_both_platforms(self):
        self.assertEqual(
            str(PureWindowsPath(r"C:\work")),
            paths.parent_any(str(PureWindowsPath(r"C:\work\proj"))),
        )
        self.assertEqual(
            str(PureWindowsPath(r"\\server\share")),
            paths.parent_any(str(PureWindowsPath(r"\\server\share\proj"))),
        )
        self.assertEqual(
            str(PurePosixPath("/workspace")),
            paths.parent_any(str(PurePosixPath("/workspace/proj"))),
        )
        self.assertEqual("", paths.parent_any(""))

    def test_gemini_projects_load_and_windows_basename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entries = {
                str(PureWindowsPath(r"C:\work\proj")): "win-alias",
                "c:/work/lower": None,
                str(PureWindowsPath(r"\\server\share\unc_proj")): None,
                str(PurePosixPath("/workspace/demo")): None,
                "relative/ignored": "bad",
            }
            (root / "projects.json").write_text(
                json.dumps({"projects": entries}), encoding="utf-8"
            )
            loaded = gemini_cli._load_projects_map(root)
            self.assertIn(str(PureWindowsPath(r"C:\work\proj")), loaded)
            self.assertIn("c:/work/lower", loaded)
            self.assertIn(str(PureWindowsPath(r"\\server\share\unc_proj")), loaded)
            self.assertIn(str(PurePosixPath("/workspace/demo")), loaded)
            self.assertNotIn("relative/ignored", loaded)

            self.assertEqual(
                str(PureWindowsPath(r"C:\work\proj")),
                gemini_cli._cwd_from_projects("proj", loaded),
            )
            self.assertEqual(
                str(PureWindowsPath(r"\\server\share\unc_proj")),
                gemini_cli._cwd_from_projects("unc_proj", loaded),
            )
            self.assertEqual(
                str(PurePosixPath("/workspace/demo")),
                gemini_cli._cwd_from_projects("demo", loaded),
            )
            self.assertEqual("", gemini_cli._cwd_from_projects("missing", loaded))

    def test_map_session_to_task_skips_foreign_absolute_cwd(self):
        foreign_cwd = (
            str(PurePosixPath("/workspace/repo"))
            if os.name == "nt"
            else str(PureWindowsPath(r"C:\work\repo"))
        )
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp).resolve() / "repo"
            worktree.mkdir()
            session = type("S", (), {"cwd": foreign_cwd, "branch": ""})()
            self.assertIsNone(sessions.map_session_to_task(
                session, [(worktree, "T001")], {}))
            # Foreign cwd still allows branch fallback to match.
            session.branch = "feat/demo"
            self.assertEqual("T001", sessions.map_session_to_task(
                session, [(worktree, "T001")], {"feat/demo": "T001"}))
            session.branch = ""
            session.cwd = "relative/repo"
            self.assertIsNone(sessions.map_session_to_task(
                session, [(worktree, "T001")], {}))
            session.cwd = str(worktree)
            self.assertEqual("T001", sessions.map_session_to_task(
                session, [(worktree, "T001")], {}))

    def test_has_off_repo_evidence_skips_non_host_absolute_paths(self):
        foreign_path = (
            str(PurePosixPath("/workspace/other/app.py"))
            if os.name == "nt"
            else str(PureWindowsPath(r"C:\work\other\app.py"))
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp).resolve()
            session = Session(
                adapter="antigravity",
                id="s1",
                cwd="",
                branch="",
                state="idle",
                started_at=None,
                last_active_at=None,
                events=[SessionEvent(timestamp=None, evidence=f"read_file {foreign_path}")],
            )
            with mock.patch("agent_taskboard.sessions.os.path.exists", return_value=True) as mocked:
                self.assertFalse(
                    sessions.has_off_repo_evidence(
                        session, [repo_root], ignored_roots=[]
                    )
                )
                mocked.assert_not_called()

    def test_evidence_paths_keeps_windows_absolute(self):
        values = list(sessions._evidence_paths(
            r"read_file C:\work\proj\app.py and file:///D:/data/x.py"))
        self.assertIn(r"C:\work\proj\app.py", values)
        self.assertIn("D:/data/x.py", values)

    def test_worktree_hit_matches_windows_drive_letter_case(self):
        worktrees = [
            (PureWindowsPath(r"C:\work\wts\T001"), "T001"),
            (PureWindowsPath(r"C:\work\wts\T0010"), "T0010"),
        ]
        matchers = sessions._prepare_worktrees(worktrees)
        for text, expected in (
            (r"Read C:\work\wts\T0010\a.py", "T0010"),
            (r"Read c:\work\wts\T0010\a.py", "T0010"),
            ("Read c:/work/wts/T001/a.py", "T001"),
            ("Read C:/work/wts/T001/a.py", "T001"),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, sessions._worktree_hit(text, matchers))


if __name__ == "__main__":
    unittest.main()
