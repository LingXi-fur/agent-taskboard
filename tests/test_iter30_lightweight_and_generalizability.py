"""Iteration 30 end-to-end checks on disposable local Git repositories."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import (
    archive, cache, checks, cli, config, doctor, export, gitops, live,
    peer_review, prompts, sessions, sheet, usage, workspace,
)
from agent_taskboard.adapters.base import Session, SessionEvent

ROOT = Path(__file__).resolve().parents[1]


class Iteration30(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.base / "sample repo"
        self.repo.mkdir()
        self.enterContext(contextlib.chdir(self.repo))
        env = gitops.worktree_env()
        for key in ("ATB_LANG", "ATB_NO_SESSIONS", "LC_ALL", "LC_MESSAGES"):
            env.pop(key, None)
        env.update(HOME=str(self.base), LANG="en_US.UTF-8", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", PYTHONPATH=str(ROOT / "src"))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.org")
        self.git("commit", "--allow-empty", "-qm", "initial")
        self.cfg = config.Config(repo_root=self.repo, target="main", test="")
        self.tasks = self.repo / ".taskboard/tasks"

    def git(self, *args):
        return subprocess.run(["git", *args], capture_output=True, check=True,
                              encoding="utf-8").stdout.strip()

    def atb(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, expected, (args, out.getvalue(), err.getvalue()))
        return out.getvalue(), err.getvalue()

    def save(self, task):
        path = self.tasks / f"{task.id}.md"
        path.write_text(sheet.dump(task), encoding="utf-8")
        return path

    def checkout(self, n=1):
        task = sheet.Sheet(f"T{n:03}", "Example", "doing", branch=f"topic-{n}",
                           base=self.git("rev-parse", "HEAD"))
        tree = checks.resolve_worktree(self.cfg, task)
        self.git("worktree", "add", "-qb", task.branch, str(tree))
        self.save(task)
        return task, tree

    def test_foreign_command_all_readers_and_local_control(self):
        self.atb("init")
        task, tree = self.checkout()
        other = self.base / "other"
        other.mkdir()
        now = datetime.now(timezone.utc)
        worktrees, branches = sessions.session_task_maps(self.cfg, [task])
        windows = {task.id: (0, None)}
        event = SessionEvent(now, f'cd "{other}" && atb check T001', {"total": 91})
        parent = str(tree) + "/.."
        ignored = self.base / "temporary files"
        ignored.mkdir()
        plain_tmp = self.base / "tmpdir"
        plain_tmp.mkdir()
        scratch = ignored / "scratch.txt"
        scratch.touch()
        (self.repo / "README.md").touch()
        space_cases = [
            [event.evidence], [f'cd "{parent}" && atb check T001'],
            [f'cd "{parent}"', "atb check T001"],
            [f'cd -- "{ignored}" && atb check T001'],
            [f'cd -P "{ignored}"', "atb check T001"],
            [f"""sh -c 'cd -L "{ignored}" && atb check T001'"""],
            [f'pushd "{ignored}" && atb check T001'],
            [f'git -C "{ignored}" status && atb check T001'],
        ]
        posix_cases = []
        if os.name != "nt":
            escaped = parent.replace(" ", r"\ ")
            space_cases.append([f"cd {escaped} && atb check T001"])
            t = str(plain_tmp)
            posix_cases.extend([
                [f"cd {t} && atb check T001"],
                [f"cd -LP {t} && atb check T001"],
                [f"cd -LP {t}", "atb check T001"],
                [f"cd -qLP {t} && atb check T001"],
                [f"env -C {t} atb check T001"],
                [f"env -iC {t} atb check T001"],
                [f"env -iC{t} atb check T001"],
                [f"env -S '-C {t} atb check T001'"],
                [f"env -S '-C' {t} atb check T001"],
                [f"env -S '-iC' {t} atb check T001"],
                [f"env --split-string=-C {t} atb check T001"],
                [f"env -iS'-C' {t} atb check T001"],
                [f"""bash -c "env -S '-C' {t} atb check T001" """],
                [f"bash -c 'cd {t} && atb check T001'"],
                [f"bash -lc 'cd {t} && atb check T001'"],
                [f"bash -o errexit -c 'cd {t} && atb check T001'"],
                [f"Bash command=cd {t} && atb check T001"],
                [f" Bash command=cd {t} && atb check T001"],
                [f'Bash command="cd {t} && atb check T001"'],
                [f"Bash command= cd {t} && atb check T001"],
                [f"exec_command cmd=ATB_LANG=en bash -lc 'cd {t} && atb check T001'"],
                [f"I will check. Bash command=cd {t} && atb check T001"],
                [f"I will check.\nBash command=cd {t} && atb check T001"],
                [f"I'll check.\nBash command=cd '{t}' && atb check T001"],
                [f"I'll check. Bash command=cd '{t}' && atb check T001"],
                [f'echo ok # 12" display\ncd "{t}" && atb check T001'],
                [f'Bash command=# 12" display\ncd "{t}" && atb check T001'],
                [f'echo ok # 12" display \\\ncd "{t}" && atb check T001'],
                [f'echo "$(echo x # )\ncd {t} && atb check T001\n)"'],
                [f"bash -s <<'EOF'\ncd {t}\natb check T001\nEOF"],
                [f"<<'EOF' bash -s\ncd {t}\natb check T001\nEOF"],
                [f"0<<'EOF' bash -s\ncd {t}\natb check T001\nEOF"],
                [f"bash -s 2>&1 <<'EOF'\ncd {t}\natb check T001\nEOF"],
                [f"cat <<'EOF' | bash -s\ncd {t}\natb check T001\nEOF"],
                [f"I'll check. Bash command=bash -s <<'EOF'\ncd {t}\natb check T001\nEOF"],
                [f"echo $((1 << 2))\ncd {t} && atb check T001"],
                [f"echo 'hello\n<<EOF\nworld'\ncd {t} && atb check T001"],
                [f'I will check. Bash command="cd {t} && atb check T001"'],
                [f"I will check. Bash command=ATB_LANG=en cd {t} && atb check T001"],
                [f'echo "$(cd {t} && atb check T001)"'],
                [f'echo "$(cd "{t}" && atb check T001)"'],
                [f"""bash -c 'echo "$(cd {t} && atb check T001)"'"""],
                [f'echo "`cd {t} && atb check T001`"'],
                [f"echo `cd {t} && pwd` && atb check T001"],
                [f'MSG="$(cd {t} && pwd)" atb check T001'],
                [f'git -c "foo.bar=$(cd {t} && pwd)" status && atb check T001'],
                [f"echo 'cd {t}' && sh -c 'cd {t}' && atb check T001"],
                [f"env --chdir={t} atb check T001"],
                [f"cd -LP \\\n  {t} && atb check T001"],
                [f"git -C \\\n  {t} status && atb check T001"],
                [f"/usr/bin/git -C {t} status && atb check T001"],
                [f"git --no-pager -C {t} status && atb check T001"],
                [f"git -c color.ui=false -C {t} status && atb check T001"],
                [f"command -p cd -LP {t} && atb check T001"],
            ])
        roots = sessions.evidence_roots([self.repo, tree])
        for tmp_dir, case_group in ((ignored, space_cases), (plain_tmp, posix_cases)):
            for commands in case_group:
                for branch in ("", task.branch):
                    with (self.subTest(commands=commands, branch=branch),
                          patch.object(sessions.tempfile, "gettempdir", return_value=str(tmp_dir))):
                        events = [SessionEvent(now, cmd, {"total": 91}) for cmd in commands]
                        session = Session("codex", "foreign", branch=branch, started_at=now, last_active_at=now,
                                          events=events, usage={"total": 91 * len(events)})
                        self.assertTrue(sessions.has_off_repo_evidence(session, roots))
                        self.assertEqual(sessions.session_evidence(session, worktrees, branches), (None, False, True))
                        self.assertIsNone(sessions.map_session_to_task(session, worktrees, branches))
                        self.assertEqual(sessions.segment_session(session, worktrees, branches, windows, {task.id}), [])
                        self.assertEqual(usage.task_usage(self.repo, self.cfg, [task], usage_sessions=[session]), {})
                        with (patch.object(sessions, "collect_sessions", return_value=([session], [])),
                              patch.object(cache, "open_cache", return_value=None)):
                            self.assertFalse(list(live.linked_activity(self.cfg, [task])))
                            self.assertFalse(list(cli._session_activity_by_task(self.cfg, self.repo, [task])))
                            record, = export.build_export(self.repo, self.cfg, [task])["tasks"]
                            self.assertEqual(record["sessions"], [])
                            self.assertIsNone(record["usage"])
        local_groups = [(ignored, [
            f'cd "{tree}" && atb check T001',
            f'/bin/cat "{scratch}" "{self.repo}/README.md" 2>/dev/null && atb check T001',
            f'echo cd "{ignored}" && atb check T001',
            f"""echo 'cd "{ignored}"' && atb check T001""",
        ])]
        if os.name != "nt":
            t = str(plain_tmp)
            local_groups.append((plain_tmp, [
                f"echo cd {t} && atb check T001",
                f"echo 'cd {t}' && atb check T001",
                f'echo "cd {t}" && atb check T001',
                f"echo 'example\ncd {t}\nend' && atb check T001",
                f'echo "example\ncd {t}\nend" && atb check T001',
                f"MSG='example; cd {t}' atb check T001",
                f"env MSG='example; cd {t}' atb check T001",
                f"cmd='example; cd {t}' atb check T001",
                f"MSG=prefix'example\ncd {t}\nend' atb check T001",
                f"cat <<'EOF'\ncd {t}\nEOF\natb check T001",
                f"Bash command=cat <<'EOF'\ncd {t}\nEOF\natb check T001",
                f"bash -s 3<<'EOF' </dev/null\ncd {t}\nEOF\natb check T001",
                f"bash -s <<'A' <<'B'\ncd {t}\nA\n:\nB\natb check T001",
                f"echo ok # $(cd {t})\natb check T001",
                f"echo ok #'example' $(cd {t})\natb check T001",
                f"Bash command=#'example' $(cd {t})\natb check T001",
                f"echo '$(cd {t} && atb check T001)' && atb check T001",
                f'echo "\\$(cd {t} && atb check T001)" && atb check T001',
                f'echo "cd {t} $(pwd)" && atb check T001',
                f"env -S 'echo' 'cd {t}' && atb check T001",
                f"""sh -c 'echo "$1"' sh 'cd {t}' && atb check T001""",
                f"""bash -c 'echo "$1"' bash 'cd {t}' && atb check T001""",
                f"Bash command=\"echo 'cd {t}' && atb check T001\"",
                f"Bash command=\"echo '$(cd {t} && atb check T001)' && atb check T001\"",
                f"I will check. Bash command=\"echo 'cd {t}' && atb check T001\"",
            ]))
        for tmp_dir, local_cmds in local_groups:
            with patch.object(sessions.tempfile, "gettempdir", return_value=str(tmp_dir)):
                for cmd in local_cmds:
                    for br in ("", task.branch):
                        session = Session(
                            "codex", "local", branch=br, usage={"total": 7},
                            events=[SessionEvent(now, cmd, {"total": 7})],
                        )
                        self.assertFalse(sessions.has_off_repo_evidence(session, roots), (cmd, br))
                        segment, = sessions.segment_session(session, worktrees, branches, windows, {task.id})
                        self.assertEqual((segment.task_id, segment.usage), (task.id, {"total": 7}))
                        with (patch.object(sessions, "collect_sessions", return_value=([session], [])),
                              patch.object(cache, "open_cache", return_value=None)):
                            record, = export.build_export(self.repo, self.cfg, [task])["tasks"]
                            self.assertEqual(record["usage"]["total"], 7, (cmd, br))
        # Pathological env -S chains expand inline with zero tail copying and preserve final -C.
        import sys as _sys
        for n in (63, 64, 256, 512, 1024):
            chain = "env " + "-S -i " * n + f"-S -C {plain_tmp} atb check T001"
            pushed = []
            enqueued = []

            def _track_work(frame, event, _arg):
                if event == "call":
                    if frame.f_code.co_name == "_push_env_split":
                        pushed.append(len(frame.f_locals["payload"]))
                    elif frame.f_code.co_name == "_enqueue":
                        enqueued.append(len(frame.f_locals["inner"]))

            _sys.setprofile(_track_work)
            try:
                evidence = list(sessions._path_evidence(chain))
            finally:
                _sys.setprofile(None)
            self.assertIn((str(plain_tmp), True), evidence, n)
            self.assertEqual(enqueued, [], n)
            self.assertLessEqual(sum(pushed), len(chain), n)
        # Deterministic O(n) scaling guards across all parser stress families.
        class _CountingStr(str):
            cr_scanned = 0
            nl_scanned = 0
            sq_scanned = 0

            def find(self, sub, start=0, *args):
                end = args[0] if args else len(self)
                res = super().find(sub, start, *args)
                span = (res - start + 1) if res != -1 else (end - start)
                if sub == "\r":
                    self.cr_scanned += span
                elif sub == "\n":
                    self.nl_scanned += span
                elif sub == "'":
                    self.sq_scanned += span
                return res

        for family_name, builder in (
            ("lf_quotes", lambda n: "'x'\n" * n),
            ("sp_quotes", lambda n: "'x' " * n),
            ("bash_semi", lambda n: "bash; " * n),
            ("unclosed_dq", lambda n: '"$(\n' * n),
            ("heredoc_ops", lambda n: "x " * 200 + "<<a " * n + "\n"),
            ("lf_comments", lambda n: "# x\n" * n),
        ):
            def _measure_work(n: int) -> tuple[int, int]:
                s_in = _CountingStr(builder(n))
                calls = [0]

                def _prof(frame, event, _arg):
                    if event == "call" and frame.f_code.co_filename == sessions.__file__:
                        calls[0] += 1

                _sys.setprofile(_prof)
                try:
                    self.assertEqual(list(sessions._path_evidence(s_in)), [], (family_name, n))
                finally:
                    _sys.setprofile(None)
                if family_name == "lf_quotes":
                    self.assertEqual((s_in.cr_scanned, s_in.nl_scanned), (0, 0))
                if family_name == "lf_comments":
                    self.assertEqual(s_in.cr_scanned, 0)
                    self.assertLessEqual(s_in.nl_scanned, len(s_in) + n)
                return calls[0], s_in.cr_scanned + s_in.nl_scanned + s_in.sq_scanned

            c1, w1 = _measure_work(400)
            c4, w4 = _measure_work(1600)
            # 4x input must remain strictly linear (<= 5x calls & scanned chars, never ~16x quadratic).
            self.assertLessEqual(c4, max(c1 * 5, c1 + 50), (family_name, c1, c4))
            self.assertLessEqual(w4, max(w1 * 5, 1600 * 8), (family_name, w1, w4))
        for raw in ("/repo/.", "/repo/..", r"C:\repo\.", r"C:\repo\.."):
            self.assertEqual(list(sessions._evidence_paths("cd " + raw)), [raw])
        self.assertEqual(list(sessions._evidence_paths("see /repo/file.txt.")), ["/repo/file.txt"])
        local = SessionEvent(now, "atb check T001", {"total": 7})
        for cwd in (None, str(self.repo)):
            session = Session("codex", "local", cwd=cwd, events=[local])
            segment, = sessions.segment_session(session, worktrees, branches, windows, {task.id})
            self.assertEqual((segment.task_id, segment.basis, segment.usage), (task.id, "command", {"total": 7}))
        hit = SessionEvent(now, f'cd "{tree}"', {"total": 5})
        mixed = Session("codex", "mixed", events=[event, hit, event, local])
        segment, = sessions.segment_session(mixed, worktrees, branches, windows, {task.id})
        self.assertEqual((segment.basis, segment.usage), ("worktree", {"total": 5}))
        # Mixed-session exclusion accounting is order-independent.
        pair = [SessionEvent(now, f'cd "{other}" && atb check T001', {"total": 5}),
                SessionEvent(now, f'cd "{tree}"', {"total": 7})]
        for ordered in (pair, pair[::-1]):
            s_mix = Session("codex", "mix-order", events=ordered)
            kept = sessions.segment_session(s_mix, worktrees, {}, {}, {task.id}, allowed_roots=roots)
            self.assertEqual([seg.usage for seg in kept], [{"total": 7}])
            excl = sessions.off_repo_time_window_exclusions([s_mix], worktrees, {}, {task.id}, roots)
            self.assertEqual((excl["sessions"], excl["segments"], excl["usage"]), (1, 1, {"total": 5}))

    def test_workspace_coordinator_wins_and_is_counted_once(self):
        self.atb("init")
        self.save(sheet.Sheet("T001", "Historic", "todo"))
        self.git("add", ".taskboard")
        self.git("commit", "-qm", "board")
        linked = self.base / "linked"
        self.git("worktree", "add", "--detach", str(linked))
        self.save(sheet.Sheet("T002", "Current", "todo"))
        ws = self.base / "ws.toml"
        ws.write_text(workspace.render_workspace_toml([("linked", linked), ("other", self.repo)]),
                      encoding="utf-8")
        with patch.object(subprocess, "Popen", side_effect=AssertionError("zero git calls expected")):
            repos = workspace.load_workspace(ws)
        self.assertEqual([(r.name, r.path) for r in repos], [("linked", self.repo)])
        direct = workspace.WorkspaceRepo("direct", linked, True)
        for inputs in (repos, [direct, *repos]):
            summary = workspace.collect_workspace_summary(inputs)
            self.assertEqual(summary["totals"]["repos"], 1)
            self.assertEqual(summary["repos"][0]["todo"], 2)

    def test_workspace_requires_reciprocal_git_metadata(self):
        self.atb("init")
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked))
        admin = Path(self.git("-C", str(linked), "rev-parse", "--absolute-git-dir"))
        copy = self.base / "copy"
        (copy / ".taskboard").mkdir(parents=True)
        (copy / ".taskboard/config.toml").touch()
        ws = self.base / "ws.toml"
        ws.write_text(workspace.render_workspace_toml([("copy", copy)]), encoding="utf-8")

        def rejected():
            item, = workspace.load_workspace(ws)
            self.assertEqual((item.path, item.available), (copy, False))
            direct = workspace.WorkspaceRepo("copy", copy, True)
            self.assertFalse(workspace.collect_workspace_summary([direct])["repos"][0]["available"])
            self.assertFalse(workspace.discover_repos([copy], max_depth=0))

        dot = copy / ".git"
        dot.write_bytes((linked / ".git").read_bytes())
        rejected()
        # Incomplete standalone Git administration dir (invalid HEAD / missing refs/) must be rejected.
        fake_admin = copy / "docs"
        (fake_admin / "objects").mkdir(parents=True)
        (fake_admin / "HEAD").write_text("NOT A GIT HEAD\n", encoding="utf-8")
        dot.write_text("gitdir: docs\n", encoding="utf-8")
        self.assertEqual(config.checkout_kind(copy), "invalid")
        rejected()
        # Valid HEAD syntax but still missing refs/ must also be rejected.
        (fake_admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        self.assertEqual(config.checkout_kind(copy), "invalid")
        rejected()
        # With refs/ present, invalid symbolic HEAD ref formats must still be rejected,
        # while valid Git ref names like refs/heads/a./topic must be accepted.
        (fake_admin / "refs").mkdir()
        for bad_ref in ("refs/heads/bad.lock", "refs/heads//topic", "refs/", "refs/heads/a?b", "refs/heads/a."):
            (fake_admin / "HEAD").write_text(f"ref: {bad_ref}\n", encoding="utf-8")
            self.assertEqual(config.checkout_kind(copy), "invalid", bad_ref)
            rejected()
        (fake_admin / "HEAD").write_text("ref: refs/heads/a./topic\n", encoding="utf-8")
        self.assertEqual(config.checkout_kind(copy), "separate")
        valid_item, = workspace.load_workspace(ws)
        self.assertTrue(valid_item.available)
        self.assertTrue(workspace.discover_repos([copy], max_depth=0))
        # Restore copied linked-worktree pointer before the remaining assertions.
        dot.write_bytes((linked / ".git").read_bytes())
        with self.assertRaises(config.ConfigError):
            config.find_board_root(copy)
        backlink = admin / "gitdir"
        original = backlink.read_bytes()
        for bad in (b"", original + b"\n", original + b"junk", original + b"\0", b"x" * 4097):
            backlink.write_bytes(bad)
            self.assertFalse(workspace._is_linked_worktree(linked))
        backlink.unlink()
        self.assertFalse(workspace._is_linked_worktree(linked))
        backlink.write_text(os.path.relpath(linked / ".git", admin) + "\r\n", encoding="utf-8", newline="")
        self.assertTrue(workspace._is_linked_worktree(linked))
        for record in ("broken", "gitdir: missing\n"):
            dot.write_text(record, encoding="utf-8")
            rejected()
        dot.unlink()
        dot.mkdir()
        rejected()
        dot.rmdir()
        self.assertTrue(workspace.load_workspace(ws)[0].available)
        self.git("init", "-q", "--separate-git-dir", str(self.base / "storage"), str(copy))
        self.assertTrue(workspace.load_workspace(ws)[0].available)
        dot.unlink()
        saved = backlink.rename(admin / "saved")
        try:
            backlink.symlink_to(saved)
            dot.symlink_to(self.repo / ".git", target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        self.assertFalse(workspace._is_linked_worktree(linked))
        rejected()

    def test_bare_storage_and_independent_submodule(self):
        self.atb("init")
        self.git("add", ".taskboard")
        self.git("commit", "-qm", "board")
        bare = self.base / "storage.git"
        self.git("clone", "--bare", str(self.repo), str(bare))
        linked = self.base / "standalone"
        self.git("-C", str(bare), "worktree", "add", "--detach", str(linked))
        (bare / ".taskboard").mkdir()
        (bare / ".taskboard/config.toml").touch()
        self.git("submodule", "add", str(bare), "nested")
        nested = self.repo / "nested"
        ws = self.base / "ws.toml"
        ws.write_text(workspace.render_workspace_toml(
            [("one", linked), ("two", nested), ("bare", bare)]), encoding="utf-8")
        self.assertEqual([r.path for r in workspace.load_workspace(ws) if r.available], [linked, nested])

    def test_adopted_relative_worktree_blocks_archive_without_ref(self):
        self.atb("init")
        path = self.base / "adopted tree"
        self.git("worktree", "add", "--detach", str(path))
        task = sheet.Sheet("T001", "Done", "done", branch="gone", extra={"worktree": "../adopted tree"})
        self.save(task)
        result = archive.collect_archive_candidates(self.repo, self.cfg, [task])
        self.assertFalse(result["candidates"])
        self.assertEqual(result["skipped"][0]["reason"], archive.REASON_LEFTOVER_WORKTREE_OR_BRANCH)

    def test_no_tests_and_powershell_handoffs(self):
        (self.repo / "examples").mkdir()
        (self.repo / "examples/walkthrough.sh").touch()
        for lang in ("en", "zh"):
            self.cfg.test = ""
            text = peer_review.build_peer_review([], self.cfg, self.repo, lang=lang)
            for unwanted in ("unittest", "TZ=", "walkthrough.sh", "$env:TZ"):
                self.assertNotIn(unwanted, text)
            with patch.object(prompts, "shell_name", return_value="powershell"):
                for wrapper in ("gradlew.bat", "mvnw.cmd"):
                    self.cfg.test = f'{wrapper} test "a b" "O\'Brien"'
                    rendered = prompts.test_command(self.cfg.test)
                    self.assertEqual(rendered, f"& '.\\{wrapper}' 'test' 'a b' 'O''Brien'")
                    text = peer_review.build_peer_review([], self.cfg, self.repo, lang=lang)
                    self.assertIn(rendered, text)
                    self.assertNotIn("bash examples/", text)
                self.assertEqual(prompts.test_command("gradle test"), "& 'gradle' 'test'")

    def test_detached_non_origin_precedence_and_attached_warning(self):
        self.git("branch", "-m", "feature")
        self.git("branch", "release")
        self.git("update-ref", "refs/remotes/upstream/release", "HEAD")
        self.git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/release")
        out, err = self.atb("init", "--detect", "--lang", "en")
        self.assertIn("target=feature", out)
        self.assertIn("upstream/HEAD", err)
        self.assertFalse(self.atb("init", "--detect", "--target", "release")[1])
        self.git("checkout", "-q", "--detach")
        self.assertEqual(config.detect_target_branch(self.repo), "release")
        self.git("branch", "-m", "release", "main")
        self.assertEqual(config.detect_target_branch(self.repo), "main")
        self.git("branch", "-m", "main", "other")
        self.assertEqual(config.detect_target_branch(self.repo), "release")
        self.assertEqual(self.git("branch", "--show-current"), "")
        self.assertEqual(self.git("branch", "--list", "release"), "")

    def test_detached_target_precedence_and_missing_local_warnings(self):
        self.git("branch", "-m", "dev")
        self.git("update-ref", "refs/remotes/upstream/release", "HEAD")
        self.git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/release")

        def preview(expected, *args):
            out, err = self.atb("init", "--detect", "--lang", "en", *args)
            self.assertIn(f"target={expected} ", out)
            return err

        preview("dev")  # Attached.
        self.git("checkout", "-q", "--detach")
        preview("dev")  # Sole local branch outranks a remote-only default.
        self.git("branch", "main")
        preview("main")
        self.git("branch", "release")
        self.assertEqual(preview("release"), "")
        self.assertEqual(preview("dev", "--target", "dev"), "")
        self.git("branch", "-D", "release")
        for conventional in ("main", "master", "trunk", "develop"):
            if conventional != "main":
                self.git("branch", "-m", "main", conventional)
            preview(conventional)
            if conventional != "main":
                self.git("branch", "-m", conventional, "main")
        self.git("branch", "-m", "main", "feature")
        self.git("branch", "-m", "dev", "other")
        for warning in (preview("release"), self.atb("init", "--lang", "en")[1]):
            self.assertIn("does not exist locally", warning)
            self.assertIn("git switch -c release upstream/release", warning)
            self.assertIn("--target", warning)
        self.assertEqual(config.load_config(self.repo).target, "release")
        self.git("symbolic-ref", "--delete", "refs/remotes/upstream/HEAD")
        self.assertIn("--target", preview("main"))
        self.assertIn("--target", preview("absent", "--target", "absent"))
        self.assertEqual(self.git("branch", "--show-current"), "")

    def test_read_only_preview_first_run_and_existing_board(self):
        def inventory():
            snap = {}
            for p in self.repo.rglob("*"):
                if p.is_file() or p.is_symlink():
                    snap[p] = (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
                else:
                    # On macOS APFS, Git read-only commands can occasionally bump a `.git/`
                    # directory's mtime by ~3ms without creating, deleting, or modifying any
                    # entry. Still track exact directory existence and all file bytes/mtimes.
                    rel_parts = p.relative_to(self.repo).parts
                    in_git_dir = bool(rel_parts and rel_parts[0] == ".git")
                    snap[p] = (None if in_git_dir else p.stat().st_mtime_ns, None)
            return snap

        before = inventory()
        out, _ = self.atb("init", "--detect", "--lang", "en")
        self.assertIn("target=main stack=none test=''", out)
        self.assertIn("does not exist", out)
        for flag in ("--json", "--hooks", "--agent-rules"):
            self.assertIn("--detect", self.atb("init", "--detect", flag, expected=2)[1])
        self.assertEqual(before, inventory())
        self.atb("init", "--lang", "en")
        (self.repo / "Cargo.toml").touch()
        before = inventory()
        out, _ = self.atb("init", "--detect", "--lang", "zh")
        for word in ("目标分支=main", "技术栈=rust", "cargo test", "已存在"):
            self.assertIn(word, out)
        self.assertEqual(before, inventory())

    def test_seven_active_git_subprocess_budget(self):
        self.atb("init")
        for n in range(1, 8):
            # Give every task its own distinct valid base commit on main to exercise distinct-base batching.
            self.git("commit", "--allow-empty", "-qm", f"base-{n}")
            task, tree = self.checkout(n)
            (tree / "file.txt").write_text(f"{n}\n", encoding="utf-8")
            self.git("-C", str(tree), "add", "file.txt")
            self.git("-C", str(tree), "commit", "-qm", task.id)
        for flags, limit in (((), 20), (("--strict",), 45)):
            with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
                result = json.loads(self.atb("check", "--all", *flags, "--json")[0])
            self.assertTrue(result["ok"], result)
            self.assertEqual([(t["ahead"], t["changed_files"]) for t in result["tasks"]],
                             [(1, 1)] * 7)
            calls = [c.args[0] for c in spawn.call_args_list if c.args and c.args[0][0] == "git"]
            self.assertEqual(sum("worktree" in c for c in calls), 1)
            self.assertEqual(sum("status" in c for c in calls), 7)
            self.assertEqual(sum("diff" in c for c in calls), 7)
            self.assertFalse(any("show-ref" in c for c in calls))
            # Older Git lacks the ahead-behind atom. Keep verifying its fallback results.
            if (config.git_version() or ()) >= (2, 41):
                self.assertFalse(any("rev-list" in c for c in calls))
                self.assertEqual(sum("for-each-ref" in c for c in calls), 1)
                self.assertLessEqual(len(calls), limit, calls)

    def test_strict_recorded_base_ancestry_and_pair_cache(self):
        self.atb("init")
        task, tree = self.checkout()
        initial = task.base
        self.git("-C", str(tree), "commit", "--allow-empty", "-qm", "topic")
        self.git("commit", "--allow-empty", "-qm", "new target")
        task.base = self.git("rev-parse", "HEAD")
        self.save(task)
        for target in ("T001", "--all"):
            out, _ = self.atb("check", target, "--strict", "--json", expected=1)
            result = json.loads(out)
            self.assertFalse(result["ok"])
            self.assertIn("not an ancestor", result.get("tasks", [result])[0]["error"])
            self.atb("check", target)
        snapshot = checks.CheckSnapshot(self.repo, config.Config(target=""), [], {})
        with patch.object(gitops, "_run", wraps=gitops._run) as run:
            self.assertTrue(snapshot.is_ancestor(initial, initial))
            run.assert_not_called()
            for _ in range(2):
                self.assertTrue(snapshot.is_ancestor(initial, task.base))
                self.assertFalse(snapshot.is_ancestor(task.base, initial))
            self.assertEqual(run.call_count, 2)
        # Batch commit resolution isolates control-char specs in 1 cat-file call and preserves branch-first derived refs.
        head_sha = self.git("rev-parse", "HEAD")
        with patch.object(gitops, "_run", wraps=gitops._run) as batch_run:
            batch = gitops.resolve_commits_batch(["HEAD", "a\vb", "a\fb", head_sha], cwd=self.repo)
            self.assertEqual(batch_run.call_count, 1)
        self.assertEqual(batch["HEAD"], head_sha)
        self.assertEqual(batch[head_sha], head_sha)
        self.assertIsNone(batch["a\vb"])
        self.assertIsNone(batch["a\fb"])
        expected_parent = self.git("rev-parse", "refs/heads/main~1")
        self.git("tag", "main", initial)
        snap_tag = checks.CheckSnapshot(self.repo, config.Config(target="main"), [], {"main": {"tip": head_sha}})
        self.assertEqual(snap_tag.verify_base("main~1"), expected_parent)
        self.assertEqual(gitops.resolve_target_commit("main~1", cwd=self.repo), expected_parent)

    def test_mutation_at_final_head_read_never_runs_or_records(self):
        self.atb("init", "--test", "example")
        original = gitops.rev_parse
        for n, mutation in enumerate(("HEAD", "branch"), 1):
            task, tree = self.checkout(n)

            def mutate(rev, cwd=None):
                if rev == "HEAD" and cwd == tree:
                    if mutation == "HEAD":
                        self.git("-C", str(tree), "commit", "--allow-empty", "-qm", "moved")
                    else:
                        self.git("-C", str(tree), "checkout", "-qb", "unexpected")
                return original(rev, cwd)

            flags = ("--isolate-home",) if n == 2 else ()
            with (patch.object(gitops, "rev_parse", side_effect=mutate),
                  patch.object(cli, "_execute_test") as execute,
                  patch.object(cli, "_append_run") as append):
                out, _ = self.atb("check", task.id, "--strict", "--test", *flags, "--json", expected=1)
            result = json.loads(out)
            self.assertFalse(result["ok"])
            self.assertIn(f"{mutation} changed before test execution", result["error"])
            execute.assert_not_called()
            append.assert_not_called()
            self.assertFalse((self.repo / f".taskboard/runs/{task.id}.jsonl").exists())

    def test_strict_checkout_identity_and_fresh_evidence(self):
        self.atb("init")
        task, tree = self.checkout()

        def failed():
            out, _ = self.atb("check", "--all", "--strict", "--json", expected=1)
            return json.loads(out)["tasks"][0]

        (tree / "dirty").touch()
        self.assertEqual(failed()["uncommitted"], ["dirty"])
        original = gitops.uncommitted_entries_and_branch

        def moved(*args, **kwargs):
            entries, branch, oid = original(*args, **kwargs)
            return entries, branch, "0" * len(oid)

        with patch.object(gitops, "uncommitted_entries_and_branch", side_effect=moved):
            self.assertIn("HEAD changed", failed()["error"])
        self.git("-C", str(tree), "checkout", "--detach", "-q")
        self.assertIn("detached", failed()["error"])
        self.git("-C", str(tree), "checkout", "-qb", "different")
        self.assertIn("expected branch", failed()["error"])
        foreign = self.base / "foreign"
        self.git("clone", "-q", str(self.repo), str(foreign))
        self.git("-C", str(foreign), "checkout", "-q", task.branch)
        task.extra["worktree"] = "../foreign"
        self.save(task)
        self.assertIn("registered Git worktree", failed()["error"])
        task.base = "0" * len(task.base)
        self.save(task)
        self.assertIn("Recorded base", failed()["error"])

    def test_tests_bypass_snapshot_and_revalidate_next_checkout(self):
        self.atb("init", "--test", "example")
        self.checkout()
        _, second = self.checkout(2)

        def change_next(*args, **kwargs):
            self.git("-C", str(second), "checkout", "--detach", "-q")
            return {"exit_code": 0, "output": "", "duration": 0.01}

        with (patch.object(checks, "CheckSnapshot", side_effect=AssertionError),
              patch.object(cli, "_run_test", side_effect=change_next) as run):
            out, _ = self.atb("check", "--all", "--test", "--strict", "--json", expected=1)
        first, next_task = json.loads(out)["tasks"]
        self.assertTrue(first["ok"])
        self.assertIn("detached", next_task["error"])
        run.assert_called_once()

    def test_lazy_help_version_and_startup_modules(self):
        code = """import sys
