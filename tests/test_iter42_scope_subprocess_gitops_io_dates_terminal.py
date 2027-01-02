"""Iter 42 security, DoS, subprocess, sheet-I/O, datetime, and terminal hardening regressions.

Covers:
1. scope.py: newline & literal-`*` `deny`-rule bypass fixes, linear/polynomial ReDoS fix
   (0 regex), iterative >1000-segment `RecursionError` fix, and DP equivalence.
2. Subprocess & Git option-injection hardening: `stdin=subprocess.DEVNULL` in
   `cli._execute_test` / `_stop_test_group` / `runner` ps & taskkill, symlink/reparse-safe
   `cli._iter_home_files`, leading-`-` / NUL / `--` guards across `gitops` (both negative
   mock tests and live `git` positive regressions incl. `-` worktree dir name), truncated
   `-z` / missing-trailing-NUL rejection in `changed_files`, and safe `config.format_merge_message`.
3. Symlink/reparse/FIFO/unbounded-read hardening across `cli`, `serve`, `sheet`
   (including `next_id` `lexists` & symlinked archive), `doctor`, `adopt`, `runner`
   (including `RecursionError` & size cap in `_read_active_json`), `notes` & `standup`
   tail-preserving capped JSONL readers, `config.write_agent_rules` (blocking `sub/../`
   and absolute symlink traversal), `cli._copy_sheet`, and `scan_report.write_report`.
4. Cross-platform Windows pre-1970 `OSError` / extreme `OverflowError` datetime &
   `NaN`/`Inf`/`bool`/huge-int (`10**400`) safety across `serve`, `history`, `runner`,
   `cli`, `standup`, `stats`, `sessions`, and `top_tui`.
5. Terminal escape (DCS/APC/2-byte ESC, 50 KB unclosed ReDoS < 0.1s, CJK/Emoji preserved)
   & C1/BiDi sanitization in `scan`, `adopt`, `top_tui`, `standup`; `scan.collect_scan`
   concurrent worktree-removal resilience; unified `cli._TASK_ID_RE`; strict JSON-RPC `id`
   (`resp["id"] is None`) & non-vacuous regex-checked string tool args in `mcp_server`;
   `pr._md_cell` `\r` & `</details foo>`/`author` escaping; `config.git_version`
   `OSError`/`timeout`; and locked startup import budgets (`6 / 3 / 3 / 10 / 3 / False`).
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import (
    adopt,
    cli,
    config,
    doctor,
    gitops,
    history,
    mcp_server,
    notes,
    pr,
    runner,
    scan,
    scan_report,
    scope,
    serve,
    sessions,
    sheet as sheet_mod,
    standup,
    stats,
    storage,
    top_tui,
)
from agent_taskboard.adapters.base import Session, SessionEvent
from agent_taskboard.errors import AtbError, ConfigError


def _make_sheet(
    task_id: str = "T001",
    *,
    title: str = "Sample task",
    status: str = "todo",
    branch: str = "",
    base: str = "main",
    allow: list[str] | None = None,
    deny: list[str] | None = None,
    body: str = "\n## Acceptance\n\n- [ ] pass\n",
) -> sheet_mod.Sheet:
    return sheet_mod.Sheet(
        id=task_id,
        title=title,
        agent="codex",
        status=status,
        branch=branch,
        base=base,
        allow=list(allow or ["src/app.py"]),
        deny=list(deny or []),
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


class ScopeSecurityAndDosTests(unittest.TestCase):
    def test_newline_and_literal_star_filenames_cannot_bypass_deny_rules(self):
        # Embedded newline bypass fix
        self.assertTrue(scope.match("secret\n.env", "*.env"))
        self.assertTrue(scope.match("a/b\nc.key", "**/*.key"))
        self.assertTrue(scope.match("a\nb", "a?b"))
        # Literal '*' in POSIX filenames must NEVER consume wildcard '*' as a 1-char literal!
        self.assertTrue(scope.match("*secret.env", "*.env"))
        self.assertTrue(scope.match("*secret", "*"))
        self.assertTrue(scope.match("a/*secret.key", "**/*.key"))
        self.assertTrue(scope.match("a*xb", "a*b"))
        self.assertTrue(scope.match("**", "*"))
        verdict = scope.classify(
            ["secret\n.env", "*secret.env", "src/ok.py"],
            allow=["**"],
            deny=["*.env"],
        )
        self.assertEqual(
            verdict,
            {"secret\n.env": "denied", "*secret.env": "denied", "src/ok.py": "ok"},
        )

    def test_wildcard_redos_and_deep_path_recursion_eliminated(self):
        t0 = time.monotonic()
        self.assertFalse(scope.match("a" * 80, "*" * 40 + "b"))
        self.assertFalse(scope.match("a" * 80, "*a" * 35 + "b"))
        self.assertTrue(scope.match("a" * 80, "*a" * 35 + "*"))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.25)

        deep_path = "/".join(["a"] * 1500)
        deep_match_pat = "**/" + "/".join(["a"] * 1499)
        deep_miss_pat = "/".join(["**"] * 1500) + "/b"
        self.assertTrue(scope.match(deep_path, deep_match_pat))
        self.assertFalse(scope.match(deep_path, deep_miss_pat))
        self.assertTrue(scope.match("docs/sub/a.md", "docs/"))
        self.assertTrue(scope.match("", "**"))


class SubprocessGitopsAndMergeMessageTests(unittest.TestCase):
    def test_execute_test_uses_devnull_stdin_and_iter_home_files_is_symlink_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cmd = f'"{sys.executable}" -c "import sys; data = sys.stdin.read(); print(len(data))"'
            seen: dict[str, object] = {}
            real_popen = subprocess.Popen

            def spy_popen(*args, **kwargs):
                seen["stdin"] = kwargs.get("stdin")
                return real_popen(*args, **kwargs)

            with patch.object(cli.subprocess, "Popen", side_effect=spy_popen):
                res = cli._execute_test(cmd, base, timeout=10, env=os.environ.copy(), lang="en")
            self.assertIs(seen.get("stdin"), subprocess.DEVNULL)
            self.assertEqual(res["exit_code"], 0)
            self.assertIn("0", res["output"])

            if os.name != "nt":
                host_secret = base / "host_secret_dir"
                host_secret.mkdir()
                (host_secret / "inside.txt").write_text("SECRET\n", encoding="utf-8")
                iso_home = base / "iso_home"
                iso_home.mkdir()
                (iso_home / "real.txt").write_text("ok\n", encoding="utf-8")
                (iso_home / "dangling").symlink_to(base / "does_not_exist")
                (iso_home / "dir_link").symlink_to(host_secret)
                found = cli._iter_home_files(iso_home)
                self.assertIn("real.txt", found)
                self.assertIn("dangling", found)
                self.assertIn("dir_link", found)
                self.assertNotIn("dir_link/inside.txt", found)

    def test_gitops_blocks_option_injection_and_works_live_with_double_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_git_repo(base / "repo")
            with patch.object(gitops, "_run", side_effect=AssertionError("git must not execute")):
                for call in (
                    lambda: gitops.rebase("--exec=evil", cwd=repo),
                    lambda: gitops.merge_branch("--strategy-option=theirs", cwd=repo),
                    lambda: gitops.merge_no_ff("--help", "msg", cwd=repo),
                    lambda: gitops.merge_no_ff("main", "bad\x00msg", cwd=repo),
                    lambda: gitops.merge_tree_conflicts("-a", "HEAD", cwd=repo),
                    lambda: gitops.merge_base("--all", "HEAD", cwd=repo),
                    lambda: gitops.is_ancestor("-x", "HEAD", repo),
                    lambda: gitops.unique_merge_base("-x", "HEAD", repo),
                    lambda: gitops.commit_time("--all", cwd=repo),
                    lambda: gitops.worktree_add(repo / "wt", "-b", "main", cwd=repo),
                    lambda: gitops.worktree_add(repo / "wt", "feat", "--evil", cwd=repo),
                    lambda: gitops.worktree_remove("bad\x00path", cwd=repo),
                    lambda: gitops.branch_delete("-D", cwd=repo),
                    lambda: gitops.config_value("--list", cwd=repo),
                ):
                    with self.assertRaises(gitops.GitError):
                        call()

            # Truncated -z diff --name-status (both missing second rename token and missing trailing NUL)
            for bad_out in ("R100\0only_old\0", "M\0src/ap"):
                fake_proc = subprocess.CompletedProcess(["git"], 0, bad_out, "")
                with patch.object(gitops, "_run", return_value=fake_proc), patch.object(
                    gitops, "revision_range", return_value="main...HEAD"
                ):
                    with self.assertRaises(gitops.GitError):
                        gitops.changed_files("main", "HEAD", cwd=repo)

            # Live Git positive regressions (including a worktree path whose basename starts with '-')
            dash_wt = base / "-dash-wt"
            gitops.worktree_add(dash_wt, "feat/live-test", "main", cwd=repo)
            self.assertTrue((dash_wt / ".git").exists())
            (dash_wt / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/new.py"], cwd=str(dash_wt), check=True)
            subprocess.run(
                ["git", "commit", "-m", "add new.py"],
                cwd=str(dash_wt), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.assertEqual(gitops.changed_files("main", "feat/live-test", cwd=repo), ["src/new.py"])
            self.assertGreater(gitops.commit_time("feat/live-test", cwd=repo), 0.0)
            subprocess.run(["git", "config", "atb.iter42test", "ok"], cwd=str(repo), check=True)
            self.assertEqual(gitops.config_value("atb.iter42test", cwd=repo), "ok")
            proc = gitops.merge_no_ff("feat/live-test", "Merge feat/live-test", cwd=repo)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            gitops.worktree_remove(dash_wt, cwd=repo)
            self.assertFalse(dash_wt.exists())
            gitops.branch_delete("feat/live-test", cwd=repo)

    def test_format_merge_message_rejects_bad_templates_and_nul_cleanly(self):
        ok = config.format_merge_message(
            "Merge {branch} ({id}: {title})", branch="codex/t1", task_id="T001", title="Fix",
        )
        self.assertEqual(ok, "Merge codex/t1 (T001: Fix)")
        for bad in (
            "",
            "Merge {unknown}",
            "Merge {branch.__class__}",
            "Merge {id:999999999}",
            "Merge {id!r}",
            "Merge {unclosed",
            "Merge \x00 {id}",
        ):
            with self.assertRaises(ConfigError):
                config.format_merge_message(bad, branch="b", task_id="T001", title="t")
        with self.assertRaises(ConfigError):
            config.format_merge_message("Merge {title}", branch="b", task_id="T001", title="a\x00b")


class SheetRunnerNotesConfigSafetyTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX symlink/FIFO test")
    def test_fifo_symlink_recursion_and_jsonl_tail_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_git_repo(base / "repo")
            tasks = repo / ".taskboard" / "tasks"
            arch = repo / ".taskboard" / "archive"
            runs = repo / ".taskboard" / "agent-runs"
            notes_dir = repo / ".taskboard" / "notes"
            arch.mkdir(parents=True)
            runs.mkdir(parents=True)
            notes_dir.mkdir(parents=True)

            # Deeply nested / RecursionError and oversized active.json return (False, None)
            deep_active = runs / "T001-active.json"
            deep_active.write_text('{"pid": 1}\n', encoding="utf-8")
            with patch.object(runner.json, "loads", side_effect=RecursionError("deep")):
                self.assertEqual(runner._read_active_json(deep_active), (False, None))
            with patch.object(runner, "_MAX_ACTIVE_JSON_BYTES", 4):
                self.assertEqual(runner._read_active_json(deep_active), (False, None))

            # next_id skips dangling symlink T001.md AND ignores symlinked archive dir
            (tasks / "T001.md").symlink_to(base / "nonexistent_target")
            self.assertEqual(sheet_mod.next_id(tasks), "T002")
            (tasks / "T001.md").unlink()

            outside_arch = base / "outside_arch"
            outside_arch.mkdir()
            (outside_arch / "T001.md").write_text(sheet_mod.dump(_make_sheet("T001")), encoding="utf-8")
            arch.rmdir()
            arch.symlink_to(outside_arch)
            self.assertEqual(sheet_mod.next_id(tasks), "T001")
            arch.unlink()
            arch.mkdir()

            # Append-only notes & events JSONL preserve NEWEST tail entries when file exceeds cap!
            note_file = notes_dir / "T001.jsonl"
            old_note = json.dumps({"timestamp": "2026-01-01T00:00:00Z", "by": "a", "text": "OLD_" + ("x" * 120)})
            new_note = json.dumps({"timestamp": "2026-01-02T00:00:00Z", "by": "b", "text": "NEWEST_TAIL"})
            note_file.write_text(old_note + "\n" + new_note + "\n", encoding="utf-8")
            with patch.object(notes, "_MAX_NOTES_BYTES", len(new_note.encode("utf-8")) + 10):
                loaded_notes = notes.load_notes(repo, "T001")
            self.assertEqual([n["text"] for n in loaded_notes], ["NEWEST_TAIL"])

            events_file = repo / ".taskboard" / "events.jsonl"
            old_ev = json.dumps({"task": "T001", "to": "done", "timestamp": "2026-01-01T00:00:00Z", "pad": "y" * 120})
            new_ev = json.dumps({"task": "T009", "to": "done", "timestamp": "2026-01-02T12:00:00Z"})
            events_file.write_text(old_ev + "\n" + new_ev + "\n", encoding="utf-8")
            with patch.object(standup, "_MAX_EVENTS_BYTES", len(new_ev.encode("utf-8")) + 10):
                done_map = standup._done_activity_map(repo)
            self.assertIn("T009", done_map)
            self.assertNotIn("T001", done_map)
            events_file.unlink()
            note_file.unlink()

            # POSIX FIFOs never hang storage._read_regular_bytes or any core reader
            if hasattr(os, "mkfifo"):
                fifo_task = tasks / "T001.md"
                os.mkfifo(fifo_task)
                with self.assertRaises(OSError):
                    storage._read_regular_bytes(fifo_task)
                with self.assertRaises((AtbError, OSError)):
                    cli._load_task_with_revision(repo, "T001")
                with self.assertRaises((AtbError, OSError)):
                    serve._load_task_with_revision(repo, "T001")
                self.assertEqual(cli._load_tasks(repo), [])
                doc_entry, doc_sheets = doctor._check_sheets(repo)
                self.assertEqual(doc_entry["status"], "FAIL")
                self.assertEqual(doc_sheets, [])
                self.assertEqual(adopt._read_sheets(repo), [])
                fifo_task.unlink()

                fifo_arch = arch / "T002.md"
                os.mkfifo(fifo_arch)
                self.assertEqual(sheet_mod.load_archived_statuses(repo), {})
                fifo_arch.unlink()

                fifo_active = runs / "T002-active.json"
                os.mkfifo(fifo_active)
                self.assertEqual(runner._read_active_json(fifo_active), (False, None))
                fifo_active.unlink()

                fifo_note = notes_dir / "T001.jsonl"
                os.mkfifo(fifo_note)
                self.assertEqual(notes.load_notes(repo, "T001"), [])
                fifo_note.unlink()

                fifo_events = repo / ".taskboard" / "events.jsonl"
                os.mkfifo(fifo_events)
                self.assertEqual(standup._done_activity_map(repo), {})
                fifo_events.unlink()

            # config.write_agent_rules refuses direct, `sub/../`, and absolute paths to in-repo symlinks!
            hook_target = repo / ".git" / "hooks" / "pre-commit"
            hook_target.parent.mkdir(parents=True, exist_ok=True)
            hook_target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (repo / "AGENTS.md").symlink_to(hook_target)
            for bypass in ("AGENTS.md", "sub/../AGENTS.md", str(repo / "AGENTS.md")):
                with self.assertRaises(ConfigError):
                    config.write_agent_rules(repo, bypass)
            self.assertEqual(hook_target.read_text(encoding="utf-8"), "#!/bin/sh\nexit 0\n")
            (repo / "AGENTS.md").unlink()

            (repo / "hook_dir").symlink_to(hook_target.parent)
            for bypass_dir in ("hook_dir/pre-commit", "sub/../hook_dir/pre-commit", str(repo / "hook_dir" / "pre-commit")):
                with self.assertRaises(ConfigError):
                    config.write_agent_rules(repo, bypass_dir)
            self.assertEqual(hook_target.read_text(encoding="utf-8"), "#!/bin/sh\nexit 0\n")

            # Normal write_agent_rules creates and idempotently updates atomically
            path1, act1 = config.write_agent_rules(repo, "AGENTS.md")
            self.assertEqual(act1, "created")
            self.assertTrue(path1.is_file())
            _path2, act2 = config.write_agent_rules(repo, "AGENTS.md")
            self.assertEqual(act2, "updated")

            # cli._copy_sheet and scan_report.write_report refuse symlink targets
            src_sheet = tasks / "T005.md"
            src_sheet.write_text(sheet_mod.dump(_make_sheet("T005")), encoding="utf-8")
            copy_dir = base / "copy_dir"
            copy_dir.mkdir()
            secret = base / "secret.md"
            secret.write_text("KEEP\n", encoding="utf-8")
            (copy_dir / "ATB_TASK_T005.md").symlink_to(secret)
            with self.assertRaises(AtbError):
                cli._copy_sheet(src_sheet, copy_dir, "T005")
            self.assertEqual(secret.read_text(encoding="utf-8"), "KEEP\n")

            html_link = base / "report.html"
            html_link.symlink_to(secret)
            with self.assertRaises(AtbError):
                scan_report.write_report(
                    {"worktrees": [], "conflicts": [], "pending": [], "mergeable": [], "errors": [], "target": {"id": "main", "ref": "main"}},
                    html_link,
                    "en",
                )
            self.assertEqual(secret.read_text(encoding="utf-8"), "KEEP\n")


class DatetimeAndNanInfHardeningTests(unittest.TestCase):
    def test_extreme_timestamps_huge_ints_and_symlink_mtime_never_crash(self):
        class _BadDT(datetime):
            def astimezone(self, tz=None):
                raise OSError(errno.EINVAL, "Invalid argument")

            def timestamp(self):
                raise OSError(errno.EINVAL, "Invalid argument")

        bad_dt = _BadDT(1960, 1, 1, tzinfo=timezone.utc)

        with patch.object(serve, "datetime") as m_serve_dt:
            m_serve_dt.fromisoformat.return_value = bad_dt
            self.assertIsNone(serve._parse_iso_local("1960-01-01T00:00:00Z"))

        with patch.object(runner, "datetime") as m_run_dt:
            m_run_dt.fromisoformat.return_value = bad_dt
            self.assertIsNone(runner._parse_utc_iso("1960-01-01T00:00:00Z"))

        with patch.object(cli, "datetime") as m_cli_dt:
            m_cli_dt.fromisoformat.return_value = bad_dt
            rendered = cli._render_note_line(
                {"timestamp": "1960-01-01T00:00:00Z", "by": "bot", "text": "hi"},
                lang="en",
            )
            self.assertIn("1960-01-01T00:00:00Z", rendered)

        # history helpers survive astimezone/timestamp/fromtimestamp errors + bool & huge-int durations
        self.assertEqual(history._format_local(bad_dt), "1960-01-01 00:00")
        self.assertEqual(history._safe_timestamp(bad_dt, 0.0), 0.0)
        self.assertIsNone(history._safe_fromtimestamp_local(1e20))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                history, "run_history",
                return_value=[
                    {"timestamp": "2026-01-01T00:00:00Z", "exit_code": 0, "duration": True, "output": ""},
                    {"timestamp": "2026-01-01T00:01:00Z", "exit_code": 0, "duration": 10**400, "output": ""},
                ],
            ):
                evts = history._test_events(Path(tmp), "T001", verbose=False, lang="en")
            self.assertEqual(len(evts), 2)
            self.assertNotIn("1.0s", evts[0]["text"])
            self.assertNotIn("inf", evts[1]["text"].lower())

        # stats.summarize, standup._completion_times, standup._sheet_mtime_utc, and uncommitted symlink lstat
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_git_repo(base / "repo")
            cfg = config.load_config(repo)
            summary = stats.summarize(repo, [], since=1e20)
            self.assertIsNone(summary["since"])

            s_done = _make_sheet("T001", status="done")
            with patch.object(
                stats, "_status_history", return_value=({"T001": [(1e20, "doing", "done")]}, {"T001": "done"})
            ), patch.object(history, "target_merges", return_value={}):
                completed = standup._completion_times(repo, cfg, [s_done], [s_done])
            self.assertEqual(completed, {})

            if os.name != "nt":
                outside = base / "outside.md"
                outside.write_text("x\n", encoding="utf-8")
                (repo / ".taskboard" / "tasks" / "T001.md").symlink_to(outside)
                self.assertIsNone(standup._sheet_mtime_utc(repo, "T001"))
                with patch.object(stats, "_status_history", return_value=({}, {"T001": "todo"})):
                    facts = stats.collect_task_facts(repo, [s_done])
                self.assertFalse(facts[0]["has_history"])

        # sessions.segment_session survives pre-1970 OSError on stamp.timestamp() and bad usage values
        ev1 = SessionEvent(bad_dt, "atb check T001", {"input": 10, "output": float("nan"), "reasoning": True, "cache_read": -5})
        ev2 = SessionEvent(bad_dt, "plain work", {"input": 5, "cache_write": float("inf"), "output": "bad"})
        sess = Session(
            id="s1",
            adapter="codex",
            cwd="/tmp",
            started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            last_active_at=datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc),
            events=[ev1, ev2],
        )
        segs = sessions.segment_session(
            sess, worktrees=[], branches={}, windows={"T001": (0.0, None)}, known_ids={"T001"},
        )
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0].usage, {"input": 15, "total": 15})

        # top_tui formatters survive NaN / Inf / bool / huge int / invalid strings
        for bad_val in (float("nan"), float("inf"), True, "bad", 10**400):
            self.assertEqual(top_tui._fmt_idle(bad_val), "—")
        for bad_dur in (float("nan"), float("inf"), True):
            self.assertEqual(top_tui._fmt_duration(bad_dur), "")
        self.assertEqual(top_tui._fmt_duration(10**400), str(10**400))


class TerminalScanMcpPrAndBudgetTests(unittest.TestCase):
    def test_terminal_sanitization_strips_c1_bidi_dcs_apc_fast_and_preserves_unicode(self):
        poison = "safe\x9b31m\u202eevil\u2066"
        disp = scan._display(poison)
        self.assertNotIn("\x9b", disp)
        self.assertNotIn("\u202e", disp)
        self.assertNotIn("\u2066", disp)

        adopt_out = adopt.render_adopt({
            "id": "T001",
            "adopted": False,
            "title": poison,
            "agent": "codex",
            "branch": "main",
            "base": "a" * 40,
            "worktree": "/tmp/wt",
            "allow": ["src/**"],
            "deny": [],
            "uncommitted_files": [poison],
            "warnings": [],
        })
        self.assertNotIn("\x9b", adopt_out)
        self.assertNotIn("\u202e", adopt_out)

        tui_clean = top_tui._sanitize_terminal_text("ok\x1bPsecret\x1b\\mid\x1b_apc\x1b\\\x1b(0\u202e中文🚀end")
        self.assertEqual(tui_clean, "okmid中文🚀end")

        # 50 KB unclosed DCS/OSC/APC must not trigger regex ReDoS
        t0 = time.monotonic()
        self.assertEqual(top_tui._sanitize_terminal_text("hi\x1bP" + ("A" * 50_000)), "hi")
        self.assertEqual(top_tui._sanitize_terminal_text("hi\x1b]" + ("B" * 50_000)), "hi")
        self.assertEqual(top_tui._sanitize_terminal_text("hi\x1b_" + ("C" * 50_000)), "hi")
        self.assertLess(time.monotonic() - t0, 0.25)

        standup_text = standup.render_standup({
            "window": {"since_spec": "24h", "agent_filter": "中文🚀\x1bPbad\x1b\\\u202e"},
            "summary": {"shipped": 0, "ready": 0, "blocked": 0, "in_progress": 0, "stale": 0, "conflicts": 0},
            "shipped": [], "ready": [], "blocked": [], "conflicts": [],
            "in_progress": [], "up_next": [], "waiting_dependencies": 0,
        }, lang="en", fmt="text")
        self.assertIn("中文🚀", standup_text)
        self.assertNotIn("bad", standup_text)
        self.assertNotIn("\u202e", standup_text)

    def test_scan_concurrent_worktree_removal_mcp_strict_validation_pr_and_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(Path(tmp) / "repo")
            # Write a real T001 sheet so atb_diff validation cannot vacuously pass on "not found"
            (repo / ".taskboard" / "tasks" / "T001.md").write_text(
                sheet_mod.dump(_make_sheet("T001", status="todo")),
                encoding="utf-8",
            )

            real_wt_list = gitops.worktree_list
            calls = {"n": 0}

            def flaky_wt_list(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] >= 2:
                    return []
                return real_wt_list(*args, **kwargs)

            with patch.object(gitops, "worktree_list", side_effect=flaky_wt_list):
                scanned = scan.collect_scan(repo)
            self.assertTrue(any(e.get("code") == "worktrees_changed" for e in scanned["errors"]))

            # cli._TASK_ID_RE matches sheet.TASK_ID_RE (rejects leading '-' or '_')
            self.assertIsNone(cli._TASK_ID_RE.fullmatch("-foo"))
            self.assertIsNone(cli._TASK_ID_RE.fullmatch("_bar"))
            self.assertIsNotNone(cli._TASK_ID_RE.fullmatch("T001"))

            # mcp_server rejects invalid JSON-RPC id types with id=None and non-string tool args
            server = mcp_server.McpServer(repo, read_only=True)
            for bad_id in (True, False, {}, [], float("nan"), float("inf")):
                resp = server.handle_message({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
                self.assertEqual(resp["error"]["code"], -32600)
                self.assertIsNone(resp["id"])

            bad_name = server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": 123, "arguments": {}},
            })
            self.assertEqual(bad_name["error"]["code"], -32602)

            with self.assertRaisesRegex(AtbError, "agent must be a string"):
                server._call_tool("atb_next", {"agent": ["codex"]})
            with self.assertRaisesRegex(AtbError, "invalid task id"):
                server._call_tool("atb_show", {"id": 123})
            with self.assertRaisesRegex(AtbError, "since must be a string"):
                server._call_tool("atb_stats", {"since": 24})
            with self.assertRaisesRegex(AtbError, "file must be a string"):
                server._call_tool("atb_diff", {"id": "T001", "file": ["a.py"]})

            # pr._md_cell strips bare \r and render_pr_markdown escapes </details ...> in author and text
            self.assertNotIn("\r", pr._md_cell("a\rb|c"))
            pr_md = pr.render_pr_markdown({
                "id": "T001", "title": "Test", "status": "review", "agent": "codex",
                "branch": "codex/t1", "base": "main", "target": "main",
                "summary": "Summary", "commits": [], "diffstat": {"files": 0, "insertions": 0, "deletions": 0},
                "files": [], "scope": {"ok": True, "denied": [], "outside": [], "uncommitted": [], "changed_files": 0},
                "test": None, "test_state": "missing", "conflicts": {"checked": False, "ok": True, "files": []},
                "acceptance": [],
                "notes": [{
                    "timestamp": "2026-01-01T00:00:00Z",
                    "by": "bot</details/>",
                    "text": "hi </DETAILS foo=1> bye",
                }],
                "closes": "",
            }, lang="en")
            self.assertIn("&lt;/details/>", pr_md)
            self.assertIn("&lt;/DETAILS foo=1>", pr_md)
            self.assertEqual(pr_md.lower().count("</details>"), 1)

            # config.git_version returns None on PermissionError / TimeoutExpired
            with patch.object(config.subprocess, "run", side_effect=PermissionError("denied")):
                self.assertIsNone(config.git_version())
            with patch.object(config.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 10)):
                self.assertIsNone(config.git_version())

            # Locked startup import budgets remain 6 / 3 / 3 / 10 / 3 / False
            startup = doctor._startup_modules()
            self.assertEqual(startup["cli_parser"], 6)
            self.assertEqual(startup["mcp_server"], 3)
            self.assertEqual(startup["mcp_scan"], 3)
            self.assertEqual(startup["top_tui"], 10)
            self.assertEqual(startup["adapters_load"], 3)
            self.assertFalse(startup["sqlite3_loaded"])


if __name__ == "__main__":
    unittest.main()
