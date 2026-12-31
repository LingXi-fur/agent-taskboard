"""Iteration 38 regression tests: O(1) batched events & midnight cache, sync ownership, run prevalidation, date/budget/usage safety, HTTP input & dep/adopt guards."""

from __future__ import annotations

import contextlib
import datetime as dt_mod
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_taskboard import (
    adopt,
    archive,
    budgets,
    checks,
    cli,
    config,
    doctor,
    export as export_mod,
    gitops,
    history,
    render,
    runner,
    serve,
    sheet as sheet_mod,
    standup,
    usage,
)
from agent_taskboard.errors import AtbError, CheckError


def _clean_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") and not k.startswith("ATB_")
    }
    env.update(
        {
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.com",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.com",
        }
    )
    return env


def _git(cwd: Path, home: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_clean_env(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=check,
    )


def _init_repo(
    base: Path, name: str = "repo", *, extra_cfg: str = "", sessions: bool = False
) -> Path:
    repo = base / name
    repo.mkdir()
    _git(repo, base, "init", "-q", "-b", "main")
    _git(repo, base, "config", "core.autocrlf", "false")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    cfg_text = (
        'target = "main"\n'
        f'worktree_root = "../{name}-wt"\n'
        'test = ""\n'
        f"sessions = {'true' if sessions else 'false'}\n"
        "isolate_home = false\n"
        + extra_cfg
    )
    (repo / ".taskboard" / "config.toml").write_text(cfg_text, encoding="utf-8")
    _git(repo, base, "add", ".")
    _git(repo, base, "commit", "-qm", "init")
    return repo


class Iter38BatchedEventsTests(unittest.TestCase):
    def test_collect_tasks_history_o1_git_forks_and_exact_parity_with_renames(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            tasks_dir = repo / ".taskboard" / "tasks"

            sheets: list[sheet_mod.Sheet] = []
            for idx in range(1, 8):
                tid = f"T{idx:03d}"
                s = sheet_mod.Sheet(id=tid, title=f"Task {idx}", status="todo", agent="codex")
                (tasks_dir / f"{tid}.md").write_text(sheet_mod.dump(s), encoding="utf-8")
                sheets.append(s)
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "create 7 tasks")

            for s in sheets:
                s.status = "doing"
                s.branch = f"codex/{s.id.lower()}"
                (tasks_dir / f"{s.id}.md").write_text(sheet_mod.dump(s), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "start 7 tasks")

            # Introduce one corrupt historical revision on T003.
            (tasks_dir / "T003.md").write_text("broken frontmatter\n", encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "corrupt T003")
            sheets[2].status = "review"
            (tasks_dir / "T003.md").write_text(sheet_mod.dump(sheets[2]), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "recover T003")

            # Verify O(1) Git forks across 7 normal tasks (<= 5 forks instead of 2*7+3=17!).
            with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen_spy:
                batched = history.collect_tasks_history(repo, cfg, sheets, lang="en")
            git_forks = [
                call.args[0]
                for call in popen_spy.call_args_list
                if call.args and call.args[0] and call.args[0][0] == "git"
            ]
            self.assertLessEqual(len(git_forks), 5, f"expected O(1) forks, got {len(git_forks)}: {git_forks}")

            # Add renamed task T008 (within .taskboard/tasks), outside-to-inside rename T009,
            # and a TREESAME --no-ff side-branch merge on T002; confirm 100% parity!
            t8 = sheet_mod.Sheet(id="T008", title="Renamed", status="todo", agent="codex")
            (tasks_dir / "draft.md").write_text(sheet_mod.dump(t8), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "draft T008")
            (tasks_dir / "draft.md").rename(tasks_dir / "T008.md")
            t8.status = "doing"
            (tasks_dir / "T008.md").write_text(sheet_mod.dump(t8), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "rename T008")
            sheets.append(t8)

            # Outside-to-inside rename: drafts/T009.md -> .taskboard/tasks/T009.md
            t9 = sheet_mod.Sheet(id="T009", title="Moved from outside", status="todo", agent="codex")
            (repo / "drafts").mkdir()
            (repo / "drafts" / "T009.md").write_text(sheet_mod.dump(t9), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "outside draft T009")
            t9.status = "doing"
            (repo / "drafts" / "T009.md").write_text(sheet_mod.dump(t9), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "outside doing T009")
            _git(repo, base, "mv", "drafts/T009.md", ".taskboard/tasks/T009.md")
            _git(repo, base, "commit", "-qm", "move T009 into tasks")
            sheets.append(t9)

            # TREESAME --no-ff merge: side branch transitions T002 doing -> review -> doing
            _git(repo, base, "checkout", "-qb", "side-treesame")
            sheets[1].status = "review"
            (tasks_dir / "T002.md").write_text(sheet_mod.dump(sheets[1]), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "side T002 review")
            sheets[1].status = "doing"
            (tasks_dir / "T002.md").write_text(sheet_mod.dump(sheets[1]), encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "side T002 back to doing")
            _git(repo, base, "checkout", "-q", "main")
            _git(repo, base, "merge", "--no-ff", "-qm", "Merge side-treesame", "side-treesame")

            batched_all = history.collect_tasks_history(repo, cfg, sheets, lang="en")
            for s in sheets:
                single = history.collect_task_history(repo, cfg, s, lang="en")
                self.assertEqual(batched_all[s.id], single, f"mismatch for {s.id}")
            self.assertTrue(any(e.get("to") == "doing" for e in batched_all["T009"]["events"]))

    def test_cached_events_invalidates_across_local_midnight(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            server = serve.build_server(repo, port=0, read_only=True)
            try:
                day1 = dt_mod.datetime(2026, 6, 15, 12, 0, tzinfo=dt_mod.timezone.utc)
                day2 = dt_mod.datetime(2026, 6, 16, 12, 0, tzinfo=dt_mod.timezone.utc)

                class _FakeDatetime(dt_mod.datetime):
                    current = day1

                    @classmethod
                    def now(cls, tz=None):
                        return cls.current if tz is None else cls.current.astimezone(tz)

                with mock.patch.object(serve, "datetime", _FakeDatetime), \
                        mock.patch.object(serve, "_payload_events", wraps=serve._payload_events) as ev_spy:
                    server.cached_events(repo, cfg, [], day=None, days=7, task_id=None)
                    server.cached_events(repo, cfg, [], day=None, days=7, task_id=None)
                    self.assertEqual(ev_spy.call_count, 1)
                    _FakeDatetime.current = day2
                    server.cached_events(repo, cfg, [], day=None, days=7, task_id=None)
                    self.assertEqual(ev_spy.call_count, 2)
            finally:
                server.server_close()


class Iter38SyncOwnershipTests(unittest.TestCase):
    def test_sync_refuses_foreign_repo_and_plain_dir_without_leaking_host_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base, "main-repo")
            cfg = config.load_config(repo)

            # Create a completely unrelated Git repository that happens to have the same branch name.
            foreign = _init_repo(base, "foreign-repo")
            _git(foreign, base, "checkout", "-qb", "codex/sync-target")
            (foreign / "src" / "app.py").write_text("foreign = 1\n", encoding="utf-8")
            _git(foreign, base, "add", ".")
            _git(foreign, base, "commit", "-qm", "foreign work")
            foreign_head = _git(foreign, base, "rev-parse", "HEAD").stdout.strip()

            # Create task T001 pointing to the foreign repo via extra.worktree.
            _git(repo, base, "branch", "codex/sync-target")
            (repo / "src" / "app.py").write_text("main = 2\n", encoding="utf-8")
            _git(repo, base, "add", ".")
            _git(repo, base, "commit", "-qm", "advance main")
            base_sha = _git(repo, base, "rev-parse", "HEAD~1").stdout.strip()
            t = sheet_mod.Sheet(
                id="T001",
                title="Sync target",
                status="doing",
                agent="codex",
                branch="codex/sync-target",
                base=base_sha,
                extra={"worktree": str(foreign)},
            )
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(sheet_mod.dump(t), encoding="utf-8")

            status, body = serve._action_sync_task(repo, cfg, "T001", {"mode": "rebase", "dry_run": False})
            self.assertEqual(status, 409)
            self.assertNotIn(str(foreign), body["error"])
            self.assertEqual(_git(foreign, base, "rev-parse", "HEAD").stdout.strip(), foreign_head)

            with self.assertRaisesRegex(AtbError, "not a registered Git worktree"):
                cli._sync_task(repo, cfg, t, mode="rebase", dry_run=False)
            self.assertEqual(_git(foreign, base, "rev-parse", "HEAD").stdout.strip(), foreign_head)

            # Plain directory (no .git) returns 409 without leaking host filesystem path!
            plain_dir = base / "plain-dir"
            plain_dir.mkdir()
            t.extra["worktree"] = str(plain_dir)
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(sheet_mod.dump(t), encoding="utf-8")
            status2, body2 = serve._action_sync_task(repo, cfg, "T001", {"mode": "rebase", "dry_run": False})
            self.assertEqual(status2, 409)
            self.assertNotIn(str(plain_dir), body2["error"])


class Iter38RunValidationTests(unittest.TestCase):
    def test_action_run_prevalidates_before_start_rejects_done_and_checks_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            extra_cfg = '\n[runners.codex]\ncommand = "echo {unknown_placeholder}"\n'
            repo = _init_repo(base, extra_cfg=extra_cfg)
            cfg = config.load_config(repo)
            _, created = serve._action_create_task(
                repo, cfg, {"title": "Prevalidate run", "agent": "codex", "allow": ["src/**"]}
            )
            tid = created["task"]["id"]
            server = serve.build_server(repo, port=0, read_only=False)
            try:
                # 1. Invalid runner template with start=True fails 400 WITHOUT starting task or creating worktree!
                status, body = serve._action_run_task(
                    server, repo, cfg, tid, {"dry_run": False, "start": True}
                )
                self.assertEqual(status, 400, body)
                reloaded = cli._load_task(repo, tid)
                self.assertEqual(reloaded.status, "todo")
                self.assertEqual(reloaded.branch, "")
                self.assertFalse(checks.resolve_worktree(cfg, reloaded, repo_root=repo).exists())

                # 2. Switch to valid runner, verify done task is rejected with 400.
                cfg_path = repo / ".taskboard" / "config.toml"
                cfg_path.write_text(
                    cfg_path.read_text(encoding="utf-8").replace("{unknown_placeholder}", "{id}"),
                    encoding="utf-8",
                )
                cfg = config.load_config(repo)
                serve._action_start_task(repo, cfg, tid, {})
                t_started = cli._load_task(repo, tid)
                wt = checks.resolve_worktree(cfg, t_started, repo_root=repo)

                # 3. Wrong branch in worktree rejected synchronously with 409 (preserving branch name),
                # AND rework+start=True refuses 409 WITHOUT mutating rework -> doing!
                _git(wt, base, "checkout", "-qb", "wrong-branch")
                status_w, body_w = serve._action_run_task(
                    server, repo, cfg, tid, {"dry_run": False, "start": False}
                )
                self.assertEqual(status_w, 409, body_w)
                self.assertIn("wrong-branch", body_w["error"])
                self.assertFalse(server.is_run_active(repo, tid))

                serve._action_rework_task(repo, cfg, tid, {"note": "needs fix"})
                status_rw, body_rw = serve._action_run_task(
                    server, repo, cfg, tid, {"dry_run": False, "start": True}
                )
                self.assertEqual(status_rw, 409, body_rw)
                self.assertEqual(cli._load_task(repo, tid).status, "rework")
                _git(wt, base, "checkout", "-q", t_started.branch)

                # 3b. Symlinked agent-runs log file rejected synchronously with 400 before start!
                if os.name != "nt":
                    _, c_sym = serve._action_create_task(
                        repo, cfg, {"title": "Sym run", "agent": "codex", "allow": ["src/**"]}
                    )
                    tid_sym = c_sym["task"]["id"]
                    runs_dir = runner.agent_runs_dir(repo)
                    runs_dir.mkdir(parents=True, exist_ok=True)
                    outside_log = base / "outside.log"
                    outside_log.write_text("x\n", encoding="utf-8")
                    (runs_dir / f"{tid_sym}-agent.log").symlink_to(outside_log)
                    st_sym, body_sym = serve._action_run_task(
                        server, repo, cfg, tid_sym, {"dry_run": False, "start": True}
                    )
                    self.assertEqual(st_sym, 400, body_sym)
                    self.assertEqual(cli._load_task(repo, tid_sym).status, "todo")

                # 4. Done task rejected with 400.
                t_started.status = "done"
                (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
                    sheet_mod.dump(t_started), encoding="utf-8"
                )
                status_d, body_d = serve._action_run_task(
                    server, repo, cfg, tid, {"dry_run": False, "start": False}
                )
                self.assertEqual(status_d, 400, body_d)
                self.assertIn("finished tasks cannot run", body_d["error"])

                # 5. _record_runner_error writes atomically with 0o600 permissions on POSIX.
                serve._record_runner_error(repo, t_started, RuntimeError("boom"))
                runs_dir = runner.agent_runs_dir(repo)
                log_path = runs_dir / f"{tid}-agent.log"
                meta_path = runs_dir / f"{tid}-agent.jsonl"
                self.assertTrue(log_path.is_file())
                self.assertTrue(meta_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(meta_path.stat().st_mode), 0o600)
            finally:
                server.server_close()


class Iter38DatesBudgetsUsageTests(unittest.TestCase):
    def test_overflow_dates_raise_atb_error_and_usage_window_caps_safely(self):
        with self.assertRaises(AtbError):
            standup.parse_since("9999999999d")
        with self.assertRaises(AtbError):
            standup.parse_since("9" * 5000 + "d")
        with self.assertRaises(AtbError):
            standup.parse_since("0001-01-01T00:00:00+05:00")
        with self.assertRaises(AtbError):
            archive.parse_before_date("0001-01-01T00:00:00+05:00")
        self.assertIsNone(
            export_mod._iso(dt_mod.datetime(1, 1, 1, tzinfo=dt_mod.timezone(dt_mod.timedelta(hours=5))))
        )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            with self.assertRaises(AtbError):
                archive.collect_archive_candidates(repo, cfg, [], older_than_days=9999999999)
            with self.assertRaises(AtbError):
                export_mod.build_export(repo, cfg, [], max_days=9999999999)

        # cli._parse_since wraps astimezone() OSError/OverflowError/ValueError as AtbError.
        with mock.patch.object(cli, "datetime") as mock_dt:
            bad_dt = mock.MagicMock()
            bad_dt.astimezone.side_effect = ValueError("year 0 is out of range")
            mock_dt.strptime.return_value = bad_dt
            with self.assertRaises(AtbError):
                cli._parse_since("0001-01-01")

        # Huge ATB_USAGE_DAYS caps cleanly instead of OverflowError.
        with mock.patch.dict(os.environ, {"ATB_USAGE_DAYS": "99999999999"}):
            self.assertEqual(usage.usage_window(), dt_mod.timedelta(days=36500))

    def test_budgets_and_usage_reject_malformed_numbers_and_treat_naive_as_utc(self):
        bad_sessions = [
            SimpleNamespace(adapter="codex", id="s1", usage={"total": float("nan")}, last_active_at=None),
            SimpleNamespace(adapter="codex", id="s2", usage={"total": float("inf")}, last_active_at=None),
            SimpleNamespace(adapter="codex", id="s3", usage={"total": True}, last_active_at=None),
            SimpleNamespace(adapter="codex", id="s4", usage={"input": -5, "output": "bad"}, last_active_at=None),
            SimpleNamespace(adapter="codex", id="s5", usage={"total": -0.5}, last_active_at=None),
        ]
        for s in bad_sessions:
            self.assertIsNone(budgets.session_tokens(s))
        summary = usage.summarize_usage(bad_sessions)
        self.assertEqual(summary["sessions"], 5)
        self.assertEqual(summary["with_usage"], 0)
        self.assertEqual(summary["missing"], 5)
        self.assertNotIn("total", summary)
        self.assertNotIn("input", summary)

        # Naive last_active_at is treated as UTC (matching live/stats/export/stale), NOT host local TZ!
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(
                base,
                sessions=True,
                extra_cfg="\n[budgets.codex]\ntokens_per_day = 5000\n",
            )
            cfg = config.load_config(repo)
            now = dt_mod.datetime(2026, 6, 15, 2, 0, tzinfo=dt_mod.timezone.utc)
            naive_utc_session = SimpleNamespace(
                adapter="codex",
                id="s-naive",
                usage={"total": 1000},
                last_active_at=dt_mod.datetime(2026, 6, 15, 1, 0),  # naive UTC
            )
            rows = budgets.compute(cfg, now=now, tz=dt_mod.timezone.utc, collected=[naive_utc_session])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["used_today"], 1000)


