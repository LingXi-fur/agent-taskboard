"""Regression & performance tests for Iter 35:
- hooks `git commit -a` / partial commit via `cli.main` + zero-fork fast path + adopted detached HEAD
- bounded streaming notes/events + O(limit) recent notes + single-scan `top_tui`
- O(K) `line_hints` caching + clean `scan --lines` skipping redundant status pass
- `diffview` gitconfig/quoting/`" b/"` hardening + selective `cmd_diff` + batched `report` & `pr`
- `atb next` clean `rework` visibility + `archive` case-insensitive branch guard + O(N) `gc --foreign` + `ci` timeout
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import (
    archive,
    checks,
    ci,
    cli,
    config,
    diffview,
    doctor,
    gc,
    gitops,
    handoff,
    hooks,
    line_hints,
    next_cmd,
    notes,
    pr,
    report,
    scan,
    scan_report,
    sheet as sheet_mod,
    standup,
    top_tui,
)
from agent_taskboard.errors import AtbError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _clean_git_env(base: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
        "GIT_DIFF_OPTS",
        "GIT_EXTERNAL_DIFF",
        "GIT_CEILING_DIRECTORIES",
        "ATB_SKIP_HOOKS",
        "ATB_ALLOW_TASK_PUSH",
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


def _git(
    cwd: Path,
    base: Path,
    *args: str,
    check: bool = True,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_clean_git_env(base, env_extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _init_board_repo(base: Path, *, ref_format: str | None = None) -> Path:
    repo = base / "repo"
    repo.mkdir()
    init_args = ["init", "-q", "-b", "main"]
    if ref_format:
        init_args.append(f"--ref-format={ref_format}")
    _git(repo, base, *init_args)
    _git(repo, base, "config", "user.name", "Tester")
    _git(repo, base, "config", "user.email", "tester@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
    (repo / "src" / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "readme.md").write_text("# Docs\n", encoding="utf-8")
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    (repo / ".taskboard" / "config.toml").write_text(
        'target = "main"\nworktree_root = "../wts"\ntest = ""\nsessions = false\n',
        encoding="utf-8",
    )
    _git(repo, base, "add", "-A")
    _git(repo, base, "commit", "-qm", "init")
    return repo


def _add_task_wt(
    base: Path,
    repo: Path,
    *,
    tid: str = "T001",
    status: str = "doing",
    branch: str = "agent/t001",
    allow: list[str] | None = None,
    deny: list[str] | None = None,
    folder_name: str | None = None,
    extra: dict | None = None,
) -> Path:
    base_sha = _git(repo, base, "rev-parse", "main").stdout.strip()
    wt = base / "wts" / (folder_name or tid)
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")
    task = sheet_mod.Sheet(
        id=tid,
        title=f"Task {tid}",
        status=status,
        agent="codex",
        branch=branch,
        base=base_sha,
        allow=allow if allow is not None else ["src/**"],
        deny=deny if deny is not None else ["src/secret.py"],
        extra=dict(extra or {}),
    )
    (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
        sheet_mod.dump(task), encoding="utf-8"
    )
    return wt


class Iter35HooksTests(unittest.TestCase):
    def _make_cli_atb_shim(self, base: Path) -> Path:
        """Create an ``atb`` shim backed by ``agent_taskboard`` (``cli.main``)."""
        bin_dir = base / "bin"
        bin_dir.mkdir(exist_ok=True)
        shim = bin_dir / "atb"
        content = (
            "#!/bin/sh\n"
            f'exec {shlex.quote(Path(sys.executable).as_posix())} -m agent_taskboard "$@"\n'
        )
        with shim.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if os.name != "nt":
            shim.chmod(0o755)
        return bin_dir

    def test_git_commit_a_and_partial_commit_blocked_through_cli_main(self):
        if os.name == "nt":
            self.skipTest("POSIX /bin/sh shim test")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            wt = _add_task_wt(base, repo)
            bin_dir = self._make_cli_atb_shim(base)
            path_env = {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}

            hooks.install_hooks(repo)

            # 1. `git commit -a` touching out-of-scope file MUST be blocked via cli.main.
            (wt / "docs" / "readme.md").write_text("# changed outside\n", encoding="utf-8")
            blocked_a = _git(wt, base, "commit", "-a", "-m", "all outside", check=False, env_extra=path_env)
            self.assertNotEqual(blocked_a.returncode, 0, blocked_a.stdout + blocked_a.stderr)
            self.assertIn("T001", blocked_a.stderr)
            self.assertIn("docs/readme.md", blocked_a.stderr)

            # 2. Partial commit `git commit <file>` from a subdirectory MUST be blocked too.
            blocked_partial = _git(
                wt / "src", base, "commit", "-m", "partial outside", "../docs/readme.md",
                check=False, env_extra=path_env,
            )
            self.assertNotEqual(blocked_partial.returncode, 0, blocked_partial.stdout + blocked_partial.stderr)
            self.assertIn("docs/readme.md", blocked_partial.stderr)

            # 3. Restore docs and test in-scope `git commit -a` succeeds cleanly.
            _git(wt, base, "checkout", "--", "docs/readme.md")
            (wt / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
            ok_a = _git(wt, base, "commit", "-a", "-m", "in scope all", check=False, env_extra=path_env)
            self.assertEqual(ok_a.returncode, 0, ok_a.stdout + ok_a.stderr)

    def test_hooks_zero_fork_main_and_single_sheet_linked_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            wt = _add_task_wt(base, repo, tid="T001")
            for idx in range(2, 12):
                tid = f"T{idx:03d}"
                task = sheet_mod.Sheet(id=tid, title=f"Sibling {tid}", status="todo", agent="codex")
                (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
                    sheet_mod.dump(task), encoding="utf-8"
                )

            # Main worktree: 0 git calls, 0 sheet parses.
            with mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")), \
                    mock.patch.object(sheet_mod, "parse", side_effect=AssertionError("unexpected parse")):
                self.assertEqual(hooks.run_pre_commit(cwd=repo), (0, ""))
                self.assertEqual(hooks.run_pre_push(cwd=repo), (0, ""))
                self.assertEqual(hooks.run_pre_commit(cwd=repo / "src"), (0, ""))

            # Linked worktree pre-push: 0 git calls, 1 sheet parse.
            with mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")), \
                    mock.patch.object(sheet_mod, "parse", wraps=sheet_mod.parse) as parse_spy:
                code, msg = hooks.run_pre_push(cwd=wt)
            self.assertEqual(code, 1)
            self.assertIn("T001", msg)
            self.assertEqual(parse_spy.call_count, 1)

            # Linked worktree pre-commit: 1 git call (diff --cached) and 1 sheet parse.
            (wt / "docs" / "readme.md").write_text("# bad\n", encoding="utf-8")
            _git(wt, base, "add", "docs/readme.md")
            with mock.patch.object(subprocess, "run", wraps=subprocess.run) as run_spy, \
                    mock.patch.object(sheet_mod, "parse", wraps=sheet_mod.parse) as parse_spy:
                code, msg = hooks.run_pre_commit(cwd=wt)
            self.assertEqual(code, 1)
            self.assertIn("docs/readme.md", msg)
            self.assertEqual(run_spy.call_count, 1)
            self.assertEqual(parse_spy.call_count, 1)

    def test_hooks_adopted_worktree_detached_head_blocked_and_diff_env_scrubbed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            wt = _add_task_wt(
                base, repo, tid="T007", branch="agent/t007", folder_name="adopted-dir",
            )
            # Record adopted worktree path on sheet and detach HEAD.
            sheet_path = repo / ".taskboard" / "tasks" / "T007.md"
            task = sheet_mod.parse(sheet_path.read_text(encoding="utf-8"))
            task.extra["worktree"] = str(wt)
            sheet_path.write_text(sheet_mod.dump(task), encoding="utf-8")
            _git(wt, base, "checkout", "-q", "--detach", "HEAD")

            code_push, msg_push = hooks.run_pre_push(cwd=wt)
            self.assertEqual(code_push, 1)
            self.assertIn("T007", msg_push)

            (wt / "docs" / "readme.md").write_text("# detached edit\n", encoding="utf-8")
            _git(wt, base, "add", "docs/readme.md")
            with mock.patch.dict(os.environ, {
                "GIT_DIFF_OPTS": "--name-only",
                "GIT_EXTERNAL_DIFF": "/nonexistent/ext-diff",
            }):
                code_commit, msg_commit = hooks.run_pre_commit(cwd=wt)
            self.assertEqual(code_commit, 1)
            self.assertIn("T007", msg_commit)
            self.assertIn("docs/readme.md", msg_commit)

    def test_hooks_reftable_renamed_linked_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            probe = subprocess.run(
                ["git", "init", "-q", "--ref-format=reftable", str(base / "probe")],
                env=_clean_git_env(base),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if probe.returncode != 0:
                self.skipTest("git does not support --ref-format=reftable")
            repo = _init_board_repo(base, ref_format="reftable")
            wt = _add_task_wt(
                base, repo, tid="T009", branch="agent/reftable", folder_name="renamed-rt",
            )
            code, msg = hooks.run_pre_push(cwd=wt)
            self.assertEqual(code, 1)
            self.assertIn("T009", msg)

            # Relative GIT_DIR from a subdirectory on a reftable repo must NOT fail open.
            wt_gitdir = Path(
                _git(wt, base, "rev-parse", "--absolute-git-dir").stdout.strip()
            ).resolve()
            subdir = wt / "src"
            rel_git_dir = os.path.relpath(wt_gitdir, subdir)
            (wt / "docs" / "readme.md").write_text("# reftable sub\n", encoding="utf-8")
            _git(wt, base, "add", "docs/readme.md")
            with contextlib.chdir(subdir), mock.patch.dict(os.environ, {"GIT_DIR": rel_git_dir}):
                code_p, msg_p = hooks.run_pre_push()
                code_c, msg_c = hooks.run_pre_commit()
            self.assertEqual(code_p, 1)
            self.assertIn("T009", msg_p)
            self.assertEqual(code_c, 1)
            self.assertIn("docs/readme.md", msg_c)

    def test_hooks_unknown_fast_coordinator_delegates_to_find_board_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            # Commit .taskboard/config.toml (already committed by _init_board_repo), while
            # T001.md exists only in the coordinator checkout, not in the linked worktree.
            wt = _add_task_wt(base, repo, tid="T001", allow=["src/**"], deny=[])
            self.assertTrue((wt / ".taskboard" / "config.toml").is_file())
            self.assertFalse((wt / ".taskboard" / "tasks" / "T001.md").exists())

            (wt / "docs" / "readme.md").write_text("# outside\n", encoding="utf-8")
            _git(wt, base, "add", "docs/readme.md")

            # When linked_coordinator_root() returns None (e.g. non-.git common dir),
            # hooks MUST delegate to config.find_board_root() instead of failing open on
            # the linked worktree's inherited .taskboard/config.toml.
            with mock.patch.object(config, "linked_coordinator_root", return_value=None), \
                    mock.patch.object(config, "find_board_root", wraps=config.find_board_root) as fbr:
                code_p, msg_p = hooks.run_pre_push(cwd=wt)
                code_c, msg_c = hooks.run_pre_commit(cwd=wt)
            self.assertEqual(fbr.call_count, 2)
            self.assertEqual(code_p, 1)
            self.assertIn("T001", msg_p)
            self.assertEqual(code_c, 1)
            self.assertIn("docs/readme.md", msg_c)

    def test_hooks_unregistered_linked_worktree_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            wt = _add_task_wt(base, repo, tid="T001")
            # Forge an unregistered worktree admin dir outside .git/worktrees/.
            fake_wt = base / "wts" / "fake"
            fake_wt.mkdir(parents=True)
            fake_admin = base / "unregistered_admin"
            fake_admin.mkdir()
            (fake_wt / ".git").write_text(f"gitdir: {fake_admin}\n", encoding="utf-8")
            (fake_admin / "HEAD").write_text("ref: refs/heads/agent/t001\n", encoding="utf-8")
            (fake_admin / "commondir").write_text(str(repo / ".git") + "\n", encoding="utf-8")
            (fake_admin / "gitdir").write_text(str(fake_wt / ".git") + "\n", encoding="utf-8")
            # Must fail closed (not bypass find_board_root's unregistered worktree check).
            code, msg = hooks.run_pre_push(cwd=fake_wt)
            self.assertEqual(code, 1)
            self.assertIn("unregistered", msg.lower())
            self.assertEqual(hooks.run_pre_push(cwd=wt)[0], 1)

    def test_hooks_relative_git_dir_from_subdir_and_case_mismatched_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            wt = _add_task_wt(base, repo, tid="T001", allow=["src/**"], deny=[])
            wt_gitdir = Path(
                _git(wt, base, "rev-parse", "--absolute-git-dir").stdout.strip()
            ).resolve()
            subdir = wt / "src"
            rel_git_dir = os.path.relpath(wt_gitdir, subdir)
            (wt / "docs" / "readme.md").write_text("# sub outside\n", encoding="utf-8")
            _git(wt, base, "add", "docs/readme.md")
            with contextlib.chdir(subdir), mock.patch.dict(os.environ, {"GIT_DIR": rel_git_dir}):
                code, msg = hooks.run_pre_commit()
            self.assertEqual(code, 1)
            self.assertIn("docs/readme.md", msg)

            # Case-mismatched filename (`t001.md` holding `id = "T001"`) must NOT bypass
            # the `parsed.id != path.stem` SheetError fail-closed check on case-insensitive FS.
            tasks_dir = repo / ".taskboard" / "tasks"
            content = (tasks_dir / "T001.md").read_text(encoding="utf-8")
            (tasks_dir / "T001.md").unlink()
            (tasks_dir / "t001.md").write_text(content, encoding="utf-8")
            code_bad, msg_bad = hooks.run_pre_push(cwd=wt)
            self.assertEqual(code_bad, 1)
            self.assertIn("does not match filename", msg_bad)


class Iter35NotesAndTopTests(unittest.TestCase):
    def test_notes_bounded_streaming_and_recent_tie_breaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            notes_dir = root / ".taskboard" / "notes"
            notes_dir.mkdir(parents=True)
            path = notes_dir / "T001.jsonl"
            same_ts = "2026-05-01T10:00:00+00:00"
            entries = [
                json.dumps({"timestamp": "2026-05-01T09:00:00+00:00", "by": "a", "text": "early"}),
                json.dumps({"timestamp": same_ts, "by": "a", "text": "tie-1"}),
                json.dumps({"timestamp": same_ts, "by": "a", "text": "tie-2"}),
                json.dumps({"timestamp": "2026-05-01T10:00:00+00:00", "by": "big", "text": "X" * (300 * 1024)}),
                json.dumps({"timestamp": same_ts, "by": "a", "text": "tie-3"}),
                json.dumps({"timestamp": same_ts, "by": "a", "text": "tie-4"}),
                json.dumps({"timestamp": "2026-05-01T08:00:00+00:00", "by": "a", "text": "oldest"}),
            ]
            path.write_text("\n".join(entries) + "\n", encoding="utf-8")

            full = notes.read_notes_file(path)
            self.assertEqual([n["text"] for n in full], ["oldest", "early", "tie-1", "tie-2", "tie-3", "tie-4"])
            recent = notes.read_recent_notes(path, limit=3)
            self.assertEqual(recent, full[-3:])
            self.assertEqual([n["text"] for n in recent], ["tie-2", "tie-3", "tie-4"])
            self.assertEqual(notes.recent_notes(root, "T001", limit=2), full[-2:])
            self.assertEqual(notes.read_recent_notes(path, limit=0), [])
            self.assertEqual(notes.latest_note(path), full[-1])

    def test_standup_done_activity_map_skips_oversized_event_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            board = root / ".taskboard"
            board.mkdir(parents=True)
            huge_blob = "Y" * (1100 * 1024)
            lines = [
                json.dumps({"task": "T001", "to": "done", "timestamp": "2026-05-01T08:00:00Z"}),
                json.dumps({"task": "T999", "to": "done", "timestamp": "2026-05-01T09:00:00Z", "blob": huge_blob}),
                json.dumps({"task": "T002", "to": "done", "timestamp": "2026-05-01T10:00:00Z"}),
            ]
            (board / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

            mapping = standup._done_activity_map(root)
            self.assertIn("T001", mapping)
            self.assertIn("T002", mapping)
            self.assertNotIn("T999", mapping)

            # Reject hardlinked events.jsonl and symlinked .taskboard directory.
            if os.name != "nt":
                hard = root / "hard_events.jsonl"
                os.link(board / "events.jsonl", hard)
                self.assertEqual(standup._done_activity_map(root), {})
                hard.unlink()

                sym_root = root / "sym_repo"
                sym_root.mkdir()
                os.symlink(board, sym_root / ".taskboard")
                self.assertEqual(standup._done_activity_map(sym_root), {})

    def test_top_tui_collect_snapshot_avoids_duplicate_test_record_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            _add_task_wt(base, repo, tid="T001", status="doing", branch="agent/t001")
            for tid, st in (("T002", "todo"), ("T003", "done")):
                task = sheet_mod.Sheet(id=tid, title=f"Task {tid}", status=st, agent="codex")
                (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
                    sheet_mod.dump(task), encoding="utf-8"
                )
            notes.append_note(repo, "T001", "note 1", by="codex")
            notes.append_note(repo, "T001", "note 2", by="codex")
            notes.append_note(repo, "T001", "note 3", by="codex")
            notes.append_note(repo, "T001", "note 4", by="codex")
            cfg = config.load_config(repo)

            # Without .taskboard/runs/, inactive tasks make 0 last_test_record reads.
            with mock.patch.object(checks, "last_test_record", wraps=checks.last_test_record) as rec_spy, \
                    mock.patch.object(notes, "load_notes", side_effect=AssertionError("should use read_recent_notes")):
                snap = top_tui.collect_snapshot(repo, cfg, lang="en")
            self.assertEqual(rec_spy.call_count, 1)  # only active T001 via evaluate_test_evidence
            t1_row = next(r for r in snap["tasks"] if r["id"] == "T001")
            self.assertEqual([n["text"] for n in t1_row["recent_notes"]], ["note 2", "note 3", "note 4"])

            # With .taskboard/runs/ present, each task is read at most once (never 2N).
            runs_dir = repo / ".taskboard" / "runs"
            runs_dir.mkdir(parents=True)
            for tid in ("T001", "T002", "T003"):
                (runs_dir / f"{tid}.jsonl").write_text(
                    json.dumps({"command": "pytest", "exit_code": 0, "passed": True, "duration": 1.2}) + "\n",
                    encoding="utf-8",
                )
            with mock.patch.object(checks, "last_test_record", wraps=checks.last_test_record) as rec_spy:
                snap2 = top_tui.collect_snapshot(repo, cfg, lang="en")
            self.assertEqual(rec_spy.call_count, 3)  # 1x per task, not 2x (6)
            t3_row = next(r for r in snap2["tasks"] if r["id"] == "T003")
            self.assertEqual(t3_row["test_cmd"], "pytest")
            self.assertEqual(t3_row["test_exit_code"], 0)


class Iter35HandoffAndLineHintsTests(unittest.TestCase):
    def test_line_hints_caches_sides_linearly_across_3_overlapping_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            (repo / "src" / "shared.py").write_text(
                "\n".join(f"line {i}" for i in range(1, 31)) + "\n", encoding="utf-8"
            )
            _git(repo, base, "add", "src/shared.py")
            _git(repo, base, "commit", "-qm", "add shared")

            wts = []
            for idx in range(1, 4):
                wt = base / "wts" / f"w{idx}"
                _git(repo, base, "worktree", "add", "-q", "-b", f"feat/w{idx}", str(wt), "main")
                lines = (wt / "src" / "shared.py").read_text(encoding="utf-8").splitlines()
                lines[5] = f"line 6 edited by w{idx}"
                (wt / "src" / "shared.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
                wts.append(wt)

            with mock.patch.object(gitops, "line_diff", wraps=gitops.line_diff) as diff_spy, \
                    mock.patch.object(gitops, "blob_sizes", wraps=gitops.blob_sizes) as blob_spy:
                data = scan.collect_scan(repo, lines=True)

            # 3 worktrees -> 3 pairs (w1-w2, w1-w3, w2-w3), but each worktree diff runs ONCE (3 <= 3, not 6).
            self.assertEqual(len(data["reviews"]), 3)
            self.assertEqual(diff_spy.call_count, 3)
            self.assertEqual(blob_spy.call_count, 1)

            # Static HTML report with prebuilt _tree matches handoff.draft output.
            html = scan_report.render_report(data, "en")
            self.assertIn("shared.py", html)

    def test_clean_scan_lines_skips_second_pass_uncommitted_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            for idx in range(1, 4):
                wt = base / "wts" / f"clean{idx}"
                _git(repo, base, "worktree", "add", "-q", "-b", f"feat/clean{idx}", str(wt), "main")

            with mock.patch.object(gitops, "uncommitted_entries", wraps=gitops.uncommitted_entries) as status_spy, \
                    mock.patch.object(line_hints.Checkout, "changed", wraps=line_hints.Checkout.changed) as changed_spy:
                data = scan.collect_scan(repo, lines=True)

            self.assertEqual(data["reviews"], [])
            # Only the 4 initial per-worktree status reads (1x each), 0 second-pass changed() probes.
            self.assertEqual(status_spy.call_count, 4)
            self.assertEqual(changed_spy.call_count, 0)


class Iter35DiffReportAndPrTests(unittest.TestCase):
    def test_parse_unified_diff_handles_b_slash_paths_and_c_quoting(self):
        sample = "\n".join([
            "diff --git a/docs/part b/guide.md b/docs/part b/guide.md",
            "index 1111111..2222222 100644",
            "--- a/docs/part b/guide.md",
            "+++ b/docs/part b/guide.md",
            "@@ -1 +1,2 @@",
            " hello",
            "+world",
            'diff --git "a/dir\\tname/file.txt" "b/dir\\tname/file.txt"',
            "index 1111111..2222222 100644",
            '--- "a/dir\\tname/file.txt"',
            '+++ "b/dir\\tname/file.txt"',
            "@@ -1 +1 @@",
            "-old",
            "+new",
        ]) + "\n"
        parsed = diffview.parse_unified_diff(sample)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["path"], "docs/part b/guide.md")
        self.assertEqual(parsed[0]["old_path"], "docs/part b/guide.md")
        self.assertEqual(parsed[0]["additions"], 1)
        self.assertEqual(parsed[1]["path"], "dir\tname/file.txt")
        self.assertEqual(parsed[1]["old_path"], "dir\tname/file.txt")

    def test_task_diff_survives_hostile_gitconfig_and_b_slash_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            # Hostile developer gitconfig settings that broke diffview before Iter 35.
            _git(repo, base, "config", "diff.mnemonicPrefix", "true")
            _git(repo, base, "config", "diff.noprefix", "true")
            _git(repo, base, "config", "diff.external", "/nonexistent/ext-diff")

            wt = _add_task_wt(base, repo, tid="T001", allow=["docs/**", "src/**"])
            weird = wt / "docs" / "part b" / "guide.md"
            weird.parent.mkdir(parents=True, exist_ok=True)
            weird.write_text("line 1\n", encoding="utf-8")
            _git(wt, base, "add", "docs/part b/guide.md")
            _git(wt, base, "commit", "-qm", "add path with b slash")
            weird.write_text("line 1\nline 2\n", encoding="utf-8")

            cfg = config.load_config(repo)
            task = sheet_mod.parse((repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))
            with mock.patch.dict(os.environ, {
                "GIT_DIFF_OPTS": "--stat",
                "GIT_EXTERNAL_DIFF": "/nonexistent/ext-diff",
            }):
                payload = diffview.task_diff(repo, cfg, task)

            self.assertEqual(len(payload["files"]), 1)
            self.assertEqual(payload["files"][0]["path"], "docs/part b/guide.md")
            self.assertEqual(payload["files"][0]["additions"], 1)
            self.assertEqual(len(payload["uncommitted_files"]), 1)
            self.assertEqual(payload["uncommitted_files"][0]["path"], "docs/part b/guide.md")
            self.assertEqual(payload["uncommitted_files"][0]["additions"], 1)

            # Selective CLI flags skip the unrequested git diff invocation.
            with contextlib.chdir(repo), mock.patch.object(diffview, "_run_diff", wraps=diffview._run_diff) as run_spy:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli.main(["diff", "T001", "--committed", "--no-color"])
                self.assertEqual(rc, 0)
                self.assertEqual(run_spy.call_count, 1)
                self.assertIn("docs/part b/guide.md", buf.getvalue())

            with contextlib.chdir(repo), mock.patch.object(diffview, "_run_diff", wraps=diffview._run_diff) as run_spy:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli.main(["diff", "T001", "--uncommitted", "--no-color"])
                self.assertEqual(rc, 0)
                self.assertEqual(run_spy.call_count, 1)
                self.assertIn("Uncommitted", buf.getvalue())

    def test_report_batches_git_calls_and_pr_skips_changed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            wt = _add_task_wt(base, repo, tid="T001", allow=["src/**", "docs/**"], deny=[])
            (wt / "docs" / "计划 v1.md").write_text("hello\nworld\n", encoding="utf-8")
            _git(wt, base, "mv", "src/app.py", "src/app_renamed.py")
            _git(wt, base, "add", "-A")
            _git(wt, base, "commit", "-qm", "rename and unicode doc")

            cfg = config.load_config(repo)
            task = sheet_mod.parse((repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))

            git_calls = 0
            orig_popen = subprocess.Popen

            def count_popen(*a, **kw):
                nonlocal git_calls
                if a and isinstance(a[0], list) and a[0] and a[0][0] == "git":
                    git_calls += 1
                return orig_popen(*a, **kw)

            with mock.patch.object(subprocess, "Popen", side_effect=count_popen):
                rep = report.build_report(repo, cfg, task, lang="en")

            self.assertEqual(git_calls, 4)
            self.assertEqual(rep["diffstat"]["files"], 2)
            self.assertEqual(rep["diffstat"]["insertions"], 2)
            # Renamed file contributes both old and new paths + new doc = 3 paths.
            self.assertEqual(rep["scope"]["changed_files"], 3)
            self.assertTrue(rep["scope"]["ok"])

            # pr.build_pr derives committed paths from structured_diffstat without calling changed_files.
            with mock.patch.object(gitops, "changed_files", side_effect=AssertionError("duplicate diff")):
                pr_payload = pr.build_pr(repo, cfg, task, include_notes=False, lang="en")
            self.assertIn("src/app.py", pr_payload["scope"]["committed"])
            self.assertIn("src/app_renamed.py", pr_payload["scope"]["committed"])
            self.assertIn("docs/计划 v1.md", pr_payload["scope"]["committed"])

            # report.build_report fails closed when branch is missing or diffstat errors.
            missing_branch_task = sheet_mod.Sheet(
                id="T099", title="Missing", status="doing", agent="codex",
                branch="agent/nonexistent", base=task.base,
            )
            with self.assertRaises(gitops.GitError):
                report.build_report(repo, cfg, missing_branch_task, lang="en")
            with mock.patch.object(gitops, "structured_diffstat", side_effect=gitops.GitError("diff boom")):
                with self.assertRaises(gitops.GitError):
                    report.build_report(repo, cfg, task, lang="en")


class Iter35NextArchiveGcAndCiTests(unittest.TestCase):
    def test_next_keeps_clean_rework_task_in_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            wt = _add_task_wt(base, repo, tid="T001", status="rework", branch="agent/rework1")
            (wt / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
            _git(wt, base, "add", "src/app.py")
            _git(wt, base, "commit", "-qm", "initial attempt")

            cfg = config.load_config(repo)
            sheets = cli._load_tasks(repo)
            payload = next_cmd.collect_next(repo, cfg, sheets, now=2_000_000_000.0)
            self.assertEqual(payload["awaiting_review"], [])
            self.assertEqual([item["id"] for item in payload["in_progress"]], ["T001"])
            self.assertEqual(payload["in_progress"][0]["status"], "rework")
            self.assertEqual(payload["in_progress"][0]["dirty"], 0)
            self.assertEqual(payload["in_progress"][0]["commits"], 1)

            en_text = next_cmd.render_next(payload, lang="en")
            zh_text = next_cmd.render_next(payload, lang="zh")
            self.assertIn("T001", en_text)
            self.assertIn("rework", en_text)
            self.assertIn("T001", zh_text)
            self.assertIn("返工", zh_text)

    def test_archive_case_insensitive_branch_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            task = sheet_mod.Sheet(
                id="T001",
                title="Done task",
                status="done",
                agent="codex",
                branch="Feat/CaseMatch",
            )
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(task), encoding="utf-8"
            )
            cfg = config.load_config(repo)
            with mock.patch.object(gitops, "local_branch_names", return_value={"main", "feat/casematch"}), \
                    mock.patch.object(gitops, "branch_exists", return_value=True) as exists_spy:
                result = archive.collect_archive_candidates(repo, cfg, [task])
            exists_spy.assert_called_once_with("Feat/CaseMatch", cwd=repo)
            self.assertEqual(result["candidates"], [])
            self.assertEqual(len(result["skipped"]), 1)
            self.assertEqual(result["skipped"][0]["reason"], archive.REASON_LEFTOVER_WORKTREE_OR_BRANCH)

    def test_gc_foreign_parses_only_main_board_and_skips_redundant_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_board_repo(base)
            # Commit task sheets onto main so every linked worktree inherits .taskboard/.
            for idx in range(1, 4):
                tid = f"T{idx:03d}"
                task = sheet_mod.Sheet(id=tid, title=f"Task {tid}", status="todo", agent="codex")
                (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
                    sheet_mod.dump(task), encoding="utf-8"
                )
            _git(repo, base, "add", ".taskboard")
            _git(repo, base, "commit", "-qm", "commit sheets")

            # Add 3 linked foreign worktrees (all inherit committed .taskboard/).
            foreign_wts = []
            for idx in range(1, 4):
                wt = base / "wts" / f"foreign{idx}"
                _git(repo, base, "worktree", "add", "-q", "-b", f"feat/f{idx}", str(wt), "main")
                foreign_wts.append(wt)

            with mock.patch.object(sheet_mod, "parse", wraps=sheet_mod.parse) as parse_spy:
                items = gc.collect_foreign_worktrees(repo, "main")
            # Only main's 3 task sheets parsed (3), NOT 4 * 3 = 12.
            self.assertEqual(parse_spy.call_count, 3)

            removable = next(i for i in items if Path(i["path"]).resolve() == foreign_wts[0].resolve())
            self.assertEqual(removable["action"], "remove")
            with mock.patch.object(gitops, "worktree_list", wraps=gitops.worktree_list) as wt_spy:
                err = gc.apply_foreign_worktree(removable, repo, target="main")
            self.assertIsNone(err)
            # Clean worktree (deleted == 0): 2 ownership checks (before status + before remove), not 3.
            self.assertEqual(wt_spy.call_count, 2)
            self.assertFalse(foreign_wts[0].exists())

    def test_ci_timeout_returns_bilingual_atb_error_and_run_gh_sets_timeout(self):
        def timeout_runner(args):
            raise subprocess.TimeoutExpired(["gh", *args], 20)

        with self.assertRaises(AtbError) as zh_ctx:
            ci.fetch_ci_report(repo="owner/repo", branch="main", lang="zh", runner=timeout_runner)
        self.assertIn("超时", str(zh_ctx.exception))

        with self.assertRaises(AtbError) as en_ctx:
            ci.fetch_ci_report(repo="owner/repo", branch="main", lang="en", runner=timeout_runner)
        self.assertIn("timed out", str(en_ctx.exception))

        with self.assertRaises(AtbError) as jobs_ctx:
            ci._fetch_attempt_jobs(
                "owner/repo", 123, 1, runner=timeout_runner, lang="en", explicit_repo=True
            )
        self.assertIn("timed out", str(jobs_ctx.exception))

        fake_proc = subprocess.CompletedProcess(["gh", "version"], 0, "ok", "")
        with mock.patch.object(subprocess, "run", return_value=fake_proc) as run_spy:
            rc, out, err = ci.run_gh(["version"])
        self.assertEqual((rc, out, err), (0, "ok", ""))
        self.assertEqual(run_spy.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(run_spy.call_args.kwargs["timeout"], 20)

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
