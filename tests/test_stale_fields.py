"""T050: latest activity (files + sessions) and conservative stale rules."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_taskboard import config, stale
from agent_taskboard.sheet import Sheet


class StaleFieldsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.cfg = config.Config(
            worktree_root=str(self.base / "wts"), target="main",
            stale_hours=3,
        )
        self.sheet = Sheet(
            id="T001", title="x", status="doing", agent="gemini",
            branch="gemini/x", allow=["**"], body="",
        )
        self.worktree = self.base / "wts" / "T001"
        self.worktree.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=self.worktree, check=True)
        (self.worktree / "app.py").write_text("ok\n", encoding="utf-8")
        self.now = 1765814400.0  # fixed epoch; no wall-clock dependence
        old = self.now - 4 * 3600
        os.utime(self.worktree / "app.py", (old, old))

    def _fields(self, **kwargs):
        defaults = dict(
            file_ts=None, session_info=None, ahead=None, test_result=None,
            all_paths=["app.py"], now=self.now,
        )
        defaults.update(kwargs)
        return stale.stale_fields(self.sheet, self.cfg, self.base, **defaults)

    def _session(self, end_ago, *, role="assistant", message="done"):
        return {
            "end": datetime.fromtimestamp(
                self.now - end_ago, tz=timezone.utc),
            "last_message": message,
            "last_message_role": role,
        }

    def test_only_file_activity(self):
        result = self._fields(file_ts=self.now - 4 * 3600)
        self.assertTrue(result["stale"])
        self.assertIsNotNone(result["file_activity_at"])
        self.assertIsNone(result["session_activity_at"])

    def test_only_session_activity(self):
        result = self._fields(session_info=self._session(4 * 3600))
        self.assertTrue(result["stale"])
        self.assertIsNone(result["file_activity_at"])
        self.assertIsNotNone(result["session_activity_at"])

    def test_latest_of_file_and_session_wins(self):
        result = self._fields(
            file_ts=self.now - 5 * 3600,
            session_info=self._session(2 * 3600),
        )
        self.assertFalse(result["stale"])
        self.assertIsNotNone(result["file_activity_at"])
        self.assertIsNotNone(result["session_activity_at"])

    def test_threshold_is_strict_and_non_doing_never_stale(self):
        boundary = self._fields(file_ts=self.now - 3 * 3600)
        self.assertFalse(boundary["stale"])
        over = self._fields(file_ts=self.now - 3 * 3600 - 5)
        self.assertTrue(over["stale"])
        self.sheet.status = "review"
        self.assertFalse(self._fields(file_ts=self.now - 9 * 3600)["stale"])

    def test_growing_uncommitted_file_is_not_stale(self):
        wip = self.worktree / "wip.py"
        wip.write_text("new\n", encoding="utf-8")
        recent = self.now - 60
        os.utime(wip, (recent, recent))
        result = self._fields(
            file_ts=self.now - 4 * 3600, all_paths=["app.py", "wip.py"])
        self.assertFalse(result["stale"])

    def test_reason_conflict_markers(self):
        # Markdown underline / separator alone must not trigger conflict marker detection.
        (self.worktree / "app.py").write_text(
            "Title\n=======\nbody\n",
            encoding="utf-8",
        )
        old = self.now - 4 * 3600
        os.utime(self.worktree / "app.py", (old, old))
        no_conflict = self._fields(file_ts=self.now - 4 * 3600)
        self.assertTrue(no_conflict["stale"])
        self.assertIsNone(no_conflict["stale_reason"])

        (self.worktree / "app.py").write_text(
            "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> branch\n",
            encoding="utf-8",
        )
        os.utime(self.worktree / "app.py", (old, old))
        result = self._fields(file_ts=self.now - 4 * 3600)
        self.assertTrue(result["stale"])
        self.assertTrue(result["stale_reason"].startswith(stale.REASON_CONFLICT))

    def test_naive_session_end_treated_as_utc_and_deleted_worktree_safe(self):
        naive_end = datetime.fromtimestamp(
            self.now - 2 * 3600, tz=timezone.utc
        ).replace(tzinfo=None)
        result = self._fields(
            file_ts=self.now - 5 * 3600,
            session_info={"end": naive_end, "last_message": "", "last_message_role": ""},
        )
        self.assertFalse(result["stale"])
        self.assertEqual(
            result["session_activity_at"],
            stale.iso_utc(self.now - 2 * 3600),
        )

        # Deleted worktree must not crash stale_fields or file_activity_at.
        import shutil
        shutil.rmtree(self.worktree)
        self.assertIsNone(stale.file_activity_at(self.sheet, self.cfg, self.base))
        res_missing = self._fields(file_ts=None, session_info=None)
        self.assertFalse(res_missing["stale"])
        self.assertIsNone(res_missing["stale_reason"])

    def test_reason_question_requires_assistant_question(self):
        result = self._fields(
            file_ts=self.now - 4 * 3600,
            session_info=self._session(4 * 3600, message="继续吗？"),
        )
        self.assertEqual(result["stale_reason"], stale.REASON_QUESTION)
        user = self._fields(
            file_ts=self.now - 4 * 3600,
            session_info=self._session(4 * 3600, role="user", message="继续吗？"),
        )
        self.assertIsNone(user["stale_reason"])
        plain = self._fields(
            file_ts=self.now - 4 * 3600,
            session_info=self._session(4 * 3600, message="done."),
        )
        self.assertIsNone(plain["stale_reason"])

    def test_reason_commits_without_check_record(self):
        result = self._fields(file_ts=self.now - 4 * 3600, ahead=2,
                              test_result=None)
        self.assertEqual(result["stale_reason"], stale.REASON_NO_CHECK)
        checked = self._fields(file_ts=self.now - 4 * 3600, ahead=2,
                               test_result="ok")
        self.assertIsNone(checked["stale_reason"])
        no_commits = self._fields(file_ts=self.now - 4 * 3600, ahead=0,
                                  test_result=None)
        self.assertIsNone(no_commits["stale_reason"])

    def test_no_evidence_gives_no_reason(self):
        result = self._fields(file_ts=self.now - 4 * 3600)
        self.assertTrue(result["stale"])
        self.assertIsNone(result["stale_reason"])

    def test_config_default_stale_hours_three(self):
        self.assertEqual(config.DEFAULTS["stale_hours"], 3)
        self.assertEqual(config.Config().stale_hours, 3)


if __name__ == "__main__":
    unittest.main()