class Iter38InputValidationAndDepsTests(unittest.TestCase):
    def test_http_write_validation_blocks_control_chars_and_non_strings(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)

            for bad_payload in (
                {"title": ["not", "str"], "agent": "codex"},
                {"title": "Bad\nTitle", "agent": "codex"},
                {"title": "Bad\x1b[31mTitle", "agent": "codex"},
                {"title": "Bad\x9b31mTitle", "agent": "codex"},
                {"title": "Good", "agent": "codex\n"},
                {"title": "Good", "agent": "codex", "body": ["list"]},
                {"title": "Good", "agent": "codex", "body": "nul\x00byte"},
            ):
                with self.subTest(payload=bad_payload), self.assertRaises(AtbError):
                    serve._action_create_task(repo, cfg, bad_payload)

            _, c1 = serve._action_create_task(repo, cfg, {"title": "Base task", "agent": "codex"})
            t1 = c1["task"]["id"]
            _, c2 = serve._action_create_task(
                repo, cfg, {"title": "Dep task", "agent": "codex", "depends": [t1, t1]}
            )
            t2 = c2["task"]["id"]
            self.assertEqual(cli._load_task(repo, t2).depends, [t1])

            # Dispatch succeeds cleanly because control chars were blocked at ingress.
            with contextlib.chdir(repo):
                out_disp = io.StringIO()
                with contextlib.redirect_stdout(out_disp):
                    self.assertEqual(cli.main(["dispatch"]), 0)
                self.assertIn("Dep task", out_disp.getvalue())

            with self.assertRaises(AtbError):
                serve._action_edit_task(repo, cfg, t2, {"title": "Bad\rTitle"})
            with self.assertRaises(AtbError):
                serve._action_add_note(repo, cfg, t2, {"text": ["not", "str"]})
            with self.assertRaises(AtbError):
                serve._action_add_note(repo, cfg, t2, {"text": "ok", "by": "bad\nby"})
            serve._action_start_task(repo, cfg, t1, {})
            with self.assertRaises(AtbError):
                serve._action_rework_task(repo, cfg, t1, {"note": ["not", "str"]})

    def test_corrupt_dependency_allows_force_start_and_adopt_handles_orphan_and_detach(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            _, c1 = serve._action_create_task(repo, cfg, {"title": "Dep", "agent": "codex"})
            t1 = c1["task"]["id"]
            _, c2 = serve._action_create_task(
                repo, cfg, {"title": "Child", "agent": "codex", "depends": [t1]}
            )
            t2 = c2["task"]["id"]

            # Corrupt T001.md: normal start raises CheckError (unmet), force=True succeeds!
            t1_path = repo / ".taskboard" / "tasks" / f"{t1}.md"
            orig_t1 = t1_path.read_text(encoding="utf-8")
            t1_path.write_text("corrupt toml\n", encoding="utf-8")
            with self.assertRaises(CheckError):
                serve._action_start_task(repo, cfg, t2, {"force": False})
            st, res = serve._action_start_task(repo, cfg, t2, {"force": True})
            self.assertEqual(st, 200, res)
            self.assertEqual(res["status"], "doing")
            t1_path.write_text(orig_t1, encoding="utf-8")

            # Adopt orphan worktree falls back cleanly to base=head with warning!
            orphan_wt = base / "orphan-wt"
            _git(repo, base, "worktree", "add", "--detach", str(orphan_wt))
            _git(orphan_wt, base, "checkout", "--orphan", "codex/orphan-work")
            _git(orphan_wt, base, "rm", "-rf", "-q", ".")
            (orphan_wt / "orphan.txt").write_text("hi\n", encoding="utf-8")
            _git(orphan_wt, base, "add", ".")
            _git(orphan_wt, base, "commit", "-qm", "orphan commit")
            plan = adopt.inspect_worktree(repo, cfg, orphan_wt, agent="codex")
            self.assertEqual(plan["base"], plan["head"])
            self.assertTrue(plan["warnings"])

            # Mid-check detached HEAD raises AtbError("worktree changed..."), NOT raw GitError!
            real_run = gitops._run

            def _detach_on_recheck(args, *a, **kw):
                if args == ["symbolic-ref", "-q", "HEAD"] and kw.get("check") is False:
                    return subprocess.CompletedProcess(["git", *args], 1, "", "")
                return real_run(args, *a, **kw)

            with mock.patch.object(gitops, "_run", side_effect=_detach_on_recheck):
                with self.assertRaisesRegex(AtbError, "changed during inspection"):
                    adopt.inspect_worktree(repo, cfg, orphan_wt, agent="codex")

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
