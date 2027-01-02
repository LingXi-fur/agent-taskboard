"""Iter 41 security, integrity, and cross-platform hardening regressions.

Covers:
1. storage.py + archive.py: symlink/reparse/non-regular/FIFO rejection in move/update/create
   (including pre-lock lock_root validation), macOS `/tmp` normalization + nearest-ancestor
   symlink rejection in `prepare_safe_output_path`, case-insensitive `.MD` archive listing /
   apply / restore + dedup + filename-stem ID binding, dangling worktree detection (`lexists`),
   and pre-1970 `--keep-recent` sorting safety.
2. workspace.py + cli.py: bounded `_read_workspace_text` (preserving dotfile symlinks,
   rejecting FIFOs/oversized files), `ConfigError` wrapping for invalid UTF-8, NUL bytes,
   unreadable paths, and deep TOML recursion, `_inspect_repo` isolation on symlink loops,
   NUL bytes, `chmod 000` (`PermissionError`), and bare-repo errors, `.MD` + filename-stem
   ID binding in `_load_repo_sheets`, atomic non-symlink `workspace init` + macOS `/tmp`.
3. cache.py: non-vacuous symlink/reparse/oversized/non-finite (`NaN`/`Infinity`) cache JSON
   rejection in `_read_record`, `_prune_locked`, and `_atomic_write_json` (starting from a
   verified valid `CacheRecord`).
4. lint.py + report.py + gitops.py: ref-flag injection guards (`--output=...`, `--help`, NUL)
   in `gitops.revision_range`, `report.build_report`, `report._diffstat`, `report._commits`,
   and `lint._git_tree_paths` (plus `--`, `stdin=DEVNULL`, `timeout`), non-linked + filename-bound
   known ID scan in `lint`, non-git worktree isolation in `report.build_report`, atomic
   non-symlink `report.write_output` (including macOS `/tmp` and symlinked ancestor + missing subdir).
5. stale.py + export.py + stats.py + peer_review.py + render.py + quick wins:
   symlinked-parent/FIFO/traversal defense in `find_conflict_markers`, `repo_root` forwarding in
   `stale_reason` & `stale_fields`, non-finite `file_ts`/`now` safety in `stale_fields`,
   `commit_resolved` & `case_only_miss` handling in `export.build_export`, `_segment_usage`
   bool/NaN/Inf/neg/huge-int handling, extreme timestamp & forced `astimezone` overflow safety
   across all 5 modules, `O_NOFOLLOW` in `completion._extract_header_text`, `storage.replace_atomic`
   Windows fallback in `mcp_install`, `stdin=DEVNULL` in `doctor._is_path_gitignored`, and locked
   startup budgets.
"""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_taskboard import (
    _fingerprint,
    archive,
    cache,
    cli,
    completion,
    config,
    doctor,
    export,
    gitops,
    lint,
    mcp_install,
    peer_review,
    render,
    report,
    sheet as sheet_mod,
    stale,
    stats,
    storage,
    workspace,
)
from agent_taskboard.errors import AtbError, ConfigError


def _make_sheet(
    task_id: str = "T001",
    *,
    title: str = "Sample task",
    status: str = "done",
    branch: str = "",
    base: str = "main",
    created: str | datetime = "2026-01-01T00:00:00Z",
    depends: list[str] | None = None,
    allow: list[str] | None = None,
    body: str = "\n## Acceptance\n\n- [ ] pass\n",
) -> sheet_mod.Sheet:
    return sheet_mod.Sheet(
        id=task_id,
        title=title,
        agent="codex",
        status=status,
        branch=branch,
        base=base,
        created=created,
        depends=list(depends or []),
        allow=list(allow or ["src/app.py"]),
        body=body,
    )


