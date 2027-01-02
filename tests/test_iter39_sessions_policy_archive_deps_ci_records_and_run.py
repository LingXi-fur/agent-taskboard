"""Iter 39 tests: sessions policy & cache keys, archived dependencies, CI input/stderr
hardening, atomic O_NOFOLLOW 0o600 local record writes & log_tail, and POST /run
preflight validation with pinned base_ref.
"""

from __future__ import annotations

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
    ci,
    cli,
    config,
    doctor,
    lint,
    mcp_server,
    next_cmd,
    notes,
    paths,
    records,
    runner,
    serve,
    sheet as sheet_mod,
    standup,
)
from agent_taskboard.errors import AtbError, CheckError
from agent_taskboard.sheet import Sheet


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path, *, sessions: bool | None = None, runner_cmd: str | None = None) -> config.Config:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "init")
    board = root / ".taskboard"
    (board / "tasks").mkdir(parents=True, exist_ok=True)
    lines = [
        'target = "main"',
        'id_prefix = "T"',
        f'worktree_root = "{(root.parent / (root.name + "-wt")).as_posix()}"',
        'lang = "en"',
    ]
    if sessions is not None:
        lines.append(f"sessions = {'true' if sessions else 'false'}")
    if runner_cmd is not None:
        lines.append("")
        lines.append("[runners.claude]")
        lines.append(f"command = {json.dumps(runner_cmd)}")
    (board / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _git(root, "add", ".taskboard/config.toml")
    _git(root, "commit", "-m", "init board")
    return config.load_config(root)


def _write_sheet(
    directory: Path,
    task_id: str,
    *,
    title: str = "Task",
    status: str = "todo",
    agent: str = "claude",
    branch: str = "",
    base: str = "",
    depends: list[str] | None = None,
    extra: dict[str, object] | None = None,
) -> Sheet:
    directory.mkdir(parents=True, exist_ok=True)
    sh = Sheet(
        id=task_id,
        title=title,
        status=status,
        agent=agent,
        base=base,
        branch=branch,
        depends=list(depends or []),
        allow=["README.md"],
        body="## Goal\n\nDo work.\n\n## Acceptance\n\n- [ ] passes\n",
        extra=dict(extra or {}),
    )
    (directory / f"{task_id}.md").write_text(sheet_mod.dump(sh), encoding="utf-8")
    return sh


def _try_symlink(target: Path, link_path: Path) -> bool:
    try:
        os.symlink(str(target), str(link_path))
        return True
    except OSError:
        return False


class TestServeSessionsPolicyAndCacheKeys(unittest.TestCase):
    def test_payload_sessions_respects_config_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            cfg_off = _init_repo(root, sessions=False)

            with mock.patch.object(cli, "_collect_sessions", side_effect=AssertionError("must not scan")):
                payload = serve._payload_sessions(root, cfg_off, [], "7d", None)
                self.assertTrue(payload["disabled"])
                self.assertEqual(payload["adapters"], [])
                self.assertEqual(payload["sessions"], [])
                self.assertEqual(payload["unmapped"], 0)
                with self.assertRaises(AtbError):
                    serve._payload_sessions(root, cfg_off, [], "not-a-range", None)

            # --observe mode passes cfg=None and remains enabled unless ATB_NO_SESSIONS is set.
            with mock.patch.dict(os.environ, {"ATB_NO_SESSIONS": ""}, clear=False):
                with mock.patch.object(cli, "_collect_sessions", return_value=([], [{"name": "codex"}])) as scan:
                    observe_payload = serve._payload_sessions(None, None, [], "7d", None)
                    self.assertEqual(scan.call_count, 1)
                    self.assertNotIn("disabled", observe_payload)

            with mock.patch.dict(os.environ, {"ATB_NO_SESSIONS": "1"}, clear=False):
                with mock.patch.object(cli, "_collect_sessions", side_effect=AssertionError("must not scan")):
                    env_off = serve._payload_sessions(None, None, [], "7d", None)
                    self.assertTrue(env_off["disabled"])

    def test_cached_sessions_and_deferred_summary_enforce_policy_eviction_and_worktree_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            cfg_on = _init_repo(root, sessions=True)
            cfg_off = config.Config(
                repo_root=cfg_on.repo_root,
                target=cfg_on.target,
                worktree_root=cfg_on.worktree_root,
                id_prefix=cfg_on.id_prefix,
                lang=cfg_on.lang,
                sessions=False,
            )
            sh1 = _write_sheet(
                root / ".taskboard" / "tasks",
                "T001",
                status="doing",
                branch="task/T001-a",
                extra={"worktree": "/wt/one"},
            )
            sh2 = Sheet(
                id=sh1.id,
                title=sh1.title,
                status="doing",
                agent=sh1.agent,
                branch=sh1.branch,
                extra={"worktree": "/wt/two"},
                body=sh1.body,
            )
            sh_unhashable_list = Sheet(
                id=sh1.id,
                title=sh1.title,
                status="doing",
                agent=sh1.agent,
                branch=sh1.branch,
                extra={"worktree": ["not", "a", "string"]},
                body=sh1.body,
            )
            sh_unhashable_dict = Sheet(
                id=sh1.id,
                title=sh1.title,
                status="doing",
                agent=sh1.agent,
                branch=sh1.branch,
                extra={"worktree": {"path": "/wt/bad"}},
                body=sh1.body,
            )

            server = serve._ServeServer(
                ("127.0.0.1", 0),
                serve._RequestHandler,
                repo_root=root,
                poll=1.0,
                allowed_hosts={"127.0.0.1"},
                sessions_ttl=60.0,
            )
            try:
                with mock.patch.dict(os.environ, {"ATB_NO_SESSIONS": ""}, clear=False):
                    with mock.patch.object(cli, "_collect_sessions", return_value=([], [])) as scan:
                        p1 = server.cached_sessions(root, cfg_on, [sh1], "7d", None)
                        self.assertNotIn("disabled", p1)
                        self.assertEqual(scan.call_count, 1)

                        # Same inputs hit cache.
                        server.cached_sessions(root, cfg_on, [sh1], "7d", None)
                        self.assertEqual(scan.call_count, 1)

                        # Changing extra["worktree"] invalidates cached_sessions key.
                        server.cached_sessions(root, cfg_on, [sh2], "7d", None)
                        self.assertEqual(scan.call_count, 2)

                        # Non-string TOML extra["worktree"] (list/dict) must not crash with TypeError.
                        server.cached_sessions(root, cfg_on, [sh_unhashable_list], "7d", None)
                        self.assertEqual(scan.call_count, 3)
                        # Both list and dict normalize to "", hitting the same cache entry.
                        server.cached_sessions(root, cfg_on, [sh_unhashable_dict], "7d", None)
                        self.assertEqual(scan.call_count, 3)

                        # Switching sessions=false evicts cached entries for this repo;
                        # switching back to sessions=true must re-scan instead of serving stale data.
                        p_off = server.cached_sessions(root, cfg_off, [sh2], "7d", None)
                        self.assertTrue(p_off["disabled"])
                        self.assertEqual(scan.call_count, 3)
                        server.cached_sessions(root, cfg_on, [sh2], "7d", None)
                        self.assertEqual(scan.call_count, 4)

                    # Seed LiveSummaries slots then verify sessions=false clears them AND never calls collectors
                    # even with active status="doing" sheets.
                    server.summaries._values[(root, "usage")] = (("old",), 1e12, "ready", {"T001": {"total": 1}})
                    server.summaries._values[(root, "activity")] = (("old",), 1e12, "ready", {"T001": {"end": "x"}})
                    with (
                        mock.patch.object(serve.usage, "task_usage", side_effect=AssertionError("must not run")),
                        mock.patch.object(serve, "linked_activity", side_effect=AssertionError("must not run")),
                    ):
                        self.assertEqual(server.deferred_summary(root, cfg_off, [sh1], "usage"), ("ready", {}))
                        self.assertEqual(server.deferred_summary(root, cfg_off, [sh1], "activity"), ("ready", {}))
                    self.assertNotIn((root, "usage"), server.summaries._values)
                    self.assertNotIn((root, "activity"), server.summaries._values)

                    # deferred_summary includes normalized extra["worktree"] and ATB_USAGE_DAYS in mapping key.
                    seen_mappings: list[tuple] = []

                    def fake_get(_repo, _kind, mapping, _collect):
                        seen_mappings.append(mapping)
                        return "ready", {}

                    with mock.patch.object(server.summaries, "get", side_effect=fake_get):
                        server.deferred_summary(root, cfg_on, [sh1], "usage")
                        server.deferred_summary(root, cfg_on, [sh2], "usage")
                        with mock.patch.dict(os.environ, {"ATB_USAGE_DAYS": "30"}, clear=False):
                            server.deferred_summary(root, cfg_on, [sh2], "usage")
                        server.deferred_summary(root, cfg_on, [sh_unhashable_list], "usage")
                        server.deferred_summary(root, cfg_on, [sh_unhashable_dict], "usage")
                    self.assertEqual(len(seen_mappings), 5)
                    self.assertNotEqual(seen_mappings[0], seen_mappings[1])
                    self.assertNotEqual(seen_mappings[1], seen_mappings[2])
                    # Both unhashable worktree values normalize to "" (hashable and equal).
                    self.assertEqual(seen_mappings[3], seen_mappings[4])
                    hash(seen_mappings[3])
            finally:
                server.server_close()


class TestArchivedDependenciesLifecycle(unittest.TestCase):
    def test_archived_done_and_dropped_dependencies_across_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            cfg = _init_repo(root, sessions=False)
            tasks_dir = root / ".taskboard" / "tasks"
            arch_dir = root / ".taskboard" / "archive"

            # Archived completed dependency T001 and archived dropped dependency T010.
            _write_sheet(arch_dir, "T001", title="Done archived", status="done")
            _write_sheet(arch_dir, "T010", title="Dropped archived", status="dropped")
            # Active tasks referencing archived dependencies.
            s2 = _write_sheet(tasks_dir, "T002", title="Finished child", status="done", depends=["T001"])
            s3 = _write_sheet(tasks_dir, "T003", title="Ready child", status="todo", depends=["T001"])
            s11 = _write_sheet(tasks_dir, "T011", title="Blocked by dropped", status="todo", depends=["T010"])
            _git(root, "add", ".taskboard")
            _git(root, "commit", "-m", "add archived and active tasks")

            # doctor & lint & MCP atb_lint see T001 and T010 as existing (no depends-missing).
            doc_payload, _rc = doctor.run_doctor(root)
            dep_failures = [
                item for item in doc_payload["checks"]
                if item["status"] == "FAIL" and "depends" in (item["name"] + " " + item["message"]).lower()
            ]
            self.assertEqual(dep_failures, [])

            lint_report, _lint_rc = lint.run_lint(root, [s2, s3, s11], id_prefix=cfg.id_prefix, lang="en")
            self.assertEqual(
                [i for i in lint_report["findings"] if i["rule"] == "depends-missing"],
                [],
            )

            mcp_lint = mcp_server.McpServer(root)._call_tool("atb_lint", {})
            self.assertEqual(
                [i for i in mcp_lint["issues"] if i["rule"] == "depends-missing"],
                [],
            )

            # next & standup: T003 is dispatchable (T001 archived done), T011 is blocked (T010 archived dropped).
            next_data = next_cmd.collect_next(root, cfg, [s2, s3, s11])
            ready_ids = [row["id"] for row in next_data["dispatchable"]]
            self.assertIn("T003", ready_ids)
            self.assertNotIn("T011", ready_ids)

            standup_data = standup.collect_standup(root, cfg, [s2, s3, s11])
            up_next_ids = [row["id"] for row in standup_data["up_next"]]
            self.assertIn("T003", up_next_ids)
            self.assertNotIn("T011", up_next_ids)
            self.assertEqual(standup_data["waiting_on_deps"], 1)

            # serve create / edit accept archived dependency T001.
            code, created = serve._action_create_task(
                root, cfg, {"title": "Follow-up", "agent": "claude", "depends": ["T001"]},
            )
            self.assertEqual(code, 201, created)
            self.assertTrue(created["lint"]["ok"])
            new_id = created["task"]["id"]

            code, edited = serve._action_edit_task(
                root, cfg, new_id, {"depends": ["T001"]},
            )
            self.assertEqual(code, 200, edited)

            # Starting T003 (depends on archived done T001) succeeds; starting T011 (depends on archived dropped T010) is blocked.
            code_start_3, res_start_3 = serve._action_start_task(root, cfg, "T003", {})
            self.assertEqual(code_start_3, 200, res_start_3)
            with self.assertRaises(CheckError):
                serve._action_start_task(root, cfg, "T011", {})

            # cli cmd_new accepts --depends T001.
            ns = cli.build_parser().parse_args(
                ["new", "CLI follow-up", "--agent", "claude", "--depends", "T001", "--json"]
            )
            cwd_before = os.getcwd()
            try:
                os.chdir(root)
                with mock.patch("sys.stdout", new=io.StringIO()):
                    rc = cli.cmd_new(ns)
                self.assertEqual(rc, 0)
            finally:
                os.chdir(cwd_before)

            # serve adopt accepts depends=["T001"].
            adopt_wt = root.parent / "adopt-wt"
            _git(root, "worktree", "add", "-b", "feat/adopt-archived-dep", str(adopt_wt), "main")
            wt_entries = serve.gitops.worktree_list(root)
            adopted_id = None
            for idx, entry in enumerate(wt_entries, start=1):
                if entry.get("branch") == "feat/adopt-archived-dep":
                    adopted_id = f"W{idx}"
                    break
            self.assertIsNotNone(adopted_id)
            code_adopt, res_adopt = serve._action_adopt_worktree(
                root,
                cfg,
                {
                    "worktree_id": adopted_id,
                    "expected_branch": "feat/adopt-archived-dep",
                    "title": "Adopted with archived dep",
                    "agent": "claude",
                    "depends": ["T001"],
                },
            )
            self.assertEqual(code_adopt, 201, res_adopt)

    def test_active_precedence_over_archived_and_symlink_not_bypassed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            cfg = _init_repo(root, sessions=False)
            tasks_dir = root / ".taskboard" / "tasks"
            arch_dir = root / ".taskboard" / "archive"

            # Same ID exists in both archive (done) and active tasks (doing): active MUST win.
            _write_sheet(arch_dir, "T001", title="Stale archived done", status="done")
            s1_active = _write_sheet(tasks_dir, "T001", title="Active doing", status="doing")
            s2_child = _write_sheet(tasks_dir, "T002", title="Child of T001", status="todo", depends=["T001"])
            _git(root, "add", ".taskboard")
            _git(root, "commit", "-m", "active and archived collision")

            next_data = next_cmd.collect_next(root, cfg, [s1_active, s2_child])
            self.assertNotIn("T002", [row["id"] for row in next_data["dispatchable"]])

            standup_data = standup.collect_standup(root, cfg, [s1_active, s2_child])
            self.assertNotIn("T002", [row["id"] for row in standup_data["up_next"]])
            self.assertEqual(standup_data["waiting_on_deps"], 1)

            with self.assertRaises(CheckError):
                serve._action_start_task(root, cfg, "T002", {})

            # Symlinked tasks/T050.md MUST NOT fall back to archive/T050.md (done).
            _write_sheet(arch_dir, "T050", title="Archived done", status="done")
            outside = Path(tmp).resolve() / "outside_sheet.md"
            outside.write_text(sheet_mod.dump(Sheet(id="T050", title="Ext", status="done", body="b\n")), encoding="utf-8")
            if _try_symlink(outside, tasks_dir / "T050.md"):
                _write_sheet(tasks_dir, "T051", title="Depends on symlink", status="todo", depends=["T050"])
                with self.assertRaises(CheckError):
                    serve._action_start_task(root, cfg, "T051", {})
                with self.assertRaises(AtbError):
                    serve._action_create_task(
                        root, cfg, {"title": "Bad dep", "agent": "claude", "depends": ["T050"]},
                    )
                ns = cli.build_parser().parse_args(
                    ["new", "Bad dep CLI", "--agent", "claude", "--depends", "T050"]
                )
                cwd_before = os.getcwd()
                try:
                    os.chdir(root)
                    with self.assertRaises(AtbError):
                        cli.cmd_new(ns)
                finally:
                    os.chdir(cwd_before)

    def test_load_archived_statuses_uppercase_ext_and_ignores_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            arch_dir = root / ".taskboard" / "archive"
            arch_dir.mkdir(parents=True)

            _write_sheet(arch_dir, "T001", status="done")
            # Uppercase .MD suffix is recognized consistently with next_id / _load_tasks.
            upper_sheet = Sheet(id="T020", title="Upper ext", status="done", body="body\n")
            (arch_dir / "T020.MD").write_text(sheet_mod.dump(upper_sheet), encoding="utf-8")

            (arch_dir / "T002.md").write_text("not a valid frontmatter sheet", encoding="utf-8")
            # ID mismatch: filename T003.md claims id = "T004"
            mismatched = Sheet(id="T004", title="Spoof", status="done", body="body\n")
            (arch_dir / "T003.md").write_text(sheet_mod.dump(mismatched), encoding="utf-8")

            outside = Path(tmp).resolve() / "outside.md"
            outside.write_text(sheet_mod.dump(Sheet(id="T005", title="Ext", status="done", body="b\n")), encoding="utf-8")
            symlink_supported = _try_symlink(outside, arch_dir / "T005.md")

            statuses = sheet_mod.load_archived_statuses(root)
            self.assertEqual(statuses, {"T001": "done", "T020": "done"})
            if symlink_supported:
                self.assertNotIn("T005", statuses)

            # Symlinked archive directory itself yields {}.
            if symlink_supported:
                root2 = Path(tmp).resolve() / "repo2"
                (root2 / ".taskboard").mkdir(parents=True)
                _try_symlink(arch_dir, root2 / ".taskboard" / "archive")
                self.assertEqual(sheet_mod.load_archived_statuses(root2), {})


class TestCiInputAndStderrHardening(unittest.TestCase):
    def test_validate_repo_and_branch_and_limit(self) -> None:
        self.assertEqual(ci._validate_repo("my.org/my_repo-1", lang="en"), "my.org/my_repo-1")
        for bad_repo in (
            "owner/repo/../x",
            "../repo",
            "owner/..",
            "./repo",
            "owner/.",
            "-owner/repo",
            "owner/-repo",
            "owner/repo?a=1",
            "owner/repo#frag",
            "owner/repo\nfoo",
            "owner/\x1b[31mrepo",
            "just-owner",
            "",
        ):
            with self.assertRaises(AtbError, msg=bad_repo):
                ci._validate_repo(bad_repo, lang="en")

        self.assertEqual(ci._validate_branch("feat/iter-39", lang="en"), "feat/iter-39")
        for bad_branch in (
            "",
            "   ",
            "-flag",
            "--all",
            "bad branch",
            "bad\tbranch",
            "bad\nbranch",
            "bad\x00branch",
            "bad\x1b[31mbranch",
            "bad\x85branch",
            "../evil",
            "main..dev",
            "main@{0}",
            "a//b",
            "/main",
            "main/",
            "main.",
            "main?a=1",
            "main#frag",
            "main*",
            "main[0]",
            "main~1",
            "main^1",
            "a:b",
            "a\\b",
        ):
            with self.assertRaises(AtbError, msg=repr(bad_branch)):
                ci._validate_branch(bad_branch, lang="en")

        # limit rejects bool and non-positive integers.
        for bad_limit in (True, False, 0, -5):
            with self.assertRaises(AtbError, msg=repr(bad_limit)):
                ci.fetch_ci_report(repo="o/r", branch="main", limit=bad_limit, lang="en")

    def test_fetch_ci_report_validates_gh_repo_view_and_non_dict_runs(self) -> None:
        def bad_repo_runner(args: list[str]) -> tuple[int, str, str]:
            if args[:2] == ["repo", "view"]:
                return 0, json.dumps({"nameWithOwner": "owner/repo?x=1", "defaultBranchRef": {"name": "main"}}), ""
            raise AssertionError(f"unexpected gh call: {args}")

        with self.assertRaises(AtbError):
            ci.fetch_ci_report(runner=bad_repo_runner, lang="en")

        def nonstr_repo_runner(args: list[str]) -> tuple[int, str, str]:
            if args[:2] == ["repo", "view"]:
                return 0, json.dumps({"nameWithOwner": 123, "defaultBranchRef": {"name": "main"}}), ""
            raise AssertionError(f"unexpected gh call: {args}")

        with self.assertRaises(AtbError):
            ci.fetch_ci_report(runner=nonstr_repo_runner, lang="en")

        def bad_branch_runner(args: list[str]) -> tuple[int, str, str]:
            if args[:2] == ["repo", "view"]:
                return 0, json.dumps({"nameWithOwner": "owner/repo", "defaultBranchRef": {"name": "--evil"}}), ""
            raise AssertionError(f"unexpected gh call: {args}")

        with self.assertRaises(AtbError):
            ci.fetch_ci_report(runner=bad_branch_runner, lang="en")

        def nonstr_branch_runner(args: list[str]) -> tuple[int, str, str]:
            if args[:2] == ["repo", "view"]:
                return 0, json.dumps({"nameWithOwner": "owner/repo", "defaultBranchRef": {"name": 123}}), ""
            raise AssertionError(f"unexpected gh call: {args}")

        with self.assertRaises(AtbError):
            ci.fetch_ci_report(runner=nonstr_branch_runner, lang="en")

        # Non-dict defaultBranchRef falls back safely to "main", and non-dict run list elements are skipped.
        def mixed_runs_runner(args: list[str]) -> tuple[int, str, str]:
            if args[:2] == ["repo", "view"]:
                return 0, json.dumps({"nameWithOwner": "owner/repo", "defaultBranchRef": "unexpected"}), ""
            if args[:2] == ["run", "list"]:
                return 0, json.dumps([
                    None,
                    "corrupt",
                    123,
                    {
                        "databaseId": 42,
                        "workflowName": "CI",
                        "headBranch": "main",
                        "status": "completed",
                        "conclusion": "success",
                    },
                ]), ""
            raise AssertionError(f"unexpected gh call: {args}")

        report = ci.fetch_ci_report(runner=mixed_runs_runner, lang="en")
        self.assertEqual(report["branch"], "main")
        self.assertEqual(len(report["runs"]), 1)
        self.assertEqual(report["runs"][0]["id"], 42)
        self.assertEqual(report["runs"][0]["category"], "ok")

    def test_first_error_line_sanitizes_ansi_controls_tokens_and_length(self) -> None:
        raw = (
            "\x1b[31merror:\x1b[0m\x07\x85 failed with ghp_SecretToken123456 "
            "and github_pat_AbCdEf987654 and Bearer eyJhbGciOiJIUzI1NiJ9 "
            "and Authorization: token my_secret_val and token=a1b2c3d4e5 "
            "and access_token: z9y8x7w6v5 "
            + ("x" * 300)
        )
        cleaned = ci._first_error_line(raw)
        self.assertLessEqual(len(cleaned), 240)
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("\x07", cleaned)
        self.assertNotIn("\x85", cleaned)
        self.assertNotIn("ghp_SecretToken123456", cleaned)
        self.assertNotIn("github_pat_AbCdEf987654", cleaned)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", cleaned)
        self.assertNotIn("my_secret_val", cleaned)
        self.assertNotIn("a1b2c3d4e5", cleaned)
        self.assertNotIn("z9y8x7w6v5", cleaned)
        self.assertIn("[redacted]", cleaned)

        # Ordinary prose mentioning "token expired" is preserved intact.
        self.assertEqual(ci._first_error_line("error: token expired"), "error: token expired")

        # Extreme ISO-8601 timestamps never raise OverflowError/OSError in _format_local_time.
        self.assertTrue(ci._format_local_time("0001-01-01T00:00:00Z"))
        self.assertTrue(ci._format_local_time("9999-12-31T23:59:59Z"))


class TestAtomicLocalRecordAndLogTail(unittest.TestCase):
    def test_open_local_record_and_log_tail_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            runs_dir = root / ".taskboard" / "runs"
            runs_dir.mkdir(parents=True)

            rec = runs_dir / "T001.log"
            with paths.open_local_record(rec, "wb", mode_bits=0o600) as fh:
                fh.write(b"first-line\n")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(rec.lstat().st_mode), 0o600)

            with paths.open_local_record(rec, "ab", mode_bits=0o600) as fh:
                fh.write(b"second-line\n")
            self.assertEqual(rec.read_text(encoding="utf-8"), "first-line\nsecond-line\n")
            self.assertEqual(records.log_tail(rec, 12), "second-line\n")

            # "wb" truncates existing regular file after fstat verification.
            with paths.open_local_record(rec, "wb", mode_bits=0o600) as fh:
                fh.write(b"fresh\n")
            self.assertEqual(rec.read_text(encoding="utf-8"), "fresh\n")

            with self.assertRaises(ValueError):
                paths.open_local_record(rec, "rb")

            # Normal notes.append_note and _record_runner_error run on all platforms (including Windows).
            notes.append_note(root, "T001", "hello note", "tester")
            note_file = root / ".taskboard" / "notes" / "T001.jsonl"
            self.assertTrue(note_file.exists())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(note_file.lstat().st_mode), 0o600)

            sh = Sheet(id="T001", title="T", status="doing", body="b\n")
            serve._record_runner_error(root, sh, RuntimeError("boom"))
            meta_file = runner.agent_runs_dir(root) / "T001-agent.jsonl"
            self.assertTrue(meta_file.exists())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(meta_file.lstat().st_mode), 0o600)

            # Hardlinked record rejected by both open_local_record and log_tail.
            hardlink_rec = runs_dir / "T002.log"
            hardlink_rec.write_text("secret\n", encoding="utf-8")
            alias = Path(tmp).resolve() / "alias.log"
            try:
                os.link(str(hardlink_rec), str(alias))
                hardlink_ok = True
            except OSError:
                hardlink_ok = False
            if hardlink_ok:
                with self.assertRaises(OSError):
                    paths.open_local_record(hardlink_rec, "ab")
                self.assertEqual(records.log_tail(hardlink_rec, 50), "")

            # Symlinked record rejected by open_local_record, log_tail, notes.append_note, and _record_runner_error.
            outside = Path(tmp).resolve() / "outside.txt"
            outside.write_text("original", encoding="utf-8")
            sym_log = runs_dir / "T003.log"
            if _try_symlink(outside, sym_log):
                with self.assertRaises(OSError):
                    paths.open_local_record(sym_log, "wb")
                with self.assertRaises(OSError):
                    paths.open_local_record(sym_log, "ab")
                self.assertEqual(records.log_tail(sym_log, 50), "")
                self.assertEqual(outside.read_text(encoding="utf-8"), "original")

                # Dangling symlink also refused.
                dangling = runs_dir / "T004.log"
                _try_symlink(Path(tmp).resolve() / "nonexistent.txt", dangling)
                with self.assertRaises(OSError):
                    paths.open_local_record(dangling, "wb")

                sym_note = root / ".taskboard" / "notes" / "T009.jsonl"
                _try_symlink(outside, sym_note)
                with self.assertRaises(AtbError):
                    notes.append_note(root, "T009", "must fail", "tester")
                self.assertEqual(outside.read_text(encoding="utf-8"), "original")

                sh_sym = Sheet(id="T010", title="Sym", status="doing", body="b\n")
                sym_meta = runner.agent_runs_dir(root) / "T010-agent.jsonl"
                _try_symlink(outside, sym_meta)
                serve._record_runner_error(root, sh_sym, RuntimeError("should not overwrite"))
                self.assertEqual(outside.read_text(encoding="utf-8"), "original")