from agent_taskboard import cli
try:
    cli.main(['--help'])
except SystemExit as exc:
    assert exc.code == 0
assert 'importlib.metadata' not in sys.modules
"""
        subprocess.run([sys.executable, "-c", code], check=True, stdout=subprocess.DEVNULL)
        for flag in ("--version", "-V"):
            out = subprocess.check_output([sys.executable, "-m", "agent_taskboard", flag], encoding="utf-8")
            self.assertEqual(out, f"atb {cli.get_version()}\n")
        counts = doctor._startup_modules()
        self.assertEqual([counts[k] for k in ("cli_parser", "mcp_server", "mcp_scan",
                                              "top_tui", "adapters_load")], [6, 3, 3, 10, 3])
        self.assertIs(counts["sqlite3_loaded"], False)

    def reports(self, *args, expected=1):
        github, _ = self.atb(*args, "--format", "github", expected=expected)
        sarif, _ = self.atb(*args, "--format", "sarif", expected=expected)
        return github, json.loads(sarif)["runs"][0]["results"]

    def test_lint_lines_on_bom_crlf_and_malformed_sheet(self):
        self.atb("init")
        source = [
            "+++", 'id = "T001"', 'title = "Task"', 'status = "todo"', "# scope",
            "allow = []", 'depends = ["T999"]', "+++", "", "```", "## Acceptance",
            "```", "## 验收", "", "- [ ] ", "atb check T098",
        ]
        path = self.tasks / "T001.md"
        path.write_bytes(("\ufeff" + "\r\n".join(source)).encode("utf-8"))
        (self.tasks / "T002.md").write_text("bad sheet", encoding="utf-8")
        github, results = self.reports("lint")
        for rule, number in (("empty-allow", 6), ("depends-missing", 7),
                             ("no-acceptance", 13), ("id-mismatch", 16), ("invalid-sheet", None)):
            item, = [r for r in results if r["ruleId"] == f"atb/lint/{rule}"]
            physical = item["locations"][0]["physicalLocation"]
            self.assertEqual(physical.get("region", {}).get("startLine"), number)
            annotation, = [line for line in github.splitlines() if f"atb lint ({rule})" in line]
            if number:
                self.assertIn(f"T001.md,line={number},", annotation)
            else:
                self.assertIn("T002.md,", annotation)
                self.assertNotIn("line=", annotation)
        self.assertIn("T001.md,line=13,", self.reports("lint", "T001")[0])
        payload = json.loads(self.atb("lint", "--json", expected=1)[0])
        for f in payload["findings"]:
            self.assertEqual(set(f), {"id", "level", "rule", "message"})

    def test_lint_invalid_title_and_absent_heading(self):
        self.atb("init")
        path = self.save(sheet.Sheet("T001", "Title", "todo", allow=["src/**"]))
        text = path.read_text(encoding="utf-8")
        github, results = self.reports("lint", expected=0)
        self.assertNotIn("line=", github)
        self.assertNotIn("region", results[0]["locations"][0]["physicalLocation"])
        path.write_text(text.replace('title = "Title"', 'title = 42'), encoding="utf-8")
        github, results = self.reports("lint")
        self.assertIn("T001.md,line=3,", github)
        self.assertEqual(results[0]["locations"][0]["physicalLocation"]["region"]["startLine"], 3)
        for args in (("lint", "T001"), ("check", "T001", "--strict")):
            github, results = self.reports(*args, expected=2)
            self.assertIn("file=.taskboard/tasks/T001.md,line=3,", github)
            location = results[0]["locations"][0]["physicalLocation"]
            self.assertEqual(location["artifactLocation"]["uri"], ".taskboard/tasks/T001.md")
            self.assertEqual(location["region"], {"startLine": 3})

    def test_git_c_escapes_and_literal_dotted_components(self):
        from agent_taskboard import ci_format

        self.assertEqual(gitops._unquote_git_path(r'"b/\344\270\255\"\\\t\n\r\b\f\v\a"'),
                         'b/中"\\\t\n\r\b\f\v\a')
        for name in ("../file", "a/../file", "/abs", "C:/file", "a\0b", "a\nb"):
            self.assertIsNone(ci_format._safe_rel_path(name))
        paths = ['a"b/README.md', "a../README.md"]
        for name in paths:
            self.assertEqual(ci_format._safe_rel_path(name), name)
        if os.name == "nt":
            return  # These literal names cannot be created on Windows.
        for name in paths:
            path = self.repo / name
            path.parent.mkdir()
            path.write_text("one\ntwo\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "inputs")
        self.atb("init")
        task, tree = self.checkout()
        task.allow = ["src/**"]
        self.save(task)
        for name in paths:
            (tree / name).write_text("one\nchanged\n", encoding="utf-8")
        self.git("-C", str(tree), "commit", "-qam", "updates")
        for target in ("T001", "--all"):
            github, results = self.reports("check", target)
            for name in paths:
                self.assertIn(f"file={name},line=2,", github)
            locations = [r["locations"][0]["physicalLocation"] for r in results]
            self.assertEqual({loc["artifactLocation"]["uri"]: loc["region"]["startLine"] for loc in locations},
                             {"a%22b/README.md": 2, "a../README.md": 2})

    def test_missing_base_location_for_batch_only_in_ci_formats(self):
        self.atb("init")
        task = sheet.Sheet("T001", "Missing", "doing", branch="topic")
        self.save(task)
        line = sheet.dump(task).splitlines().index('base = ""') + 1
        github, results = self.reports("check", "--all", "--strict")
        self.assertIn(f"T001.md,line={line},", github)
        location = results[0]["locations"][0]["physicalLocation"]
        self.assertEqual(location["region"]["startLine"], line)
        self.assertNotIn("line", json.loads(self.atb("check", "--all", "--json")[0])["skipped"][0])

    def test_check_real_lines_single_batch_dirty_and_missing_locations(self):
        for name in ("denied.txt", "other file.txt", "gone.txt", "binary.dat", "deletion.txt"):
            (self.repo / name).write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
        (self.repo / "before.txt").write_text("renamed file\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "tracked inputs")
        self.atb("init")
        task, tree = self.checkout()
        task.deny = ["denied.txt"]
        task.allow = ["src/**"]
        self.save(task)
        (tree / "denied.txt").write_text("one\ntwo\nchanged\nfour\n", encoding="utf-8")
        (tree / "other file.txt").write_text("one\ntwo\nthree\nchanged\n", encoding="utf-8")
        (tree / "deletion.txt").write_text("one\nthree\nfour\n", encoding="utf-8")
        (tree / "gone.txt").unlink()
        (tree / "binary.dat").write_bytes(b"\0\0")
        self.git("-C", str(tree), "mv", "before.txt", "after.txt")
        self.git("-C", str(tree), "commit", "-qam", "changes")
        for target in ("T001", "--all"):
            with patch.object(gitops, "line_diff", wraps=gitops.line_diff) as probe:
                github, results = self.reports("check", target)
                self.assertEqual(probe.call_count, 2)  # One per format, not per file.
            self.assertIn("file=denied.txt,line=3,", github)
            self.assertIn("file=other file.txt,line=4,", github)
            locations = [r["locations"][0]["physicalLocation"] for r in results]
            self.assertEqual({loc["artifactLocation"]["uri"]: loc.get("region") for loc in locations},
                             {"denied.txt": {"startLine": 3}, "other%20file.txt": {"startLine": 4},
                              "gone.txt": None, "binary.dat": None, "deletion.txt": None,
                              "before.txt": None, "after.txt": None})
        with patch.object(gitops, "line_diff", side_effect=AssertionError):
            data = json.loads(self.atb("check", "T001", "--json", expected=1)[0])
            self.assertEqual(data["denied"], ["denied.txt"])
            self.assertTrue(all(isinstance(p, str) for p in data["outside"]))
        (tree / "denied.txt").write_text("one\nnew\nthree\nfour\n", encoding="utf-8")
        (tree / "untracked").touch()
        github, _ = self.reports("check", "--all", "--strict")
        self.assertIn("file=denied.txt,line=2,", github)
        self.assertIn("file=untracked,title=", github)
        with patch.object(gitops, "unique_merge_base", return_value=None):
            self.assertNotIn("line=", self.reports("check", "T001")[0])

    def test_quickstart_and_removal_commands(self):
        for suffix in (".md", ".zh-CN.md"):
            readme = (ROOT / ("README" + suffix)).read_text(encoding="utf-8")
            for token in ('test = ""', "sessions = false", "atb init --detect",
                          "atb mcp --install claude --scan-only --apply",
                          "atb mcp --uninstall claude --scan-only --apply"):
                self.assertIn(token, readme)
            self.assertNotIn("atb mcp --uninstall claude --apply", readme)
            self.assertLess(readme.index("- [ ] "), readme.index("atb start T001"))
            for name in ("guide", "recipes"):
                self.assertIn("atb init --detect", (ROOT / "docs" / (name + suffix)).read_text(encoding="utf-8"))
