"""Tests for ``atb gc`` (cleaning up leftover worktrees and branches)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class GcTests(unittest.TestCase):
    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(cwd),
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            check=check,
        )

    def _atb(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cwd),
            env=self._env(cwd),
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    def _setup_repo(self, tmp: Path) -> Path:
        repo = tmp / "proj"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "user.email", "t@t")
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "init")
        res = self._atb(repo, "init")
        self.assertEqual(res.returncode, 0, res.stderr)
        self._git(repo, "add", ".taskboard")
        self._git(repo, "commit", "-qm", "init taskboard")
        return repo

    def _create_started_task(
        self,
        repo: Path,
        title: str,
        *,
        commit_file: str | None = None,
        merge_into_main: bool = False,
        status: str | None = None,
        dirty_file: str | None = None,
    ) -> tuple[str, Path, str]:
        new_res = self._atb(repo, "new", title, "--agent", "gemini", "--allow", "**", "--json")
        self.assertEqual(new_res.returncode, 0, new_res.stderr)
        tid = json.loads(new_res.stdout)["id"]

        start_res = self._atb(repo, "start", tid, "--json")
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        start_data = json.loads(start_res.stdout)
        wt = Path(start_data["worktree"])
        branch = start_data["branch"]

        if commit_file is not None:
            (wt / commit_file).write_text(f"content for {tid}\n", encoding="utf-8")
            self._git(wt, "add", commit_file)
            self._git(wt, "commit", "-qm", f"{tid}: add {commit_file}")

        if merge_into_main:
            self._git(repo, "merge", "--no-ff", branch, "-qm", f"merge {tid}")

        if dirty_file is not None:
            (wt / dirty_file).write_text("uncommitted\n", encoding="utf-8")

        if status is not None:
            sheet_path = repo / ".taskboard" / "tasks" / f"{tid}.md"
            s = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
            s.status = status
            sheet_path.write_text(sheet_mod.dump(s), encoding="utf-8")

        return tid, wt, branch

    def _branch_exists(self, repo: Path, branch: str) -> bool:
        proc = self._git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
        return proc.returncode == 0

    def test_gc_dry_run_and_apply_across_statuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))

            # T001: done & merged & clean -> remove
            t1, wt1, br1 = self._create_started_task(
                repo, "Done clean", commit_file="a.txt", merge_into_main=True, status="done"
            )
            # T002: done & merged & dirty -> skip: dirty
            t2, wt2, br2 = self._create_started_task(
                repo, "Done dirty", commit_file="b.txt", merge_into_main=True, status="done",
                dirty_file="untracked.txt",
            )
            # T003: dropped & unmerged & clean -> skip: unmerged
            t3, wt3, br3 = self._create_started_task(
                repo, "Dropped unmerged", commit_file="c.txt", merge_into_main=False, status="dropped"
            )
            # T004: doing -> must never appear
            t4, wt4, br4 = self._create_started_task(
                repo, "Still doing", commit_file="d.txt", merge_into_main=False, status="doing"
            )

            # Dry-run JSON
            dry = self._atb(repo, "gc", "--json")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            payload = json.loads(dry.stdout)
            self.assertFalse(payload["apply"])
            by_id = {item["id"]: item for item in payload["candidates"]}
            self.assertEqual(set(by_id), {t1, t2, t3})
            self.assertNotIn(t4, by_id)

            for item in payload["candidates"]:
                self.assertEqual(
                    set(item), {"id", "status", "worktree", "branch", "action", "reason"}
                )

            self.assertEqual(by_id[t1]["action"], "remove")
            self.assertEqual(by_id[t2]["action"], "skip: dirty")
            self.assertEqual(by_id[t3]["action"], "skip: unmerged")

            # Dry-run must leave everything intact
            for wt, br in [(wt1, br1), (wt2, br2), (wt3, br3), (wt4, br4)]:
                self.assertTrue(wt.exists())
                self.assertTrue(self._branch_exists(repo, br))

            # Apply without --include-unmerged
            applied = self._atb(repo, "gc", "--apply", "--json")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse(wt1.exists())
            self.assertFalse(self._branch_exists(repo, br1))
            # Task sheet status remains untouched
            t1_sheet = sheet_mod.parse(
                (repo / ".taskboard" / "tasks" / f"{t1}.md").read_text(encoding="utf-8")
            )
            self.assertEqual(t1_sheet.status, "done")
            # Dirty and unmerged and doing remain intact
            self.assertTrue(wt2.exists())
            self.assertTrue(self._branch_exists(repo, br2))
            self.assertTrue(wt3.exists())
            self.assertTrue(self._branch_exists(repo, br3))
            self.assertTrue(wt4.exists())
            self.assertTrue(self._branch_exists(repo, br4))

    def test_gc_include_unmerged_removes_only_clean_worktree_and_keeps_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))
            t1, wt1, br1 = self._create_started_task(
                repo, "Dropped unmerged", commit_file="u.txt", merge_into_main=False, status="dropped"
            )

            dry = self._atb(repo, "gc", "--include-unmerged")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("remove-worktree", dry.stdout)
            self.assertIn("kept", dry.stdout)
            self.assertTrue(wt1.exists())
            self.assertTrue(self._branch_exists(repo, br1))

            res = self._atb(repo, "gc", "--include-unmerged", "--apply")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(wt1.exists())
            self.assertTrue(self._branch_exists(repo, br1))

    def test_gc_specific_ids_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))
            t1, wt1, br1 = self._create_started_task(
                repo, "Done one", commit_file="x.txt", merge_into_main=True, status="done"
            )
            t2, wt2, br2 = self._create_started_task(
                repo, "Done two", commit_file="y.txt", merge_into_main=True, status="done"
            )

            # Only clean t1
            res = self._atb(repo, "gc", t1, "--apply")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(wt1.exists())
            self.assertTrue(wt2.exists())

            # Inspecting already-cleaned t1 explicitly reports skip: missing
            again = self._atb(repo, "gc", t1, "--json")
            self.assertEqual(again.returncode, 0, again.stderr)
            items = json.loads(again.stdout)["candidates"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["action"], "skip: missing")

            # Unknown task ID exits with friendly error code 2
            bad = self._atb(repo, "gc", "T999")
            self.assertEqual(bad.returncode, 2)
            self.assertIn("T999", bad.stderr)

    def test_gc_apply_partial_failure_returns_nonzero_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))
            # T001: valid done task
            t1, wt1, br1 = self._create_started_task(
                repo, "Healthy done", commit_file="ok.txt", merge_into_main=True, status="done"
            )
            # T002: done task whose worktree is corrupted/unregistered (git worktree remove fails)
            t2, wt2, br2 = self._create_started_task(
                repo, "Broken worktree", commit_file="bad.txt", merge_into_main=True, status="done"
            )
            # Corrupt wt2/.git so uncommitted_files fails or worktree_remove fails:
            # Remove wt2 via git worktree remove, then recreate an empty directory at wt2
            # so wt2.exists() is True, uncommitted_files() runs in repo? No, git status
            # inside an empty dir outside git repo fails -> skip: dirty.
            # Instead, lock the worktree so `git worktree remove` refuses!
            self._git(repo, "worktree", "lock", str(wt2))

            res = self._atb(repo, "gc", "--apply", "--json")
            self.assertNotEqual(res.returncode, 0)
            data = json.loads(res.stdout)
            self.assertEqual(len(data["errors"]), 1)
            self.assertEqual(data["errors"][0]["id"], t2)
            # T001 was still cleaned up despite T002 failing
            self.assertFalse(wt1.exists())
            self.assertFalse(self._branch_exists(repo, br1))
            # T002 remains locked and untouched
            self.assertTrue(wt2.exists())
            self.assertTrue(self._branch_exists(repo, br2))
            by_id = {item["id"]: item for item in data["candidates"]}
            self.assertEqual(by_id[t1]["result"], "removed")
            self.assertEqual(by_id[t2]["result"], "failed")
            self.assertEqual(data["summary"], {"removed": 1, "skipped": 0, "failed": 1})

    def test_gc_apply_text_reports_what_was_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))
            t1, wt1, br1 = self._create_started_task(
                repo, "Done clean", commit_file="a.txt", merge_into_main=True, status="done"
            )
            t2, wt2, br2 = self._create_started_task(
                repo, "Dropped unmerged", commit_file="b.txt", merge_into_main=False, status="dropped"
            )
            res = self._atb(repo, "gc", "--apply")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(f"{t1} [done] removed worktree and branch", res.stdout)
            self.assertNotIn("ready to remove", res.stdout)
            self.assertIn(f"{t2} [dropped] -> skip: unmerged", res.stdout)
            self.assertIn("removed 1, skipped 1, failed 0", res.stdout)
            self.assertNotIn("dry-run only", res.stdout)

            res = self._atb(repo, "gc", "--include-unmerged", "--apply")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(f"{t2} [dropped] removed worktree; branch kept", res.stdout)
            self.assertTrue(self._branch_exists(repo, br2))




class ForeignGcTests(unittest.TestCase):
    """T047: inspect worktrees atb did not create (no .taskboard needed)."""

    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str, check: bool = True):
        return subprocess.run(
            ["git", *args], cwd=str(cwd), env=self._env(cwd),
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=check,
        )

    def _atb(self, cwd: Path, *args: str):
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cwd), env=self._env(cwd), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    def _repo(self, tmp: Path) -> Path:
        repo = tmp / "proj"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "user.email", "t@t")
        (repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "init")
        return repo

    def _worktree(self, repo: Path, name: str, branch: str) -> Path:
        path = repo.parent / name
        self._git(repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
        return path

    def _commit_and_merge(self, repo: Path, path: Path, branch: str) -> None:
        (path / "work.txt").write_text("work\n", encoding="utf-8")
        self._git(path, "add", "-A")
        self._git(path, "commit", "-qm", "work")
        self._git(repo, "merge", "-q", "--no-ff", branch, "-m", "merge")

    def _foreign(self, repo: Path, *extra: str, cwd: Path | None = None):
        return self._atb(
            cwd or repo, "gc", "--foreign", "--repo", str(repo),
            "--target", "main", "--json", *extra,
        )

    def _branch_exists(self, repo: Path, branch: str) -> bool:
        proc = self._git(
            repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}",
            check=False)
        return proc.returncode == 0

    def test_merged_worktree_preview_then_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            merged = self._worktree(repo, "wt-merged", "feat-merged")
            self._commit_and_merge(repo, merged, "feat-merged")

            preview = self._foreign(repo)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            data = json.loads(preview.stdout)
            by_path = {item["path"]: item for item in data["worktrees"]}
            item = by_path[str(merged.resolve())]
            self.assertEqual(item["classification"], "merged")
            self.assertEqual(item["action"], "remove")
            self.assertEqual(data["summary"]["removable"], 1)
            self.assertTrue(merged.exists())
            self.assertTrue(self._branch_exists(repo, "feat-merged"))

            applied = self._foreign(repo, "--apply")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            data = json.loads(applied.stdout)
            self.assertEqual(data["summary"]["removed"], 1)
            self.assertFalse(merged.exists())
            self.assertFalse(self._branch_exists(repo, "feat-merged"))

    def test_unmerged_worktree_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            wt = self._worktree(repo, "wt-unmerged", "feat-unmerged")
            (wt / "u.txt").write_text("u\n", encoding="utf-8")
            self._git(wt, "add", "-A")
            self._git(wt, "commit", "-qm", "unmerged")
            data = json.loads(self._foreign(repo).stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(wt.resolve())]
            self.assertEqual(item["classification"], "unmerged")
            self.assertEqual(item["action"], "skip: unmerged")
            json.loads(self._foreign(repo, "--apply").stdout)
            self.assertTrue(wt.exists())
            self.assertTrue(self._branch_exists(repo, "feat-unmerged"))

    def test_tracked_change_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            wt = self._worktree(repo, "wt-dirty", "feat-dirty")
            (wt / "base.txt").write_text("dirty\n", encoding="utf-8")
            data = json.loads(self._foreign(repo).stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(wt.resolve())]
            self.assertEqual(item["classification"], "tracked_dirty")
            self.assertEqual(item["action"], "skip: dirty")
            self.assertEqual(item["tracked_dirty"], 1)

    def test_untracked_requires_matching_ignore_pattern(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            wt = self._worktree(repo, "wt-untracked", "feat-untracked")
            (wt / "ui" / "world").mkdir(parents=True)
            (wt / "ui" / "world" / "node_modules").write_text("x\n", encoding="utf-8")

            data = json.loads(self._foreign(repo).stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(wt.resolve())]
            self.assertEqual(item["classification"], "untracked")
            self.assertEqual(item["action"], "skip: untracked")
            self.assertEqual(item["untracked_count"], 1)

            preview = self._foreign(
                repo, "--ignore-untracked", "ui/world/node_modules")
            data = json.loads(preview.stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(wt.resolve())]
            self.assertEqual(item["classification"], "merged")
            self.assertEqual(item["action"], "remove")
            self.assertEqual(item["ignored_untracked_count"], 1)
            self.assertTrue(wt.exists())

            applied = self._foreign(
                repo, "--ignore-untracked", "ui/world/node_modules", "--apply")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse(wt.exists())
            self.assertFalse(self._branch_exists(repo, "feat-untracked"))

    def test_locked_worktree_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            wt = self._worktree(repo, "wt-locked", "feat-locked")
            self._git(repo, "worktree", "lock", str(wt))
            data = json.loads(self._foreign(repo).stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(wt.resolve())]
            self.assertEqual(item["classification"], "locked")
            self.assertEqual(item["action"], "skip: locked")
            self.assertTrue(item["locked"])

    def test_detached_worktree_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            wt = repo.parent / "wt-detached"
            self._git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
            data = json.loads(self._foreign(repo).stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(wt.resolve())]
            self.assertEqual(item["classification"], "detached")
            self.assertEqual(item["action"], "skip: detached")

    def test_missing_directory_is_prunable(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            wt = self._worktree(repo, "wt-prunable", "feat-prunable")
            shutil.rmtree(wt)
            data = json.loads(self._foreign(repo).stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(wt.resolve())]
            self.assertEqual(item["classification"], "prunable")
            self.assertEqual(item["action"], "skip: prunable")
            self.assertTrue(item["prunable"])

    def test_main_and_current_worktrees_are_never_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            current = self._worktree(repo, "wt-current", "feat-current")
            self._commit_and_merge(repo, current, "feat-current")

            data = json.loads(self._foreign(repo).stdout)
            main = {i["path"]: i for i in data["worktrees"]}[str(repo.resolve())]
            self.assertEqual(main["classification"], "main")
            self.assertEqual(main["action"], "skip: main")

            # Run from the linked worktree: it is current even though merged.
            data = json.loads(self._foreign(repo, cwd=current).stdout)
            item = {i["path"]: i for i in data["worktrees"]}[str(current.resolve())]
            self.assertEqual(item["classification"], "current")
            self.assertEqual(item["action"], "skip: current")
            self.assertTrue(current.exists())
            self.assertTrue(self._branch_exists(repo, "feat-current"))

    def test_default_target_and_json_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            merged = self._worktree(repo, "wt-merged", "feat-merged")
            self._commit_and_merge(repo, merged, "feat-merged")
            result = self._atb(
                repo, "gc", "--foreign", "--repo", str(repo), "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["mode"], "foreign")
            self.assertEqual(data["target"], "main")
            self.assertEqual(data["repo"], str(repo.resolve()))
            self.assertEqual(data["ignore_untracked"], [])
            self.assertIn("summary", data)
            self.assertEqual(data["summary"]["total"], 2)
            self.assertEqual(data["summary"]["removable"], 1)
            self.assertIn("merged", data["summary"]["by_classification"])

    def test_foreign_rejects_ids_and_include_unmerged(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            bad = self._atb(
                repo, "gc", "--foreign", "--repo", str(repo), "T001")
            self.assertEqual(bad.returncode, 2)
            bad = self._atb(
                repo, "gc", "--foreign", "--repo", str(repo),
                "--include-unmerged")
            self.assertEqual(bad.returncode, 2)

    def test_foreign_skips_atb_managed_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            self.assertEqual(self._atb(repo, "init").returncode, 0)
            self._git(repo, "add", ".taskboard")
            self._git(repo, "commit", "-qm", "init taskboard")

            # Active doing task with zero commits ahead of main (so its branch
            # is an ancestor of main): foreign gc must exclude it completely.
            new_res = self._atb(repo, "new", "Active task", "--agent", "gemini", "--json")
            self.assertEqual(new_res.returncode, 0, new_res.stderr)
            tid = json.loads(new_res.stdout)["id"]
            start_res = self._atb(repo, "start", tid, "--json")
            self.assertEqual(start_res.returncode, 0, start_res.stderr)
            task_info = json.loads(start_res.stdout)
            task_wt = Path(task_info["worktree"])
            task_br = task_info["branch"]

            # Real foreign merged worktree should still be cleaned.
            foreign_wt = self._worktree(repo, "wt-foreign", "feat-foreign")
            self._commit_and_merge(repo, foreign_wt, "feat-foreign")

            preview = self._foreign(repo)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            data = json.loads(preview.stdout)
            paths = {item["path"] for item in data["worktrees"]}
            self.assertNotIn(str(task_wt.resolve()), paths)
            self.assertIn(str(foreign_wt.resolve()), paths)

            applied = self._foreign(repo, "--apply")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse(foreign_wt.exists())
            self.assertFalse(self._branch_exists(repo, "feat-foreign"))
            self.assertTrue(task_wt.exists())
            self.assertTrue(self._branch_exists(repo, task_br))

    def test_untracked_symlink_unlinked_without_touching_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = self._repo(tmp_path)
            target_dir = tmp_path / "shared_node_modules"
            target_dir.mkdir()
            sentinel = target_dir / "keep.txt"
            sentinel.write_text("keep\n", encoding="utf-8")

            wt = self._worktree(repo, "wt-symlink", "feat-symlink")
            self._commit_and_merge(repo, wt, "feat-symlink")
            (wt / "ui" / "world").mkdir(parents=True)
            os.symlink(target_dir, wt / "ui" / "world" / "node_modules")

            applied = self._foreign(
                repo, "--ignore-untracked", "ui/world/node_modules", "--apply")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse(wt.exists())
            self.assertFalse(self._branch_exists(repo, "feat-symlink"))
            self.assertTrue(sentinel.exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")


if __name__ == "__main__":
    unittest.main()
