"""Iter 34 regression tests: batched POST /batch/check + zero-waste do_POST +
test="" docs-repo fix, zero-fork RegisteredWorktrees + single-pass doctor,
Git reftable zero-fork fingerprinting, single-status export + bounded stale
reader, shared MCP lint tree_cache + bilingual lint, and polynomial scope.match.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import (
    _fingerprint,
    checks,
    cli,
    config,
    doctor,
    export,
    gitops,
    lint,
    mcp_server,
    scope,
    serve,
    sheet,
    stale,
)
from agent_taskboard.errors import GitError


def _git_env(home: Path, ts: int | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(home)
    env["ATB_LANG"] = "en"
    env["ATB_NO_SESSIONS"] = "1"
    if ts is not None:
        env["GIT_COMMITTER_DATE"] = f"{ts} +0000"
        env["GIT_AUTHOR_DATE"] = f"{ts} +0000"
    return env


def _git(cwd: Path, home: Path, *args: str, ts: int | None = None, check: bool = True):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_git_env(home, ts=ts),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _init_repo(
    base: Path,
    *,
    extra_config: str = "",
    ref_format: str | None = None,
    gitignore: str = ".taskboard/runs/\n.taskboard/notes/\n.taskboard/agent-runs/\n",
) -> Path:
    repo = base / "repo"
    repo.mkdir()
    init_args = ["init", "-q", "-b", "main"]
    if ref_format:
        init_args.append(f"--ref-format={ref_format}")
    _git(repo, base, *init_args)
    _git(repo, base, "config", "user.name", "Test")
    _git(repo, base, "config", "user.email", "test@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, base, "add", "-A")
    _git(repo, base, "commit", "-qm", "initial", ts=1_780_000_000)
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    (repo / ".taskboard" / "config.toml").write_text(
        'target = "main"\nworktree_root = "../wts"\n' + extra_config,
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
    _git(repo, base, "add", ".taskboard/config.toml", ".gitignore")
    _git(repo, base, "commit", "-qm", "init taskboard", ts=1_780_000_010)
    return repo


def _write_task(
    repo: Path,
    tid: str,
    *,
    status: str = "todo",
    agent: str = "codex",
    branch: str = "",
    base_sha: str = "",
    allow: list[str] | None = None,
    test: str | None = None,
    body: str = "\n## Background\n\nDetails.\n\n## Acceptance\n\n- [ ] done\n",
) -> sheet.Sheet:
    s = sheet.Sheet(
        id=tid,
        title=f"Task {tid}",
        agent=agent,
        status=status,
        branch=branch,
        base=base_sha,
        allow=list(allow if allow is not None else ["src/**"]),
        test=test,
        body=body,
    )
    (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
        sheet.dump(s), encoding="utf-8"
    )
    return s


def _start_writable_server(repo: Path):
    httpd = serve.build_server(
        repo, host="127.0.0.1", port=0, poll=1.0, read_only=False
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def _post_json(port: int, token: str, path: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-ATB-Token": token,
            "Origin": f"http://127.0.0.1:{port}",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class BatchCheckPostAndEmptyTestTests(unittest.TestCase):
    def _build_active_repo(self, base: Path, *, extra_config: str = "") -> tuple[Path, list[Path]]:
        repo = _init_repo(base, extra_config=extra_config)
        base_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
        wts = base / "wts"
        wts.mkdir()
        wt_paths: list[Path] = []
        # 5 active tasks: T001..T003 have 0 ahead commits; T004..T005 have 1 ahead commit.
        for idx in range(1, 6):
            tid = f"T{idx:03d}"
            branch = f"codex/task-{tid.lower()}"
            wt = wts / tid
            _git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")
            if idx >= 4:
                (wt / "src" / f"f{idx}.py").write_text(f"v = {idx}\n", encoding="utf-8")
                _git(wt, base, "add", "-A")
                _git(wt, base, "commit", "-qm", f"work {tid}", ts=1_780_000_100 + idx)
            _write_task(repo, tid, status="doing", branch=branch, base_sha=base_sha)
            wt_paths.append(wt)
        return repo, wt_paths

    def test_post_skips_full_board_scan_and_batch_check_uses_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _wts = self._build_active_repo(Path(tmp))
            httpd, thread = _start_writable_server(repo)
            port = httpd.server_address[1]
            token = httpd.csrf_token
            try:
                # Single-task POST (/note) must NOT call serve._sheets at all!
                with patch.object(serve, "_sheets", wraps=serve._sheets) as load_sheets:
                    status, payload = _post_json(
                        port, token, "/api/v1/tasks/T001/note", {"text": "progress note"}
                    )
                    self.assertEqual(status, 201)
                    self.assertEqual(payload["id"], "T001")
                    self.assertEqual(load_sheets.call_count, 0)

                # POST /api/v1/batch/check (run_tests=False) batches Git checks and skips diff on ahead==0
                git_calls: list[list[str]] = []
                real_run = gitops._run

                def _spy(args, *a, **kw):
                    git_calls.append(list(args))
                    return real_run(args, *a, **kw)

                with (
                    patch.object(serve, "_sheets", wraps=serve._sheets) as load_sheets,
                    patch.object(gitops, "_run", side_effect=_spy),
                ):
                    status, batch = _post_json(
                        port, token, "/api/v1/batch/check", {"run_tests": False}
                    )
                self.assertEqual(status, 200)
                self.assertEqual(load_sheets.call_count, 0)
                self.assertEqual(batch["total"], 5)
                self.assertEqual(batch["ok"], 5)
                self.assertEqual(batch["failed"], 0)
                by_id = {item["id"]: item for item in batch["results"]}
                self.assertEqual(by_id["T001"]["ahead"], 0)
                self.assertEqual(by_id["T001"]["changed_files"], 0)
                self.assertEqual(by_id["T004"]["ahead"], 1)
                self.assertEqual(by_id["T004"]["changed_files"], 1)

                if (config.git_version() or (0, 0)) >= (2, 41):
                    # 1 has_commits + 1 branch_snapshot + 5 status + 2 diff (only T004 & T005!) = 9 calls
                    self.assertLessEqual(len(git_calls), 10, f"too many git calls: {git_calls}")
                    diff_calls = [c for c in git_calls if c and c[0] == "diff"]
                    self.assertEqual(len(diff_calls), 2, f"unexpected diff calls: {diff_calls}")

                # Older Git fallback (branch_snapshot ahead_behind raises GitError) produces identical results
                real_snapshot = gitops.branch_snapshot

                def _old_snapshot(*a, **kw):
                    if kw.get("ahead_behind"):
                        raise GitError("unknown field name: ahead-behind")
                    return real_snapshot(*a, **kw)

                with patch.object(gitops, "branch_snapshot", side_effect=_old_snapshot):
                    status2, batch2 = _post_json(
                        port, token, "/api/v1/batch/check", {"run_tests": False}
                    )
                self.assertEqual(status2, 200)
                self.assertEqual(batch2, batch)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_empty_test_command_skips_cleanly_in_web_batch_and_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _wts = self._build_active_repo(Path(tmp), extra_config='test = ""\n')
            httpd, thread = _start_writable_server(repo)
            port = httpd.server_address[1]
            token = httpd.csrf_token
            runs_file = repo / ".taskboard" / "runs" / "T001.jsonl"
            try:
                # 1. Single-task Web check with run_tests=True
                status, single = _post_json(
                    port, token, "/api/v1/tasks/T001/check", {"run_tests": True}
                )
                self.assertEqual(status, 200)
                self.assertTrue(single["ok"])
                self.assertEqual(single["test_skipped"], "no test command configured")
                self.assertNotIn("test", single)
                self.assertFalse(runs_file.exists())

                # 2. Batch Web check with run_tests=True
                status, batch = _post_json(
                    port, token, "/api/v1/batch/check", {"run_tests": True}
                )
                self.assertEqual(status, 200)
                self.assertEqual(batch["ok"], 5)
                self.assertEqual(batch["failed"], 0)
                self.assertTrue(
                    all(r.get("test_skipped") == "no test command configured" for r in batch["results"])
                )
                self.assertFalse(runs_file.exists())

                # 3. MCP atb_check with run_tests=True
                server = mcp_server.McpServer(repo, read_only=False)
                mcp_res = server._call_tool("atb_check", {"id": "T001", "run_tests": True})
                self.assertTrue(mcp_res["ok"])
                self.assertEqual(mcp_res["test_skipped"], "no test command configured")
                self.assertNotIn("test", mcp_res)
                self.assertFalse(runs_file.exists())
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_batch_check_unborn_repo_ambiguous_target_and_md_variant_safety(self):
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1. Unborn repo (no commits yet) -> per-task error results, never 500
            unborn = base / "unborn"
            unborn.mkdir()
            _git(unborn, base, "init", "-q", "-b", "main")
            (unborn / ".taskboard" / "tasks").mkdir(parents=True)
            (unborn / ".taskboard" / "config.toml").write_text(
                'target = "main"\nworktree_root = "../wts"\n', encoding="utf-8"
            )
            _write_task(unborn, "T001", status="doing", branch="codex/t1", base_sha="a" * 40)
            cfg_unborn = config.load_config(unborn)
            code, res_unborn = serve._action_batch_check(unborn, cfg_unborn, {"run_tests": False})
            self.assertEqual(code, 200)
            self.assertEqual(res_unborn["failed"], 1)
            self.assertTrue(res_unborn["results"][0]["error"])

            # 2. Ambiguous target (refs/heads/main vs refs/heads/refs/heads/main) falls back cleanly
            repo, _wts = self._build_active_repo(base)
            head_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
            _git(repo, base, "branch", "refs/heads/main", head_sha)
            cfg = config.load_config(repo)
            amb_cfg = replace(cfg, target="refs/heads/main")
            code_amb, res_amb = serve._action_batch_check(repo, amb_cfg, {"run_tests": False})
            self.assertEqual(code_amb, 200)
            self.assertEqual(res_amb["total"], 5)
            self.assertEqual(res_amb["ok"], 5)

            # 3. Non-canonical .MD entry in sheet_files MUST fall back to cli._load_task
            fake_upper = sheet.Sheet(
                id="T001", title="UPPER", agent="codex", status="doing",
                branch="codex/task-t001", base=head_sha, allow=["src/**"],
            )

            def _fake_load_tasks(root, *a, sheet_files=None, **kw):
                if sheet_files is not None:
                    sheet_files[id(fake_upper)] = "T001.MD"
                return [fake_upper]

            with (
                patch.object(cli, "_load_tasks", side_effect=_fake_load_tasks),
                patch.object(cli, "_load_task", wraps=cli._load_task) as load_one,
            ):
                code_md, res_md = serve._action_batch_check(repo, cfg, {"run_tests": False})
            self.assertEqual(code_md, 200)
            self.assertEqual(res_md["ok"], 1)
            self.assertEqual(load_one.call_count, 1)


class ZeroForkWorktreesAndDoctorTests(unittest.TestCase):
    def test_registered_worktrees_zero_fork_common_and_rejects_foreign_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            wts = base / "wts"
            wts.mkdir()
            wt_paths: list[Path] = []
            for idx in range(1, 6):
                wt = wts / f"T{idx:03d}"
                _git(repo, base, "worktree", "add", "-q", "-b", f"codex/t{idx}", str(wt), "main")
                wt_paths.append(wt)

            # Nested foreign git repo (not registered)
            foreign = base / "foreign"
            foreign.mkdir()
            _git(foreign, base, "init", "-q", "-b", "main")

            git_calls: list[list[str]] = []
            real_run = gitops._run

            def _spy(args, *a, **kw):
                git_calls.append(list(args))
                return real_run(args, *a, **kw)

            registry = checks.RegisteredWorktrees(repo.resolve())
            with patch.object(gitops, "_run", side_effect=_spy):
                for wt in wt_paths:
                    self.assertTrue(registry.contains(wt.resolve()))
                self.assertFalse(registry.contains(foreign.resolve()))

            rev_parse_common = [
                c for c in git_calls if "--git-common-dir" in c
            ]
            self.assertEqual(rev_parse_common, [], f"unexpected rev-parse forks: {rev_parse_common}")

    def test_doctor_reuses_worktree_list_batches_check_ignore_and_prunes_failures_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(
                base,
                extra_config=(
                    "\n[runners.codex]\n"
                    'command = "python3 -c pass"\n'
                ),
            )
            base_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
            wts = base / "wts"
            wts.mkdir()
            for idx in range(1, 4):
                tid = f"T{idx:03d}"
                branch = f"codex/task-{tid.lower()}"
                wt = wts / tid
                _git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")
                _write_task(repo, tid, status="doing", branch=branch, base_sha=base_sha)

            # T004: detached HEAD worktree (must still be detected as FAIL!)
            wt4 = wts / "T004"
            _git(repo, base, "worktree", "add", "-q", "-b", "codex/task-t004", str(wt4), "main")
            _git(wt4, base, "checkout", "-q", "--detach")
            _write_task(repo, "T004", status="doing", branch="codex/task-t004", base_sha=base_sha)

            env = dict(os.environ, ATB_NO_SESSIONS="1")
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(gitops, "worktree_list", wraps=gitops.worktree_list) as wt_list_spy,
                patch.object(gitops, "current_branch", wraps=gitops.current_branch) as cur_branch_spy,
                patch.object(doctor.subprocess, "run", wraps=doctor.subprocess.run) as subproc_spy,
            ):
                payload = serve._payload_doctor(repo)

            self.assertEqual(wt_list_spy.call_count, 1)
            # Only T004 (detached) needed current_branch fallback; T001..T003 reused worktree_list!
            self.assertEqual(cur_branch_spy.call_count, 1)
            active_chk = next(c for c in payload["checks"] if c["name"] == "active")
            self.assertEqual(active_chk["status"], "FAIL")
            self.assertIn("T004", active_chk["message"])

            check_ignore_calls = [
                call.args[0]
                for call in subproc_spy.call_args_list
                if call.args and isinstance(call.args[0], list) and len(call.args[0]) >= 2 and call.args[0][1] == "check-ignore"
            ]
            self.assertEqual(len(check_ignore_calls), 1, f"expected 1 check-ignore call, got {check_ignore_calls}")

            # Replace T001 worktree with a foreign git init repo -> doctor MUST NOT trust worktree_list!
            wt1 = wts / "T001"
            import shutil
            shutil.rmtree(wt1)
            wt1.mkdir()
            _git(wt1, base, "init", "-q", "-b", "wrong-branch")
            _git(wt1, base, "config", "user.name", "Test")
            _git(wt1, base, "config", "user.email", "test@example.com")
            (wt1 / "x.txt").write_text("x\n", encoding="utf-8")
            _git(wt1, base, "add", "x.txt")
            _git(wt1, base, "commit", "-qm", "foreign")
            with patch.dict(os.environ, env, clear=True):
                tampered, rc = doctor.run_doctor(repo)
            self.assertEqual(rc, 1)
            active_tampered = next(c for c in tampered["checks"] if c["name"] == "active")
            self.assertEqual(active_tampered["status"], "FAIL")
            self.assertIn("T001", active_tampered["message"])

            # Caller observed_branches MUST take precedence over worktree_list even if unresolved!
            wt2 = wts / "T002"
            unresolved_wt2 = wt2.parent / ".." / wt2.parent.name / wt2.name
            self.assertNotEqual(unresolved_wt2, wt2.resolve())
            with patch.dict(os.environ, env, clear=True):
                obs_payload, obs_rc = doctor.run_doctor(
                    repo,
                    failures_only=True,
                    task_id="T002",
                    observed_branches={unresolved_wt2: "wrong-caller-branch"},
                )
            self.assertEqual(obs_rc, 1)
            obs_active = next(c for c in obs_payload["checks"] if c["name"] == "active")
            self.assertEqual(obs_active["status"], "FAIL")
            self.assertIn("wrong-caller-branch", obs_active["message"])

            # failures_only=True MUST skip _check_runners, _check_hooks, _check_agent_runs_gitignore, check-ignore
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(doctor, "_check_runners", side_effect=AssertionError("runners called!")),
                patch.object(doctor, "_check_hooks", side_effect=AssertionError("hooks called!")),
                patch.object(doctor, "_check_agent_runs_gitignore", side_effect=AssertionError("agent-runs called!")),
                patch.object(doctor, "_gitignored_paths", side_effect=AssertionError("gitignore called!")),
            ):
                fast_payload, fast_rc = doctor.run_doctor(
                    repo, failures_only=True, task_id="T002"
                )
            self.assertEqual(fast_rc, 0)
            self.assertEqual(fast_payload["status"], "OK")


class ReftableFingerprintTests(unittest.TestCase):
    @staticmethod
    def _supports_reftable() -> bool:
        ver = config.git_version()
        return ver is not None and ver >= (2, 45)

    def test_reftable_fingerprint_detects_ref_changes_zero_fork_and_fails_closed(self):
        if not self._supports_reftable():
            self.skipTest("git < 2.45 does not support --ref-format=reftable")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base, ref_format="reftable")
            cfg = config.load_config(repo)
            wts = base / "wts"
            wts.mkdir()
            wt1 = wts / "T001"
            _git(repo, base, "worktree", "add", "-q", "-b", "codex/task-t001", str(wt1), "main")

            # Zero Git forks during repo_fingerprint()
            with patch.object(gitops, "_run", side_effect=AssertionError("Git fork in repo_fingerprint!")):
                fp0 = _fingerprint.repo_fingerprint(repo, cfg)
                fp0_again = _fingerprint.repo_fingerprint(repo, cfg)
            self.assertIsNotNone(fp0)
            self.assertEqual(fp0, fp0_again)

            # Empty commit (no index modification!) must immediately change fingerprint!
            _git(repo, base, "commit", "--allow-empty", "-qm", "empty bump", ts=1_780_000_500)
            fp1 = _fingerprint.repo_fingerprint(repo, cfg)
            self.assertIsNotNone(fp1)
            self.assertNotEqual(fp1, fp0)

            # Branch update via update-ref must immediately change fingerprint!
            head_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
            _git(repo, base, "update-ref", "refs/heads/codex/task-t001", head_sha)
            fp2 = _fingerprint.repo_fingerprint(repo, cfg)
            self.assertIsNotNone(fp2)
            self.assertNotEqual(fp2, fp1)

            # Linked worktree checkout switch (changes only wt1/reftable/tables.list!)
            _git(wt1, base, "checkout", "-q", "-b", "codex/alt")
            fp3 = _fingerprint.repo_fingerprint(repo, cfg)
            self.assertIsNotNone(fp3)
            self.assertNotEqual(fp3, fp2)

            # Sampling from inside the linked worktree itself (trusted_git) also works!
            trusted = _fingerprint.resolve_trusted_git(wt1)
            self.assertIsNotNone(trusted)
            fp_wt = _fingerprint.repo_fingerprint(wt1, cfg, trusted_git=trusted)
            self.assertIsNotNone(fp_wt)

            # Deleting reftable/tables.list fails closed (returns None)
            tables_list = repo / ".git" / "reftable" / "tables.list"
            saved = tables_list.read_bytes()
            tables_list.unlink()
            self.assertIsNone(_fingerprint.repo_fingerprint(repo, cfg))

            # Symlink tables.list also fails closed
            outside = base / "outside.txt"
            outside.write_bytes(saved)
            try:
                tables_list.symlink_to(outside)
            except OSError:
                tables_list.write_bytes(saved)
            else:
                self.assertIsNone(_fingerprint.repo_fingerprint(repo, cfg))
                tables_list.unlink()
                tables_list.write_bytes(saved)

    def test_spoofed_reftable_head_without_reftable_dir_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            cfg = config.load_config(repo)
            self.assertIsNotNone(_fingerprint.repo_fingerprint(repo, cfg))
            (repo / ".git" / "HEAD").write_text("ref: refs/heads/.invalid\n", encoding="utf-8")
            self.assertIsNone(_fingerprint.repo_fingerprint(repo, cfg))


class ExportAndBoundedStaleTests(unittest.TestCase):
    def test_export_runs_single_status_per_doing_task_and_skips_done_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base, extra_config='test = "python3 -c pass"\n')
            base_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
            wts = base / "wts"
            wts.mkdir()

            # 3 doing tasks: T001 (0 ahead), T002 & T003 (1 ahead) — with old commits to trigger stale check
            old_ts = int(time.time()) - 10 * 3600
            for idx in range(1, 4):
                tid = f"T{idx:03d}"
                branch = f"codex/task-{tid.lower()}"
                wt = wts / tid
                _git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")
                if idx >= 2:
                    (wt / "src" / f"d{idx}.py").write_text(f"d = {idx}\n", encoding="utf-8")
                    _git(wt, base, "add", "-A")
                    _git(wt, base, "commit", "-qm", f"work {tid}", ts=old_ts)
                _write_task(repo, tid, status="doing", branch=branch, base_sha=base_sha)

            # 6 done tasks with recorded test runs
            runs_dir = repo / ".taskboard" / "runs"
            runs_dir.mkdir(parents=True)
            for idx in range(4, 10):
                tid = f"T{idx:03d}"
                _write_task(repo, tid, status="done", branch=f"codex/task-{tid.lower()}", base_sha=base_sha)
                (runs_dir / f"{tid}.jsonl").write_text(
                    json.dumps({
                        "timestamp": "2026-05-01T12:00:00+00:00",
                        "exit_code": 0,
                        "duration": 0.1,
                        "command": "python3 -c pass",
                        "head_sha": base_sha,
                    }) + "\n",
                    encoding="utf-8",
                )

            cfg = config.load_config(repo)
            sheets = cli._load_tasks(repo)
            env = dict(os.environ, ATB_NO_SESSIONS="1")
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(gitops, "uncommitted_entries", wraps=gitops.uncommitted_entries) as status_spy,
                patch.object(checks, "evaluate_test_evidence", wraps=checks.evaluate_test_evidence) as ev_spy,
                patch.object(checks, "task_committed", wraps=checks.task_committed) as diff_spy,
            ):
                payload = export.build_export(repo, cfg, sheets, use_cache=False)

            self.assertEqual(len(payload["tasks"]), 9)
            # Exactly 1 git status per doing task (3 total, down from 9)!
            self.assertEqual(status_spy.call_count, 3)
            # Test evidence evaluated ONLY for the 3 doing tasks (not the 6 done tasks)!
            self.assertEqual(ev_spy.call_count, 3)
            # T001 has ahead == 0 so task_committed skipped on Git >= 2.41!
            if (config.git_version() or (0, 0)) >= (2, 41):
                self.assertEqual(diff_spy.call_count, 2)

            # Plain worktree dir without .git inside a dirty parent repo MUST NOT leak parent uncommitted files!
            plain_dir = repo / ".worktrees" / "T010"
            plain_dir.mkdir(parents=True)
            (repo / "src" / "parent_dirty.py").write_text("dirty\n", encoding="utf-8")
            plain_cfg = config.load_config(repo)
            plain_cfg.worktree_root = ".worktrees"
            t10 = _write_task(repo, "T010", status="doing", branch="codex/task-t001", base_sha=base_sha)
            self.assertEqual(stale.uncommitted_entries(t10, plain_cfg, repo_root=repo), [])
            with patch.dict(os.environ, env, clear=True):
                plain_export = export.build_export(repo, plain_cfg, [t10], use_cache=False)
            self.assertEqual(len(plain_export["tasks"]), 1)
            self.assertIsNone(plain_export["tasks"][0]["stale_reason"])

    def test_find_conflict_markers_reads_bounded_prefix_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            # File with marker within first 256 KiB
            good = wt / "conflict.txt"
            good.write_text("ok\n<<<<<<< HEAD\na\n=======\nb\n>>>>>>> branch\n", encoding="utf-8")
            self.assertEqual(stale.find_conflict_markers(wt, ["conflict.txt"]), "conflict.txt")

            # Large file (> 300 KiB) with marker ONLY after 256 KiB must NOT read full file
            big = wt / "large.bin"
            padding = b"x" * (260 * 1024)
            trailer = b"\n<<<<<<< HEAD\na\n=======\nb\n>>>>>>> branch\n"
            big.write_bytes(padding + trailer)
            with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read_bytes() called!")):
                self.assertIsNone(stale.find_conflict_markers(wt, ["large.bin"]))


class LintTreeCacheBilingualAndScopeDpTests(unittest.TestCase):
    def test_mcp_lint_shares_tree_cache_lazy_skips_and_bilingual_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            # Create 5 todo tasks with concrete allow paths
            for idx in range(1, 6):
                _write_task(
                    repo,
                    f"T{idx:03d}",
                    status="todo",
                    allow=["src/app.py"],
                    body="\n## Rules\n\n- Only edit `app.py`\n\n## Acceptance\n\n- [ ] works\n",
                )
            server = mcp_server.McpServer(repo, read_only=True)
            with patch.object(lint, "_git_tree_paths", wraps=lint._git_tree_paths) as tree_spy:
                res = server._call_tool("atb_lint", {})
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["checked"]), 5)
            self.assertEqual(tree_spy.call_count, 1)

            # Pure glob allow + no backticked tokens in rules -> 0 git ls-tree calls!
            glob_sheet = sheet.Sheet(
                id="T099",
                title="Pure glob",
                agent="codex",
                status="todo",
                allow=["src/**"],
                body="\n## Rules\n\n- Keep changes clean.\n\n## Acceptance\n\n- [ ] done\n",
            )
            with patch.object(lint, "_git_tree_paths", side_effect=AssertionError("unnecessary ls-tree!")):
                findings = lint.lint_sheet(glob_sheet, repo, known_ids={"T099"})
            self.assertEqual(findings, [])

            # Bilingual English allow-missing-path handling
            new_file_sheet = sheet.Sheet(
                id="T101",
                title="Add helper",
                agent="codex",
                status="todo",
                allow=["src/new_helper.py", "src/created_mod.py", "src/added_mod.py"],
                body=(
                    "\n## Rules\n\n"
                    "- Create new file `src/new_helper.py`\n"
                    "- Create `src/created_mod.py`\n"
                    "- Add a new module `src/added_mod.py`\n\n"
                    "## Acceptance\n\n- [ ] tests pass\n"
                ),
            )
            new_findings = lint.lint_sheet(new_file_sheet, repo, known_ids={"T101"})
            self.assertEqual(
                [f for f in new_findings if f.rule == "allow-missing-path"], []
            )

            # Generic "create" in background prose MUST NOT mask a typo in allow!
            typo_sheet = sheet.Sheet(
                id="T102",
                title="Fix auth",
                agent="codex",
                status="todo",
                allow=["src/typo_existing.py"],
                body=(
                    "\n## Background\n\nUsers can create accounts.\n\n"
                    "## Rules\n\n- Modify `src/typo_existing.py`\n\n"
                    "## Acceptance\n\n- [ ] works\n"
                ),
            )
            typo_findings = lint.lint_sheet(typo_sheet, repo, known_ids={"T102"})
            self.assertTrue(
                any(f.rule == "allow-missing-path" for f in typo_findings),
                f"expected allow-missing-path for typo, got {typo_findings}",
            )

    def test_scope_match_polynomial_with_many_globstars_and_startup_budgets(self):
        # Worst-case multi-globstar pattern would take minutes without DP memoization
        pattern = "a/" + "**/" * 20 + "z.py"
        non_matching = "a/" + "/".join(f"d{i}" for i in range(25)) + "/other.py"
        matching = "a/" + "/".join(f"d{i}" for i in range(25)) + "/z.py"

        t0 = time.monotonic()
        self.assertFalse(scope.match(non_matching, pattern))
        self.assertTrue(scope.match(matching, pattern))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5, f"scope.match took {elapsed:.3f}s (expected polynomial)")

        # Locked startup import budgets
        budgets_report = doctor._startup_modules()
        self.assertEqual(budgets_report["cli_parser"], 6)
        self.assertEqual(budgets_report["mcp_server"], 3)
        self.assertEqual(budgets_report["mcp_scan"], 3)
        self.assertLessEqual(budgets_report["top_tui"], 13)
        self.assertLessEqual(budgets_report["adapters_load"], 4)
        self.assertFalse(budgets_report["sqlite3_loaded"])


if __name__ == "__main__":
    unittest.main()