class TestServeRunPreflightAndPinnedBase(unittest.TestCase):
    def test_run_preflight_rejects_bad_command_before_starting_todo_task(self) -> None:
        for bad_cmd in (
            "nonexistent_atb_bin_xyz_999 {id}",
            "echo {id} 'unclosed quote",
        ):
            with self.subTest(bad_cmd=bad_cmd), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve() / "repo"
                root.mkdir()
                cfg = _init_repo(root, sessions=False, runner_cmd=bad_cmd)
                _write_sheet(root / ".taskboard" / "tasks", "T001", title="Preflight test", status="todo")
                _git(root, "add", ".taskboard")
                _git(root, "commit", "-m", "add T001")

                server = serve._ServeServer(
                    ("127.0.0.1", 0),
                    serve._RequestHandler,
                    repo_root=root,
                    poll=1.0,
                    allowed_hosts={"127.0.0.1"},
                )
                try:
                    code, body = serve._action_run_task(
                        server, root, cfg, "T001", {"start": True, "dry_run": False}
                    )
                finally:
                    server.server_close()

                self.assertEqual(code, 400, body)
                self.assertNotIn("no [runners.", body.get("error", ""))
                reloaded = sheet_mod.parse((root / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))
                self.assertEqual(reloaded.status, "todo")
                self.assertEqual(reloaded.branch, "")
                branches = _git(root, "branch", "--list").splitlines()
                self.assertEqual([b.strip().lstrip("* ") for b in branches], ["main"])

    def test_run_passes_pinned_base_ref_and_doing_wrong_branch_returns_409_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            cfg = _init_repo(root, sessions=False, runner_cmd="./scripts/run_agent.sh {id}")
            script = root / "scripts" / "run_agent.sh"
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(script, 0o755)
            _git(root, "add", "scripts/run_agent.sh")
            _git(root, "update-index", "--chmod=+x", "scripts/run_agent.sh")
            _write_sheet(root / ".taskboard" / "tasks", "T001", title="Pin base", status="todo")
            _write_sheet(
                root / ".taskboard" / "tasks",
                "T002",
                title="Missing rework wt",
                status="rework",
                branch="task/T002-missing",
                base="main",
            )
            _write_sheet(
                root / ".taskboard" / "tasks",
                "T003",
                title="Doing wrong branch",
                status="doing",
                branch="task/T003-expected",
                base="main",
            )
            _git(root, "add", ".taskboard")
            _git(root, "commit", "-m", "add runner script and T001 T002 T003")
            head_sha = _git(root, "rev-parse", "HEAD")

            # Create T003 worktree on a wrong branch that does NOT have ./scripts/run_agent.sh.
            wt3 = config.resolve_worktree_root(cfg) / "T003"
            _git(root, "worktree", "add", "-b", "wrong-branch", str(wt3), "HEAD~1")

            server = serve._ServeServer(
                ("127.0.0.1", 0),
                serve._RequestHandler,
                repo_root=root,
                poll=1.0,
                allowed_hosts={"127.0.0.1"},
            )
            try:
                # Rework task with missing worktree returns HTTP 400 and stays rework.
                code_rw, body_rw = serve._action_run_task(
                    server, root, cfg, "T002", {"start": True, "dry_run": False}
                )
                self.assertEqual(code_rw, 400, body_rw)
                rw_sheet = sheet_mod.parse((root / ".taskboard" / "tasks" / "T002.md").read_text(encoding="utf-8"))
                self.assertEqual(rw_sheet.status, "rework")

                # Doing task on wrong branch returns HTTP 409 (NOT 400 from missing ./scripts/run_agent.sh!)
                # and does not leak host paths.
                code_wrong, body_wrong = serve._action_run_task(
                    server, root, cfg, "T003", {"start": False, "dry_run": False}
                )
                self.assertEqual(code_wrong, 409, body_wrong)
                self.assertNotIn(str(root), body_wrong.get("error", ""))
                self.assertNotIn(str(wt3.resolve()), body_wrong.get("error", ""))

                # Todo task pins base_ref via runner.validate_start and forwards it to _action_start_task.
                captured_base: list[str | None] = []
                real_start = serve._action_start_task

                def spy_start(*args, **kwargs):
                    captured_base.append(kwargs.get("base_ref"))
                    return real_start(*args, **kwargs)

                with (
                    mock.patch.object(serve, "_action_start_task", side_effect=spy_start),
                    mock.patch.object(runner, "run_agent", return_value={"ok": True}),
                ):
                    code_ok, body_ok = serve._action_run_task(
                        server, root, cfg, "T001", {"start": True, "dry_run": False}
                    )
                    server._cancel_active_runs()
                self.assertEqual(code_ok, 200, body_ok)
                self.assertTrue(body_ok["started"])
                self.assertEqual(captured_base, [head_sha])
            finally:
                server._cancel_active_runs()
                server.server_close()


class TestStartupImportBudgetsIter39(unittest.TestCase):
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
