"""Adoption against real, isolated Git worktrees."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import adopt, config, gitops, scope, storage
from agent_taskboard.errors import AtbError
from agent_taskboard.sheet import Sheet, parse


# The target and task each advanced once since the fork. Import a fixed
# history directly into the temporary repo, independent of user Git settings.
_HISTORY = b"""commit refs/heads/main
mark :1
committer Fixture <fixture@example.org> 1700000000 +0000
data 4
base
M 100644 inline README.md
data 5
hello

commit refs/heads/codex/fix-login
committer Fixture <fixture@example.org> 1700000001 +0000
data 3
fix
from :1
M 100644 inline src/api/login.py
data 4
pass

commit refs/heads/main
committer Fixture <fixture@example.org> 1700000002 +0000
data 6
target
from :1
M 100644 inline main-only.txt
data 4
main

done
"""


class AdoptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.wt = self.root / "外部 worktree"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }))
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "fast-import", "--quiet", data=_HISTORY)
        self.git(self.repo, "read-tree", "-m", "-u", "HEAD")
        self.git(self.repo, "worktree", "add", "-q", str(self.wt), "codex/fix-login")
        self.cfg = config.load_config(self.repo)
        self.branch = "codex/fix-login"
        self.base = self.git(self.repo, "rev-parse", "main^")
        self.head = self.git(self.wt, "rev-parse", "HEAD")

    def git(self, cwd, *args, data=None):
        with gitops.per_worktree():
            proc = subprocess.run(
                ["git", *args], cwd=cwd, env=gitops.git_env(), input=data, capture_output=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.decode("utf-8").strip()

    def snapshot(self):
        """Include Git metadata, both checkouts and any newly created directories."""
        return {
            p.relative_to(self.root).as_posix():
                (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
            for p in self.root.rglob("*")
        }

    def edit(self):
        (self.wt / "src/api/login.py").write_bytes(b"in progress\n")
        self.git(self.wt, "mv", "README.md", "Notes.md")
        (self.wt / "tests").mkdir()
        (self.wt / "tests/登录 test.py").write_bytes(b"untracked\n")

    def test_dry_run_reads_relative_path_and_preserves_every_file(self):
        self.edit()
        before = self.snapshot()
        with patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git")}):
            plan = adopt.adopt_worktree(
                self.repo, self.cfg, Path("..") / self.wt.name, agent="codex", dry_run=True,
            )
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.repo / ".taskboard").exists())
        self.assertTrue(plan["dry_run"])
        self.assertFalse(plan["adopted"])
        self.assertIsNone(plan["id"])
        self.assertIsNone(plan["path"])
        self.assertEqual(Path(plan["worktree"]).as_posix(), self.wt.as_posix())
        self.assertEqual(plan["branch"], self.branch)
        self.assertEqual(plan["base"], self.base)
        self.assertEqual(plan["head"], self.head)
        self.assertEqual(plan["title"], "Fix login")
        self.assertEqual(plan["committed_files"], ["src/api/login.py"])
        dirty = ["Notes.md", "README.md", "src/api/login.py", "tests/登录 test.py"]
        self.assertEqual(plan["uncommitted_files"], dirty)
        self.assertEqual(plan["changed_files"], dirty)
        self.assertTrue(plan["dirty"])
        self.assertEqual(plan["allow"], ["Notes.md", "README.md", "src/api/**", "tests/**"])
        self.assertEqual(plan["warnings"], [])

    def test_create_only_writes_sheet_and_preserves_history_index_and_work(self):
        self.edit()
        self.cfg.id_prefix = "DEV-"
        self.assertFalse(self.wt.is_relative_to(config.resolve_worktree_root(self.cfg)))
        before = self.snapshot()
        with patch.object(storage, "create_task_sheet", wraps=storage.create_task_sheet) as create:
            result = adopt.adopt_worktree(
                self.repo, self.cfg, self.wt, agent="codex", title="登录修复",
                allow=["src/**", "tests/**"], deny=["src/private/**"], depends=["T024"],
            )
        create.assert_called_once()
        self.assertTrue(result["adopted"])
        self.assertFalse(result["dry_run"])
        self.assertEqual(result["id"], "DEV-001")
        path = self.repo / ".taskboard/tasks/DEV-001.md"
        self.assertEqual(Path(result["path"]).as_posix(), path.as_posix())
        sheet = parse(path.read_text(encoding="utf-8"))
        self.assertEqual(sheet.id, result["id"])
        self.assertEqual(sheet.status, "doing")
        self.assertEqual(sheet.agent, "codex")
        self.assertEqual(sheet.title, "登录修复")
        self.assertEqual(sheet.branch, self.branch)
        self.assertEqual(sheet.base, self.base)
        self.assertEqual(sheet.allow, ["src/**", "tests/**"])
        self.assertEqual(sheet.deny, ["src/private/**"])
        self.assertEqual(sheet.depends, ["T024"])
        self.assertEqual(sheet.extra, {"worktree": f"../{self.wt.name}"})
        self.assertIn(f"../{self.wt.name}", sheet.body)
        self.assertNotIn(self.wt.as_posix(), sheet.body)
        self.assertIn(self.branch, sheet.body)
        self.assertIn("- [ ]", sheet.body)
        after = self.snapshot()
        for new in (path, path.parent, path.parent.parent):
            after.pop(new.relative_to(self.root).as_posix())
        self.assertEqual(before, after)
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git(self.wt, "branch", "--show-current"), self.branch)

    def test_refuse_main_detached_target_and_unregistered(self):
        detached = self.root / "detached"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(detached))
        self.cfg.target = self.branch
        before = self.snapshot()
        for path, reason in (
            (self.repo, "main worktree"), (detached, "detached HEAD"),
            (self.wt, "target branch"), (self.wt / "src", "not a registered"),
            (self.root / "missing", "not a registered"),
        ):
            with self.subTest(path=path), self.assertRaisesRegex(AtbError, reason):
                adopt.adopt_worktree(self.repo, self.cfg, path, agent="codex")
        self.assertEqual(before, self.snapshot())

    def test_refuse_missing_checkout_and_board_inside_checkout(self):
        with self.assertRaisesRegex(AtbError, "inside the worktree"):
            adopt.adopt_worktree(self.wt, self.cfg, self.wt, agent="codex")
        self.wt.rename(self.root / "moved")
        with self.assertRaisesRegex(AtbError, "missing linked worktree"):
            adopt.adopt_worktree(self.repo, self.cfg, self.wt, agent="codex")
        self.assertFalse((self.repo / ".taskboard").exists())

    def test_clean_worktree_still_has_committed_scope(self):
        # An identically named tag makes Git's short symbolic ref ambiguous.
        self.git(self.repo, "tag", self.branch, "main")
        plan = adopt.inspect_worktree(self.repo, self.cfg, self.wt, agent="codex")
        self.assertFalse(plan["dirty"])
        self.assertEqual(plan["uncommitted_files"], [])
        self.assertEqual(plan["changed_files"], ["src/api/login.py"])
        self.assertEqual(plan["allow"], ["src/api/**"])

    @unittest.skipIf(os.name == "nt", "Windows disallows these filename characters")
    def test_literal_stars_and_control_characters_in_filenames(self):
        (self.wt / "**").touch()
        (self.wt / "line\nbreak.txt").touch()
        plan = adopt.inspect_worktree(self.repo, self.cfg, self.wt, agent="codex")
        self.assertEqual(plan["uncommitted_files"], ["**", "line\nbreak.txt"])
        self.assertNotIn("**", plan["allow"])
        self.assertTrue(plan["warnings"])
        self.assertIn(r"line\nbreak.txt", adopt.render_adopt(plan))

    def test_refuse_active_branch_and_path_including_default_task_directory(self):
        for status in ("todo", "doing", "review", "rework"):
            for owner in (
                Sheet("T007", "owner", status, branch=self.branch),
                Sheet("T007", "owner", status, branch="other", extra={"worktree": str(self.wt)}),
            ):
                with self.subTest(owner=owner), self.assertRaisesRegex(AtbError, "T007"):
                    adopt.inspect_worktree(
                        self.repo, self.cfg, self.wt, agent="codex", existing_sheets=[owner],
                    )
        self.cfg.worktree_root = ".."
        other = self.root / "T007"
        self.git(self.repo, "worktree", "add", "-q", "-b", "other", str(other))
        with self.assertRaisesRegex(AtbError, "T007"):
            adopt.inspect_worktree(
                self.repo, self.cfg, other, agent="codex",
                existing_sheets=[Sheet("T007", "owner", "doing")],
            )

    def test_duplicate_on_disk_and_stale_caller_snapshot(self):
        inactive = [Sheet("T099", "old", s, branch=self.branch) for s in ("done", "dropped")]
        adopt.adopt_worktree(self.repo, self.cfg, self.wt, agent="one", existing_sheets=inactive)
        before = self.snapshot()
        for sheets, preview in ((None, False), ([], True)):
            with self.subTest(sheets=sheets), self.assertRaisesRegex(AtbError, "T001"):
                adopt.adopt_worktree(
                    self.repo, self.cfg, self.wt, agent="two", existing_sheets=sheets, dry_run=preview,
                )
        self.assertEqual(self.snapshot(), before)

    def test_missing_target_and_empty_changes_warn_unless_scope_supplied(self):
        self.cfg.target = "absent"
        plan = adopt.inspect_worktree(self.repo, self.cfg, self.wt, agent="codex")
        self.assertEqual(plan["base"], self.head)
        self.assertFalse(plan["dirty"])
        self.assertEqual(plan["changed_files"], [])
        self.assertEqual(plan["allow"], ["**"])
        self.assertEqual(len(plan["warnings"]), 2)
        explicit = adopt.inspect_worktree(self.repo, self.cfg, self.wt, agent="codex", allow=[])
        self.assertEqual(explicit["allow"], [])
        self.assertEqual(len(explicit["warnings"]), 1)

    def test_large_scope_groups_siblings_before_capping(self):
        for i in range(30):
            directory = self.wt / "src" / str(i)
            directory.mkdir()
            (directory / "file.py").touch()
        plan = adopt.inspect_worktree(self.repo, self.cfg, self.wt, agent="codex")
        self.assertEqual(plan["allow"], ["src/**"])
        self.assertTrue(all(scope.match(p, "src/**") for p in plan["changed_files"]))
        for i in range(30):
            (self.wt / f"root-{i}.txt").touch()
        plan = adopt.inspect_worktree(self.repo, self.cfg, self.wt, agent="codex")
        self.assertLessEqual(len(plan["allow"]), 20)
        self.assertNotIn("**", plan["allow"])
        self.assertTrue(plan["warnings"])

    def test_preview_and_receipt_in_both_languages(self):
        self.edit()
        for preview in (True, False):
            result = adopt.adopt_worktree(
                self.repo, self.cfg, self.wt, agent="codex", dry_run=preview,
            )
            for lang, heading, label in (
                ("en", "dry-run" if preview else "Created task sheet", "Dirty files"),
                ("zh", "预览" if preview else "已创建任务单", "未提交文件"),
            ):
                text = adopt.render_adopt(result, lang=lang)
                for value in (
                    heading, label, self.branch, self.base[:10], self.wt.as_posix(),
                    "src/api/**", "tests/登录 test.py",
                    "atb check " + ("<ID>" if preview else "T001") + " --test",
                ):
                    with self.subTest(lang=lang, preview=preview, value=value):
                        self.assertIn(value, text)

    def test_adopted_worktree_works_across_http_check_runner_preview_and_session_maps(self):
        from agent_taskboard import cli, serve, sessions

        tb_dir = self.repo / ".taskboard"
        (tb_dir / "tasks").mkdir(parents=True, exist_ok=True)
        (tb_dir / "config.toml").write_text(
            config.render_config_toml(target="main", test="true")
            + '\n[runners.codex]\ncommand = "codex exec - < {prompt_file}"\ntimeout = 60\n',
            encoding="utf-8",
        )
        self.cfg = config.load_config(self.repo)
        (self.wt / "src").mkdir(parents=True, exist_ok=True)
        (self.wt / "src" / "wip.py").write_text("dirty = 1\n", encoding="utf-8")
        result = adopt.adopt_worktree(self.repo, self.cfg, self.wt, agent="codex", allow=["src/**"])
        tid = result["id"]
        sheet = cli._load_task(self.repo, tid)

        # 1. HTTP/MCP strict check must inspect the adopted worktree and see uncommitted src/wip.py!
        status, chk = serve._action_check_task(self.repo, self.cfg, tid, {"strict": True})
        self.assertEqual(status, 200, chk)
        self.assertFalse(chk["ok"], chk)
        self.assertIn("src/wip.py", chk["uncommitted"])

        # 2. HTTP runner dry_run preview must target the adopted worktree directory!
        server = serve.build_server(self.repo, host="127.0.0.1", port=0, poll=0.5, read_only=False)
        try:
            r_status, preview = serve._action_run_task(
                server, self.repo, self.cfg, tid, {"dry_run": True}
            )
            self.assertEqual(r_status, 200, preview)
            self.assertEqual(Path(preview["worktree"]).resolve(), self.wt.resolve())
            self.assertTrue(preview["worktree_exists"])
        finally:
            server.server_close()

        # 3. session_task_maps (used by sessions & live.linked_activity) maps cwd-only adopted sessions!
        worktrees, branches = sessions.session_task_maps(self.cfg, [sheet])
        self.assertIn((self.wt.resolve(), tid), worktrees)
        fake_session = type("S", (), {"cwd": str(self.wt / "src"), "branch": ""})()
        self.assertEqual(sessions.map_session_to_task(fake_session, worktrees, branches), tid)
