"""Unit tests for ``atb ci`` (read-only CI status classifier).

All tests use fixed JSON fixtures and replace :func:`agent_taskboard.ci.run_gh`
in-process — ``gh`` is never executed and no network calls are made.
"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from datetime import datetime, timezone
from unittest import mock

from agent_taskboard import ci, cli


def _make_run(
    run_id: int,
    *,
    number: int,
    workflow: str = "CI",
    workflow_id: int = 100,
    branch: str = "main",
    event: str = "push",
    status: str = "completed",
    conclusion: str | None = "success",
    attempt: int = 1,
    created_at: str = "2026-12-09T17:11:14Z",
    updated_at: str = "2026-12-09T17:20:00Z",
) -> dict:
    return {
        "databaseId": run_id,
        "number": number,
        "workflowName": workflow,
        "workflowDatabaseId": workflow_id,
        "headBranch": branch,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "attempt": attempt,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "url": f"https://github.com/org/repo/actions/runs/{run_id}",
    }


def _job_ok(name: str = "test (ubuntu-latest, 3.12)") -> dict:
    return {
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "runner_id": 1001,
        "runner_name": "GitHub Actions 1001",
        "steps": [
            {"name": "Checkout", "conclusion": "success"},
            {"name": "Run tests", "conclusion": "success"},
        ],
    }


def _job_fail(name: str, failed_step: str | None = "Run unit tests") -> dict:
    steps = [{"name": "Checkout", "conclusion": "success"}]
    if failed_step is not None:
        steps.append({"name": failed_step, "conclusion": "failure"})
    return {
        "name": name,
        "status": "completed",
        "conclusion": "failure",
        "runner_id": 1002,
        "runner_name": "GitHub Actions 1002",
        "steps": steps,
    }


def _job_capacity_cancelled(name: str = "test (macos-15, 3.13)") -> dict:
    return {
        "name": name,
        "status": "completed",
        "conclusion": "cancelled",
        "runner_id": 0,
        "runner_name": "",
        "steps": [],
    }


def _job_cancelled_after_start(name: str = "test (ubuntu-latest, 3.13)") -> dict:
    return {
        "name": name,
        "status": "completed",
        "conclusion": "cancelled",
        "runner_id": 1003,
        "runner_name": "GitHub Actions 1003",
        "steps": [
            {"name": "Checkout", "conclusion": "success"},
            {"name": "Run tests", "conclusion": "cancelled"},
        ],
    }


class ClassifyTests(unittest.TestCase):
    """Pure classification tests covering all 6 categories and edge cases."""

    def test_six_categories(self) -> None:
        runs = [
            _make_run(106, number=6, status="in_progress", conclusion=None, created_at="2026-12-10T03:10:00Z"),
            _make_run(105, number=5, status="completed", conclusion="success", created_at="2026-12-10T03:00:00Z"),
            _make_run(104, number=4, status="completed", conclusion="failure", created_at="2026-12-09T17:00:00Z"),
            _make_run(103, number=3, status="completed", conclusion="failure", created_at="2026-12-09T16:30:00Z"),
            _make_run(102, number=2, status="completed", conclusion="cancelled", created_at="2026-12-09T16:00:00Z"),
            # Distinct workflow with no newer run, manually cancelled after starting -> unknown
            _make_run(
                101,
                number=1,
                workflow="Release",
                workflow_id=200,
                status="completed",
                conclusion="cancelled",
                created_at="2026-12-09T15:00:00Z",
            ),
        ]
        jobs = {
            (104, 1): [
                _job_ok(),
                _job_fail("test (windows-latest, 3.13)", "Run unit tests (TZ=UTC)"),
            ],
            (103, 1): [
                _job_ok(),
                _job_capacity_cancelled("test (macos-15, 3.13)"),
                _job_capacity_cancelled("test (macos-15, 3.11)"),
            ],
            (102, 1): [
                _job_cancelled_after_start(),
            ],
            (101, 1): [
                _job_cancelled_after_start("publish"),
            ],
        }

        result = ci.classify_runs(runs, jobs)
        by_id = {row["id"]: row for row in result}

        self.assertEqual(by_id[106]["category"], "running")
        self.assertEqual(by_id[105]["category"], "ok")
        self.assertEqual(by_id[104]["category"], "real-failure")
        self.assertEqual(
            by_id[104]["failures"],
            [{"job": "test (windows-latest, 3.13)", "step": "Run unit tests (TZ=UTC)"}],
        )
        self.assertEqual(by_id[103]["category"], "runner-capacity")
        self.assertEqual(by_id[103]["failures"], [])
        self.assertEqual(by_id[102]["category"], "superseded")
        self.assertEqual(by_id[101]["category"], "unknown")

    def test_mixed_real_failure_and_runner_capacity_is_real_failure(self) -> None:
        runs = [_make_run(201, number=10, conclusion="failure")]
        jobs = {
            (201, 1): [
                _job_ok("test (ubuntu-latest, 3.12)"),
                _job_capacity_cancelled("test (macos-15, 3.13)"),
                _job_fail("test (windows-latest, 3.13)", "Run tests"),
                _job_capacity_cancelled("test (macos-15, 3.11)"),
            ],
        }

        result = ci.classify_runs(runs, jobs)
        self.assertEqual(result[0]["category"], "real-failure")
        self.assertEqual(
            result[0]["failures"],
            [{"job": "test (windows-latest, 3.13)", "step": "Run tests"}],
        )

    def test_real_failure_caps_at_three_jobs(self) -> None:
        runs = [_make_run(202, number=11, conclusion="failure")]
        jobs = {
            (202, 1): [
                _job_fail("job-1", "step-1"),
                _job_fail("job-2", "step-2"),
                _job_fail("job-3", "step-3"),
                _job_fail("job-4", "step-4"),
            ],
        }
        result = ci.classify_runs(runs, jobs)
        self.assertEqual(result[0]["category"], "real-failure")
        self.assertEqual(len(result[0]["failures"]), 3)
        self.assertEqual([f["job"] for f in result[0]["failures"]], ["job-1", "job-2", "job-3"])

    def test_rerun_annotations(self) -> None:
        runs = [
            _make_run(301, number=62, conclusion="success", attempt=2),
            _make_run(302, number=61, conclusion="success", attempt=3),
            _make_run(303, number=60, conclusion="failure", attempt=2),
        ]
        jobs = {
            (301, 1): [_job_ok(), _job_capacity_cancelled()],
            (302, 1): [_job_ok(), _job_capacity_cancelled()],
            (303, 1): [_job_fail("lint", "ruff")],
            (303, 2): [_job_fail("lint", "ruff")],
        }
        result = ci.classify_runs(runs, jobs)

        self.assertEqual(result[0]["category"], "ok")
        self.assertEqual(result[0]["reruns"], 1)
        self.assertEqual(result[0]["first_attempt_category"], "runner-capacity")
        self.assertEqual(
            ci.format_classification(result[0]),
            "ok (rerun ×1, first: runner-capacity)",
        )

        self.assertEqual(result[1]["reruns"], 2)
        self.assertEqual(
            ci.format_classification(result[1]),
            "ok (rerun ×2, first: runner-capacity)",
        )

        self.assertEqual(result[2]["category"], "real-failure")
        self.assertEqual(
            ci.format_classification(result[2]),
            "real-failure (rerun ×1, first: real-failure) [lint / ruff]",
        )

    def test_summary_line_variants(self) -> None:
        # Green
        green = ci.summarize_branch(
            "main",
            ci.classify_runs([_make_run(1, number=2, conclusion="success")]),
            lang="zh",
        )
        self.assertEqual(green["status"], "green")
        self.assertEqual(green["text"], "main 当前：绿")

        green_en = ci.summarize_branch(
            "main",
            ci.classify_runs([_make_run(1, number=2, conclusion="success")]),
            lang="en",
        )
        self.assertEqual(green_en["text"], "main: green")

        # Real failure — even if a helper workflow (e.g. CI Retry) ran later and succeeded
        runs_real = [
            _make_run(2, number=1, workflow="CI Retry (Runner Capacity)", workflow_id=200, conclusion="success"),
            _make_run(1, number=61, workflow="CI", workflow_id=100, conclusion="failure"),
        ]
        classified_real = ci.classify_runs(runs_real, {(1, 1): [_job_fail("win", "tests")]})
        red_real = ci.summarize_branch("main", classified_real, lang="zh")
        self.assertEqual(red_real["status"], "real-failure")
        self.assertEqual(red_real["text"], "main 当前：红（真失败）")
        red_real_en = ci.summarize_branch("main", classified_real, lang="en")
        self.assertEqual(red_real_en["text"], "main: red (real failure)")

        # Runner-capacity only
        runs_cap = [_make_run(3, number=60, conclusion="failure")]
        classified_cap = ci.classify_runs(runs_cap, {(3, 1): [_job_ok(), _job_capacity_cancelled()]})
        red_cap = ci.summarize_branch("main", classified_cap, lang="zh")
        self.assertEqual(red_cap["status"], "runner-capacity")
        self.assertEqual(red_cap["text"], "main 当前：红（仅 runner 容量）")
        red_cap_en = ci.summarize_branch("main", classified_cap, lang="en")
        self.assertEqual(red_cap_en["text"], "main: red (runner capacity only)")

        # Running
        runs_ing = [_make_run(4, number=63, status="in_progress", conclusion=None)]
        running = ci.summarize_branch("main", ci.classify_runs(runs_ing), lang="zh")
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["text"], "main 当前：运行中")

        # Empty
        empty = ci.summarize_branch("main", [], lang="zh")
        self.assertEqual(empty["status"], "empty")
        self.assertEqual(empty["text"], "main 当前：无运行记录")

    def test_skipped_workflow_is_ok(self) -> None:
        runs = [
            _make_run(10, number=4, workflow="CI Retry (Runner Capacity)", workflow_id=200, event="workflow_run", conclusion="skipped"),
            _make_run(11, number=63, workflow="CI", workflow_id=100, event="push", conclusion="success"),
        ]
        classified = ci.classify_runs(runs)
        self.assertEqual([r["category"] for r in classified], ["ok", "ok"])
        summary = ci.summarize_branch("main", classified, lang="zh")
        self.assertEqual(summary["status"], "green")


class CliAndRunnerTests(unittest.TestCase):
    """CLI integration tests with mocked ``ci.run_gh`` (no subprocess, no network)."""

    def _invoke(self, argv: list[str], fake_runner) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.dict("os.environ", ATB_LANG="zh"),
            mock.patch.object(ci, "run_gh", side_effect=fake_runner),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = cli.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_cli_text_and_json_output_and_read_only_calls(self) -> None:
        recorded_calls: list[list[str]] = []

        runs_payload = [
            _make_run(402, number=62, conclusion="success", attempt=2, created_at="2026-12-09T17:11:14Z"),
            _make_run(401, number=61, conclusion="failure", attempt=1, created_at="2026-12-09T16:55:38Z"),
            _make_run(400, number=60, conclusion="failure", attempt=1, created_at="2026-12-09T16:12:09Z"),
        ]

        def fake_gh(args: list[str]) -> tuple[int, str, str]:
            recorded_calls.append(list(args))
            if args[:2] == ["repo", "view"]:
                return 0, json.dumps({
                    "nameWithOwner": "LingXi-fur/agent-taskboard",
                    "defaultBranchRef": {"name": "main"},
                }), ""
            if args[:2] == ["run", "list"]:
                return 0, json.dumps(runs_payload), ""
            if args == ["api", "repos/LingXi-fur/agent-taskboard/actions/runs/402/attempts/1/jobs?per_page=100"]:
                return 0, json.dumps({"jobs": [_job_ok(), _job_capacity_cancelled()]}), ""
            if args == ["api", "repos/LingXi-fur/agent-taskboard/actions/runs/401/attempts/1/jobs?per_page=100"]:
                return 0, json.dumps({"jobs": [_job_ok(), _job_fail("test (windows-latest, 3.13)", "Run unit tests (TZ=UTC)")]}), ""
            if args == ["api", "repos/LingXi-fur/agent-taskboard/actions/runs/400/attempts/1/jobs?per_page=100"]:
                return 0, json.dumps({"jobs": [_job_ok(), _job_capacity_cancelled("test (macos-15, 3.13)")]}), ""
            raise AssertionError(f"unexpected gh call: {args}")

        rc, out, err = self._invoke(["ci", "--limit", "3"], fake_gh)
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "main 当前：绿")
        self.assertIn("ok (rerun ×1, first: runner-capacity)", out)
        self.assertIn("real-failure [test (windows-latest, 3.13) / Run unit tests (TZ=UTC)]", out)
        self.assertIn("runner-capacity", out)

        # Timestamp formatted in current local timezone (works for both UTC and Asia/Shanghai).
        expected_ts = datetime(2026, 12, 9, 17, 11, 14, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
        self.assertIn(expected_ts, out)

        # Verify strictly read-only gh invocations.
        for call in recorded_calls:
            self.assertIn(call[0], ("repo", "run", "api"))
            self.assertNotIn("rerun", call)
            self.assertNotIn("cancel", call)
            self.assertNotIn("-X", call)
            self.assertNotIn("POST", call)

        # Verify --json output schema
        rc_j, out_j, err_j = self._invoke(["ci", "--limit", "3", "--json", "--lang", "en"], fake_gh)
        self.assertEqual(rc_j, 0)
        self.assertEqual(err_j, "")
        payload = json.loads(out_j)
        self.assertEqual(payload["repo"], "LingXi-fur/agent-taskboard")
        self.assertEqual(payload["branch"], "main")
        self.assertEqual(payload["limit"], 3)
        self.assertEqual(payload["summary"], {
            "branch": "main",
            "status": "green",
            "text": "main: green",
        })
        self.assertEqual(len(payload["runs"]), 3)
        first_run = payload["runs"][0]
        for key in (
            "id", "number", "workflow", "branch", "event", "status",
            "conclusion", "created_at", "updated_at", "attempt", "reruns",
            "category", "first_attempt_category", "failures", "url",
        ):
            self.assertIn(key, first_run)
        self.assertEqual(first_run["category"], "ok")
        self.assertEqual(first_run["reruns"], 1)
        self.assertEqual(first_run["first_attempt_category"], "runner-capacity")
        self.assertEqual(payload["runs"][1]["category"], "real-failure")
        self.assertEqual(payload["runs"][2]["category"], "runner-capacity")

    def test_gh_missing_returns_exit_2_without_traceback(self) -> None:
        def raise_missing(args: list[str]) -> tuple[int, str, str]:
            raise FileNotFoundError("gh")

        rc, out, err = self._invoke(["ci"], raise_missing)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("gh", err)
        self.assertNotIn("Traceback", err)

        rc_en, _, err_en = self._invoke(["ci", "--lang", "en", "--json"], raise_missing)
        self.assertEqual(rc_en, 2)
        parsed = json.loads(err_en)
        self.assertIn("gh CLI not found", parsed["error"])

    def test_gh_not_logged_in_returns_exit_2(self) -> None:
        def not_logged_in(args: list[str]) -> tuple[int, str, str]:
            return 4, "", "To get started with GitHub CLI, please run:  gh auth login\n"

        rc, out, err = self._invoke(["ci"], not_logged_in)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("gh auth login", err)
        self.assertNotIn("Traceback", err)

    def test_not_in_git_repo_returns_exit_2(self) -> None:
        def not_git(args: list[str]) -> tuple[int, str, str]:
            return 1, "", "failed to run git: fatal: not a git repository (or any of the parent directories): .git\n"

        rc, out, err = self._invoke(["ci"], not_git)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--repo", err)
        self.assertNotIn("Traceback", err)

    def test_network_error_returns_exit_2(self) -> None:
        def net_err(args: list[str]) -> tuple[int, str, str]:
            return 1, "", 'error connecting to api.github.com: dial tcp: lookup api.github.com: no such host\n'

        rc, out, err = self._invoke(["ci", "--repo", "LingXi-fur/tokens"], net_err)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("网络", err)
        self.assertNotIn("Traceback", err)

    def test_generic_nonzero_gh_error_returns_exit_2(self) -> None:
        def generic_err(args: list[str]) -> tuple[int, str, str]:
            return 1, "", "GraphQL: Could not resolve to a Repository with the name 'org/nope'.\n"

        rc, out, err = self._invoke(["ci", "--repo", "org/nope", "--lang", "en"], generic_err)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("exit 1", err)
        self.assertIn("org/nope", err)
        self.assertNotIn("Traceback", err)

    def test_invalid_limit_returns_exit_2(self) -> None:
        def should_not_run(args: list[str]) -> tuple[int, str, str]:
            raise AssertionError("gh should not be called on invalid --limit")

        rc, out, err = self._invoke(["ci", "--limit", "0"], should_not_run)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)


if __name__ == "__main__":
    unittest.main()
