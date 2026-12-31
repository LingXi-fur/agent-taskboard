"""Regression & performance tests for Iter 36:
- Top 1: `atb pr --copy` / `atb standup --copy` ClipboardResult fix, `--out` OSError -> AtbError,
  and Web/MCP `_action_sync_task` in-progress merge/rebase protection + `per_worktree` + `refs/heads/`
- Top 2: lightweight `readiness_only=True` `_done_readiness`, `refs/heads/` target consistency,
  and `serve._payload_task` using `runner.last_run_record`
- Top 3: hostile `~/.gitconfig` & non-ASCII resilience in `stats.py` / `gitops.py` + `stdin=DEVNULL`
- Top 4: Windows `storage.replace_atomic` retries, `_directory_lock(timeout=None)` EACCES fast-fail,
  and POSIX `0o600` `runner._write_text_atomic`
- Top 5: zero-waste Git fork reductions in `watch`, `sync --all`, `scan`, `resolve_target_commit`,
  `_branch_snapshot`, and `peer_review._read_branches`
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import (
    cache,
    checks,
    cli,
    clipboard,
    config,
    doctor,
    gitops,
    history,
    notes,
    peer_review,
    runner,
    scan,
    serve,
    sheet as sheet_mod,
    stats,
    storage,
    usage,
    watch,
)
from agent_taskboard.errors import AtbError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _clean_env(base: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
        "GIT_DIFF_OPTS",
        "GIT_EXTERNAL_DIFF",
        "ATB_NO_SESSIONS",
    ):
        env.pop(var, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(base)
    env["ATB_NO_SESSIONS"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SRC), env.get("PYTHONPATH")]))
    if extra:
        env.update(extra)
    return env


def _git(cwd: Path, base: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_clean_env(base),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _init_repo(base: Path, *, target: str = "main") -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, base, "init", "-q", "-b", "main")
    _git(repo, base, "config", "user.name", "Tester")
    _git(repo, base, "config", "user.email", "tester@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    (repo / ".taskboard" / "config.toml").write_text(
        f'target = "{target}"\nworktree_root = "../wts"\ntest = ""\nsessions = false\n',
        encoding="utf-8",
    )
    _git(repo, base, "add", "-A")
    _git(repo, base, "commit", "-qm", "init")
    return repo


def _add_task(
    base: Path,
    repo: Path,
    *,
    tid: str = "T001",
    status: str = "review",
    branch: str = "agent/t001",
    allow: list[str] | None = None,
    commit_change: bool = True,
) -> Path:
    base_sha = _git(repo, base, "rev-parse", "main").stdout.strip()
    wt = base / "wts" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")
    if commit_change:
        (wt / "src" / "app.py").write_text(f"changed by {tid}\nline2\nline3\n", encoding="utf-8")
        _git(wt, base, "add", "src/app.py")
        _git(wt, base, "commit", "-qm", f"{tid} work")
    task = sheet_mod.Sheet(
        id=tid,
        title=f"Task {tid}",
        status=status,
        agent="codex",
        branch=branch,
        base=base_sha,
        allow=allow if allow is not None else ["src/**"],
        deny=[],
    )
    (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
        sheet_mod.dump(task), encoding="utf-8"
    )
    return wt


class Iter36CrashAndSyncTests(unittest.TestCase):
    def test_pr_copy_and_standup_copy_handle_clipboard_result_without_typeerror(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            _add_task(base, repo, tid="T001", status="review", branch="agent/t001")

            for result, expect_warn in (
                (clipboard.ClipboardResult(ok=True, backend="pbcopy"), False),
                (clipboard.ClipboardResult(ok=False, backend=None), True),
            ):
                with self.subTest(ok=result.ok), contextlib.chdir(repo), \
                        mock.patch.object(clipboard, "copy_text", return_value=result) as copy_spy:
                    out_pr, err_pr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out_pr), contextlib.redirect_stderr(err_pr):
                        rc = cli.main(["pr", "T001", "--copy", "--json", "--lang", "en"])
                    self.assertEqual(rc, 0)
                    parsed_pr = json.loads(out_pr.getvalue())
                    self.assertEqual(parsed_pr["id"], "T001")
                    self.assertEqual("warning:" in err_pr.getvalue(), expect_warn)

                    out_st, err_st = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out_st), contextlib.redirect_stderr(err_st):
                        rc2 = cli.main(["standup", "--copy", "--json", "--lang", "en"])
                    self.assertEqual(rc2, 0)
                    parsed_st = json.loads(out_st.getvalue())
                    self.assertIn("markdown", parsed_st)
                    self.assertEqual("warning:" in err_st.getvalue(), expect_warn)
                    self.assertEqual(copy_spy.call_count, 2)
                    # --json passes stream=sys.stderr so SSH OSC 52 never corrupts JSON stdout.
                    self.assertIs(copy_spy.call_args_list[0].kwargs.get("stream"), err_pr)
                    self.assertIs(copy_spy.call_args_list[1].kwargs.get("stream"), err_st)

    def test_pr_out_and_review_out_wrap_oserror_as_atb_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            _add_task(base, repo, tid="T001", status="review", branch="agent/t001")
            bad_target = base / "nonexistent_dir" / "out.md"

            with contextlib.chdir(repo):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc_pr = cli.main(["pr", "T001", "--out", str(bad_target)])
                self.assertEqual(rc_pr, 2)
                self.assertIn("cannot write PR output", err.getvalue())

                out2, err2 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                    rc_rev = cli.main(["review", "T001", "--out", str(bad_target)])
                self.assertEqual(rc_rev, 2)
                self.assertIn("cannot write review output", err2.getvalue())

    def test_serve_sync_refuses_in_progress_merge_without_aborting_user_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            wt = _add_task(base, repo, tid="T001", status="doing", branch="agent/t001")

            # Advance main on the same line to create a real merge conflict.
            (repo / "src" / "app.py").write_text("main change\nline2\nline3\n", encoding="utf-8")
            _git(repo, base, "add", "src/app.py")
            _git(repo, base, "commit", "-qm", "main advance")

            # Start a manual merge in the worktree and partially resolve the conflict.
            proc = _git(wt, base, "merge", "main", check=False)
            self.assertNotEqual(proc.returncode, 0)
            partial_resolution = "user hand-resolved content\nline2\nline3\n"
            (wt / "src" / "app.py").write_text(partial_resolution, encoding="utf-8")

            cfg = config.load_config(repo)
            with mock.patch.object(gitops, "merge_abort", side_effect=AssertionError("must not abort")), \
                    mock.patch.object(gitops, "rebase_abort", side_effect=AssertionError("must not abort")):
                for mode in ("merge", "rebase"):
                    status, body = serve._action_sync_task(
                        repo, cfg, "T001", {"mode": mode, "dry_run": False}
                    )
                    self.assertEqual(status, 409, body)
                    self.assertEqual(body.get("in_progress"), "merge")
                    self.assertIn("already in progress", body["error"])

            # User's partial manual resolution is untouched!
            self.assertEqual((wt / "src" / "app.py").read_text(encoding="utf-8"), partial_resolution)


class Iter36DoneReadinessAndTargetTests(unittest.TestCase):
    def test_done_readiness_skips_history_usage_diffstat_notes_and_empty_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            _add_task(base, repo, tid="T001", status="review", branch="agent/t001")
            cfg = config.load_config(repo)
            task = sheet_mod.parse((repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))

            full_payload = cli._review_payload(task, cfg, repo, "en")

            with mock.patch.object(history, "collect_task_history", side_effect=AssertionError("history called")), \
                    mock.patch.object(usage, "task_usage", side_effect=AssertionError("usage called")), \
                    mock.patch.object(gitops, "diff_stat", side_effect=AssertionError("diff_stat called")), \
                    mock.patch.object(gitops, "commit_time", side_effect=AssertionError("commit_time called")), \
                    mock.patch.object(notes, "recent_notes", side_effect=AssertionError("notes called")), \
                    mock.patch.object(checks, "compute_conflicts", side_effect=AssertionError("empty conflicts called")):
                blockers, warnings = cli._done_readiness(task, cfg, repo, lang="en")

            self.assertEqual(blockers, full_payload["blockers"])
            self.assertEqual(warnings, full_payload["warnings"])

            # When a second active task overlaps, readiness_only STILL detects overlap warnings!
            _add_task(base, repo, tid="T002", status="doing", branch="agent/t002")
            with mock.patch.object(history, "collect_task_history", side_effect=AssertionError("history called")), \
                    mock.patch.object(usage, "task_usage", side_effect=AssertionError("usage called")):
                blockers2, warnings2 = cli._done_readiness(task, cfg, repo, lang="en")
            self.assertEqual(blockers2, [])
            self.assertTrue(any(w["code"] == "task_conflict" for w in warnings2), warnings2)

    def test_refs_heads_target_and_serve_payload_task_last_run_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base, target="refs/heads/main")
            _add_task(base, repo, tid="T001", status="review", branch="agent/t001")
            cfg = config.load_config(repo)

            # upstream_status with refs/heads/main must not double-prefix refs/heads/refs/heads/main.
            bare = base / "origin.git"
            _git(base, base, "init", "--bare", "-q", "-b", "main", str(bare))
            _git(repo, base, "remote", "add", "origin", str(bare))
            _git(repo, base, "push", "-q", "-u", "origin", "main")
            up = gitops.upstream_status("refs/heads/main", cwd=repo)
            self.assertEqual(up["upstream"], "origin/main")
            self.assertEqual(up["ahead"], 0)
            self.assertEqual(up["behind"], 0)
            # Empty target after stripping refs/heads/ returns None safely.
            self.assertIsNone(gitops.upstream_ref("", cwd=repo))
            self.assertIsNone(gitops.upstream_ref("refs/heads/", cwd=repo))

            # serve._payload_task uses runner.last_run_record (not read_last_run_log).
            with mock.patch.object(runner, "read_last_run_log", side_effect=AssertionError("read_last_run_log called")), \
                    mock.patch.object(runner, "last_run_record", wraps=runner.last_run_record) as rec_spy:
                detail = serve._payload_task(repo, cfg, "T001")
            self.assertEqual(rec_spy.call_count, 1)
            self.assertIsNone(detail["last_agent_run"])

            # serve._action_done_task(..., merge=True) succeeds with target="refs/heads/main".
            sheet_path = repo / ".taskboard" / "tasks" / "T001.md"
            rev = storage.sheet_revision(sheet_path)
            status, body = serve._action_done_task(
                repo, cfg, "T001", {"merge": True, "expected_revision": rev}
            )
            self.assertEqual(status, 200, body)
            self.assertTrue(body["merged"])
            self.assertEqual(body["status"], "done")

            # CLI `atb done T002 --merge` also succeeds with target="refs/heads/main".
            _add_task(base, repo, tid="T002", status="review", branch="agent/t002", allow=["docs/**"], commit_change=False)
            wt2 = base / "wts" / "T002"
            (wt2 / "docs").mkdir(exist_ok=True)
            (wt2 / "docs" / "a.md").write_text("hi\n", encoding="utf-8")
            _git(wt2, base, "add", "docs/a.md")
            _git(wt2, base, "commit", "-qm", "T002 doc")
            with contextlib.chdir(repo):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["done", "T002", "--merge"])
            self.assertEqual(rc, 0)
            self.assertIn("merged", out.getvalue())


class Iter36GitconfigAndStdinTests(unittest.TestCase):
    def test_stats_and_gitops_survive_hostile_gitconfig_body_codeblock_and_unicode_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            # Hostile developer ~/.gitconfig settings.
            _git(repo, base, "config", "diff.noprefix", "true")
            _git(repo, base, "config", "diff.mnemonicPrefix", "true")
            _git(repo, base, "config", "diff.relative", "true")
            _git(repo, base, "config", "color.ui", "always")
            _git(repo, base, "config", "color.diff", "always")

            sheet_path = repo / ".taskboard" / "tasks" / "T001.md"
            t = sheet_mod.Sheet(
                id="T001", title="Stats test", status="todo", agent="codex",
                body='\n## Notes\n\n```toml\nstatus = "dropped"\n```\n',
            )
            sheet_path.write_text(sheet_mod.dump(t), encoding="utf-8")
            _git(repo, base, "add", ".taskboard/tasks/T001.md")
            _git(repo, base, "commit", "-qm", "create T001")

            t.status = "doing"
            sheet_path.write_text(sheet_mod.dump(t), encoding="utf-8")
            _git(repo, base, "add", ".taskboard/tasks/T001.md")
            _git(repo, base, "commit", "-qm", "start T001")

            # Body-only edit containing a status-looking line must NOT forge a transition.
            t.body += '\n```toml\nstatus = "dropped"\n```\n'
            sheet_path.write_text(sheet_mod.dump(t), encoding="utf-8")
            _git(repo, base, "add", ".taskboard/tasks/T001.md")
            _git(repo, base, "commit", "-qm", "body example")

            t.status = "done"
            sheet_path.write_text(sheet_mod.dump(t), encoding="utf-8")
            _git(repo, base, "add", ".taskboard/tasks/T001.md")
            _git(repo, base, "commit", "-qm", "finish T001")

            transitions, committed = stats._status_history(repo)
            self.assertEqual(committed.get("T001"), "done")
            pairs = [(old, new) for _, old, new in transitions.get("T001", [])]
            self.assertEqual(pairs, [("todo", "doing"), ("doing", "done")])

            # gitops diff helpers survive diff.relative=true + color.ui=always from subdir!
            _git(repo, base, "checkout", "-qb", "feat/rel")
            (repo / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, base, "add", "src/new.py")
            _git(repo, base, "commit", "-qm", "add src/new.py")

            subdir = repo / "src"
            self.assertEqual(gitops.changed_files("main", "feat/rel", cwd=subdir), ["src/new.py"])
            ds = gitops.structured_diffstat("main", "feat/rel", cwd=subdir)
            self.assertEqual(ds["files"][0]["path"], "src/new.py")
            stat_text = gitops.diff_stat("main", "feat/rel", cwd=subdir)
            self.assertNotIn("\x1b[", stat_text)
            self.assertIn("src/new.py", stat_text)

            # gitops.conflicted_files returns unquoted Unicode/space path via -z.
            _git(repo, base, "checkout", "-q", "main")
            uni = repo / "docs" / "计划 冲突.md"
            uni.parent.mkdir(exist_ok=True)
            uni.write_text("base\n", encoding="utf-8")
            _git(repo, base, "add", "docs/计划 冲突.md")
            _git(repo, base, "commit", "-qm", "add unicode file")
            _git(repo, base, "checkout", "-qb", "feat/uni")
            uni.write_text("branch side\n", encoding="utf-8")
            _git(repo, base, "add", "docs/计划 冲突.md")
            _git(repo, base, "commit", "-qm", "branch side")
            _git(repo, base, "checkout", "-q", "main")
            uni.write_text("main side\n", encoding="utf-8")
            _git(repo, base, "add", "docs/计划 冲突.md")
            _git(repo, base, "commit", "-qm", "main side")
            _git(repo, base, "merge", "feat/uni", check=False)
            self.assertEqual(gitops.conflicted_files(cwd=repo), ["docs/计划 冲突.md"])
            _git(repo, base, "merge", "--abort")

            # conflicted_files under @per_worktree() never raises on non-UTF-8 bytes.
            fake_raw = subprocess.CompletedProcess(["git"], 0, b"bad/\xffname.txt\x00", "")
            with gitops.per_worktree(), mock.patch.object(gitops, "_run", return_value=fake_raw):
                self.assertEqual(gitops.conflicted_files(cwd=repo), ["bad/\ufffdname.txt"])

    def test_subprocess_calls_pass_stdin_devnull(self):
        fake_cp = subprocess.CompletedProcess(["git"], 0, "ok\n", "")
        with mock.patch.object(subprocess, "run", return_value=fake_cp) as run_spy:
            gitops._run(["status"], check=False)
            self.assertEqual(run_spy.call_args.kwargs["stdin"], subprocess.DEVNULL)

            config.git_version()
            self.assertEqual(run_spy.call_args.kwargs["stdin"], subprocess.DEVNULL)

            watch.commit_subject("abc1234", Path.cwd())
            self.assertEqual(run_spy.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(run_spy.call_args.kwargs["timeout"], 5)
            self.assertIn("--end-of-options", run_spy.call_args.args[0])

            watch.run_notify_command(["true"])
            self.assertEqual(run_spy.call_args.kwargs["stdin"], subprocess.DEVNULL)


class Iter36WindowsAtomicsAndRunnerTests(unittest.TestCase):
    def test_storage_replace_atomic_retries_windows_sharing_errors(self):
        calls = 0

        def flaky_replace(src, dst):
            nonlocal calls
            calls += 1
            if calls < 3:
                err = PermissionError("sharing violation")
                err.winerror = 32
                raise err

        with mock.patch.object(storage.os, "name", "nt"), \
                mock.patch.object(storage.os, "replace", side_effect=flaky_replace), \
                mock.patch.object(storage.time, "sleep"):
            storage.replace_atomic("a.tmp", "a.md", retries=5, delay=0.0)
        self.assertEqual(calls, 3)

        # Non-transient PermissionError fails immediately without burning retries.
        bad_calls = 0

        def fatal_replace(src, dst):
            nonlocal bad_calls
            bad_calls += 1
            err = PermissionError("unexpected")
            err.winerror = 999
            raise err

        with mock.patch.object(storage.os, "name", "nt"), \
                mock.patch.object(storage.os, "replace", side_effect=fatal_replace):
            with self.assertRaises(PermissionError):
                storage.replace_atomic("a.tmp", "a.md", retries=5, delay=0.0)
        self.assertEqual(bad_calls, 1)

    def test_storage_directory_lock_timeout_none_fails_fast_on_windows_eacces(self):
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp).resolve()
            attempts = 0

            def denied_open(*_a, **_kw):
                nonlocal attempts
                attempts += 1
                err = PermissionError("access denied")
                err.winerror = 5
                raise err

            with mock.patch.object(storage.os, "name", "nt"), \
                    mock.patch.object(storage.os, "O_TEMPORARY", 0, create=True), \
                    mock.patch.object(storage.os, "open", side_effect=denied_open), \
                    mock.patch.object(storage.os.path, "lexists", return_value=False), \
                    mock.patch.object(storage.time, "sleep", side_effect=AssertionError("must fail fast")):
                with self.assertRaises(PermissionError):
                    with storage._directory_lock(target_dir, timeout=None):
                        pass
            self.assertEqual(attempts, 2)

    def test_runner_write_text_atomic_sets_0600_on_posix_and_uses_replace_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp).resolve() / "T001-active.json"
            with mock.patch.object(storage, "replace_atomic", wraps=storage.replace_atomic) as rep_spy:
                runner._write_text_atomic(target, '{"ok": true}')
            self.assertEqual(rep_spy.call_count, 1)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

            # cache._atomic_write_json also routes through storage.replace_atomic.
            c_target = Path(tmp).resolve() / "cache.json"
            with mock.patch.object(storage, "replace_atomic", wraps=storage.replace_atomic) as rep_spy2:
                cache._atomic_write_json(c_target, {"v": 1})
            self.assertEqual(rep_spy2.call_count, 1)


class Iter36ZeroWasteForksTests(unittest.TestCase):
    def test_watch_skips_inactive_worktrees_uses_single_rev_list_and_caches_subjects(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            # Done task with leftover worktree dir + active task with non-git empty dir.
            _add_task(base, repo, tid="T001", status="done", branch="agent/t001")
            empty_wt = base / "wts" / "T002"
            empty_wt.mkdir(parents=True)
            t2 = sheet_mod.Sheet(id="T002", title="Empty dir", status="doing", agent="codex", branch="agent/t001")
            (repo / ".taskboard" / "tasks" / "T002.md").write_text(sheet_mod.dump(t2), encoding="utf-8")

            cfg = config.load_config(repo)
            with mock.patch.object(gitops, "uncommitted_entries", side_effect=AssertionError("should not inspect")), \
                    mock.patch.object(checks, "last_test_record", side_effect=AssertionError("no runs dir")):
                snap, failed = cli._watch_scan(repo, cfg)
            self.assertEqual(failed, set())
            self.assertIsNone(snap["T001"]["dirty"])
            self.assertIsNone(snap["T002"]["dirty"])

            # _watch_changes uses single rev_list_count (no merge_base) and shares subjects cache.
            wt3 = _add_task(base, repo, tid="T003", status="doing", branch="agent/t003", commit_change=False)
            tip1 = _git(wt3, base, "rev-parse", "HEAD").stdout.strip()
            (wt3 / "src" / "app.py").write_text("v2\n", encoding="utf-8")
            _git(wt3, base, "add", "src/app.py")
            _git(wt3, base, "commit", "-qm", "ready commit subject")
            tip2 = _git(wt3, base, "rev-parse", "HEAD").stdout.strip()

            old = {"T003": {"status": "doing", "title": "Task T003", "tip": tip1, "dirty": 0, "idle": 0}}
            new = {"T003": {"status": "doing", "title": "Task T003", "tip": tip2, "dirty": 0, "idle": 0}}
            subjects: dict[str, str] = {}
            with mock.patch.object(gitops, "merge_base", side_effect=AssertionError("merge_base removed")), \
                    mock.patch.object(watch, "commit_subject", wraps=watch.commit_subject) as subj_spy:
                changes = cli._watch_changes(
                    old, new, repo, stall_seconds=None, activity=False,
                    reported_stall=set(), lang="en", subjects=subjects,
                )
                sent = watch.notify_changes(
                    changes, snapshot=new, repo_root=repo, notify_on={"ready"},
                    lang="en", platform="darwin", runner=lambda _cmd: True, subjects=subjects,
                )
            self.assertEqual(sent, 1)
            self.assertEqual(subj_spy.call_count, 1)
            # Strict change dict key contract preserved (no extra keys).
            for ch in changes:
                self.assertEqual(set(ch.keys()), {"id", "kind", "from", "to", "text"})

    def test_scan_target_resolve_hex_oid_peer_review_and_sync_all_batching(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            head_sha = _git(repo, base, "rev-parse", "main").stdout.strip()

            # resolve_target_commit skips refs/heads/<oid> fork for 40-hex OIDs.
            with mock.patch.object(gitops, "_run", wraps=gitops._run) as run_spy:
                resolved = gitops.resolve_target_commit(head_sha, cwd=repo)
            self.assertEqual(resolved, head_sha)
            self.assertEqual(run_spy.call_count, 1)

            # scan._target reuses entries[0] with 0 extra Git calls!
            entries = [e for e in gitops.worktree_list(cwd=repo) if not e.get("bare")]
            with mock.patch.object(config, "detect_target_branch", side_effect=AssertionError("skipped")), \
                    mock.patch.object(gitops, "branch_exists", side_effect=AssertionError("skipped")), \
                    mock.patch.object(gitops, "resolve_commit", side_effect=AssertionError("skipped")):
                self.assertEqual(scan._target(repo, entries, None), ("main", head_sha))

            # peer_review._read_branches skips config.git_version() and passes count_local_target=True.
            cfg = config.load_config(repo)
            with mock.patch.object(config, "git_version", side_effect=AssertionError("no version fork")), \
                    mock.patch.object(gitops, "branch_snapshot", wraps=gitops.branch_snapshot) as snap_spy:
                peer_review._read_branches(cfg, repo)
            self.assertTrue(snap_spy.call_args.kwargs.get("count_local_target"))

            # Unsupported ahead-behind on Git < 2.41 falls straight to ahead_behind=False (no wasted retry).
            calls_legacy: list[tuple[bool, bool]] = []

            def fake_legacy(target, *, cwd=None, ahead_behind=False, count_local_target=False):
                calls_legacy.append((ahead_behind, count_local_target))
                if ahead_behind:
                    raise gitops.GitError("fatal: unknown field name: ahead-behind")
                return {"main": {"tip": head_sha, "committer_time": 1.0}}

            with mock.patch.object(gitops, "branch_snapshot", side_effect=fake_legacy):
                cli._branch_snapshot(cfg, repo, ahead_behind=True, count_local_target=True)
            self.assertEqual(calls_legacy, [(True, True), (False, False)])
            calls_legacy.clear()
            with mock.patch.object(gitops, "branch_snapshot", side_effect=fake_legacy):
                peer_review._read_branches(cfg, repo)
            self.assertEqual(calls_legacy, [(True, True), (False, False)])

            # cmd_sync --all (non-dry-run) reuses single branch_snapshot counts.
            _add_task(base, repo, tid="T001", status="doing", branch="agent/t001")
            _add_task(base, repo, tid="T002", status="doing", branch="agent/t002")
            ver = config.git_version()
            if ver is not None and ver >= (2, 41):
                # Real non-local target (tag v1.0) still falls back to count_local_target=False
                # and populates ahead/behind instead of misclassifying argv's %(ahead-behind:...).
                _git(repo, base, "tag", "v1.0", head_sha)
                tag_cfg = config.Config(repo_root=repo, target="v1.0")
                cli_tag_snap = cli._branch_snapshot(tag_cfg, repo, ahead_behind=True, count_local_target=True)
                self.assertEqual(cli_tag_snap["agent/t001"].get("ahead"), 1)
                self.assertEqual(cli_tag_snap["agent/t001"].get("behind"), 0)
                pr_tag_snap = peer_review._read_branches(tag_cfg, repo)
                self.assertEqual(pr_tag_snap["agent/t001"].get("ahead"), 1)
                self.assertEqual(pr_tag_snap["agent/t001"].get("behind"), 0)

                with contextlib.chdir(repo), \
                        mock.patch.object(gitops, "rev_list_count", side_effect=AssertionError("batched")):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = cli.main(["sync", "--all", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(out.getvalue())
                self.assertTrue(data["ok"])
                self.assertEqual(len(data["tasks"]), 2)

    def test_startup_import_budgets_locked(self):
        mods = doctor._startup_modules()
        self.assertEqual(mods["cli_parser"], 6)
        self.assertEqual(mods["mcp_server"], 3)
        self.assertEqual(mods["mcp_scan"], 3)
        self.assertLessEqual(mods["top_tui"], 13)
        self.assertLessEqual(mods["adapters_load"], 4)
        self.assertFalse(mods["sqlite3_loaded"])


if __name__ == "__main__":
    unittest.main()
