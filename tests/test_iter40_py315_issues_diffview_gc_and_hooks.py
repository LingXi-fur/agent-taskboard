"""Iter 40 tests: Python 3.15 deprecation removal in _fingerprint, issues hardening,
diffview hunk/worktree/pathspec/terminal fixes, gc anchored untracked cleanup & isolation,
and hooks symlink-safe atomic writes.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

from agent_taskboard import (
    _fingerprint,
    config,
    diffview,
    doctor,
    gc,
    hooks,
    issues,
    sheet as sheet_mod,
)
from agent_taskboard.errors import AtbError
from agent_taskboard.sheet import Sheet


def _clean_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(key, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        cwd=str(cwd),
        env=_clean_git_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path, *, worktree_root: str | None = None) -> config.Config:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "init")
    board = root / ".taskboard"
    (board / "tasks").mkdir(parents=True, exist_ok=True)
    wt_root = worktree_root or (root.parent / (root.name + "-wt")).as_posix()
    (board / "config.toml").write_text(
        f'target = "main"\nid_prefix = "T"\nworktree_root = "{wt_root}"\nlang = "en"\nsessions = false\n',
        encoding="utf-8",
    )
    _git(root, "add", ".taskboard/config.toml")
    _git(root, "commit", "-m", "init board")
    return config.load_config(root)


def _try_symlink(target: Path, link_path: Path) -> bool:
    try:
        os.symlink(str(target), str(link_path))
        return True
    except OSError:
        return False


class TestFingerprintPy315NoDeprecation(unittest.TestCase):
    def test_is_windows_reserved_and_zero_deprecation_warnings(self) -> None:
        for reserved in (
            "CON", "con", "PRN", "AUX", "NUL", "nul.txt", "CONIN$", "CONOUT$",
            "COM1", "com9.log", "LPT1", "lpt9", "COM¹", "LPT³",
            "foo ", "bar.", "a:b", "a<b", "a>b", "a?b", "a*b", "a|b", "a\x00b", "a\x1fb",
        ):
            self.assertTrue(_fingerprint._is_windows_reserved(reserved), msg=repr(reserved))

        for ok_name in ("main", "refs", "console.py", "aux_helper", "com10", "lpt0", ".", ".."):
            self.assertFalse(_fingerprint._is_windows_reserved(ok_name), msg=repr(ok_name))

        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            self.assertTrue(_fingerprint._is_valid_ref("refs/heads/main"))
            self.assertFalse(_fingerprint._is_valid_ref("refs/heads/NUL"))
            self.assertFalse(_fingerprint._is_valid_ref("refs/heads/COM1.txt"))
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                resolved = _fingerprint._pointer_path(base, "worktrees/T001")
                self.assertTrue(str(resolved).endswith("T001"))
                with self.assertRaises(ValueError):
                    _fingerprint._pointer_path(base, "worktrees/CON")


class TestIssuesHardening(unittest.TestCase):
    def test_validate_repo_c1_and_stderr_sanitization(self) -> None:
        # Reject owner/-repo and C0/C1 controls BEFORE .strip().
        for bad_ref in (
            "owner/-repo#42",
            "-owner/repo#42",
            "https://github.com/owner/repo/issues/42#\x9b31m",
            "42\x85",
            "\n42",
        ):
            with self.assertRaises(AtbError, msg=repr(bad_ref)):
                issues.parse_issue_ref(bad_ref)
        for bad_repo in ("owner/-repo", "owner/repo\x85", "owner/repo\n"):
            with self.assertRaises(AtbError, msg=repr(bad_repo)):
                issues._validate_repo(bad_repo)
        # Valid org/.github remains accepted.
        self.assertEqual(issues.parse_issue_ref("org/.github#9"), ("9", "org/.github"))

        raw_err = (
            '\x1b]0;pwn\x07\x1b[31mfailed\x1b[0m\x85\x9b31m '
            'Authorization: token supersecret123456 '
            'and {"access_token": "opaque_tok_987654"} '
            'and gh_token="prefixed_tok_112233" '
            'and ghp_SecretToken123456 '
            'and Bearer eyJhbGciOiJIUzI1NiJ9 '
            + ("z" * 250)
        )
        cleaned = issues._first_error_line(raw_err)
        self.assertLessEqual(len(cleaned), 200)
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("[31m", cleaned)
        self.assertNotIn("\x85", cleaned)
        self.assertNotIn("\x9b", cleaned)
        self.assertNotIn("supersecret123456", cleaned)
        self.assertNotIn("opaque_tok_987654", cleaned)
        self.assertNotIn("prefixed_tok_112233", cleaned)
        self.assertNotIn("ghp_SecretToken123456", cleaned)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", cleaned)
        self.assertIn("[redacted]", cleaned)
        self.assertEqual(issues._first_error_line("error: token expired"), "error: token expired")
        self.assertNotIn("sec_998877", issues._first_error_line("x-auth-token: sec_998877"))
        # Linear-time regex behavior on adversarial long single-line stderr (no quadratic ReDoS).
        self.assertEqual(len(issues._first_error_line("a_-" * 10000)), 200)

    def test_excerpt_commonmark_fences_bounds_and_metadata_newline_injection(self) -> None:
        # Case 1: Truncation near newly opened fence + label/title/url injection.
        body_cut_near_open = ("A" * 1993) + "\n```py\nprint(1)\n```\n\n- [ ] real item\n"
        rendered = issues.render_issue_body(
            {
                "number": 7,
                "ref": "#7",
                "title": "Fix\n## Acceptance\n- [x] evil",
                "url": "https://github.com/o/r/issues/7\n## Acceptance",
                "labels": ["bug\n## Acceptance\n- [x] injected", "\x1b[31murgent\x1b[0m"],
                "body": body_cut_near_open,
            },
            lang="en",
        )
        self.assertEqual([i["text"] for i in sheet_mod.acceptance_items(rendered)], ["real item"])
        self.assertNotIn("injected\n", rendered)
        self.assertNotIn("\x1b", rendered)

        # Case 2: CommonMark edge cases matching sheet.scan_markdown:
        # (a) inline triple-backtick code span, (b) 4-space indented code block,
        # (c) bullet-opened fence, (d) unclosed standard fence.
        for label, body, expected_item in (
            ("inline_backticks", "```inline code```\nnormal text\n- [ ] keep one\n", "keep one"),
            ("indented_4_spaces", "Example:\n\n    ```py\n    x = 1\n\n- [ ] keep two\n", "keep two"),
            ("bullet_fence", "- ```py\n  x = 1\n", "Resolve #9 and pass test suite"),
            ("unclosed_fence", "Context:\n```sql\nSELECT 1;\n", "Resolve #9 and pass test suite"),
        ):
            with self.subTest(case=label):
                out = issues.render_issue_body(
                    {"number": 9, "ref": "#9", "body": body, "labels": []},
                    lang="en",
                )
                self.assertEqual(
                    [i["text"] for i in sheet_mod.acceptance_items(out)],
                    [expected_item],
                )

        # Case 3: _clean_excerpt strictly honors max_chars even with long fences or exact-length dangling fences.
        long_fence_body = ("`" * 10) + "py\n" + ("x" * 60) + "\n" + ("`" * 10) + "\n```js\n12345"
        ex1 = issues._clean_excerpt(long_fence_body, max_chars=82)
        self.assertLessEqual(len(ex1), 82)
        self.assertIsNone(issues._open_fence(ex1))

        exact_dangling = "```py\n" + ("a" * 34)
        ex2 = issues._clean_excerpt(exact_dangling, max_chars=len(exact_dangling))
        self.assertLessEqual(len(ex2), len(exact_dangling))
        self.assertIsNone(issues._open_fence(ex2))


class TestDiffviewHardening(unittest.TestCase):
    def test_parse_unified_diff_hunk_bounds_triple_dash_and_no_ghost_hunks(self) -> None:
        sample = (
            "diff --git a/query.sql b/query.sql\n"
            "index 1111111..2222222 100644\n"
            "--- a/query.sql\n"
            "+++ b/query.sql\n"
            "@@ -1,4 +1,4 @@\n"
            " SELECT 1;\n"
            "--- old SQL comment\n"
            "+++ new prefix line\n"
            "-index 000..111\n"
            "+diff --git a/FAKE b/FAKE\n"
            " SELECT 2;\n"
        )
        parsed = diffview.parse_unified_diff(sample)
        self.assertEqual(len(parsed), 1)
        entry = parsed[0]
        self.assertEqual(entry["path"], "query.sql")
        self.assertEqual(entry["additions"], 2)
        self.assertEqual(entry["deletions"], 2)
        lines = entry["hunks"][0]["lines"]
        self.assertEqual(
            [(l["kind"], l["old_no"], l["new_no"], l["text"]) for l in lines],
            [
                ("ctx", 1, 1, "SELECT 1;"),
                ("del", 2, None, "-- old SQL comment"),
                ("add", None, 2, "++ new prefix line"),
                ("del", 3, None, "index 000..111"),
                ("add", None, 3, "diff --git a/FAKE b/FAKE"),
                ("ctx", 4, 4, "SELECT 2;"),
            ],
        )

        # C1 NEL (\x85) inside a diff line must NOT split and forge a second file header.
        nel_sample = (
            "diff --git a/x.txt b/x.txt\n"
            "--- a/x.txt\n"
            "+++ b/x.txt\n"
            "@@ -1,1 +1,1 @@\n"
            "-old\n"
            "+ok\x85diff --git a/FAKE b/FAKE\n"
        )
        self.assertEqual([f["path"] for f in diffview.parse_unified_diff(nel_sample)], ["x.txt"])

        # Short/truncated @@ -0,0 +1,2 @@ hunk (old_rem == 0) must NOT consume '--- a/next.py' as a deletion!
        short_zero_old = (
            "diff --git a/new.py b/new.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/new.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+line1\n"
            "--- a/next.py\n"
        )
        parsed_short = diffview.parse_unified_diff(short_zero_old)
        self.assertEqual(parsed_short[0]["additions"], 1)
        self.assertEqual(parsed_short[0]["deletions"], 0)

        # Exact max_lines_per_file boundary must NOT append a ghost empty 2nd hunk.
        two_hunks = (
            "diff --git a/f.py b/f.py\n"
            "--- a/f.py\n"
            "+++ b/f.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-a\n"
            "+b\n"
            "@@ -10,1 +10,1 @@\n"
            "-c\n"
            "+d\n"
        )
        bounded = diffview.parse_unified_diff(two_hunks, max_lines_per_file=2)
        self.assertEqual(len(bounded[0]["hunks"]), 1)
        self.assertTrue(bounded[0]["truncated"])
        self.assertEqual(bounded[0]["additions"], 2)
        self.assertEqual(bounded[0]["deletions"], 2)

    def test_validate_file_path_rejects_controls_before_strip_and_pathspec_magic(self) -> None:
        self.assertEqual(diffview._validate_file_path("src/app.py"), "src/app.py")
        for bad in (
            "\n",
            "\x85",
            "src/app.py\x85",
            "src/app.py\n",
            ":(glob)**",
            ":!src",
            ":/foo",
            "a\\..\\b",
            "C:\\foo.py",
            "C:foo.py",
            ".git/config",
            "sub/.GIT/HEAD",
            "foo\x1b[31mbar",
            "foo\x9b31mbar",
            "foo\x00bar",
        ):
            with self.assertRaises(AtbError, msg=repr(bad)):
                diffview._validate_file_path(bad)

    def test_task_diff_worktree_isolation_symlink_foreign_and_terminal_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            cfg = _init_repo(root, worktree_root=".worktrees")
            _git(root, "checkout", "-b", "task/T001-demo")
            (root / "README.md").write_text("committed\n", encoding="utf-8")
            _git(root, "add", "README.md")
            _git(root, "commit", "-m", "branch commit")
            _git(root, "checkout", "main")
            # Dirty the main repo AND test: (a) empty non-git dir, (b) extra["worktree"] = ".",
            # (c) unregistered foreign git repo, (d) symlinked worktree.
            (root / "README.md").write_text("main-dirty\n", encoding="utf-8")
            fake_wt = root / ".worktrees" / "T001"
            fake_wt.mkdir(parents=True)

            sh = Sheet(id="T001", title="Demo", status="doing", base="main", branch="task/T001-demo", body="b\n")
            self.assertEqual(diffview.task_diff(root, cfg, sh)["uncommitted_files"], [])

            # extra["worktree"] pointing to main repo "." must NOT leak main repo dirty edits!
            sh_main = Sheet(
                id="T001", title="Demo", status="doing", base="main",
                branch="task/T001-demo", body="b\n", extra={"worktree": "."},
            )
            self.assertEqual(diffview.task_diff(root, cfg, sh_main)["uncommitted_files"], [])

            # Unregistered foreign git repo at worktree path must NOT leak foreign dirty edits!
            foreign = Path(tmp).resolve() / "foreign"
            foreign.mkdir()
            _init_repo(foreign)
            (foreign / "README.md").write_text("foreign-secret\n", encoding="utf-8")
            sh_foreign = Sheet(
                id="T001", title="Demo", status="doing", base="main",
                branch="task/T001-demo", body="b\n", extra={"worktree": str(foreign)},
            )
            self.assertEqual(diffview.task_diff(root, cfg, sh_foreign)["uncommitted_files"], [])

            # Real registered worktree works cleanly even with a literal file named "HEAD".
            (root / "README.md").write_text("hello\n", encoding="utf-8")
            fake_wt.rmdir()
            _git(root, "worktree", "add", str(fake_wt), "task/T001-demo")
            (fake_wt / "HEAD").write_text("literal head file\n", encoding="utf-8")
            (fake_wt / "README.md").write_text("wt-dirty\n", encoding="utf-8")
            payload_wt = diffview.task_diff(root, cfg, sh)
            self.assertEqual([f["path"] for f in payload_wt["uncommitted_files"]], ["README.md"])

            # Symlink pointing to the real worktree is still rejected by _is_valid_worktree_dir.
            sym_wt = Path(tmp).resolve() / "sym-wt"
            if _try_symlink(fake_wt, sym_wt):
                sh_sym = Sheet(
                    id="T001", title="Demo", status="doing", base="main",
                    branch="task/T001-demo", body="b\n", extra={"worktree": str(sym_wt)},
                )
                self.assertEqual(diffview.task_diff(root, cfg, sh_sym)["uncommitted_files"], [])

        with mock.patch.object(diffview.subprocess, "Popen", side_effect=FileNotFoundError("git")):
            with self.assertRaises(AtbError):
                diffview._run_diff(["diff"], Path("."), 1024)

        malicious_payload = {
            "files": [
                {
                    "path": "a\x1b[31m.txt",
                    "old_path": "a\x1b[31m.txt",
                    "status": "M",
                    "scope": "ok",
                    "additions": 1,
                    "deletions": 0,
                    "binary": False,
                    "truncated": False,
                    "hunks": [
                        {
                            "header": "@@ -1,1 +1,1 @@ \x1b]0;evil\x07ctx",
                            "lines": [{"kind": "add", "text": "\thello\x9b31m\x07world"}],
                        }
                    ],
                }
            ],
            "uncommitted_files": [],
            "truncated": False,
        }
        rendered_plain = diffview.render_terminal_diff(malicious_payload, color=False)
        self.assertNotIn("\x1b", rendered_plain)
        self.assertNotIn("\x07", rendered_plain)
        self.assertNotIn("\x9b", rendered_plain)
        self.assertIn("\thello", rendered_plain)


class TestGcAnchoredCleanupAndIsolation(unittest.TestCase):
    def test_discard_ignored_untracked_blocks_parent_and_root_symlink_escapes(self) -> None:
        for use_dir_fd in (gc._USE_DIR_FD, False):
            with self.subTest(use_dir_fd=use_dir_fd), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve() / "repo"
                root.mkdir()
                _init_repo(root)
                wt = Path(tmp).resolve() / "wt"
                _git(root, "worktree", "add", "-b", "task/T001-gc", str(wt), "main")

                victim_dir = Path(tmp).resolve() / "victim_outside"
                victim_dir.mkdir()
                victim_file = victim_dir / "precious.tmp"
                victim_file.write_text("DO NOT DELETE", encoding="utf-8")

                cache_dir = wt / "cache"
                cache_dir.mkdir()
                (cache_dir / "precious.tmp").write_text("scratch", encoding="utf-8")

                def swap_parent_to_symlink() -> str | None:
                    (cache_dir / "precious.tmp").unlink()
                    cache_dir.rmdir()
                    if not _try_symlink(victim_dir, cache_dir):
                        return "symlink_unsupported"
                    return None

                with mock.patch.object(gc, "_USE_DIR_FD", use_dir_fd):
                    err, _count = gc._discard_ignored_untracked(
                        wt, ["cache/**"], before_delete=swap_parent_to_symlink,
                    )
                self.assertIsNotNone(err)
                self.assertTrue(victim_file.exists())
                self.assertEqual(victim_file.read_text(encoding="utf-8"), "DO NOT DELETE")

                if cache_dir.is_symlink():
                    cache_dir.unlink()

                # Nested file + directory entry cleanup + terminal symlink.
                nested = wt / "tmpbuild" / "sub"
                nested.mkdir(parents=True)
                (nested / "artifact.tmp").write_text("ok", encoding="utf-8")
                with mock.patch.object(gc, "_USE_DIR_FD", use_dir_fd):
                    err2, removed2 = gc._discard_ignored_untracked(wt, ["tmpbuild/**"])
                self.assertIsNone(err2)
                self.assertEqual(removed2, 1)
                self.assertFalse((nested / "artifact.tmp").exists())

                (nested / "artifact2.tmp").write_text("ok2", encoding="utf-8")
                with (
                    mock.patch.object(gc, "_USE_DIR_FD", use_dir_fd),
                    mock.patch.object(gc.gitops, "uncommitted_entries", return_value=[("??", ["tmpbuild/"])]),
                ):
                    err2b, removed2b = gc._discard_ignored_untracked(wt, ["tmpbuild/**"])
                self.assertIsNone(err2b)
                self.assertEqual(removed2b, 1)
                self.assertFalse((wt / "tmpbuild").exists())

                sym_leaf = wt / "link.tmp"
                if _try_symlink(victim_file, sym_leaf):
                    with mock.patch.object(gc, "_USE_DIR_FD", use_dir_fd):
                        err3, removed3 = gc._discard_ignored_untracked(wt, ["*.tmp"])
                    self.assertIsNone(err3)
                    self.assertEqual(removed3, 1)
                    self.assertFalse(os.path.lexists(sym_leaf))
                    self.assertTrue(victim_file.exists())

                # Swapping root ITSELF to a symlink inside before_delete must be refused.
                (wt / "one.tmp").write_text("x", encoding="utf-8")
                backup_wt = Path(tmp).resolve() / "wt-moved"

                def swap_root_to_symlink() -> str | None:
                    wt.rename(backup_wt)
                    if not _try_symlink(victim_dir, wt):
                        backup_wt.rename(wt)
                        return "symlink_unsupported"
                    return None

                with mock.patch.object(gc, "_USE_DIR_FD", use_dir_fd):
                    err_root, _ = gc._discard_ignored_untracked(
                        wt, ["*.tmp"], before_delete=swap_root_to_symlink,
                    )
                self.assertIsNotNone(err_root)
                self.assertTrue(victim_file.exists())

    def test_managed_gc_validation_missing_dir_cwd_subdir_and_poisoned_git_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            cfg = _init_repo(root, worktree_root=".worktrees")
            _git(root, "branch", "task/T001-done", "main")
            empty_dir = root / ".worktrees" / "T001"
            empty_dir.mkdir(parents=True)

            sh = Sheet(id="T001", title="Done", status="done", base="main", branch="task/T001-done", body="b\n")
            cand = gc.evaluate_candidate(sh, cfg, root)
            self.assertEqual(cand["action"], "skip: dirty")
            self.assertIn("not a valid git worktree", cand["reason"])

            # Non-existent worktree must report "not a valid git worktree" (NOT "invoking checkout").
            err_missing = gc.apply_candidate(
                {"id": "T001", "status": "done", "worktree": str(root / ".worktrees" / "NOPE"), "branch": "task/T001-done", "action": "remove"},
                root,
                target="main",
            )
            self.assertIsNotNone(err_missing)
            self.assertIn("not a valid git worktree", err_missing)

            err_apply = gc.apply_candidate(
                {"id": "T001", "status": "done", "worktree": str(empty_dir), "branch": "task/T001-done", "action": "remove"},
                root,
                target="main",
            )
            self.assertIsNotNone(err_apply)
            self.assertIn("not a valid git worktree", err_apply)

            # Real worktree with cwd inside a subdirectory MUST be refused by apply_candidate.
            empty_dir.rmdir()
            _git(root, "worktree", "add", str(empty_dir), "task/T001-done")
            sub = empty_dir / "subdir"
            sub.mkdir()
            cwd_before = os.getcwd()
            try:
                os.chdir(sub)
                err_cwd = gc.apply_candidate(
                    {"id": "T001", "status": "done", "worktree": str(empty_dir), "branch": "task/T001-done", "action": "remove"},
                    root,
                    target="main",
                )
            finally:
                os.chdir(cwd_before)
            self.assertIsNotNone(err_cwd)
            self.assertIn("invoking checkout", err_cwd)

            # Poisoned GIT_DIR/GIT_WORK_TREE env must not break _check_worktree_ancestry or _foreign_entry.
            with mock.patch.dict(os.environ, {"GIT_DIR": str(root / ".git"), "GIT_WORK_TREE": str(root)}, clear=False):
                self.assertIsNone(
                    gc._check_worktree_ancestry(empty_dir, "task/T001-done", "main", root, require_branch_match=True)
                )
                entry = gc._foreign_entry(
                    {"path": str(empty_dir), "branch": "task/T001-done"},
                    repo_root=root,
                    target="main",
                    main_path=root,
                    current_path=root,
                    ignore_untracked=[],
                )
                self.assertEqual(entry["classification"], "merged")


class TestHooksSymlinkAndAtomicWrites(unittest.TestCase):
    def test_hooks_reject_dangling_live_multi_hook_symlinks_and_preserve_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            _init_repo(root)
            hooks_dir = hooks.resolve_hooks_dir(root)
            hooks_dir.mkdir(parents=True, exist_ok=True)

            # 1. Dangling symlink at pre-commit must NOT create outside file.
            outside_new = Path(tmp).resolve() / "should_not_exist.txt"
            hook_path = hooks_dir / "pre-commit"
            if _try_symlink(outside_new, hook_path):
                with self.assertRaises(AtbError):
                    hooks.install_hooks(root, hooks=("pre-commit",))
                self.assertFalse(outside_new.exists())
                status = hooks.hooks_status(root)
                self.assertFalse(status["hooks"]["pre-commit"]["installed"])
                self.assertFalse(status["hooks"]["pre-commit"]["custom_present"])
                hook_path.unlink()

                # 2. Live symlink at pre-commit must NOT be overwritten or stripped.
                outside_live = Path(tmp).resolve() / "outside_live.sh"
                outside_live.write_text(
                    f"#!/bin/sh\necho keep\n{hooks.MARKER_START}\nexit 0\n{hooks.MARKER_END}\n",
                    encoding="utf-8",
                )
                if os.name != "nt":
                    os.chmod(outside_live, 0o600)
                _try_symlink(outside_live, hook_path)
                for kwargs in ({}, {"force": True}, {"append": True}):
                    with self.assertRaises(AtbError):
                        hooks.install_hooks(root, hooks=("pre-commit",), **kwargs)
                with self.assertRaises(AtbError):
                    hooks.uninstall_hooks(root, hooks=("pre-commit",))
                self.assertIn("echo keep", outside_live.read_text(encoding="utf-8"))
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(outside_live.lstat().st_mode), 0o600)
                hook_path.unlink()

                # 3. Multi-hook uninstall atomicity: symlinked pre-push must NOT half-uninstall pre-commit.
                hooks.install_hooks(root, hooks=("pre-commit",))
                _try_symlink(outside_live, hooks_dir / "pre-push")
                with self.assertRaises(AtbError):
                    hooks.uninstall_hooks(root, hooks=("pre-commit", "pre-push"))
                self.assertTrue(hook_path.is_file())
                (hooks_dir / "pre-push").unlink()
                hook_path.unlink()

            # 4. Normal atomic install + custom strip preserves orig_mode (0o750 set AFTER install).
            hook_path.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
            res_install = hooks.install_hooks(root, hooks=("pre-commit",), append=True)
            self.assertEqual(res_install["updated"], ["pre-commit"])
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(hook_path.lstat().st_mode), 0o755)
                os.chmod(hook_path, 0o750)
            self.assertNotIn(b"\r\n", hook_path.read_bytes())

            res_un = hooks.uninstall_hooks(root, hooks=("pre-commit",))
            self.assertEqual(res_un["stripped"], ["pre-commit"])
            self.assertEqual(hook_path.read_text(encoding="utf-8").strip(), "#!/bin/sh\necho custom")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(hook_path.lstat().st_mode), 0o750)
            leftovers = [p.name for p in hooks_dir.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # 5. _run_git passes stdin=subprocess.DEVNULL.
            with mock.patch.object(hooks.subprocess, "run") as spy_run:
                spy_run.return_value = subprocess.CompletedProcess(["git"], 0, "", "")
                hooks._run_git(["rev-parse", "--git-dir"], cwd=root)
                self.assertEqual(spy_run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)


class TestStartupImportBudgetsIter40(unittest.TestCase):
    def test_startup_modules_within_locked_budgets(self) -> None:
        info = doctor._startup_modules()
        self.assertEqual(info["cli_parser"], 6)
        self.assertEqual(info["mcp_server"], 3)
        self.assertEqual(info["mcp_scan"], 3)
        self.assertEqual(info["top_tui"], 10)
        self.assertLessEqual(info["adapters_load"], 4)
        self.assertFalse(info["sqlite3_loaded"])


if __name__ == "__main__":
    unittest.main()
