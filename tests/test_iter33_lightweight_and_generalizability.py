"""Iter 33 regression tests: demand-driven MCP/HTTP reads, batched sync preview,
shared target-log timeline, shared stats+budgets scan & TTL cache, O(N) scan
--current pairing, and top-level --help Quick start.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import (
    budgets,
    checks,
    cli,
    config,
    doctor,
    gitops,
    history,
    mcp_server,
    scan,
    serve,
    sessions,
    sheet,
    stats,
)
from agent_taskboard.adapters.base import Session
from agent_taskboard.errors import AtbError, GitError

ROOT = Path(__file__).resolve().parents[1]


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


def _init_repo(base: Path, *, extra_config: str = "") -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, base, "init", "-q", "-b", "main")
    _git(repo, base, "config", "user.name", "Test")
    _git(repo, base, "config", "user.email", "test@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "shared.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _git(repo, base, "add", "-A")
    _git(repo, base, "commit", "-qm", "initial commit", ts=1_780_000_000)
    (repo / ".taskboard" / "tasks").mkdir(parents=True)
    (repo / ".taskboard" / "config.toml").write_text(
        'target = "main"\nworktree_root = "../wts"\n' + extra_config,
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".taskboard/runs/\n.taskboard/notes/\n", encoding="utf-8")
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
    depends: list[str] | None = None,
    body: str = "\n## Background\n\nDetails.\n\n## Acceptance\n\n- [ ] done\n",
) -> sheet.Sheet:
    s = sheet.Sheet(
        id=tid,
        title=f"Task {tid}",
        agent=agent,
        status=status,
        branch=branch,
        base=base_sha,
        allow=["src/**"],
        depends=list(depends or []),
        body=body,
    )
    (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
        sheet.dump(s), encoding="utf-8"
    )
    return s


def _make_server(repo: Path, *, sessions_ttl: float = 30.0) -> serve._ServeServer:
    return serve.build_server(
        repo,
        host="127.0.0.1",
        port=0,
        poll=1.0,
        read_only=True,
        sessions_ttl=sessions_ttl,
    )


class McpDemandDrivenReadsTests(unittest.TestCase):
    def _build_board(self, base: Path) -> tuple[Path, Path]:
        repo = _init_repo(base)
        base_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
        wts = base / "wts"
        wts.mkdir()
        wt1 = wts / "T001"
        _git(repo, base, "worktree", "add", "-q", "-b", "codex/task-t001", str(wt1), "main")
        (wt1 / "src" / "t001.py").write_text("print('t001')\n", encoding="utf-8")
        _git(wt1, base, "add", "-A")
        _git(wt1, base, "commit", "-qm", "work T001", ts=1_780_000_100)

        _write_task(
            repo, "T001", status="doing", agent="codex",
            branch="codex/task-t001", base_sha=base_sha,
        )
        for i in range(2, 21):
            _write_task(
                repo, f"T{i:03d}", status="todo", agent="codex",
                depends=["T001"] if i == 2 else [],
            )
        _git(repo, base, "add", ".taskboard/tasks")
        _git(repo, base, "commit", "-qm", "add 20 tasks", ts=1_780_000_200)
        return repo, wt1

    def test_mcp_single_task_and_invalid_tools_avoid_full_board_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _wt1 = self._build_board(Path(tmp))
            server = mcp_server.McpServer(repo, read_only=True)

            for tool_name, tool_args in (
                ("atb_prompt", {"id": "T001", "lang": "en"}),
                ("atb_diff", {"id": "T001"}),
                ("atb_log", {"id": "T001"}),
                ("atb_pr", {"id": "T001", "lang": "en"}),
                ("atb_show", {"id": "T002"}),
            ):
                with (
                    patch.object(cli, "_load_tasks", wraps=cli._load_tasks) as load_all,
                    patch.object(cli, "_load_task", wraps=cli._load_task) as load_one,
                ):
                    result = server._call_tool(tool_name, tool_args)
                    self.assertIsInstance(result, dict, tool_name)
                    self.assertEqual(load_all.call_count, 0, f"{tool_name} loaded full board")
                    self.assertEqual(load_one.call_count, 1, f"{tool_name} expected 1 sheet load")

            # Active task show & resource load full board ONCE (for blocks/conflicts), no double-load.
            for label, fn in (
                ("atb_show", lambda: server._call_tool("atb_show", {"id": "T001"})),
                ("resource", lambda: server._read_resource("atb://tasks/T001")),
            ):
                with (
                    patch.object(cli, "_load_tasks", wraps=cli._load_tasks) as load_all,
                    patch.object(cli, "_load_task", wraps=cli._load_task) as load_one,
                ):
                    res = fn()
                    self.assertIsInstance(res, dict, label)
                    self.assertEqual(load_all.call_count, 1, f"{label} double-loaded board")
                    self.assertEqual(load_one.call_count, 1, f"{label} double-loaded task")
                    payload = (
                        json.loads(res["contents"][0]["text"])
                        if label == "resource"
                        else res
                    )
                    self.assertEqual(payload["blocks"], ["T002"])

            # Invalid ID syntax, unknown tool, and blocked write tool load 0 sheets!
            with (
                patch.object(cli, "_load_tasks", wraps=cli._load_tasks) as load_all,
                patch.object(cli, "_load_task", wraps=cli._load_task) as load_one,
            ):
                for bad_fn in (
                    lambda: server._call_tool("atb_prompt", {"id": "../evil"}),
                    lambda: server._call_tool("atb_diff", {"id": "bad/id"}),
                    lambda: server._call_tool("atb_lint", {"ids": ["bad/id"]}),
                    lambda: server._call_tool("atb_new", {"title": "blocked"}),
                    lambda: server._call_tool("atb_does_not_exist", {}),
                    lambda: server._read_resource("atb://tasks/bad/id"),
                    lambda: server._read_resource("atb://unknown"),
                ):
                    with self.assertRaises((AtbError, mcp_server._UnknownToolError)):
                        bad_fn()
                self.assertEqual(load_all.call_count, 0)
                self.assertEqual(load_one.call_count, 0)

    def test_http_single_task_subroutes_and_config_endpoints_skip_full_board_scan(self):
        import threading
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            repo, _wt1 = self._build_board(Path(tmp))
            httpd = _make_server(repo)
            httpd.enable_antigravity = True
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                def _get(path: str) -> dict:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}{path}", timeout=5
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        return json.loads(resp.read().decode("utf-8"))

                with patch.object(serve, "_sheets", wraps=serve._sheets) as load_sheets:
                    for endpoint in (
                        "/api/v1/templates",
                        "/api/v1/runners",
                        "/api/v1/tasks/T001/prompt",
                        "/api/v1/tasks/T001/diff",
                        "/api/v1/tasks/T001/run-log",
                        "/api/v1/tasks/T001/pr",
                    ):
                        data = _get(endpoint)
                        self.assertIsInstance(data, dict, endpoint)
                        if endpoint == "/api/v1/runners":
                            agents = {r["agent"] for r in data["configured"]}
                            self.assertIn("antigravity", agents)
                    # /api/v1/handoff also uses _repo_config (0 full-board sheet scans)
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/v1/handoff", timeout=5
                        )
                    self.assertEqual(ctx.exception.code, 400)
                    ctx.exception.close()
                    self.assertEqual(load_sheets.call_count, 0)

                # GET /api/v1/tasks/T001 loads canonical T001.md via _load_task (fail-closed)
                with patch.object(cli, "_load_task", wraps=cli._load_task) as load_one:
                    detail = _get("/api/v1/tasks/T001?activity=paused")
                    self.assertEqual(detail["id"], "T001")
                    self.assertEqual(detail["blocks"], ["T002"])
                    self.assertEqual(load_one.call_count, 1)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_case_variant_md_does_not_shadow_or_mask_canonical_md(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _wt1 = self._build_board(Path(tmp))
            cfg = config.load_config(repo)
            tasks_dir = repo / ".taskboard" / "tasks"
            server = mcp_server.McpServer(repo, read_only=True)

            # Cross-platform check (macOS/Windows/Linux): simulated .MD entry in sheet_files
            # MUST NOT satisfy canonical T002.md lookup in atb_lint or _payload_task.
            fake_upper = sheet.Sheet(
                id="T002", title="UPPER SHADOW", agent="codex", status="todo",
                allow=["src/**"], body="\n## Background\n\nupper\n",
            )
            canonical_t002 = cli._load_task(repo, "T002")

            def _fake_load_tasks(root, *a, sheet_files=None, **kw):
                if sheet_files is not None:
                    sheet_files[id(fake_upper)] = "T002.MD"
                return [fake_upper]

            with (
                patch.object(cli, "_load_tasks", side_effect=_fake_load_tasks),
                patch.object(cli, "_load_task", wraps=cli._load_task) as load_one,
            ):
                lint_res = server._call_tool("atb_lint", {"ids": ["T002"]})
                self.assertEqual(lint_res["checked"], ["T002"])
                self.assertEqual(load_one.call_count, 1)

            detail = serve._payload_task(
                repo, cfg, "T002", all_sheets=[fake_upper]
            )
            self.assertEqual(detail["title"], canonical_t002.title)

            # Native case-sensitive filesystem test (Linux CI): real T002.MD + T002.md
            upper_probe = tasks_dir / "CASE_PROBE.MD"
            lower_probe = tasks_dir / "CASE_PROBE.md"
            upper_probe.write_text("upper", encoding="utf-8")
            case_sensitive = not lower_probe.exists()
            upper_probe.unlink()
            if case_sensitive:
                (tasks_dir / "T002.MD").write_text(
                    sheet.dump(fake_upper), encoding="utf-8"
                )
                all_sheets = cli._load_tasks(repo)
                payload = serve._payload_task(repo, cfg, "T002", all_sheets=all_sheets)
                self.assertEqual(payload["title"], canonical_t002.title)

                # Corrupt canonical T002.md while T002.MD is valid -> BOTH must fail closed!
                (tasks_dir / "T002.md").write_text("not valid frontmatter\n", encoding="utf-8")
                all_sheets_corrupt = cli._load_tasks(repo)
                with self.assertRaises(AtbError):
                    serve._payload_task(repo, cfg, "T002", all_sheets=all_sheets_corrupt)
                with self.assertRaises(AtbError):
                    server._call_tool("atb_lint", {"ids": ["T002"]})


class BatchedSyncPreviewTests(unittest.TestCase):
    def _build_sync_repo(self, base: Path) -> tuple[Path, config.Config, list[sheet.Sheet]]:
        repo = _init_repo(base)
        base_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
        wts = base / "wts"
        wts.mkdir()

        # T001..T005 clean behind, T006 conflicting behind, T008 missing worktree behind.
        for idx in range(1, 7):
            tid = f"T{idx:03d}"
            branch = f"codex/task-{tid.lower()}"
            wt = wts / tid
            _git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")
            if idx == 6:
                (wt / "src" / "shared.py").write_text("line1\nline2\nTASK6\n", encoding="utf-8")
            else:
                (wt / "src" / f"f{idx}.py").write_text(f"val = {idx}\n", encoding="utf-8")
            _git(wt, base, "add", "-A")
            _git(wt, base, "commit", "-qm", f"work {tid}", ts=1_780_000_100 + idx)
            _write_task(repo, tid, status="doing", branch=branch, base_sha=base_sha)

        # T008: branch exists & is behind, but its worktree directory was removed.
        wt8 = wts / "T008"
        _git(repo, base, "worktree", "add", "-q", "-b", "codex/task-t008", str(wt8), "main")
        (wt8 / "src" / "f8.py").write_text("val = 8\n", encoding="utf-8")
        _git(wt8, base, "add", "-A")
        _git(wt8, base, "commit", "-qm", "work T008", ts=1_780_000_108)
        _git(repo, base, "worktree", "remove", "--force", str(wt8))
        _write_task(repo, "T008", status="doing", branch="codex/task-t008", base_sha=base_sha)

        # Advance main (conflicting with T006 on src/shared.py).
        (repo / "src" / "shared.py").write_text("line1\nline2\nMAIN\n", encoding="utf-8")
        _git(repo, base, "add", "src/shared.py")
        _git(repo, base, "commit", "-qm", "main advances", ts=1_780_000_200)

        # T007: forked AFTER main advanced -> up_to_date (behind == 0).
        new_base = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
        wt7 = wts / "T007"
        _git(repo, base, "worktree", "add", "-q", "-b", "codex/task-t007", str(wt7), "main")
        (wt7 / "src" / "f7.py").write_text("val = 7\n", encoding="utf-8")
        _git(wt7, base, "add", "-A")
        _git(wt7, base, "commit", "-qm", "work T007", ts=1_780_000_210)
        _write_task(repo, "T007", status="doing", branch="codex/task-t007", base_sha=new_base)

        cfg = config.load_config(repo)
        sheets = cli._load_tasks(repo)
        return repo, cfg, sheets

    def test_batch_sync_preview_git_budget_and_cli_web_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, cfg, sheets = self._build_sync_repo(base)

            # Web preview (require_worktree=False)
            git_calls_web: list[list[str]] = []
            real_run = gitops._run

            def _spy_run(args, *a, **kw):
                git_calls_web.append(list(args))
                return real_run(args, *a, **kw)

            with patch.object(gitops, "_run", side_effect=_spy_run):
                web_payload = serve._payload_batch_sync_preview(repo, cfg, sheets)

            if (config.git_version() or (0, 0)) >= (2, 41):
                self.assertLessEqual(len(git_calls_web), 4, f"too many git calls: {git_calls_web}")
            self.assertEqual(web_payload["total"], 8)
            self.assertEqual(web_payload["clean"], 6)  # T001..T005 + T008
            self.assertEqual(web_payload["conflicts"], 1)  # T006
            self.assertEqual(web_payload["up_to_date"], 1)  # T007
            by_id = {item["id"]: item for item in web_payload["results"]}
            self.assertEqual(by_id["T006"]["state"], "conflict")
            self.assertEqual(by_id["T006"]["conflicts"], ["src/shared.py"])
            self.assertEqual(by_id["T007"]["state"], "up_to_date")
            self.assertEqual(by_id["T007"]["behind"], 0)
            self.assertEqual(by_id["T008"]["state"], "clean")

            # CLI `sync --all --dry-run --json` (require_worktree=True)
            git_calls_cli: list[list[str]] = []

            def _spy_cli(args, *a, **kw):
                git_calls_cli.append(list(args))
                return real_run(args, *a, **kw)

            buf = io.StringIO()
            args = cli.build_parser().parse_args(["sync", "--all", "--dry-run", "--json"])
            old_cwd = os.getcwd()
            try:
                os.chdir(repo)
                with (
                    patch.object(gitops, "_run", side_effect=_spy_cli),
                    contextlib.redirect_stdout(buf),
                ):
                    rc = cli.cmd_sync(args)
                # Also verify text output in both zh and en
                for lang, clean_marker in (("en", "clean rebase expected"), ("zh", "预测可干净 rebase")):
                    text_buf = io.StringIO()
                    text_args = cli.build_parser().parse_args(
                        ["sync", "--all", "--dry-run", "--lang", lang]
                    )
                    with contextlib.redirect_stdout(text_buf):
                        cli.cmd_sync(text_args)
                    self.assertIn(clean_marker, text_buf.getvalue())
            finally:
                os.chdir(old_cwd)

            self.assertEqual(rc, 1)  # T006 conflicts + T008 missing worktree
            # find_board_root does 1 rev-parse + batch preview does <= 3 calls on Git >= 2.41
            if (config.git_version() or (0, 0)) >= (2, 41):
                self.assertLessEqual(len(git_calls_cli), 5, f"too many CLI git calls: {git_calls_cli}")
            cli_payload = json.loads(buf.getvalue())
            self.assertFalse(cli_payload["ok"])
            self.assertTrue(cli_payload["dry_run"])
            cli_by_id = {item["id"]: item for item in cli_payload["tasks"]}
            for idx in range(1, 6):
                tid = f"T{idx:03d}"
                self.assertTrue(cli_by_id[tid]["ok"])
                self.assertTrue(cli_by_id[tid]["clean"])
                self.assertFalse(cli_by_id[tid]["up_to_date"])
            self.assertFalse(cli_by_id["T006"]["ok"])
            self.assertEqual(cli_by_id["T006"]["conflicts"], ["src/shared.py"])
            self.assertTrue(cli_by_id["T007"]["up_to_date"])
            self.assertFalse(cli_by_id["T008"]["ok"])
            self.assertIn("does not exist", cli_by_id["T008"]["error"])

    def test_batch_sync_preview_older_git_fallback_and_error_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, cfg, sheets = self._build_sync_repo(base)
            expected = serve._payload_batch_sync_preview(repo, cfg, sheets)

            # Simulate Git < 2.41 lacking %(ahead-behind)
            real_snapshot = gitops.branch_snapshot

            def _old_git_snapshot(*a, **kw):
                if kw.get("ahead_behind"):
                    raise GitError("unknown field name: ahead-behind:refs/heads/main")
                return real_snapshot(*a, **kw)

            with patch.object(gitops, "branch_snapshot", side_effect=_old_git_snapshot):
                fallback = serve._payload_batch_sync_preview(repo, cfg, sheets)
            self.assertEqual(fallback, expected)

            # ValueError from malformed ahead-behind output also falls back cleanly.
            def _bad_value_snapshot(*a, **kw):
                if kw.get("ahead_behind"):
                    raise ValueError("invalid literal for int(): '?'")
                return real_snapshot(*a, **kw)

            with patch.object(gitops, "branch_snapshot", side_effect=_bad_value_snapshot):
                val_fallback = serve._payload_batch_sync_preview(repo, cfg, sheets)
            self.assertEqual(val_fallback, expected)

            # Failed or missing merge-tree probe (even with empty GitError) MUST NEVER be clean.
            with patch.object(
                gitops,
                "merge_tree_pairs",
                side_effect=lambda pairs, _cwd: {
                    p: GitError("") for p in list(pairs)[:1]
                },
            ):
                failed_web = serve._payload_batch_sync_preview(repo, cfg, sheets)
                self.assertEqual(failed_web["clean"], 0)
                self.assertEqual(failed_web["conflicts"], 0)
                self.assertEqual(failed_web["up_to_date"], 1)  # T007 untouched
                failed_cli = checks.batch_sync_preview(repo, cfg, sheets, require_worktree=True)
                by_id = {item["id"]: item for item in failed_cli}
                self.assertFalse(by_id["T001"]["clean"])
                self.assertEqual(by_id["T001"]["error"], "cannot predict the sync: merge-tree failed")

            # Fast-forward branch (ahead == 0, behind > 0) predicts clean.
            old_commit = _git(repo, base, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
            _git(repo, base, "branch", "codex/task-t009", old_commit)
            s9 = _write_task(repo, "T009", status="doing", branch="codex/task-t009", base_sha=old_commit)
            ff_items = checks.batch_sync_preview(repo, cfg, [s9], require_worktree=False)
            self.assertEqual(ff_items[0]["ahead"], 0)
            self.assertGreater(ff_items[0]["behind"], 0)
            self.assertEqual(ff_items[0]["state"], "clean")
            self.assertTrue(ff_items[0]["clean"])

    def test_batch_sync_preview_blocks_tag_shadowing_and_ambiguous_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, cfg, sheets = self._build_sync_repo(base)

            # Tag named "main" pointing at the OLD initial commit must NOT shadow refs/heads/main.
            old_commit = _git(repo, base, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
            _git(repo, base, "tag", "main", old_commit)
            shadowed = serve._payload_batch_sync_preview(repo, cfg, sheets)
            by_id = {item["id"]: item for item in shadowed["results"]}
            self.assertEqual(by_id["T006"]["state"], "conflict")
            self.assertEqual(by_id["T006"]["conflicts"], ["src/shared.py"])

            # Ambiguous refs/heads/main vs refs/heads/refs/heads/main must fail safe.
            _git(repo, base, "branch", "refs/heads/main", old_commit)
            amb_cfg = replace(cfg, target="refs/heads/main")
            amb_items = checks.batch_sync_preview(repo, amb_cfg, sheets, require_worktree=False)
            self.assertTrue(all(item["state"] == "missing" and not item["clean"] for item in amb_items))
            self.assertTrue(all("ambiguous" in (item["error"] or "") for item in amb_items))


class SharedTargetTimelineTests(unittest.TestCase):
    def _build_timeline_repo(self, base: Path) -> tuple[Path, config.Config, list[sheet.Sheet]]:
        repo = _init_repo(base)
        base_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()

        # T001: two merge commits into main (testing multiple merges per task)
        _git(repo, base, "checkout", "-q", "-b", "codex/task-t001")
        (repo / "src" / "a1.py").write_text("v1\n", encoding="utf-8")
        _git(repo, base, "add", "src/a1.py")
        _git(repo, base, "commit", "-qm", "t001 part 1", ts=1_780_001_000)
        _git(repo, base, "checkout", "-q", "main")
        _git(repo, base, "merge", "--no-ff", "-qm", "Merge codex/task-t001 (T001: part 1)", "codex/task-t001", ts=1_780_001_100)
        _git(repo, base, "checkout", "-q", "codex/task-t001")
        (repo / "src" / "a2.py").write_text("v2\n", encoding="utf-8")
        _git(repo, base, "add", "src/a2.py")
        _git(repo, base, "commit", "-qm", "t001 part 2", ts=1_780_001_200)
        _git(repo, base, "checkout", "-q", "main")
        _git(repo, base, "merge", "--no-ff", "-qm", "Merge codex/task-t001 (T001: part 2)", "codex/task-t001", ts=1_780_001_300)

        # T002: matched ONLY by second-parent tip SHA (generic commit subject)
        _git(repo, base, "checkout", "-q", "-b", "codex/task-t002")
        (repo / "src" / "b1.py").write_text("b1\n", encoding="utf-8")
        _git(repo, base, "add", "src/b1.py")
        _git(repo, base, "commit", "-qm", "work b", ts=1_780_001_400)
        _git(repo, base, "checkout", "-q", "main")
        _git(repo, base, "merge", "--no-ff", "-qm", "Combine feature branch", "codex/task-t002", ts=1_780_001_500)

        # T003: historical branch committed in sheet, then branch deleted and cleared from sheet!
        _write_task(repo, "T003", status="doing", branch="codex/historical-t003", base_sha=base_sha)
        _git(repo, base, "add", ".taskboard/tasks/T003.md")
        _git(repo, base, "commit", "-qm", "T003 doing", ts=1_780_001_600)
        _git(repo, base, "checkout", "-q", "-b", "codex/historical-t003")
        (repo / "src" / "c1.py").write_text("c1\n", encoding="utf-8")
        _git(repo, base, "add", "src/c1.py")
        _git(repo, base, "commit", "-qm", "work c", ts=1_780_001_700)
        _git(repo, base, "checkout", "-q", "main")
        _git(repo, base, "merge", "--no-ff", "-qm", "Merge codex/historical-t003", "codex/historical-t003", ts=1_780_001_800)
        _git(repo, base, "branch", "-D", "codex/historical-t003")
        _write_task(repo, "T003", status="done", branch="", base_sha=base_sha)

        # T004: squash-style commit starting with "Merge " mentioning (T004: ...) with TAB in subject
        (repo / "src" / "d1.py").write_text("d1\n", encoding="utf-8")
        _git(repo, base, "add", "src/d1.py")
        _git(repo, base, "commit", "-qm", "Merge squash\twith-tab (T004: clean)", ts=1_780_001_900)

        _write_task(repo, "T001", status="done", branch="codex/task-t001", base_sha=base_sha)
        _write_task(repo, "T002", status="done", branch="codex/task-t002", base_sha=base_sha)
        _write_task(repo, "T004", status="done", branch="", base_sha=base_sha)
        _write_task(repo, "T005", status="todo", branch="", base_sha="")
        _write_task(repo, "T006", status="todo", branch="", base_sha="")
        _git(repo, base, "add", ".taskboard/tasks")
        _git(repo, base, "commit", "-qm", "save final sheets", ts=1_780_002_000)

        cfg = config.load_config(repo)
        sheets = cli._load_tasks(repo)
        return repo, cfg, sheets

    def test_batch_merge_and_timeline_match_single_task_and_walk_target_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, cfg, sheets = self._build_timeline_repo(base)

            for lang in ("zh", "en"):
                specs = [(s.id, s.branch or None) for s in sheets]
                batched_merges = history.collect_batch_merge_events(repo, cfg, specs, lang=lang)
                for tid, br in specs:
                    single = history._merge_events(repo, cfg, tid, br, lang=lang)
                    self.assertEqual(batched_merges[tid], single, f"{tid} ({lang})")

                batched_all = history.collect_tasks_history(repo, cfg, sheets, lang=lang)
                for s in sheets:
                    self.assertEqual(
                        batched_all[s.id],
                        history.collect_task_history(repo, cfg, s, lang=lang),
                        f"full history mismatch {s.id} ({lang})",
                    )

            # T001 has 2 merges, T002 matched by parent SHA, T003 via deleted historical branch!
            self.assertEqual(
                len([e for e in batched_all["T001"]["events"] if e["kind"] == "merge"]), 2
            )
            self.assertEqual(
                len([e for e in batched_all["T002"]["events"] if e["kind"] == "merge"]), 1
            )
            self.assertEqual(
                len([e for e in batched_all["T003"]["events"] if e["kind"] == "merge"]), 1
            )
            self.assertEqual(
                len([e for e in batched_all["T004"]["events"] if e["kind"] == "merge"]), 1
            )

            # serve._payload_events walks target merge log ONCE across all 6 tasks!
            merge_log_calls = 0
            real_log_lines = gitops.log_lines

            def _spy_log_lines(args, *a, **kw):
                nonlocal merge_log_calls
                if any("%P%x09%s" in str(arg) for arg in args):
                    merge_log_calls += 1
                return real_log_lines(args, *a, **kw)

            with patch.object(gitops, "log_lines", side_effect=_spy_log_lines):
                events_payload = serve._payload_events(
                    repo, cfg, sheets, day=None, days=None, task_id=None
                )
            self.assertEqual(merge_log_calls, 1)
            merged_tasks = [e["task"] for e in events_payload["events"] if e["kind"] == "merge"]
            self.assertEqual(merged_tasks.count("T001"), 2)
            self.assertEqual(merged_tasks.count("T002"), 1)
            self.assertEqual(merged_tasks.count("T003"), 1)
            self.assertEqual(merged_tasks.count("T004"), 1)

            # skip_errors=True skips one broken task without breaking the rest of the batch.
            real_local = history._collect_local_task_parts

            def _flaky_local(r, s, **kw):
                if s.id == "T005":
                    raise OSError("transient read error")
                return real_local(r, s, **kw)

            with patch.object(history, "_collect_local_task_parts", side_effect=_flaky_local):
                partial = history.collect_tasks_history(repo, cfg, sheets, skip_errors=True)
            self.assertNotIn("T005", partial)
            self.assertIn("T001", partial)
            self.assertIn("T004", partial)

            # Ambiguous target returns empty merge lists cleanly.
            head = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
            _git(repo, base, "branch", "refs/heads/main", head)
            amb = history.collect_batch_merge_events(
                repo, replace(cfg, target="refs/heads/main"), [("T001", "codex/task-t001")]
            )
            self.assertEqual(amb, {"T001": []})


class SharedStatsBudgetsAndCacheTests(unittest.TestCase):
    def _build_budget_repo(self, base: Path) -> tuple[Path, config.Config, list[sheet.Sheet]]:
        repo = _init_repo(
            base,
            extra_config=(
                "\n[budgets.codex]\n"
                "tokens_per_day = 1000\n"
                "tokens_per_week = 5000\n"
            ),
        )
        base_sha = _git(repo, base, "rev-parse", "HEAD").stdout.strip()
        _write_task(
            repo, "T001", status="done", agent="codex",
            branch="codex/task-t001", base_sha=base_sha,
        )
        _git(repo, base, "add", ".taskboard/tasks/T001.md")
        _git(repo, base, "commit", "-qm", "T001 done", ts=1_790_000_000)
        cfg = config.load_config(repo)
        sheets = cli._load_tasks(repo)
        return repo, cfg, sheets

    def test_shared_session_scan_and_narrower_since_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, sheets = self._build_budget_repo(Path(tmp))
            # Wednesday 2026-11-25 12:00 UTC (week starts Monday 2026-11-23 00:00 UTC)
            now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
            monday_ts = datetime(2026, 11, 23, 10, 0, tzinfo=timezone.utc)
            wed_ts = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
            all_fake = [
                Session(
                    adapter="codex", id="s-mon", branch="codex/task-t001",
                    last_active_at=monday_ts, usage={"input": 300, "total": 300},
                ),
                Session(
                    adapter="codex", id="s-wed", branch="codex/task-t001",
                    last_active_at=wed_ts, usage={"input": 400, "total": 400},
                ),
            ]

            def _fake_collect(since, adapter_filter):
                return [s for s in all_fake if s.last_active_at >= since], []

            env = {k: v for k, v in os.environ.items() if k != "ATB_NO_SESSIONS"}
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sessions, "collect_sessions", side_effect=_fake_collect) as collect_mock,
            ):
                # Case 1: full window (since=None) -> 1 shared scan, both sessions counted!
                summary, budget_rows = stats.summarize_with_budgets(
                    repo, cfg, sheets, include_tokens=True, now=now, tz=timezone.utc,
                )
                self.assertEqual(collect_mock.call_count, 1)
                self.assertEqual(summary["agents"][0]["avg_tokens_per_done_task"], 700)
                self.assertEqual(budget_rows[0]["used_today"], 400)
                self.assertEqual(budget_rows[0]["used_week"], 700)

                # Case 2: narrower stats --since (Wednesday 00:00) vs weekly budget (Monday 00:00)
                # Still 1 shared scan, budgets see Monday+Wednesday (700), stats see only Wednesday (400)!
                collect_mock.reset_mock()
                wed_midnight = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc).timestamp()
                # Make task activity recent so --since includes T001
                with patch.object(
                    stats,
                    "collect_task_facts",
                    return_value=[{
                        "id": "T001", "agent": "codex", "status": "done",
                        "start_ts": wed_midnight, "done_ts": wed_midnight + 60,
                        "last_review_ts": None, "rework_count": 0,
                        "last_test_exit": 0, "last_activity": wed_midnight + 60,
                        "has_history": True,
                    }],
                ):
                    narrow_summary, narrow_budgets = stats.summarize_with_budgets(
                        repo, cfg, sheets, since=wed_midnight, include_tokens=True,
                        now=now, tz=timezone.utc,
                    )
                self.assertEqual(collect_mock.call_count, 1)
                self.assertEqual(narrow_summary["agents"][0]["avg_tokens_per_done_task"], 400)
                self.assertEqual(narrow_budgets[0]["used_today"], 400)
                self.assertEqual(narrow_budgets[0]["used_week"], 700)

            # Case 3b: explicit now= is honored even when NO budgets are configured.
            no_budget_cfg = replace(cfg, extra={})
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sessions, "collect_sessions", side_effect=_fake_collect) as collect_mock,
            ):
                nb_summary, nb_budgets = stats.summarize_with_budgets(
                    repo, no_budget_cfg, sheets, include_tokens=True, now=now, tz=timezone.utc,
                )
                self.assertEqual(collect_mock.call_count, 1)
                self.assertEqual(nb_budgets, [])
                self.assertEqual(nb_summary["agents"][0]["avg_tokens_per_done_task"], 700)

            # Case 4: sessions disabled / paused -> 0 collect_sessions calls!
            with (
                patch.dict(os.environ, {"ATB_NO_SESSIONS": "1"}),
                patch.object(sessions, "collect_sessions", side_effect=_fake_collect) as collect_mock,
            ):
                _s, b_disabled = stats.summarize_with_budgets(
                    repo, cfg, sheets, include_tokens=True, now=now, tz=timezone.utc,
                )
                self.assertEqual(collect_mock.call_count, 0)
                self.assertEqual(b_disabled[0]["status"], "no_data")

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sessions, "collect_sessions", side_effect=_fake_collect) as collect_mock,
            ):
                paused_payload = serve._payload_stats(
                    repo, cfg, sheets, include_tokens=True, paused=True
                )
                self.assertEqual(collect_mock.call_count, 0)
                self.assertEqual(paused_payload["budgets"], [])

    def test_cached_stats_expires_with_sessions_ttl_and_date_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, sheets = self._build_budget_repo(Path(tmp))
            httpd = _make_server(repo, sessions_ttl=30.0)
            try:
                token_reading = [200]
                clock = [100.0]
                day_box = [datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)]

                def _fake_collect(since, adapter_filter):
                    return [
                        Session(
                            adapter="codex", id="s1", branch="codex/task-t001",
                            last_active_at=day_box[0],
                            usage={"input": token_reading[0], "total": token_reading[0]},
                        )
                    ], []

                class _FakeDatetime(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        base = day_box[0]
                        return base.astimezone(tz) if tz is not None else base

                env = {k: v for k, v in os.environ.items() if k != "ATB_NO_SESSIONS"}
                with (
                    patch.dict(os.environ, env, clear=True),
                    patch.object(sessions, "collect_sessions", side_effect=_fake_collect) as collect_mock,
                    patch.object(serve.time, "monotonic", side_effect=lambda: clock[0]),
                    patch.object(serve, "datetime", _FakeDatetime),
                    patch.object(stats, "datetime", _FakeDatetime),
                ):
                    first = httpd.cached_stats(repo, cfg, sheets, include_tokens=False)
                    self.assertEqual(first["budgets"][0]["used_today"], 200)
                    self.assertEqual(collect_mock.call_count, 1)

                    # Within sessions_ttl and same local date -> cache hit
                    token_reading[0] = 600
                    clock[0] = 110.0
                    second = httpd.cached_stats(repo, cfg, sheets, include_tokens=False)
                    self.assertEqual(second["budgets"][0]["used_today"], 200)
                    self.assertEqual(collect_mock.call_count, 1)

                    # Local calendar date rollover (+1 day works in EVERY host timezone!) -> immediate cache miss!
                    day_box[0] = day_box[0] + timedelta(days=1)
                    clock[0] = 115.0
                    rolled = httpd.cached_stats(repo, cfg, sheets, include_tokens=False)
                    self.assertEqual(rolled["budgets"][0]["used_today"], 600)
                    self.assertEqual(collect_mock.call_count, 2)

                    # Past sessions_ttl on same date -> refreshed! (no permanently stale budget)
                    token_reading[0] = 750
                    clock[0] = 150.0
                    third = httpd.cached_stats(repo, cfg, sheets, include_tokens=False)
                    self.assertEqual(third["budgets"][0]["used_today"], 750)
                    self.assertEqual(collect_mock.call_count, 3)

                    # sessions_ttl=0 bypasses stats cache when live sessions/budgets are active
                    httpd.sessions_ttl = 0
                    token_reading[0] = 900
                    fourth = httpd.cached_stats(repo, cfg, sheets, include_tokens=False)
                    self.assertEqual(fourth["budgets"][0]["used_today"], 900)
                    self.assertEqual(collect_mock.call_count, 4)

                    # Paused request never triggers session collection
                    paused = httpd.cached_stats(repo, cfg, sheets, include_tokens=True, paused=True)
                    self.assertEqual(paused["budgets"], [])
                    self.assertEqual(collect_mock.call_count, 4)
            finally:
                httpd.server_close()


class ScanCurrentLinearAndHelpQuickStartTests(unittest.TestCase):
    def test_scan_current_generates_only_linear_pairs_and_keeps_rename_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            wts = base / "wts"
            wts.mkdir()

            # Create 5 worker worktrees (6 total checkouts -> full scan has C(6,2)=15 pairs,
            # current-only must inspect only 5 pairs!).
            wt_paths: list[Path] = []
            for idx in range(1, 6):
                wt = wts / f"w{idx}"
                _git(repo, base, "worktree", "add", "-q", "-b", f"worker-{idx}", str(wt), "main")
                if idx == 2:
                    # Rename src/shared.py -> src/renamed.py (disjoint paths from worker-3!)
                    _git(wt, base, "mv", "src/shared.py", "src/renamed.py")
                    (wt / "src" / "renamed.py").write_text("line1\nW2\nline3\n", encoding="utf-8")
                elif idx == 3:
                    # Edit original src/shared.py -> rename/modify conflict with W2!
                    (wt / "src" / "shared.py").write_text("line1\nW3\nline3\n", encoding="utf-8")
                else:
                    (wt / "src" / f"unique_{idx}.py").write_text(f"{idx}\n", encoding="utf-8")
                _git(wt, base, "add", "-A")
                _git(wt, base, "commit", "-qm", f"worker {idx}", ts=1_780_003_000 + idx)
                wt_paths.append(wt)

            # Check current_only from worker-3 (middle worker: tests both i < k and j > k order!)
            wt3 = wt_paths[2]
            full = scan.collect_scan(root=wt3, target="main", current_only=False)
            cur_id = next(r["id"] for r in full["worktrees"] if r["current"])

            with (
                patch.object(checks, "record_overlap", wraps=checks.record_overlap) as overlap_spy,
                patch.object(scan, "combinations", side_effect=AssertionError("O(N^2) combinations used!")),
            ):
                cur_only = scan.collect_scan(root=wt3, target="main", current_only=True)

            # 6 active worktrees -> exactly 5 pairs involving current worker!
            self.assertEqual(overlap_spy.call_count, 5)
            self.assertTrue(cur_only["current_only"])

            for key in ("conflicts", "pending", "mergeable"):
                expected = [
                    p for p in full[key] if p["a"] == cur_id or p["b"] == cur_id
                ]
                self.assertEqual(cur_only[key], expected, f"mismatch in {key}")
            # Rename/modify conflict between worker-2 and worker-3 MUST still be detected!
            self.assertTrue(
                any(
                    {p["a"], p["b"]} == {"W3", "W4"}
                    or "src/shared.py" in p["files"]
                    or "src/renamed.py" in p["files"]
                    for p in cur_only["conflicts"]
                ),
                f"expected rename conflict in {cur_only['conflicts']}",
            )

            # Also verify current_only when current checkout IS the baseline (repo root).
            full_base = scan.collect_scan(root=repo, target="main", current_only=False)
            base_id = next(r["id"] for r in full_base["worktrees"] if r["current"])
            with (
                patch.object(checks, "record_overlap", wraps=checks.record_overlap) as overlap_spy,
                patch.object(scan, "combinations", side_effect=AssertionError("O(N^2) combinations used!")),
            ):
                base_only = scan.collect_scan(root=repo, target="main", current_only=True)
            self.assertEqual(overlap_spy.call_count, 5)
            for key in ("conflicts", "pending", "mergeable"):
                expected = [
                    p for p in full_base[key] if p["a"] == base_id or p["b"] == base_id
                ]
                self.assertEqual(base_only[key], expected, f"baseline mismatch in {key}")

            # Also verify synthetic BASE (target is an older commit with no checkout).
            old_commit = _git(repo, base, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
            full_synth = scan.collect_scan(root=wt3, target=old_commit, current_only=False)
            self.assertEqual(full_synth["target"]["id"], "BASE")
            cur_synth_id = next(r["id"] for r in full_synth["worktrees"] if r["current"])
            with (
                patch.object(checks, "record_overlap", wraps=checks.record_overlap) as overlap_spy,
                patch.object(scan, "combinations", side_effect=AssertionError("O(N^2) combinations used!")),
            ):
                cur_synth = scan.collect_scan(root=wt3, target=old_commit, current_only=True)
            # synthetic BASE + 5 other active checkouts = 6 pairs involving current worker!
            self.assertEqual(overlap_spy.call_count, 6)
            for key in ("conflicts", "pending", "mergeable"):
                expected = [
                    p for p in full_synth[key] if p["a"] == cur_synth_id or p["b"] == cur_synth_id
                ]
                self.assertEqual(cur_synth[key], expected, f"synthetic BASE mismatch in {key}")

    def test_top_level_help_quickstart_and_locked_startup_budgets(self):
        help_text = cli.build_parser().format_help()
        self.assertIn("Quick start:", help_text)
        self.assertIn("atb scan --demo --fail-on never", help_text)
        self.assertIn("atb serve --demo --open", help_text)
        self.assertIn("atb scan --lines", help_text)
        self.assertIn("atb init --detect", help_text)

        budgets_report = doctor._startup_modules()
        self.assertEqual(budgets_report["cli_parser"], 6)
        self.assertEqual(budgets_report["mcp_server"], 3)
        self.assertEqual(budgets_report["mcp_scan"], 3)
        self.assertLessEqual(budgets_report["top_tui"], 13)
        self.assertLessEqual(budgets_report["adapters_load"], 4)
        self.assertFalse(budgets_report["sqlite3_loaded"])


if __name__ == "__main__":
    unittest.main()
