"""Tests for safe task archiving (atb archive)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from agent_taskboard import archive, config, sheet as sheet_mod, storage
from agent_taskboard.errors import AtbError, GitError


class ArchiveTests(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        return env

    def _git(self, cwd: Path, base: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _make_repo(self, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "tester")
        self._git(repo, base, "config", "user.email", "tester@example.com")
        (repo / "README.md").write_text("# demo\n", encoding="utf-8")
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\nworktree_root = "../wts"\n',
            encoding="utf-8",
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "init")
        return repo

    def _write_sheet(self, repo: Path, s: sheet_mod.Sheet) -> sheet_mod.Sheet:
        (repo / ".taskboard" / "tasks" / f"{s.id}.md").write_text(
            sheet_mod.dump(s), encoding="utf-8"
        )
        return s

    def test_empty_selection_never_archives_eligible_sheets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            tasks = repo / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            cfg = config.load_config(repo)
            sheets = [self._write_sheet(repo, sheet_mod.Sheet("T001", "done", "done"))]
            plan = archive.collect_archive_candidates(repo, cfg, sheets, ids=None)
            self.assertEqual([c["id"] for c in plan["candidates"]], ["T001"])
            result = archive.apply_archive(repo, cfg, sheets, ids=[], apply=True)
            self.assertEqual(result["candidates"], [])
            self.assertEqual(result["moved"], [])
            self.assertTrue((tasks / "T001.md").is_file())
            self.assertFalse(archive.archive_dir(repo).exists())

    def test_unknown_branches_skip_only_tasks_with_recorded_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            tasks = repo / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            cfg = config.load_config(repo)
            sheets = [
                self._write_sheet(repo, sheet_mod.Sheet("T001", "first", "done", branch="a/b")),
                self._write_sheet(repo, sheet_mod.Sheet("T002", "second", "dropped")),
            ]
            with mock.patch.object(archive.gitops, "branch_snapshot", side_effect=GitError("failed")):
                result = archive.apply_archive(repo, cfg, sheets, apply=True)
            self.assertEqual([c["id"] for c in result["moved"]], ["T002"])
            self.assertEqual(result["skipped"], [
                {"id": "T001", "status": "done", "reason": "unable to verify local branches"}
            ])
            self.assertTrue((tasks / "T001.md").is_file())

    def test_archive_and_restore_resist_destination_races(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            tasks = repo / ".taskboard" / "tasks"
            tasks.mkdir(parents=True)
            cfg = config.load_config(repo)
            sheets = [self._write_sheet(repo, sheet_mod.Sheet("T001", "done", "done"))]
            active = tasks / "T001.md"
            archived = archive.archive_dir(repo) / active.name
            original = active.read_bytes()
            move = storage.move_sheet_no_overwrite

            def competing_move(src, dst):
                dst.write_bytes(b"concurrent writer")
                move(src, dst)

            with mock.patch.object(storage, "move_sheet_no_overwrite", side_effect=competing_move):
                result = archive.apply_archive(repo, cfg, sheets, apply=True)
                self.assertEqual(result["moved"], [])
                self.assertEqual(len(result["errors"]), 1)
                self.assertEqual(active.read_bytes(), original)
                self.assertEqual(archived.read_bytes(), b"concurrent writer")

                archived.unlink()
                move(active, archived)
                with self.assertRaises(AtbError):
                    archive.restore_archived(repo, "T001")
                self.assertEqual(active.read_bytes(), b"concurrent writer")
                self.assertEqual(archived.read_bytes(), original)

    def test_dry_run_apply_list_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            cfg = config.load_config(repo)
            now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

            sheets = [
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T001", title="Old done", agent="claude", status="done",
                    created=now - timedelta(days=40),
                )),
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T002", title="Recent done", agent="codex", status="done",
                    created=now - timedelta(days=2),
                )),
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T003", title="Old dropped", agent="opencode", status="dropped",
                    created=now - timedelta(days=30),
                )),
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T004", title="Still doing", agent="gemini", status="doing",
                    created=now - timedelta(days=50),
                )),
            ]

            # Dry-run with --older-than 14 does NOT move anything
            preview = archive.apply_archive(
                repo, cfg, sheets, older_than_days=14, apply=False, now=now
            )
            self.assertFalse(preview["applied"])
            self.assertEqual([c["id"] for c in preview["candidates"]], ["T001", "T003"])
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())
            self.assertFalse((repo / ".taskboard" / "archive").exists())
            self.assertIn("dry-run", archive.render_archive(preview, lang="en"))
            self.assertIn("归档预览", archive.render_archive(preview, lang="zh"))

            # Apply moves T001 and T003, leaves T002 and T004 untouched
            applied = archive.apply_archive(
                repo, cfg, sheets, older_than_days=14, apply=True, now=now
            )
            self.assertTrue(applied["applied"])
            self.assertEqual([m["id"] for m in applied["moved"]], ["T001", "T003"])
            self.assertFalse((repo / ".taskboard" / "tasks" / "T001.md").exists())
            self.assertTrue((repo / ".taskboard" / "archive" / "T001.md").is_file())
            self.assertTrue((repo / ".taskboard" / "tasks" / "T002.md").is_file())
            self.assertTrue((repo / ".taskboard" / "tasks" / "T004.md").is_file())

            # List archived
            archived = archive.list_archived(repo)
            self.assertEqual([a["id"] for a in archived], ["T001", "T003"])
            self.assertIn("T001", archive.render_archived_list(archived, lang="en"))

            # Restore T001
            restored = archive.restore_archived(repo, "T001")
            self.assertTrue(restored["restored"])
            self.assertTrue((repo / ".taskboard" / "tasks" / "T001.md").is_file())
            self.assertFalse((repo / ".taskboard" / "archive" / "T001.md").exists())

            # Path traversal and missing/duplicate restores rejected
            with self.assertRaises(AtbError):
                archive.restore_archived(repo, "../T001")
            with self.assertRaises(AtbError):
                archive.restore_archived(repo, "T999")

    def test_safety_guards_leftover_branch_active_dep_and_keep_recent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            cfg = config.load_config(repo)
            now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

            # Create a leftover branch for T001
            self._git(repo, base, "branch", "claude/leftover")
            sheets = [
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T001", title="Leftover branch", agent="claude", status="done",
                    branch="claude/leftover", created=now - timedelta(days=30),
                )),
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T002", title="Depended on by active T005", agent="claude", status="done",
                    created=now - timedelta(days=25),
                )),
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T003", title="Clean older done", agent="codex", status="done",
                    created=now - timedelta(days=20),
                )),
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T004", title="Clean newest done", agent="codex", status="done",
                    created=now - timedelta(days=5),
                )),
                self._write_sheet(repo, sheet_mod.Sheet(
                    id="T005", title="Active child", agent="gemini", status="todo",
                    depends=["T002"], created=now - timedelta(days=1),
                )),
            ]

            plan = archive.collect_archive_candidates(
                repo, cfg, sheets, keep_recent=1, now=now
            )
            self.assertEqual([c["id"] for c in plan["candidates"]], ["T003"])
            reasons = {s["id"]: s["reason"] for s in plan["skipped"]}
            self.assertEqual(reasons["T001"], archive.REASON_LEFTOVER_WORKTREE_OR_BRANCH)
            self.assertEqual(reasons["T002"], archive.REASON_ACTIVE_DEPENDENCY)
            self.assertEqual(reasons["T004"], archive.REASON_KEPT_BY_KEEP_RECENT)

            # --before date filter works cleanly
            before_plan = archive.collect_archive_candidates(
                repo, cfg, sheets, before=archive.parse_before_date("2026-06-01"), now=now
            )
            self.assertEqual([c["id"] for c in before_plan["candidates"]], ["T003"])


if __name__ == "__main__":
    unittest.main()
