"""Iteration 28 CLI regressions. Git fixtures and push destinations are local."""
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import (
    adapters, adopt, budgets, cache, checks, ci_format, cli, config, doctor,
    gitops, pr, review_verdict, runner, scan, sessions, standup, usage,
)
from agent_taskboard.adapters.base import Session
from agent_taskboard.sheet import Sheet, dump, parse

UTC = timezone.utc


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.enterContext(contextlib.chdir(self.repo))
        env = gitops.worktree_env()
        env.update(HOME=str(self.root), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   ATB_NO_SESSIONS="", ATB_LANG="en", GIT_ALLOW_PROTOCOL="file")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.git("init", "-q", "-b", "develop")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.org")
        self.git("commit", "-qm", "start", "--allow-empty")
        self.base = self.git("rev-parse", "HEAD")
        self.tasks = self.repo / ".taskboard/tasks"
        self.tasks.mkdir(parents=True)
        self.toml = self.tasks.parent / "config.toml"
        self.settings = 'target = "develop"\ntest = ""\n'
        self.toml.write_text(self.settings, encoding="utf-8")
        self.cfg = config.load_config(self.repo)
        self.tree = self.root / "repo-tasks" / "T001"

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.repo, capture_output=True,
            check=True, encoding="utf-8",
        ).stdout.strip()

    def atb(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = cli.main(list(args))
        self.assertEqual(result, expected, err.getvalue() + out.getvalue())
        return out.getvalue(), err.getvalue()

    def save(self, item):
        path = self.tasks / f"{item.id}.md"
        path.write_text(dump(item), encoding="utf-8")
        return path

    def prepare(self, branch="v1"):
        self.git("worktree", "add", "-qb", branch, str(self.tree))
        (self.tree / "file.txt").write_text("new\n", encoding="utf-8")
        self.git("add", "file.txt", cwd=self.tree)
        self.git("commit", "-qm", "change", cwd=self.tree)
        item = Sheet("T001", "Shipped feature", "review", agent="claude", branch=branch,
                     base=self.base, allow=["**"])
        self.save(item)
        return item

    def test_human_mode_never_opens_cache_or_probes_adapters(self):
        item = self.prepare()
        for setting, env in (("sessions = false\n", ""), ("", "1")):
            with self.subTest(setting=setting, env=env), patch.dict(os.environ, ATB_NO_SESSIONS=env):
                self.toml.write_text(self.settings + setting + "[budgets.claude]\ntokens_per_day = 10\n",
                                     encoding="utf-8")
                cfg = config.load_config(self.repo)
                with contextlib.ExitStack() as stack:
                    probes = [
                        stack.enter_context(patch.object(module, name, side_effect=AssertionError(name)))
                        for module, name in ((cache, "open_cache"), (adapters, "load_adapters"),
                                             (sessions, "collect_sessions"), (cli, "_collect_sessions"))
                    ]
                    with patch.object(usage, "task_usage", side_effect=AssertionError):
                        for args in (("status",), ("review", item.id), ("standup",), ("stats",), ("export",)):
                            json.loads(self.atb(*args, "--json")[0])
                    self.assertEqual(usage.task_usage(self.repo, cfg, [item]), {})
                    self.assertEqual(usage.task_usage(self.repo, cfg, [item], task_id=item.id)["sessions"], 0)
                    self.assertEqual(sessions.sessions_for_task(self.repo, cfg, [item], item.id, since=None), [])
                    self.assertEqual(budgets.compute(cfg)[0]["status"], "no_data")
                    self.assertIn("disabled", self.atb("sessions")[0])
                    self.assertIn("已关闭", self.atb("sessions", "--lang", "zh")[0])
                    data = json.loads(self.atb("sessions", "--json", "--redact")[0])
                    self.assertTrue(data["disabled"])
                    self.assertEqual(data["sessions"], [])
                    self.assertEqual(data["adapters"], [])
                    self.assertEqual(set(data), {"since", "since_spec", "sessions", "adapters", "redacted",
                                                 "unmapped", "foreign_cwd", "off_repo_evidence", "disabled"})
                    for probe in probes:
                        probe.assert_not_called()

    def test_empty_stores_collapse_text_only_and_keep_errors(self):
        stores = [dict(name=f"a{i}", available=False, error=None, count=0) for i in range(8)]
        with patch.object(cli, "_collect_sessions", return_value=([], stores)):
            for lang in ("en", "zh"):
                text, _ = self.atb("sessions", "--lang", lang)
                self.assertEqual(len(text.splitlines()), 1)
                self.assertIn("sessions = false", text)
            data = json.loads(self.atb("sessions", "--json")[0])
            self.assertNotIn("disabled", data)
            self.assertEqual(data["adapters"], stores)
            stores[0]["error"] = "plugin failed"
            self.assertIn("plugin failed", self.atb("sessions")[0])

    def test_standup_completion_order_and_fixed_history_cost(self):
        now = datetime.now(UTC).replace(microsecond=0)
        old = now - timedelta(days=7)
        items = [Sheet(f"T{i:03}", "Feature", "done", created=old) for i in range(1, 9)]
        items[0].extra.update(done_at=now, completed_at=old)
        items[1].extra["completed_at"] = old
        items[1].body = f"- [{now.isoformat()}] review → done"
        items[2].body = f"- [{old.isoformat()}] review → done\n- [{now.isoformat()}] review -> done"
        items[3].extra["history"] = [{"to": "done", "timestamp": now.isoformat()}]
        for item in items[:4]:
            os.utime(self.save(item), (old.timestamp(), old.timestamp()))
        self.save(items[4])  # New mtime, old creation.
        self.save(items[5])
        self.git("add", ".taskboard/tasks/T006.md")
        self.git("commit", "-qm", "unrelated")
        os.utime(self.tasks / "T006.md", (old.timestamp(), old.timestamp()))
        (self.tasks.parent / "events.jsonl").write_text(
            json.dumps({"task": "T006", "to": "review", "at": now.isoformat()}) + "\n",
            encoding="utf-8",
        )
        self.git("merge", "--no-ff", "-m", "Merge topic (T007: Feature)", self.make_topic())
        os.utime(self.save(items[6]), (old.timestamp(), old.timestamp()))
        # T008 has only created. T009 has a committed status transition.
        review = Sheet("T009", "Review", "review", created=old)
        path = self.save(review)
        for status in ("review", "done"):
            review.status = status
            self.save(review)
            self.git("add", ".taskboard/tasks/T009.md")
            self.git("commit", "-qm", status)
        os.utime(path, (old.timestamp(), old.timestamp()))
        items.append(review)
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as calls:
            # The real Git commits and sheet mtimes above postdate fixture creation.
            data = standup.collect_standup(self.repo, self.cfg, items, now=datetime.now(UTC), since="24h")
        self.assertEqual({row["id"] for row in data["shipped"]},
                         {"T001", "T003", "T004", "T005", "T007", "T009"})
        self.assertEqual(sum(c.args[0][:2] == ["git", "log"] for c in calls.call_args_list), 2)

    def make_topic(self):
        self.git("switch", "-qc", "topic")
        self.git("commit", "--allow-empty", "-qm", "feature")
        self.git("switch", "-q", "develop")
        return "topic"

    def test_only_structured_completions_inside_closed_window_ship(self):
        now = datetime(2027, 1, 2, 12, tzinfo=UTC)
        old = now - timedelta(days=7)
        items = [Sheet(f"T{i:03}", "Feature", "done", created=old) for i in range(1, 10)]
        items[0].body = "Please do not change status to done before 2027-01-03"
        items[1].body = "- [2027-01-02] Please do not change status to done before noon"
        items[2].body = "- [2027-01-02] review → done tomorrow"
        items[3].body = "- [2027-01-03] review → done"
        items[4].extra["done_at"] = now + timedelta(seconds=1)
        items[5].body = "- [2027-01-02T20:00:00+08:00] review → done"
        items[6].body = "2027-01-01 12:00  e7d5acc  review -> done"
        items[7].body = "```\n- [2027-01-02] review → done\n```"
        items[8].extra["history"] = [{"to": "done", "at": "2027-01-03"}]
        self.assertEqual(list(standup._sheet_transitions(items[0])), [])
        data = standup.collect_standup(self.repo, self.cfg, items, now=now, since="24h")
        self.assertEqual({row["id"]: row["finished_at"] for row in data["shipped"]},
                         {"T006": "2027-01-02T12:00:00Z", "T007": "2027-01-01T12:00:00Z"})

    def test_agent_filter_cannot_disambiguate_reused_merge_branch(self):
        self.git("merge", "--no-ff", "-m", "Merge branch 'topic'", self.make_topic())
        old = datetime.now(UTC) - timedelta(days=7)
        items = [Sheet("T001", "Old", "done", branch="topic", agent="a", created=old),
                 Sheet("T002", "New", "done", branch="topic", agent="b", created=old)]
        for agent in (None, "a", "b"):
            data = standup.collect_standup(self.repo, self.cfg, items, agent=agent)
            self.assertEqual(data["shipped"], [])
        data = standup.collect_standup(self.repo, self.cfg, items[:1], agent="a")
        self.assertEqual([row["id"] for row in data["shipped"]], ["T001"])

    def upstream(self):
        bare = self.root / "remote.git"
        self.git("init", "--bare", "-q", str(bare))
        self.git("remote", "add", "upstream", str(bare))
        self.git("push", "-qu", "upstream", "develop:trunk")
        return bare

    def assert_preflight_refused(self, bare):
        path = self.tasks / "T001.md"
        before = path.read_bytes()
        with patch.object(gitops, "merge_no_ff", side_effect=AssertionError("merged")):
            self.atb("done", "T001", "--merge", "--push", expected=2)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("rev-parse", "refs/heads/trunk", cwd=bare), self.base)
        self.assertEqual(path.read_bytes(), before)

    def test_invalid_tracking_never_falls_back_or_merges(self):
        self.prepare()
        bare = self.upstream()
        remote, merge = "branch.develop.remote", "branch.develop.merge"
        for key, original, invalid in (
            (remote, "upstream", [None, "", "."]),
            (merge, "refs/heads/trunk", [None, "", "refs/heads/", "refs/tags/tag",
                                         "refs/heads/bad..name", "refs/heads/trunk "]),
        ):
            for value in invalid:
                with self.subTest(key=key, value=value):
                    if value is None:
                        self.git("config", "--unset", key)
                    else:
                        self.git("config", key, value)
                    self.assert_preflight_refused(bare)
                    self.git("config", key, original)
        for key, value in ((remote, "upstream"), (merge, "refs/heads/other"),
                           ("branch.develop.pushRemote", "other"), ("remote.pushDefault", "other")):
            with self.subTest(duplicate=key):
                if key not in (remote, merge):
                    self.git("config", key, "upstream")
                self.git("config", "--add", key, value)
                self.assert_preflight_refused(bare)
                self.git("config", "--unset-all", key)
                if key in (remote, merge):
                    self.git("config", key, "upstream" if key == remote else "refs/heads/trunk")

    def test_push_remote_precedence_and_no_tracking_fallback(self):
        bare = self.upstream()
        self.git("remote", "add", "fork", str(bare))
        self.git("config", "remote.pushDefault", "fork")
        self.assertEqual(gitops.push_target("develop"), ("fork", "trunk"))
        self.git("config", "branch.develop.pushRemote", "upstream")
        self.assertEqual(gitops.push_target("develop"), ("upstream", "trunk"))
        for key in ("branch.develop.pushRemote", "remote.pushDefault",
                    "branch.develop.remote", "branch.develop.merge"):
            self.git("config", "--unset", key)
        with self.assertRaises(gitops.GitError):
            gitops.push_target("develop")
        self.git("remote", "remove", "fork")
        self.assertEqual(gitops.push_target("develop"), ("upstream", "develop"))
        self.git("remote", "add", "origin", str(bare))
        self.assertEqual(gitops.push_target("develop"), ("origin", "develop"))

    def test_multiple_or_missing_push_urls_prevent_publication(self):
        self.prepare()
        bare = self.upstream()
        for url in (bare, self.root / "missing.git"):
            self.git("remote", "set-url", "--add", "--push", "upstream", str(url))
        self.assert_preflight_refused(bare)
        self.git("config", "--unset-all", "remote.upstream.pushurl")
        self.git("config", "--unset-all", "remote.upstream.url")
        self.assert_preflight_refused(bare)

    def test_push_pins_verified_merge_and_suppresses_follow_tags(self):
        self.prepare()
        bare = self.upstream()
        self.git("config", "push.followTags", "true")
        self.git("tag", "-a", "draft", "-m", "unrelated draft", "v1")
        push = gitops.push

        def advance_then_push(remote, ref, cwd, **kwargs):
            merge = self.git("rev-parse", "HEAD")
            self.assertEqual(ref, f"{merge}:refs/heads/trunk")
            self.git("commit", "-qm", "parallel work", "--allow-empty")
            return push(remote, ref, cwd, **kwargs)

        with patch.object(gitops, "push", side_effect=advance_then_push):
            _, err = self.atb("done", "T001", "--merge", "--push", "--clean", expected=1)
        published = self.git("rev-parse", "refs/heads/trunk", cwd=bare)
        self.assertIn(published, err)
        self.assertEqual(published, self.git("rev-parse", "HEAD^"))
        self.assertEqual(self.git("show", "-s", "--format=%P", published, cwd=bare),
                         f"{self.base} {self.git('rev-parse', 'refs/heads/v1')}")
        self.assertEqual(self.git("tag", "--list", cwd=bare), "")
        self.assertTrue(self.tree.is_dir())
        self.assertEqual(parse((self.tasks / "T001.md").read_text(encoding="utf-8")).status, "review")

    def test_unverified_merge_result_never_pushes(self):
        self.prepare()
        bare = self.upstream()
        merge = gitops.merge_no_ff

        def move_before_verification(*args, **kwargs):
            result = merge(*args, **kwargs)
            self.git("commit", "-qm", "intervening commit", "--allow-empty")
            return result

        with patch.object(gitops, "merge_no_ff", side_effect=move_before_verification), \
                patch.object(gitops, "push", side_effect=AssertionError("pushed")):
            _, err = self.atb("done", "T001", "--merge", "--push", expected=2)
        self.assertIn("merge parents", err)
        self.assertEqual(self.git("rev-parse", "trunk", cwd=bare), self.base)

    def test_additional_push_url_after_merge_still_blocks_publication(self):
        self.prepare()
        bare = self.upstream()
        merge = gitops.merge_no_ff

        def change_routes(*args, **kwargs):
            result = merge(*args, **kwargs)
            for url in (bare, self.root / "missing.git"):
                self.git("config", "--add", "remote.upstream.pushurl", str(url))
            return result

        with patch.object(gitops, "merge_no_ff", side_effect=change_routes):
            _, err = self.atb("done", "T001", "--merge", "--push", expected=2)
        self.assertIn("exactly one push URL", err)
        self.assertEqual(self.git("rev-parse", "trunk", cwd=bare), self.base)
        self.assertEqual(self.git("rev-parse", "HEAD^"), self.base)

    def test_amended_merge_tree_and_swapped_single_push_url_blocked(self):
        # P1-3: same-parent replacement merge with altered tree must fail verification.
        self.prepare()
        bare = self.upstream()
        merge = gitops.merge_no_ff

        def amend_tree_keeping_parents(*args, **kwargs):
            result = merge(*args, **kwargs)
            (self.repo / "injected.txt").write_text("tampered\n", encoding="utf-8")
            self.git("add", "injected.txt")
            self.git("commit", "--amend", "--no-edit", "-q")
            return result

        with patch.object(gitops, "merge_no_ff", side_effect=amend_tree_keeping_parents), \
                patch.object(gitops, "push", side_effect=AssertionError("pushed")):
            _, err = self.atb("done", "T001", "--merge", "--push", expected=2)
        self.assertIn("merge tree", err)
        self.assertEqual(self.git("rev-parse", "trunk", cwd=bare), self.base)

        # Reset local develop to pre-merge base, then test P1-4: single push URL swap
        # and explicit pushurl removal exposing a different fetch URL.
        self.git("reset", "--hard", self.base)
        other_bare = self.root / "other.git"
        self.git("init", "-q", "--bare", str(other_bare))
        self.git("push", "-q", str(other_bare), f"{self.base}:refs/heads/trunk")
        self.git("config", "remote.upstream.pushurl", str(bare))

        for mode in ("swap", "unset_pushurl", "late_merge_ref"):
            with self.subTest(mode=mode):
                if mode == "unset_pushurl":
                    self.git("remote", "set-url", "upstream", str(other_bare))
                    self.git("config", "remote.upstream.pushurl", str(bare))
                elif mode == "late_merge_ref":
                    self.git("remote", "set-url", "upstream", str(bare))

                def mutate_url(*args, **kwargs):
                    result = merge(*args, **kwargs)
                    if mode == "swap":
                        self.git("config", "remote.upstream.pushurl", str(other_bare))
                    elif mode == "unset_pushurl":
                        self.git("config", "--unset-all", "remote.upstream.pushurl")
                    return result

                orig_verify = gitops.verified_merge_oid

                def mutate_during_verify(*args, **kwargs):
                    oid = orig_verify(*args, **kwargs)
                    if mode == "late_merge_ref":
                        self.git("config", "branch.develop.merge", "refs/heads/hijack")
                    return oid

                with patch.object(gitops, "merge_no_ff", side_effect=mutate_url), \
                        patch.object(gitops, "verified_merge_oid", side_effect=mutate_during_verify):
                    _, err = self.atb("done", "T001", "--merge", "--push", expected=2)
                self.assertIn("changed after preflight", err)
                self.assertEqual(self.git("rev-parse", "trunk", cwd=bare), self.base)
                self.assertEqual(self.git("rev-parse", "trunk", cwd=other_bare), self.base)
                if mode == "late_merge_ref":
                    self.git("config", "branch.develop.merge", "refs/heads/trunk")
                self.git("reset", "--hard", self.base)

        # P1-1: malformed tracking remote rejected even when pushRemote override exists.
        self.git("remote", "set-url", "upstream", str(bare))
        self.git("config", "branch.develop.pushRemote", "upstream")
        for bad_remote in ("bad name", "bad..name", "bad\nname"):
            self.git("config", "branch.develop.remote", bad_remote)
            with self.assertRaises(gitops.GitError, msg=bad_remote):
                gitops.push_target("develop", self.repo)
        self.git("config", "branch.develop.remote", "upstream")
        self.git("config", "--unset-all", "branch.develop.pushRemote")

        # P1-3: merge-tree fail-closed on exit 129, empty output, or invalid OID.
        orig_run = gitops._run
        head_oid = self.git("rev-parse", "HEAD")
        for fake_proc in (
            subprocess.CompletedProcess([], 129, stdout="", stderr="unsupported"),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="not-a-tree-oid\n", stderr=""),
        ):
            def fake_git(args, *a, _fake=fake_proc, **kw):
                if "merge-tree" in args:
                    return _fake
                if "rev-list" in args and "--parents" in args:
                    return subprocess.CompletedProcess([], 0, stdout=f"{head_oid} {self.base} {self.base}\n", stderr="")
                return orig_run(args, *a, **kw)

            with patch.object(gitops, "_run", side_effect=fake_git):
                with self.assertRaisesRegex(gitops.GitError, "cannot verify merge tree"):
                    gitops.verified_merge_oid(self.base, self.base, self.repo)

        # P1-4: lossy CR and invalid UTF-8 URL bytes rejected in raw mode.
        for bad_url in (b"/read/publish\r\n", b"/read/\x80\n"):
            with patch.object(
                gitops, "_run",
                return_value=subprocess.CompletedProcess([], 0, stdout=bad_url, stderr=b""),
            ):
                with self.assertRaises(gitops.GitError):
                    gitops._single_push_url_bytes("upstream", self.repo)

        # P1-4: late url.*.pushInsteadOf rule blocked before push, and relative path
        # matching a configured remote name still pushes to the local path via ephemeral pushurl.
        self.git("remote", "set-url", "upstream", str(bare))
        self.git("config", "remote.upstream.pushurl", str(bare))
        prefix = str(bare.parent) + "/"

        def inject_push_instead_of(*args, **kwargs):
            result = merge(*args, **kwargs)
            self.git("config", "url.https://audit.invalid/.pushInsteadOf", prefix)
            return result

        with patch.object(gitops, "merge_no_ff", side_effect=inject_push_instead_of):
            _, err = self.atb("done", "T001", "--merge", "--push", expected=2)
        self.assertIn("url rewrite configuration changed", err)
        self.git("config", "--unset-all", "url.https://audit.invalid/.pushInsteadOf")
        self.git("reset", "--hard", self.base)

        local_bare = self.repo / "relbare.git"
        self.git("init", "-q", "--bare", "-b", "trunk", str(local_bare))
        self.git("push", "-q", str(local_bare), f"{self.base}:refs/heads/trunk")
        self.git("remote", "add", "relbare.git", "https://hijack.invalid/repo.git")
        self.git("config", "remote.upstream.pushurl", "relbare.git")
        self.git("config", "url.https://audit.invalid/.pushInsteadOf", "relbare")
        proc = gitops.push("upstream", f"{self.base}:refs/heads/trunk", cwd=self.repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.git("rev-parse", "refs/heads/trunk", cwd=local_bare), self.base)
        self.git("config", "--unset-all", "url.https://audit.invalid/.pushInsteadOf")
        self.git("remote", "remove", "relbare.git")
        self.git("config", "--unset-all", "remote.upstream.pushurl")

        # P1-4: empty insteadOf prefix rejected, and late insteadOf injection neutralized by nonce pin.
        self.git("config", "url.ht.insteadOf", "")
        with self.assertRaisesRegex(gitops.GitError, "insteadOf"):
            gitops.push("upstream", f"{self.base}:refs/heads/trunk", cwd=self.repo)
        self.git("config", "--unset-all", "url.ht.insteadOf")

        # P1-5: refs/heads/HEAD rejected as tracking target, symbolic/error/negative-refspec skipped.
        self.git("config", "branch.develop.merge", "refs/heads/HEAD")
        with self.assertRaises(gitops.GitError):
            gitops.tracking_target("develop", self.repo)
        self.git("config", "branch.develop.merge", "refs/heads/trunk")
        self.git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/trunk")
        self.assertIsNone(gitops._mapped_tracking_ref("upstream", "HEAD", self.base, self.repo))
        self.git("symbolic-ref", "refs/remotes/upstream/alias", "refs/remotes/upstream/trunk")
        self.assertIsNone(gitops._mapped_tracking_ref("upstream", "alias", self.base, self.repo))
        self.assertEqual(
            gitops._mapped_tracking_ref("upstream", "trunk", self.base, self.repo)[0],
            "refs/remotes/upstream/trunk",
        )
        # Negative fetch refspec excludes tracking ref update.
        self.git("config", "--add", "remote.upstream.fetch", "^refs/heads/trunk")
        self.assertIsNone(gitops._mapped_tracking_ref("upstream", "trunk", self.base, self.repo))
        self.git("config", "--unset", "remote.upstream.fetch", r"\^refs/heads/trunk")
        # Symbolic-ref exit 128 fails closed.
        real_run = gitops._run

        def fail_symref(args, *a, **kw):
            if args and args[0] == "symbolic-ref":
                return subprocess.CompletedProcess(args, 128, stdout="", stderr="fatal: corrupt")
            return real_run(args, *a, **kw)

        with patch.object(gitops, "_run", side_effect=fail_symref):
            self.assertIsNone(gitops._mapped_tracking_ref("upstream", "trunk", self.base, self.repo))
        # Genuinely absent tracking ref resolves with zero OID and is created on first push.
        self.assertEqual(
            gitops._mapped_tracking_ref("upstream", "brand-new", self.base, self.repo),
            ("refs/remotes/upstream/brand-new", "0" * len(self.base)),
        )
        first_push = gitops.push("upstream", f"{self.base}:refs/heads/brand-new", cwd=self.repo)
        self.assertEqual(first_push.returncode, 0, first_push.stderr)
        self.assertEqual(self.git("rev-parse", "refs/remotes/upstream/brand-new"), self.base)
        # Inspection error on show-ref --exists fails closed.
        def fail_exists(args, *a, **kw):
            if args[:2] == ["show-ref", "--exists"]:
                return subprocess.CompletedProcess(args, 128, stdout="", stderr="fatal: io error")
            return real_run(args, *a, **kw)

        with patch.object(gitops, "_run", side_effect=fail_exists):
            self.assertIsNone(gitops._mapped_tracking_ref("upstream", "never-pushed", self.base, self.repo))

    def test_full_tracking_ref_wins_over_short_tag(self):
        self.upstream()
        self.git("commit", "-qm", "ahead", "--allow-empty")
        self.git("tag", "upstream/trunk")
        self.assertEqual(gitops.upstream_ref("develop"), "refs/remotes/upstream/trunk")
        self.assertEqual(gitops.upstream_status("develop"),
                         dict(target="develop", upstream="upstream/trunk", ahead=1, behind=0))
        self.assertIn("upstream/trunk", doctor._check_upstream(self.cfg, self.repo)["message"])

    def test_push_tracks_remote_branch_and_missing_remote_prevents_merge(self):
        self.prepare()
        self.git("config", "branch.develop.remote", "upstream")
        self.git("config", "branch.develop.merge", "refs/heads/trunk")
        args = ("done", "T001", "--merge", "--push")
        self.assertIn("does not exist", self.atb(*args, expected=2)[1])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        path = self.tasks / "T001.md"
        self.assertEqual(parse(path.read_text(encoding="utf-8")).status, "review")
        bare = self.upstream()
        self.assertEqual(gitops.upstream_name("develop", self.repo), "upstream/trunk")
        self.git("config", "branch.develop.merge", "refs/heads/release/v2")
        self.assertEqual(gitops.push_target("develop", self.repo), ("upstream", "release/v2"))
        self.git("config", "branch.develop.merge", "refs/heads/trunk")
        self.atb(*args)
        self.assertEqual(self.git("rev-parse", "refs/heads/trunk", cwd=bare), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("branch", "--list", "develop", cwd=bare), "")
        self.assertIn("done_at", parse(path.read_text(encoding="utf-8")).extra)

    def test_tag_collisions(self):
        self.git("tag", "v1")
        self.git("tag", "develop")
        self.git("commit", "--allow-empty", "-qm", "new base")
        item = self.prepare()
        self.assertEqual(gitops.current_branch(self.repo), "develop")
        self.assertEqual(gitops.rev_parse("v1", self.repo), self.git("rev-parse", "HEAD", cwd=self.tree))
        self.assertEqual(gitops.merge_base("develop", "v1", self.repo), self.git("rev-parse", "HEAD"))
        self.assertEqual(gitops.rev_list_count("develop", "v1", self.repo), (1, 0))
        self.assertEqual(gitops.changed_files("develop", "v1", self.repo), ["file.txt"])
        self.assertEqual(checks.task_committed(item, self.cfg, self.repo), ["file.txt"])
        self.assertEqual(checks.task_ahead_behind(item, self.cfg, self.repo), (1, 0))
        self.assertTrue(json.loads(self.atb("check", item.id, "--json")[0])["ok"])

    def test_scan_and_adopt_use_primary_target_and_no_lazy_fetch(self):
        self.git("branch", "-m", "trunk")
        self.cfg.target = "trunk"
        self.git("worktree", "add", "-qb", "main", str(self.tree))
        (self.tree / "feature").touch()
        paths = {}
        with patch.dict(os.environ, GIT_NO_LAZY_FETCH="0"), patch.object(
            subprocess, "run", wraps=subprocess.run
        ) as calls:
            data = scan.collect_scan(self.tree, worktree_paths=paths)
            plan = adopt.adopt_worktree(self.repo, self.cfg, self.tree, agent="human")
        self.assertTrue(calls.called)
        for call in calls.call_args_list:
            self.assertEqual(call.kwargs["env"]["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(data["target"]["ref"], "trunk")
        self.assertIn("atb adopt", scan.render_text(data, "en", worktree_paths=paths))
        item = parse(Path(plan["path"]).read_text(encoding="utf-8"))
        self.assertEqual(item.extra["worktree"], "../repo-tasks/T001")
        for saved in ("../repo-tasks/T001", str(self.tree)):
            item.extra["worktree"] = saved
            self.assertEqual(checks.resolve_worktree(self.cfg, item), self.tree)

    def test_doctor_and_pr_guidance(self):
        self.prepare()
        info = doctor._check_upstream(self.cfg, self.repo)
        self.assertIsNone(info["hint"])
        self.assertIn("local-only", info["message"])
        no_remote = self.atb("pr", "T001")[1]
        self.assertIn("git push", no_remote)
        self.assertNotIn("gh pr", no_remote)
        self.git("remote", "add", "upstream", "https://github.com/org/repo")
        self.assertIn("upstream/develop", doctor._check_upstream(self.cfg, self.repo)["hint"])
        self.assertIn("gh pr create", self.atb("pr", "T001")[1])
        self.git("remote", "set-url", "--push", "upstream", "git@gitlab.com:group/repo.git")
        self.assertIn("glab mr create", self.atb("pr", "T001")[1])
        for host in ("bitbucket.org", "gitea.example.org", "forgejo.example.org", "codeberg.org"):
            url = f"https://username:secret@{host}/org/repo.git"
            self.git("remote", "set-url", "--push", "upstream", url)
            hint = pr.creation_hint(self.repo, {"branch": "v1", "target": "develop"})
            self.assertIn("git push", hint)
            self.assertIn("upstream", hint)
            self.assertNotIn("secret", hint)
        exclude = self.repo / ".git/info/exclude"
        for path, pattern in ((exclude, ".taskboard/notes*"), (self.repo / ".gitignore", ".taskboard/")):
            self.assertEqual(doctor._check_gitignore(self.repo)["status"], "WARN")
            path.write_text(pattern + "\n", encoding="utf-8")
            self.assertEqual(doctor._check_gitignore(self.repo)["status"], "OK")
            path.write_text("", encoding="utf-8")

    def test_doctor_probes_real_note_extension_with_and_without_git(self):
        for pattern, expected in (("*.md", "WARN"), (".taskboard/notes/*.jsonl", "OK"),
                                  ("*.jsonl", "OK"), ("/.taskboard/notes/", "OK"),
                                  (".taskboard/notes/*.jsonl\n!.taskboard/notes/T001.jsonl", "WARN")):
            with self.subTest(pattern=pattern):
                (self.repo / ".gitignore").write_text(pattern + "\n", encoding="utf-8")
                self.assertEqual(doctor._check_gitignore(self.repo)["status"], expected)
                with patch.object(subprocess, "run", side_effect=FileNotFoundError) as run:
                    self.assertEqual(doctor._check_gitignore(self.repo)["status"], expected)
                    self.assertEqual(run.call_args.args[0],
                                     ["git", "check-ignore", "-q", "--", ".taskboard/notes/T001.jsonl"])

    def test_pr_guidance_uses_remote_base_but_json_keeps_local_base(self):
        self.prepare()
        self.upstream()
        for provider, flag in (("github", "--base"), ("gitlab", "--target-branch")):
            self.git("remote", "set-url", "--push", "upstream", f"git@{provider}.com:org/repo.git")
            self.assertIn(f"{flag} trunk", self.atb("pr", "T001")[1])
            data = json.loads(self.atb("pr", "T001", "--json")[0])
            self.assertIn("--base develop", data["gh_command"])

    def test_stale_diagnostic_visible_at_60_columns(self):
        item = self.prepare(branch="feature/" + "x" * 72)
        item.status = "doing"
        item.test = "echo check"  # Required but never run, so a stale reason exists.
        self.save(item)
        self.save(Sheet("T002", "Queued", "todo"))
        with (patch.dict(os.environ, COLUMNS="60", ATB_NO_SESSIONS="1"),
              patch.object(cli, "_last_activity", return_value=datetime.now(UTC).timestamp() - 5 * 3600)):
            for lang in ("en", "zh"):
                text = self.atb("status", "--stale", "--lang", lang)[0]
                self.assertIn("T001", text)
                self.assertNotIn("T002", text)
                self.assertIn("5h", text)
                self.assertIn("commits exist but no check --test record", text)
                self.assertNotIn("feature/", text)
                self.assertLessEqual(max(map(cli._display_width, text.splitlines())), 60)

    def test_terminal_width_and_wide_compatibility(self):
        self.save(Sheet("T001", "很长的标题" * 12, "todo", agent="human" * 6, branch="topic/" + "x" * 80))
        with patch.dict(os.environ, COLUMNS="60"):
            for lang in ("zh", "en"):
                out, _ = self.atb("status", "--lang", lang)
                self.assertLessEqual(max(map(cli._display_width, out.splitlines())), 60)
                self.assertIn("T001", out)
                self.assertIn("…", out)
        with patch.dict(os.environ, COLUMNS="85"):
            wide = self.atb("status")[0]
        with patch.dict(os.environ, COLUMNS="120"):
            self.assertEqual(self.atb("status")[0], wide)
        self.assertIn("AHEAD/BEHIND", wide)

    def test_ci_strict_severity_and_paths(self):
        self.prepare()
        (self.tree / "dirty").touch()
        for strict, level in (([], "warning"), (["--strict"], "error")):
            for fmt in ("json", "github", "sarif"):
                out, _ = self.atb("check", "--all", *strict, "--format", fmt, expected=int(bool(strict)))
                if fmt == "json":
                    self.assertEqual(json.loads(out)["ok"], not strict)
                elif fmt == "github":
                    self.assertTrue(out.startswith(f"::{level} "))
                else:
                    self.assertEqual(json.loads(out)["runs"][0]["results"][0]["level"], level)
        payload = {"id": "T001", "outside": ["src/a..b.js", "foo..bar.py", "../secret.txt", "a/../b"]}
        for result in (ci_format.render_check_github(payload), ci_format.render_check_sarif(payload)):
            self.assertIn("src/a..b.js", result)
            self.assertIn("foo..bar.py", result)
            self.assertNotIn("secret", result)
            self.assertNotIn("a/../b", result)


class PortabilityTests(unittest.TestCase):
    def test_session_configuration_and_env(self):
        self.assertNotIn("sessions", config.render_config_toml())
        raw = config.render_config_toml(sessions=False).encode()
        cfg = config.parse_config(Path.cwd(), raw)
        self.assertIs(cfg.sessions, False)
        with self.assertRaises(config.ConfigError):
            config.parse_config(Path.cwd(), b'sessions = "false"')
        for value in ("1", "True", "YES", "on", "0", "off", ""):
            with patch.dict(os.environ, ATB_NO_SESSIONS=value):
                self.assertFalse(config.sessions_enabled(cfg))
                self.assertEqual(config.sessions_enabled(config.Config()), value in ("0", "off", ""))

    def test_budget_aliases_both_directions(self):
        now = datetime.now(UTC)
        pairs = [("claude", "claude-code"), ("gemini", "gemini-cli"), ("codex", "codex-cli"),
                 ("opencode", "open-code"), ("antigravity", "agy")]
        with patch.dict(os.environ, ATB_NO_SESSIONS=""):
            for left, right in pairs:
                for key, adapter in ((left, right), (right, left)):
                    cfg = config.Config(extra={"budgets": {key: {"tokens_per_day": 10}}})
                    entries = [Session(adapter=name, id=name, last_active_at=now, usage={"total": 6})
                               for name in (key, adapter, "unrelated")]
                    row, = budgets.compute(cfg, collected=entries, now=now, tz=UTC)
                    self.assertEqual(row["agent"], key)
                    self.assertEqual((row["used_today"], row["used_week"]), (12, 12))
                    self.assertEqual(row["status"], "over")

    def test_budget_aliases_count_each_native_session_once(self):
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        pairs = [("claude", "claude-code"), ("gemini", "gemini-cli"), ("codex", "codex-cli"),
                 ("opencode", "open-code"), ("antigravity", "agy")]
        for left, right in pairs:
            with self.subTest(adapter=left), patch.dict(os.environ, ATB_NO_SESSIONS=""):
                cfg = config.Config(extra={"budgets": {
                    left: {"tokens_per_day": 8}, right: {"tokens_per_day": 20},
                }})
                entries = [Session(adapter=name, id="native", last_active_at=now, usage={"total": 6})
                           for name in (left, right)]
                entries.append(Session(adapter=right, id="second", last_active_at=now, usage={"total": 3}))
                entries.append(Session(adapter=left, id="native", last_active_at=now - timedelta(days=1),
                                       usage={"total": 2}))
                for observations in (entries, reversed(entries)):
                    rows = budgets.compute(cfg, collected=observations, now=now, tz=UTC)
                    self.assertEqual({r["agent"]: r["status"] for r in rows}, {left: "over", right: "ok"})
                    self.assertEqual([(r["used_today"], r["used_week"]) for r in rows], [(9, 9)] * 2)

    def test_reviewed_sha256(self):
        for size in (7, 40, 64):
            oid = "a" * size
            self.assertEqual(review_verdict.extract_post_commit(f"Reviewed commit: {oid}"), oid)
        for size in (6, 65):
            self.assertIsNone(review_verdict.extract_post_commit("审后提交: " + "b" * size))

    def test_legacy_encoding_and_utf8_precedence(self):
        with tempfile.TemporaryDirectory() as temp:
            for encoding, expected in (("gbk", "中文输出"), ("cp1252", "café €"), ("utf-8", "中文")):
                command = [sys.executable, "-c", f"import sys;sys.stdout.buffer.write({expected.encode(encoding)!r})"]
                with patch("locale.getpreferredencoding", return_value="gbk" if encoding == "gbk" else "cp1252"):
                    cmd = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
                    result = cli._run_test(cmd, Path(temp), 10)
                self.assertEqual(result["exit_code"], 0, result)
                self.assertEqual(result["output"], expected)

    @unittest.skipIf(os.name == "nt", "POSIX identity")
    def test_proc_identity_and_group_without_ps(self):
        pid = 23456
        stat = f"{pid} (worker ) name) S 1 {pid} " + "0 " * 16 + "98765 123"
        with (
            patch.object(sys, "platform", "linux"),
            patch.object(subprocess, "run", side_effect=FileNotFoundError),
            patch.object(os, "kill") as kill,
            patch.object(os, "getpgid", return_value=pid),
            patch.object(Path, "read_text", return_value=stat) as read,
            patch.object(Path, "stat", return_value=os.stat_result((0, 0, 0, 0, os.getuid(), 0, 0, 0, 0, 0))),
            patch.object(Path, "iterdir", return_value=[Path(f"/proc/{pid}")]),
            patch.object(Path, "read_bytes", return_value=b"sh\0atb-run-r1\0ATB_RUN_ID=r1\0ATB_TASK_ID=T001\0"),
        ):
            self.assertTrue(runner._pid_alive(pid))
            kill.assert_called_with(pid, 0)
            identity = runner._process_identity(pid)
            self.assertEqual(identity["proc_start"], "ticks:98765")
            self.assertEqual(identity["proc_uid"], os.getuid())
            record = dict(identity, run_id="r1", task_id="T001", pid=pid, pgid=pid)
            self.assertIsNone(runner._verify_runner_process(pid, record, "T001"))
            self.assertFalse(runner._linux_group_only_zombies(pid))
            read.return_value = stat.replace("98765", "98766")
            self.assertIn("start time", runner._verify_runner_process(pid, record, "T001"))
            for state in ("Z", "X", "x"):
                with self.subTest(state=state):
                    dead = stat.replace(" S ", f" {state} ")
                    read.return_value = dead
                    self.assertFalse(runner._pid_alive(pid))
                    self.assertFalse(runner._process_identity(pid))
                    self.assertTrue(runner._linux_group_only_zombies(pid))
                    read.side_effect = [stat, dead]
                    self.assertFalse(runner._linux_identity(pid))
                    read.side_effect = None
                    ps = subprocess.CompletedProcess([], 0, stdout=f"{pid} {state}+\n")
                    with patch.object(subprocess, "run", return_value=ps):
                        self.assertTrue(runner._linux_group_only_zombies(pid))
                    ps_id = subprocess.CompletedProcess(
                        [], 0, stdout=f"{state}+ {os.getuid()} Mon Jan 1 01:02:03 2024 [worker] <defunct>\n"
                    )
                    with patch.object(subprocess, "run", return_value=ps_id):
                        self.assertEqual(runner._process_identity(pid), {})
                    ps_defunct = subprocess.CompletedProcess(
                        [], 0, stdout=f"{os.getuid()} Mon Jan 1 01:02:03 2024 [worker] <defunct>\n"
                    )
                    with patch.object(subprocess, "run", return_value=ps_defunct):
                        self.assertEqual(runner._process_identity(pid), {})

    def test_locked_startup_modules(self):
        actual = doctor._startup_modules()
        for key, expected in (("cli_parser", 6), ("mcp_server", 3), ("mcp_scan", 3),
                              ("top_tui", 10), ("adapters_load", 3)):
            self.assertEqual(actual[key], expected, actual)
        self.assertIs(actual["sqlite3_loaded"], False)