def _init_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=str(root), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=str(root), check=True)
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (root / ".taskboard" / "tasks").mkdir(parents=True, exist_ok=True)
    (root / ".taskboard" / "config.toml").write_text(
        'target = "main"\nworktree_root = "../wt"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(root), check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(root), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return root


class StorageAndArchiveHardeningTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX symlink/FIFO test")
    def test_move_update_create_and_read_refuse_symlinks_and_fifos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            board = root / ".taskboard"
            tasks = board / "tasks"
            arch = board / "archive"
            tasks.mkdir(parents=True)
            arch.mkdir(parents=True)

            secret = Path(tmp) / "secret.txt"
            secret.write_text("TOP_SECRET\n", encoding="utf-8")
            linked_sheet = tasks / "T001.md"
            linked_sheet.symlink_to(secret)

            with self.assertRaises(OSError) as ctx:
                storage.move_sheet_no_overwrite(linked_sheet, arch / "T001.md")
            self.assertEqual(ctx.exception.errno, errno.ELOOP)
            self.assertFalse(os.path.lexists(arch / "T001.md"))
            self.assertEqual(secret.read_text(encoding="utf-8"), "TOP_SECRET\n")

            with self.assertRaises(AtbError):
                storage.update_task_sheet(linked_sheet, _make_sheet("T001", status="todo"))
            self.assertEqual(secret.read_text(encoding="utf-8"), "TOP_SECRET\n")

            # Symlinked archive directory is rejected before locking or moving
            real_sheet = tasks / "T002.md"
            real_sheet.write_text(sheet_mod.dump(_make_sheet("T002")), encoding="utf-8")
            outside_dir = Path(tmp) / "outside_dir"
            outside_dir.mkdir()
            arch.rmdir()
            arch.symlink_to(outside_dir)
            with self.assertRaises(OSError):
                storage.move_sheet_no_overwrite(real_sheet, arch / "T002.md")
            self.assertTrue(real_sheet.exists())
            self.assertFalse((outside_dir / "T002.md").exists())

            # create_task_sheet refuses symlinked/non-dir .taskboard cleanly with AtbError
            bad_repo = Path(tmp) / "bad_repo"
            bad_repo.mkdir()
            (bad_repo / ".taskboard").write_text("not a dir", encoding="utf-8")
            with self.assertRaises(AtbError):
                storage.create_task_sheet(bad_repo, lambda tid: _make_sheet(tid, status="todo"))

            # POSIX FIFO rejected cleanly (never blocks) in _read_regular_bytes and lock_root
            if hasattr(os, "mkfifo"):
                fifo_file = Path(tmp) / "pipe.md"
                os.mkfifo(fifo_file)
                with self.assertRaises(OSError):
                    storage._read_regular_bytes(fifo_file)

                fifo_repo = Path(tmp) / "fifo_repo"
                fifo_repo.mkdir()
                fifo_board = fifo_repo / ".taskboard"
                os.mkfifo(fifo_board)
                with self.assertRaises(OSError):
                    storage.move_sheet_no_overwrite(
                        fifo_board / "tasks" / "T001.md",
                        fifo_board / "archive" / "T001.md",
                    )

    def test_archive_uppercase_md_restore_dedup_and_pre1970_sort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            tasks = root / ".taskboard" / "tasks"
            arch = root / ".taskboard" / "archive"
            tasks.mkdir(parents=True)
            arch.mkdir(parents=True)
            (root / ".taskboard" / "config.toml").write_text(
                'target = "main"\nworktree_root = "../wt"\n',
                encoding="utf-8",
            )

            # Uppercase .MD with matching id loads; spoofed filename with mismatched id is skipped
            (arch / "T001.MD").write_text(sheet_mod.dump(_make_sheet("T001", title="Upper")), encoding="utf-8")
            (arch / "evil.md").write_text(sheet_mod.dump(_make_sheet("T999")), encoding="utf-8")
            if os.name != "nt":
                outside = Path(tmp) / "outside.md"
                outside.write_text(sheet_mod.dump(_make_sheet("T002")), encoding="utf-8")
                (arch / "T002.md").symlink_to(outside)

            archived = archive.list_archived(root)
            self.assertEqual([item["id"] for item in archived], ["T001"])

            # restore_archived works on .MD even on case-sensitive Linux
            restored = archive.restore_archived(root, "T001")
            self.assertTrue(restored["restored"])
            self.assertTrue((tasks / "T001.md").is_file())
            self.assertEqual(archive.list_archived(root), [])

            # Re-creating T001.MD in archive while T001.md is active refuses restore (no duplicate)
            (arch / "T001.MD").write_text(sheet_mod.dump(_make_sheet("T001")), encoding="utf-8")
            with self.assertRaises(AtbError):
                archive.restore_archived(root, "T001")

            # On case-sensitive filesystems, .md + .MD dedup prefers .md cleanly
            (arch / "T005.MD").write_text(sheet_mod.dump(_make_sheet("T005", title="Upper")), encoding="utf-8")
            (arch / "T005.md").write_text(sheet_mod.dump(_make_sheet("T005", title="Lower")), encoding="utf-8")
            t005_entries = [item for item in archive.list_archived(root) if item["id"] == "T005"]
            self.assertEqual(len(t005_entries), 1)
            self.assertEqual(t005_entries[0]["title"], "Lower")

            # Pre-1970 created dates sort safely under --keep-recent without calling .timestamp()
            cfg = config.load_config(root)
            s_old = _make_sheet("T010", status="done", created=datetime(1960, 1, 1, tzinfo=timezone.utc))
            s_new = _make_sheet("T011", status="done", created=datetime(2026, 6, 1, tzinfo=timezone.utc))
            with patch.object(archive, "_local_branches", return_value=set()):
                result = archive.collect_archive_candidates(
                    root, cfg, [s_old, s_new], keep_recent=1,
                )
            self.assertEqual([c["id"] for c in result["candidates"]], ["T010"])
            self.assertEqual([s["id"] for s in result["skipped"]], ["T011"])

    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_archive_treats_dangling_worktree_symlink_as_leftover(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / ".taskboard" / "tasks").mkdir(parents=True)
            (root / ".taskboard" / "config.toml").write_text(
                'target = "main"\nworktree_root = "../wt"\n',
                encoding="utf-8",
            )
            wt_root = Path(tmp) / "wt"
            wt_root.mkdir()
            (wt_root / "T001").symlink_to(Path(tmp) / "nonexistent_target")

            cfg = config.load_config(root)
            s1 = _make_sheet("T001", status="done")
            with patch.object(archive, "_local_branches", return_value=set()):
                result = archive.collect_archive_candidates(root, cfg, [s1])
            self.assertEqual(result["candidates"], [])
            self.assertEqual(len(result["skipped"]), 1)
            self.assertEqual(result["skipped"][0]["reason"], archive.REASON_LEFTOVER_WORKTREE_OR_BRANCH)


class WorkspaceAndCliInitHardeningTests(unittest.TestCase):
    def test_load_workspace_wraps_utf8_recursion_nul_fifo_and_oversized_as_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Invalid UTF-8
            bad_utf8 = base / "bad.toml"
            bad_utf8.write_bytes(b"\xff\xfe[[repos]]\n")
            with self.assertRaises(ConfigError):
                workspace.load_workspace(bad_utf8)

            # Deeply nested TOML recursion error
            deep = base / "deep.toml"
            deep.write_text("a = " + "[" * 2000 + "]" * 2000 + "\n", encoding="utf-8")
            with self.assertRaises(ConfigError):
                workspace.load_workspace(deep)

            # NUL byte in path raises ConfigError (not raw ValueError)
            with self.assertRaises(ConfigError):
                workspace.load_workspace(str(base / "bad\x00ws.toml"))

            # Oversized workspace file
            big = base / "big.toml"
            big.write_text('[[repos]]\nname = "x"\npath = "/tmp"\n' + ("#" * 128), encoding="utf-8")
            with patch.object(workspace, "_MAX_WORKSPACE_BYTES", 32):
                with self.assertRaises(ConfigError):
                    workspace.load_workspace(big)

            # POSIX FIFO rejected cleanly (never hangs)
            if os.name != "nt" and hasattr(os, "mkfifo"):
                fifo_ws = base / "ws.fifo"
                os.mkfifo(fifo_ws)
                with self.assertRaises(ConfigError):
                    workspace.load_workspace(fifo_ws)
                with self.assertRaises(OSError):
                    workspace._read_workspace_text(fifo_ws)

            # Dotfile symlink to valid workspace.toml continues to work
            if os.name != "nt":
                repo = _init_git_repo(base / "repo")
                real_ws = base / "real_ws.toml"
                real_ws.write_text(f'[[repos]]\nname = "demo"\npath = "{repo.as_posix()}"\n', encoding="utf-8")
                linked_ws = base / "dotfile_ws.toml"
                linked_ws.symlink_to(real_ws)
                repos = workspace.load_workspace(linked_ws)
                self.assertEqual(len(repos), 1)
                self.assertTrue(repos[0].available)

    @unittest.skipIf(os.name == "nt", "POSIX symlink/chmod test")
    def test_workspace_inspect_isolates_loop_nul_chmod_and_cli_init_output_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            loop_a = base / "loop_a"
            loop_b = base / "loop_b"
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)

            inspected_loop = workspace._inspect_repo("broken", str(loop_a), base)
            self.assertFalse(inspected_loop.available)
            self.assertIsNotNone(inspected_loop.error)

            inspected_nul = workspace._inspect_repo("nul", "bad\x00path", base)
            self.assertFalse(inspected_nul.available)
            self.assertIsNotNone(inspected_nul.error)

            # Unreadable directory (chmod 000) yields available=False (when not root)
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                locked = base / "locked"
                locked.mkdir()
                (locked / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
                locked.chmod(0)
                try:
                    inspected_perm = workspace._inspect_repo("locked", str(locked), base)
                    self.assertFalse(inspected_perm.available)
                finally:
                    locked.chmod(0o700)

            repo = _init_git_repo(base / "repo")
            tasks = repo / ".taskboard" / "tasks"
            (tasks / "T001.MD").write_text(sheet_mod.dump(_make_sheet("T001", status="todo", title="Upper")), encoding="utf-8")
            (tasks / "T001.md").write_text(sheet_mod.dump(_make_sheet("T001", status="todo", title="Lower")), encoding="utf-8")
            (tasks / "spoof.md").write_text(sheet_mod.dump(_make_sheet("T002", status="todo")), encoding="utf-8")
            outside = base / "outside.md"
            outside.write_text(sheet_mod.dump(_make_sheet("T003", status="todo")), encoding="utf-8")
            (tasks / "T003.md").symlink_to(outside)

            sheets = workspace._load_repo_sheets(repo)
            self.assertEqual([s.id for s in sheets], ["T001"])
            self.assertEqual(sheets[0].title, "Lower")

            # cmd_workspace init refuses symlink target AND symlinked ancestor + missing subdir
            ws_target = base / "ws_link.toml"
            ws_target.symlink_to(base / "would_clobber.toml")
            err = io.StringIO()
            with redirect_stderr(err):
                code = cli.main(["workspace", "init", str(repo), "--out", str(ws_target), "--force"])
            self.assertNotEqual(code, 0)
            self.assertFalse((base / "would_clobber.toml").exists())

            outside_dir = base / "outside_ws_dir"
            outside_dir.mkdir()
            dir_link = base / "dir_link"
            dir_link.symlink_to(outside_dir)
            err2 = io.StringIO()
            with redirect_stderr(err2):
                code2 = cli.main([
                    "workspace", "init", str(repo),
                    "--out", str(dir_link / "missing_sub" / "workspace.toml"),
                    "--force",
                ])
            self.assertNotEqual(code2, 0)
            self.assertFalse((outside_dir / "missing_sub").exists())

            # On macOS, /tmp/* normalizes cleanly to /private/tmp/* instead of false-failing
            if os.path.islink("/tmp") and os.readlink("/tmp") == "private/tmp":
                tmp_ws = Path("/tmp") / f"atb-iter41-ws-{os.getpid()}.toml"
                try:
                    out_buf = io.StringIO()
                    with redirect_stdout(out_buf):
                        code_tmp = cli.main([
                            "workspace", "init", str(repo), "--out", str(tmp_ws), "--force",
                        ])
                    self.assertEqual(code_tmp, 0)
                    self.assertTrue(tmp_ws.is_file())
                finally:
                    tmp_ws.unlink(missing_ok=True)


class CacheHardeningTests(unittest.TestCase):
    def test_cache_rejects_nonfinite_oversized_and_symlink_records_non_vacuously(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            cdir.mkdir()
            src = Path(tmp) / "session.jsonl"
            src.write_text("{}\n", encoding="utf-8")
            st = src.stat()

            # Step 1: Write a genuinely VALID record and verify fresh ParseCache reads it!
            writer = cache.ParseCache(cdir)
            valid_meta = {
                "id": "s1",
                "cwd": str(Path(tmp)),
                "started_at": datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
                "last_active_at": datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc),
                "branch": "main",
                "model": "gpt-5",
                "last_message": "done",
                "last_message_role": "assistant",
                "pending_user_turn": False,
                "extra": {"score": 1.5},
            }
            writer.put("codex", src, st, valid_meta, has_usage=True, usage={"input": 10})
            writer.flush()

            real = writer._key(src, None)
            fname = cache._cache_filename("codex", real)
            rec_path = cdir / fname
            valid_json = rec_path.read_text(encoding="utf-8")
            baseline = cache.ParseCache(cdir).get("codex", src, st)
            self.assertIsNotNone(baseline)
            self.assertEqual(baseline.meta["extra"]["score"], 1.5)

            # Step 2: Oversized record rejected BEFORE Path.read_text is called!
            with patch.object(cache, "_MAX_RECORD_BYTES", 16), patch.object(
                Path, "read_text", side_effect=AssertionError("read_text must not run on oversized cache")
            ):
                self.assertIsNone(cache.ParseCache(cdir).get("codex", src, st))

            # Step 3: Non-finite JSON constant (NaN / Infinity) in extra rejected by parse_constant
            nan_json = valid_json.replace("1.5", "NaN", 1)
            self.assertIn("NaN", nan_json)
            rec_path.write_text(nan_json, encoding="utf-8")
            self.assertIsNone(cache.ParseCache(cdir).get("codex", src, st))

            inf_json = valid_json.replace("1.5", "Infinity", 1)
            rec_path.write_text(inf_json, encoding="utf-8")
            self.assertIsNone(cache.ParseCache(cdir).get("codex", src, st))

            # Step 4: Symlink pointing to a VALID matching outside JSON record rejected on read & write
            if os.name != "nt":
                outside = Path(tmp) / "outside_valid.json"
                outside.write_text(valid_json, encoding="utf-8")
                rec_path.unlink()
                rec_path.symlink_to(outside)
                self.assertIsNone(cache.ParseCache(cdir).get("codex", src, st))
                with self.assertRaises(OSError):
                    cache._atomic_write_json(rec_path, {"ok": True})
                self.assertEqual(outside.read_text(encoding="utf-8"), valid_json)

                # _prune_locked visits codex__*.json when marked complete and skips symlinked records
                pc_prune = cache.ParseCache(cdir)
                pc_prune.mark_adapter_complete("codex")
                self.assertEqual(pc_prune._prune_locked(), 0)
                self.assertTrue(os.path.lexists(rec_path))
                self.assertEqual(outside.read_text(encoding="utf-8"), valid_json)


class LintAndReportHardeningTests(unittest.TestCase):
    def test_lint_blocks_flag_ref_passes_hardened_git_args_and_binds_stem_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(Path(tmp) / "repo")
            with patch.object(lint.subprocess, "run", side_effect=AssertionError("git must not run")):
                self.assertIsNone(lint._git_tree_paths(repo, "--help"))
                self.assertIsNone(lint._git_tree_paths(repo, "-x"))
                self.assertIsNone(lint._git_tree_paths(repo, "main\x00evil"))
                self.assertIsNone(lint._git_tree_paths(repo, ""))

            # Valid ref passes --, stdin=DEVNULL, and timeout
            captured: dict[str, object] = {}
            real_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                captured["cmd"] = list(cmd)
                captured["stdin"] = kwargs.get("stdin")
                captured["timeout"] = kwargs.get("timeout")
                return real_run(cmd, *args, **kwargs)

            with patch.object(lint.subprocess, "run", side_effect=spy_run):
                tree = lint._git_tree_paths(repo, "HEAD")
            self.assertIsNotNone(tree)
            self.assertEqual(captured["cmd"][-1], "--")
            self.assertIs(captured["stdin"], subprocess.DEVNULL)
            self.assertEqual(captured["timeout"], 15)

            tasks = repo / ".taskboard" / "tasks"
            (tasks / "T001.MD").write_text(sheet_mod.dump(_make_sheet("T001", status="todo")), encoding="utf-8")
            (tasks / "spoof.md").write_text(sheet_mod.dump(_make_sheet("T099", status="todo")), encoding="utf-8")
            if os.name != "nt":
                outside = Path(tmp) / "outside.md"
                outside.write_text(sheet_mod.dump(_make_sheet("T088", status="todo")), encoding="utf-8")
                (tasks / "T088.md").symlink_to(outside)

            known = lint._scan_known_task_ids(repo)
            self.assertIn("T001", known)
            self.assertNotIn("T099", known)
            self.assertNotIn("T088", known)

    def test_report_blocks_flag_injection_in_build_report_diffstat_commits_and_output_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_git_repo(base / "repo")
            cfg = config.load_config(repo)
            s1 = _make_sheet("T001", status="doing", branch="task/T001", base="--help")

            with patch.object(report, "_git", side_effect=AssertionError("git must not run")):
                self.assertEqual(report._commits(repo, cfg, s1, base_rev="--help", head_rev="HEAD"), [])
                self.assertEqual(report._commits(repo, cfg, s1, base_rev="main", head_rev="-n1"), [])
                self.assertEqual(report._commits(repo, cfg, s1, base_rev="main\x00a", head_rev="HEAD"), [])

            # P0 regression: sheet.base = "--output=..." with missing cfg.target MUST NOT write file!
            subprocess.run(["git", "branch", "task/T001"], cwd=str(repo), check=True)
            pwn_target = base / "pwned_diff.txt"
            cfg_no_target = config.Config(target="nonexistent-target", worktree_root="../wt", repo_root=repo)
            s_evil = _make_sheet(
                "T001", status="doing", branch="task/T001",
                base=f"--output={pwn_target.as_posix()}",
            )
            with self.assertRaises(gitops.GitError):
                report.build_report(repo, cfg_no_target, s_evil)
            self.assertFalse(pwn_target.exists())
            self.assertEqual(
                report._diffstat(repo, cfg_no_target, s_evil),
                {"files": 0, "insertions": 0, "deletions": 0},
            )
            self.assertFalse(pwn_target.exists())
            with self.assertRaises(gitops.GitError):
                gitops.revision_range(f"--output={pwn_target.as_posix()}", "HEAD", repo)

            # Non-git directory inside repo at worktree path must NOT leak parent repo edits
            (repo / ".taskboard" / "config.toml").write_text(
                'target = "main"\nworktree_root = ".wt"\n',
                encoding="utf-8",
            )
            cfg_inside = config.load_config(repo)
            (repo / "src" / "dirty.py").write_text("dirty\n", encoding="utf-8")
            plain_wt = repo / ".wt" / "T001"
            plain_wt.mkdir(parents=True)
            s_unstarted = _make_sheet("T001", status="todo", branch="")
            data = report.build_report(repo, cfg_inside, s_unstarted)
            self.assertEqual(data["scope"]["uncommitted"], [])

            # write_output refuses symlink target AND symlinked ancestor + missing subdir
            out_file = base / "report.md"
            report.write_output(out_file, "# Report\n")
            self.assertEqual(out_file.read_text(encoding="utf-8"), "# Report\n")
            if os.name != "nt":
                secret = base / "secret.md"
                secret.write_text("SAFE\n", encoding="utf-8")
                link_out = base / "report_link.md"
                link_out.symlink_to(secret)
                with self.assertRaises(AtbError):
                    report.write_output(link_out, "# Clobber\n")
                self.assertEqual(secret.read_text(encoding="utf-8"), "SAFE\n")

                outside_dir = base / "outside_rep"
                outside_dir.mkdir()
                anc_link = base / "anc_link"
                anc_link.symlink_to(outside_dir)
                with self.assertRaises(AtbError):
                    report.write_output(anc_link / "missing_sub" / "report.md", "# Escape\n")
                self.assertFalse((outside_dir / "missing_sub").exists())

                # On macOS, writing directly to /tmp/* succeeds cleanly via _native_path
                if os.path.islink("/tmp") and os.readlink("/tmp") == "private/tmp":
                    tmp_rep = Path("/tmp") / f"atb-iter41-report-{os.getpid()}.md"
                    try:
                        report.write_output(tmp_rep, "# OK\n")
                        self.assertEqual(tmp_rep.read_text(encoding="utf-8"), "# OK\n")
                    finally:
                        tmp_rep.unlink(missing_ok=True)


class StaleExportDatesAndQuickWinsTests(unittest.TestCase):
    def test_find_conflict_markers_blocks_traversal_symlink_parents_and_fifo(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            wt = base / "wt"
            wt.mkdir()
            outside = base / "outside"
            outside.mkdir()
            conflict_text = "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> other\n"
            (outside / "leak.txt").write_text(conflict_text, encoding="utf-8")
            (wt / "real.txt").write_text(conflict_text, encoding="utf-8")

            self.assertIsNone(stale.find_conflict_markers(wt, ["../outside/leak.txt"]))
            self.assertIsNone(stale.find_conflict_markers(wt, [str(outside / "leak.txt")]))
            self.assertIsNone(stale.find_conflict_markers(wt, ["a\\b", "bad\x00name", "C:drive.txt"]))
            if os.name != "nt":
                (wt / "sub").symlink_to(outside)
                self.assertIsNone(stale.find_conflict_markers(wt, ["sub/leak.txt"]))
                if hasattr(os, "mkfifo"):
                    os.mkfifo(wt / "pipe.txt")
                    self.assertIsNone(stale.find_conflict_markers(wt, ["pipe.txt"]))
            self.assertEqual(stale.find_conflict_markers(wt, ["../outside/leak.txt", "real.txt"]), "real.txt")

    def test_export_segment_usage_huge_int_commit_resolved_and_case_only_miss(self):
        seg_bad = SimpleNamespace(usage={
            "input": True,
            "output": float("nan"),
            "cache_read": float("inf"),
            "cache_write": -5,
            "reasoning": "100",
        })
        self.assertIsNone(export._segment_usage([seg_bad]))

        huge_int = 10**400
        seg_mix = SimpleNamespace(usage={"input": 42, "output": False, "reasoning": -1, "cache_read": huge_int})
        self.assertEqual(export._segment_usage([seg_mix]), {"input": 42, "cache_read": huge_int})

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(Path(tmp) / "repo")
            cfg = config.load_config(repo)
            wt = Path(tmp) / "wt" / "T001"
            wt.mkdir(parents=True)
            s_deleted = _make_sheet("T001", status="doing", branch="task/deleted")
            with patch.object(gitops, "commit_time", side_effect=AssertionError("should skip commit_time")):
                stale.file_activity_at(
                    s_deleted, cfg, repo, commit_ts=None, commit_resolved=True, uncommitted_paths=[],
                )

            # build_export case_only_miss: snapshot has "task/t001" while sheet has "task/T001"
            # -> commit_resolved must be False so commit_time fallback is NOT skipped!
            s_case = _make_sheet("T001", status="doing", branch="task/T001")
            seen_resolved: list[bool] = []
            orig_activity = stale.file_activity_at

            def spy_activity(*args, **kwargs):
                seen_resolved.append(bool(kwargs.get("commit_resolved", False)))
                return orig_activity(*args, **kwargs)

            with patch.object(
                export, "_branch_heads", return_value={"task/t001": {"oid": "a" * 40, "committer_time": 1700000000.0}}
            ), patch.object(
                export.config, "sessions_enabled", return_value=False
            ), patch.object(
                export.stale, "file_activity_at", side_effect=spy_activity
            ), patch.object(
                gitops, "commit_time", return_value=1700000000.0
            ):
                export.build_export(repo, cfg, [s_case], use_cache=False)
            self.assertEqual(seen_resolved, [False])

    def test_extreme_timestamps_and_astimezone_overflow_never_crash(self):
        self.assertIsNone(stale.iso_utc(float("nan")))
        self.assertIsNone(stale.iso_utc(1e20))
        self.assertIsNone(stale.iso_utc(True))
        self.assertIsNone(export._iso(True))
        self.assertIsNone(export._iso(1e20))
        self.assertIsNone(peer_review._format_commit_time(True))
        self.assertIsNone(peer_review._format_commit_time(float("nan")))
        self.assertIsNone(peer_review._format_commit_time(1e20))

        # stale_fields survives NaN/Inf file_ts and now without crashing
        cfg = config.Config(target="main", worktree_root="../wt", repo_root=Path("."))
        s_doing = _make_sheet("T001", status="doing")
        res_nan = stale.stale_fields(
            s_doing, cfg, Path("."),
            file_ts=float("nan"), session_info=None, ahead=0,
            test_result=None, all_paths=[], now=float("inf"),
        )
        self.assertIsNone(res_nan["file_activity_at"])
        self.assertFalse(res_nan["stale"])

        # Forced astimezone OverflowError / OSError in render._notes_lines and peer_review._format_commit_time
        class _OverflowAstimezoneDT(datetime):
            def astimezone(self, tz=None):
                raise OverflowError("date value out of range")

        overflow_dt = _OverflowAstimezoneDT(9999, 12, 31, 23, 59, tzinfo=timezone.utc)
        with patch.object(render, "datetime") as mock_render_dt:
            mock_render_dt.fromisoformat.return_value = overflow_dt
            lines = render._notes_lines(
                {"notes": [{"timestamp": "9999-12-31T23:59:00Z", "by": "agent", "text": "hello"}]},
                zh=False,
            )
        self.assertEqual(len(lines), 1)
        self.assertIn("9999-12-31T23:59:00Z", lines[0])

        with patch.object(peer_review, "datetime") as mock_pr_dt:
            mock_pr_dt.fromtimestamp.return_value = overflow_dt
            formatted = peer_review._format_commit_time(1700000000.0)
        self.assertEqual(formatted, "9999-12-31 23:59")

        # Simulate Windows-like OSError on .timestamp() in stale, stats, and export
        class _FakeDT(datetime):
            def timestamp(self):
                raise OSError(errno.EINVAL, "Invalid argument")

        fake_dt = _FakeDT(1960, 1, 1, tzinfo=timezone.utc)
        self.assertIsNone(stale._dt_to_utc_timestamp(fake_dt))
        self.assertIsNone(stats._created_ts(_make_sheet("T001", created=fake_dt)))

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            with patch.object(
                stats.checks, "last_test_record",
                return_value={"timestamp": "1960-01-01T00:00:00Z", "exit_code": 0},
            ):
                with patch.object(stats, "datetime") as mock_dt:
                    mock_dt.fromisoformat.return_value = fake_dt
                    ts, code = stats._last_test(repo, "T001")
                    self.assertIsNone(ts)
                    self.assertEqual(code, 0)
            with patch.object(
                export.checks, "last_test_record",
                return_value={"timestamp": "1960-01-01T00:00:00Z", "exit_code": 0},
            ):
                with patch.object(export, "datetime") as mock_dt:
                    mock_dt.fromisoformat.return_value = fake_dt
                    self.assertIsNone(export._run_last_ts(repo, "T001"))

    def test_quick_wins_stale_fields_repo_root_mcp_install_and_startup_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real.md"
            real.write_text('+++\nid = "T001"\nstatus = "todo"\ntitle = "ok"\n+++\n', encoding="utf-8")
            self.assertIn('id = "T001"', completion._extract_header_text(str(real)) or "")
            if os.name != "nt":
                link = base / "link.md"
                link.symlink_to(real)
                self.assertIsNone(completion._extract_header_text(str(link)))

            # doctor._is_path_gitignored passes stdin=subprocess.DEVNULL
            seen: dict[str, object] = {}

            def fake_run(*args, **kwargs):
                seen.update(kwargs)
                return subprocess.CompletedProcess(args[0], 0, b"", b"")

            with patch.object(doctor.subprocess, "run", side_effect=fake_run):
                self.assertTrue(doctor._is_path_gitignored(base, ".taskboard/run.log"))
            self.assertIs(seen.get("stdin"), subprocess.DEVNULL)

            # stale_reason & stale_fields forward repo_root to resolve_worktree
            repo = _init_git_repo(base / "repo")
            wt = base / "wt" / "T001"
            wt.mkdir(parents=True)
            (wt / "conflict.py").write_text(
                "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> other\n",
                encoding="utf-8",
            )
            s_doing = _make_sheet("T001", status="doing", branch="task/T001")
            cfg_wrong_root = config.Config(target="main", worktree_root="../wt", repo_root=Path("/nonexistent"))
            reason = stale.stale_reason(
                s_doing, cfg_wrong_root, repo,
                all_paths=["conflict.py"], ahead=1, test_result=None, session_info=None,
            )
            self.assertEqual(reason, f"{stale.REASON_CONFLICT}: conflict.py")

            fields = stale.stale_fields(
                s_doing, cfg_wrong_root, repo,
                file_ts=1_000.0, session_info=None, ahead=1, test_result=None,
                all_paths=["conflict.py"], uncommitted_paths=[], now=100_000.0,
            )
            self.assertTrue(fields["stale"])
            self.assertEqual(fields["stale_reason"], f"{stale.REASON_CONFLICT}: conflict.py")

            # mcp_install fallback (parent_fd is None) uses storage.replace_atomic
            cfg_json = base / "mcp.json"
            cfg_json.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            out = io.StringIO()
            with patch.object(_fingerprint, "_USE_DIR_FD", False), patch.object(
                storage, "replace_atomic", wraps=storage.replace_atomic
            ) as replace_spy, redirect_stdout(out):
                code = cli.main(["mcp", "--install", "claude", "--target", str(cfg_json), "--apply"])
            self.assertEqual(code, 0)
            self.assertGreaterEqual(replace_spy.call_count, 1)

            # Locked startup import budgets remain intact (6 / 3 / 3 / 10 / 3 / False)
            startup = doctor._startup_modules()
            self.assertEqual(startup["cli_parser"], 6)
            self.assertEqual(startup["mcp_server"], 3)
            self.assertEqual(startup["mcp_scan"], 3)
            self.assertEqual(startup["top_tui"], 10)
            self.assertEqual(startup["adapters_load"], 3)
            self.assertFalse(startup["sqlite3_loaded"])


if __name__ == "__main__":
    unittest.main()
