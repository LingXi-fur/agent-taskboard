"""Fixed Actions responses. No real gh, remote endpoints or repository required."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_taskboard import cli, pr_checks as checks, serve, sheet
from agent_taskboard.errors import GitError

URL = "https://github.com/org/a-repo/pull/7"
HEAD = "b" * 40
RECORDED = "c" * 40
META = dict(url=URL, head=HEAD, state="open", merged=False)
PATH = "/api/v1/tasks/T001/pr-checks"


def run(outcome="success", *, number=1, attempt=1, **extra):
    return dict(id=number, name="CI", event="workflow_dispatch", head_sha=HEAD,
                run_attempt=attempt, status="completed", conclusion=outcome) | extra


def job(outcome="success", *, attempt=1, **extra):
    return dict(run_id=1, run_attempt=attempt, status="completed", conclusion=outcome,
                name="macOS", runner_id=0, runner_name="", steps=[]) | extra


def history(*jobs):
    return {"jobs": list(jobs), "total": len(jobs)}


def lookup(runs, *details, latest=META, total=None):
    """Serve the two head reads around a bounded run/job listing."""
    listing = {"total": len(runs) if total is None else total, "runs": runs}
    return Mock(side_effect=[META, listing, *details, latest])


class SnapshotTest(unittest.TestCase):

    def test_uses_pr_head_and_groups_retries_not_job_totals(self):
        # Successful jobs may be copied into a rerun of the missing job.
        jobs = [job("cancelled"), job(attempt=2)]
        for attempt in (1, 2):
            jobs.extend(job(attempt=attempt, name=f"other {i}") for i in range(7))
        get = lookup([run(attempt=2)], history(*jobs))
        result = checks.inspect_pr(URL + "/", read=get)
        self.assertEqual(result["url"], URL)
        self.assertEqual(result["total"], 1)
        self.assertFalse(result["partial"])
        row, = result["runs"]
        self.assertEqual(row["outcome"], "passed")
        self.assertEqual(row["history"], [
            dict(attempt=1, outcome="unassigned", unassigned=1, runner_job="macOS"),
            dict(attempt=2, outcome="passed"),
        ])
        self.assertFalse(row["limited"])
        self.assertEqual([c.args[0] for c in get.call_args_list], [
            "repos/org/a-repo/pulls/7",
            f"repos/org/a-repo/actions/runs?head_sha={HEAD}&per_page=10",
            "repos/org/a-repo/actions/runs/1/jobs?filter=all&per_page=100",
            "repos/org/a-repo/pulls/7",
        ])
        self.assertIn("未分配运行机", checks.render(result, "zh"))
        self.assertIn("unassigned", checks.render(result, "en"))

    def test_failed_step_survives_other_unassigned_jobs(self):
        steps = [dict(name="Setup", conclusion="success"), dict(name="Run tests", conclusion="failure")]
        data = history(job("cancelled"), job("failure", name="Win", runner_id=444, steps=steps))
        report = checks.inspect_pr(URL, read=lookup([run("failure")], data))
        row, = report["runs"]
        self.assertEqual((row["outcome"], row["job"], row["step"]), ("failed", "Win", "Run tests"))
        self.assertEqual(row["unassigned"], 1)
        self.assertIn("Win / Run tests", checks.render(report, "zh"))

    def test_cancelled_run_keeps_failure_and_unassigned_evidence(self):
        jobs = history(
            job("cancelled"),
            job("failure", name="Linux", runner_id=8,
                steps=[dict(name="Run tests", conclusion="failure")]),
        )
        report = checks.inspect_pr(URL, read=lookup([run("cancelled")], jobs))
        row, = report["runs"]
        self.assertEqual((row["outcome"], row["conclusion"]), ("cancelled", "cancelled"))
        self.assertEqual((row["job"], row["step"], row["unassigned"]), ("Linux", "Run tests", 1))
        self.assertEqual(row["history"][0]["outcome"], "cancelled")
        self.assertIn("cancelled · failure recorded · Linux / Run tests", checks.render(report, "en"))
        self.assertIn("取消 · 有失败记录 · Linux / Run tests", checks.render(report, "zh"))

    def test_ordinary_cancellation_and_inaccessible_jobs_remain_distinct(self):
        stopped = job("cancelled", runner_id=8, steps=[dict(name="Build", conclusion="cancelled")])
        advisory = job(steps=[dict(name="Optional", conclusion="failure")])
        for detail, limited in [(history(stopped, advisory), False), (checks.Unavailable("login"), True)]:
            with self.subTest(limited=limited):
                report = checks.inspect_pr(URL, read=lookup([run("cancelled")], detail))
                row, = report["runs"]
                self.assertEqual((row["outcome"], row["limited"]), ("cancelled", limited))
                self.assertNotIn("job", row)
                self.assertNotIn("failure recorded", checks.render(report, "en"))

    def test_cancellations_only_take_spare_job_lookups(self):
        runs = [run("cancelled"), run(attempt=2, number=2), run("failure", number=3)]
        get = lookup(runs, history(job("failure", run_id=3)),
                     history(job("cancelled", run_id=2), job(attempt=2, run_id=2)))
        rows = checks.inspect_pr(URL, read=get)["runs"]
        self.assertEqual(get.call_count, 5)
        self.assertIn("/3/jobs?", get.call_args_list[2].args[0])
        self.assertIn("/2/jobs?", get.call_args_list[3].args[0])
        self.assertEqual([r["outcome"] for r in rows], ["cancelled", "passed", "failed"])
        self.assertEqual([r["limited"] for r in rows], [True, False, False])

    def test_incomplete_evidence_cannot_reclassify_a_failure(self):
        cancelled = job("cancelled")
        samples = [
            history(cancelled | dict(runner_id=1)), history(cancelled | dict(steps=None)),
            history(cancelled | dict(runner_name="host")), history(cancelled | dict(runner_id=False)),
            history({k: v for k, v in cancelled.items() if k != "runner_id"}),
            history(cancelled | dict(steps=[{"conclusion": "cancelled"}])),
            history(cancelled, job("timed_out")), history(cancelled, job(None, status="queued")),
            history(cancelled) | {"total": 101}, checks.Unavailable("login"),
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                row, = checks.inspect_pr(URL, read=lookup([run("failure")], sample))["runs"]
                self.assertEqual(row["outcome"], "failed")
        row, = checks.inspect_pr(URL, read=lookup([run("failure")], history(cancelled)))["runs"]
        self.assertEqual((row["outcome"], row["conclusion"]), ("unassigned", "failure"))

    def test_live_attempt_and_other_conclusions_remain_distinct(self):
        runs = [run(None, status="queued"), run("action_required", number=2), run("neutral", number=3),
                run("skipped", number=4), run("cancelled", number=5), run("future", number=6)]
        data = checks.inspect_pr(URL, read=lookup(runs, history(job("cancelled", run_id=5)), total=12))
        self.assertEqual([r["outcome"] for r in data["runs"]],
                         ["running", "action", "neutral", "skipped", "cancelled", "unknown"])
        self.assertTrue(data["partial"])
        self.assertIn("6/12", checks.render(data, "en"))
        self.assertEqual(checks.inspect_pr(URL, read=lookup([]))["runs"], [])

    def test_workflow_conclusion_wins_over_continue_on_error(self):
        tolerated = job(steps=[dict(name="Advisory", conclusion="failure")], attempt=2)
        data = history(job("cancelled", runner_id=31), tolerated)
        row, = checks.inspect_pr(URL, read=lookup([run(attempt=2)], data))["runs"]
        self.assertEqual(row["outcome"], "passed")
        self.assertNotIn("job", row)
        self.assertEqual([item["outcome"] for item in row["history"]], ["cancelled", "passed"])

    def test_bounded_detail_budget_prioritizes_failures(self):
        runs = [run(attempt=4), run("failure", number=2), run("timed_out", number=3),
                run("startup_failure", number=4)]
        get = lookup(runs, checks.Unavailable("invalid"), history(job("timed_out", run_id=3)))
        rows = checks.inspect_pr(URL, read=get)["runs"]
        self.assertEqual(len(get.call_args_list), 5)
        self.assertIn("/2/jobs?", get.call_args_list[2].args[0])
        self.assertIn("/3/jobs?", get.call_args_list[3].args[0])
        self.assertEqual([r["limited"] for r in rows], [True, True, False, True])
        self.assertEqual([r["outcome"] for r in rows], ["passed", "failed", "failed", "failed"])

    def test_long_retry_history_preserves_first_failure_and_current(self):
        data = history(*(job("failure" if n == 4 else "cancelled", attempt=n) for n in range(1, 16)),
                       job(attempt=16))
        row, = checks.inspect_pr(URL, read=lookup([run(attempt=16)], data))["runs"]
        self.assertTrue(row["limited"])
        self.assertLessEqual(len(row["history"]), checks.MAX_ATTEMPTS)
        self.assertEqual([i["attempt"] for i in row["history"] if i.get("job")], [4])
        self.assertEqual(row["history"][-1]["attempt"], 16)

    def test_wrong_or_incomplete_job_history_is_not_attached(self):
        for sample in [history(), history(job(run_id=3)), history(job(attempt=4)), history(job(steps=["a"])),
                       history(job(steps=[dict(conclusion=[])])), history(job(conclusion={}))]:
            with self.subTest(sample=sample):
                row, = checks.inspect_pr(URL, read=lookup([run("failure")], sample))["runs"]
                self.assertTrue(row["limited"])
                self.assertEqual(row["history"], [])
                self.assertEqual(row["outcome"], "failed")

    def test_accepts_only_full_github_com_urls_and_valid_bounds(self):
        get = Mock()
        for invalid in [URL + "?foo", URL + "#x", URL + "/files", URL + "\n", URL[:-1] + "0",
                        URL.replace("/org/", "/../"), URL.replace("/org/", "/a%2fb/"),
                        URL.replace(".com", ".com.evil.test"), URL.replace("org/", "@self/"),
                        "http://github.com/org/a-repo/pull/7", "", None, 0]:
            with self.subTest(invalid=invalid), self.assertRaisesRegex(checks.Unavailable, "^url$"):
                checks.inspect_pr(invalid, read=get)
        for limit in (True, -2, 0, 21):
            with self.assertRaisesRegex(checks.Unavailable, "^limit$"):
                checks.inspect_pr(URL, limit=limit, read=get)
        get.assert_not_called()

    def test_does_not_mix_commits_or_merge_state(self):
        for after in [META | {"head": RECORDED}, META | {"state": "closed", "merged": True}]:
            with self.assertRaisesRegex(checks.Unavailable, "^changed$"):
                checks.inspect_pr(URL, read=lookup([run()], latest=after))
        for get in [lookup([run(head_sha=RECORDED)]), lookup([run(), run()]), lookup([run()], total=0),
                    Mock(return_value=META | dict(head="ab")), Mock(return_value=META | dict(url=URL+"1"))]:
            with self.assertRaisesRegex(checks.Unavailable, "^invalid$"):
                checks.inspect_pr(URL, read=get)

    def test_filters_remote_strings_and_rebuilds_links(self):
        entry = run(name="\x1b\tTest\u202e\n" + "a"*200, url="file:///secret")
        row, = checks.inspect_pr(URL, read=lookup([entry]))["runs"]
        self.assertEqual(row["url"], "https://github.com/org/a-repo/actions/runs/1")
        self.assertEqual(row["name"], "Test " + "a"*115)
        self.assertNotIn("secret", json.dumps(row))

    @patch("agent_taskboard.pr_checks.subprocess.run")
    def test_gh_is_read_only_noninteractive_and_never_echoes_stderr(self, call):
        get = checks._reader()
        call.return_value = subprocess.CompletedProcess([], 0, '{"x":1}', "")
        self.assertEqual(get("repos/a/b", "."), {"x": 1})
        args, kw = call.call_args
        self.assertEqual(args[0][:7], ["gh", "api", "--hostname", "github.com", "--method", "GET", "repos/a/b"])
        self.assertNotIn("shell", kw)
        self.assertEqual(kw["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertLessEqual(kw["timeout"], checks.BUDGET)
        for n, text, code in [(4, "{}", "login"), (1, "", "unavailable"), (0, "raw body", "invalid"),
                              (0, "[]", "invalid")]:
            call.return_value = subprocess.CompletedProcess([], n, text, "secret")
            with self.assertRaisesRegex(checks.Unavailable, f"^{code}$"):
                get("repos/a/b", ".")
        for issue, code in [(FileNotFoundError(), "missing"), (subprocess.TimeoutExpired("gh", 1), "timeout")]:
            call.side_effect = issue
            with self.assertRaisesRegex(checks.Unavailable, f"^{code}$"):
                get("repos/a/b", ".")

    @patch("agent_taskboard.pr_checks.subprocess.run")
    def test_timeout_is_shared_across_all_gh_reads(self, call):
        with patch.object(checks.time, "monotonic", side_effect=[100, 100 + checks.BUDGET]):
            with self.assertRaisesRegex(checks.Unavailable, "^timeout$"):
                checks.inspect_pr(URL)
        call.assert_not_called()

    def test_cli_json_text_and_incompatible_options(self):
        for flags in [[], ["--lang", "en"], ["--json"]]:
            stdout = io.StringIO()
            with patch.object(checks, "_reader", return_value=lookup([run()])), contextlib.redirect_stdout(stdout):
                self.assertEqual(cli.main(["ci", "--pr", URL, *flags]), 0)
            if "--json" in flags:
                self.assertEqual(json.loads(stdout.getvalue())["head"], HEAD)
            else:
                self.assertIn(HEAD, stdout.getvalue())
        with patch.object(checks, "_reader") as reader, contextlib.redirect_stderr(io.StringIO()):
            self.assertNotEqual(cli.main(["ci", "--pr", URL, "--repo", "x/y"]), 0)
            reader.assert_not_called()


class ConsoleTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / ".taskboard" / "tasks" / "T001.md"
        self.path.parent.mkdir(parents=True)
        self.task = sheet.Sheet("T001", "PR tests", "review", branch="feat/read",
                                extra={"pr_url": URL, "review_head": RECORDED})
        self.path.write_text(sheet.dump(self.task), encoding="utf8")
        self.request = dict(url=URL, linked=True, review_head=RECORDED)
        self.report = checks.inspect_pr(URL, read=lookup([run()]))
        mock = patch.object(checks, "inspect_pr", return_value=self.report)
        self.inspect = mock.start()
        self.addCleanup(mock.stop)

    @contextlib.contextmanager
    def server(self, **options):
        options.setdefault("read_only", False)
        with serve.build_server(self.root, host="127.0.0.1", port=0, poll=1, **options) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
            worker.start()
            try:
                yield server
            finally:
                server.shutdown()
                worker.join(5)
                self.assertFalse(worker.is_alive())

    def post(self, server, *, body=None, token=None, path=PATH):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        try:
            conn.request("POST", path, json.dumps(self.request if body is None else body), {
                "X-ATB-Token": server.csrf_token if token is None else token,
                "Content-Type": "application/json",
            })
            with conn.getresponse() as resp:
                self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                return resp.status, json.load(resp)
        finally:
            conn.close()

    def test_other_modes_and_tokens_never_read_github(self):
        for options, status in [({"demo": True}, 403), ({"redact": True}, 403),
                                ({"read_only": True}, 501), ({"observe": True}, 404)]:
            with self.subTest(options=options), self.server(**options) as server:
                self.assertEqual(self.post(server)[0], status)
        with self.server() as server:
            self.assertEqual(self.post(server, token="invalid")[0], 403)
            self.assertEqual(self.post(server, path=PATH + "?repo=missing")[0], 400)
            self.assertEqual(self.post(server, path=PATH.replace("T001", ".."))[0], 400)
            self.assertEqual(self.post(server, path=PATH.replace("T001", "T404"))[0], 404)
        self.inspect.assert_not_called()

    def test_invalid_or_outdated_selection_stops_before_network(self):
        with self.server() as server:
            for changes, status in [({"url": URL+"?q=x"}, 400), ({"url": URL+"1"}, 409),
                                    ({"linked": 1}, 409), ({"linked": False}, 409),
                                    ({"review_head": None}, 409)]:
                self.assertEqual(self.post(server, body=self.request | changes)[0], status)
            self.task.id = "T022"
            self.path.write_text(sheet.dump(self.task), encoding="utf8")
            self.assertEqual(self.post(server), (409, {"error": "changed"}))
        self.inspect.assert_not_called()

    def test_bound_read_reports_both_heads_without_holding_write_lock(self):
        before = self.path.read_bytes()
        self.assertEqual(serve._progress_rows([self.task], None)[0]["review_head"], RECORDED)
        with self.server() as server, patch.object(serve.gitops, "resolve_commit", return_value="a"*40) as get:
            with server.repo_lock(self.root):
                code, report = self.post(server)
            self.assertEqual(code, 200)
            self.assertTrue(report["linked"])
            self.assertEqual((report["head"], report["review_head"], report["local_head"]),
                             (HEAD, RECORDED, "a"*40))
            get.assert_called_once_with("refs/heads/feat/read", self.root)
        self.inspect.assert_called_once_with(URL)
        self.assertEqual(self.path.read_bytes(), before)

    def test_manual_lookup_does_not_link_or_compare_unrelated_branch(self):
        self.task.extra.clear()
        self.path.write_text(sheet.dump(self.task), encoding="utf8")
        before = self.path.read_bytes()
        with self.server() as server, patch.object(serve.gitops, "resolve_commit") as get:
            code, result = self.post(server, body=dict(url=URL, linked=False))
            self.assertEqual(code, 200)
            self.assertFalse(result["linked"])
            self.assertIsNone(result["local_head"])
            self.assertIsNone(result["review_head"])
            get.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_slot_released_after_failure_and_missing_branch(self):
        with self.server() as server, patch.object(serve.gitops, "resolve_commit", side_effect=GitError("missing")):
            with server._checks_slot:
                self.assertEqual(self.post(server), (429, {"error": "busy"}))
            self.inspect.assert_not_called()
            self.inspect.side_effect = [checks.Unavailable("timeout"), checks.Unavailable("changed"), self.report]
            self.assertEqual(self.post(server), (502, {"error": "timeout"}))
            self.assertEqual(self.post(server), (409, {"error": "changed"}))
            code, report = self.post(server)
            self.assertEqual(code, 200)
            self.assertIsNone(report["local_head"])

    def test_invalid_sheet_is_not_a_selection_mismatch(self):
        self.path.write_text("not a sheet", encoding="utf8")
        with self.server() as server:
            self.assertEqual(self.post(server), (400, {"error": "invalid task sheet"}))
        self.inspect.assert_not_called()

    def test_discard_if_task_is_replaced_or_removed_during_lookup(self):
        original = self.path.read_bytes()

        def replace(_):
            self.task.id = "T022"
            self.path.write_text(sheet.dump(self.task), encoding="utf8")
            return self.report

        def remove(_):
            self.path.unlink()
            return self.report

        with self.server() as server:
            for change in (replace, remove):
                with self.subTest(change=change.__name__):
                    self.inspect.side_effect = change
                    self.assertEqual(self.post(server), (409, {"error": "changed"}))
                    self.path.write_bytes(original)
            self.inspect.side_effect = None
            self.assertEqual(self.post(server)[0], 200)
        self.assertEqual(self.inspect.call_count, 3)

    def test_discard_if_task_relinked_while_github_is_read(self):
        def move(_):
            self.task.extra["pr_url"] = URL + "1"
            self.path.write_text(sheet.dump(self.task), encoding="utf8")
            return self.report

        self.inspect.side_effect = move
        with self.server() as server:
            self.assertEqual(self.post(server), (409, {"error": "changed"}))
        self.inspect.assert_called_once_with(URL)


if __name__ == "__main__":
    unittest.main()
