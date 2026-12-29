"""Iteration 29 regressions on disposable repositories and isolated processes."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import tracemalloc
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from agent_taskboard import (
    adapters, cache, ci_format, cli, config, diffview, doctor, export, gitops,
    history, live, mcp_install, sessions, sheet, standup, stats, usage, workspace,
)
from agent_taskboard.adapters.base import Session, SessionEvent
from agent_taskboard.errors import AtbError

SRC = Path(__file__).resolve().parents[1] / "src"


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.base / "sample repo"
        self.repo.mkdir()
        self.enterContext(contextlib.chdir(self.repo))
        env = gitops.worktree_env()
        for key in ("ATB_LANG", "LC_MESSAGES", "LC_ALL", "ATB_NO_SESSIONS"):
            env.pop(key, None)
        env.update(HOME=str(self.base), LANG="en_US.UTF-8", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.org")
        self.git("commit", "--allow-empty", "-qm", "initial")
        self.tip = self.git("rev-parse", "HEAD")
        self.cfg = config.Config(repo_root=self.repo, target="main", test="")
        self.toml = self.repo / ".taskboard/config.toml"

    def git(self, *args):
        return subprocess.run(["git", *args], capture_output=True, check=True,
                              encoding="utf-8").stdout.strip()

    def atb(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, expected, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_no_cwd_branch_collision_across_readers(self):
        task = sheet.Sheet("T001", "Example", "doing", branch="topic", base=self.tip)
        self.git("branch", task.branch)
        now = datetime.now(timezone.utc)
        os.environ["ATB_ANTIGRAVITY_DIR"] = str(self.base)
        other = self.base / "scratch/other/repo"
        other.mkdir(parents=True)
        plain = other / "README.md"
        plain.touch()
        path = other / ("my file#2.md" if os.name == "nt" else "my file?1#2.md")
        path.touch()
        local = self.repo / "README.md"
        local.touch()
        hosts = "/etc/hosts" if Path("/etc/hosts").is_file() and os.name != "nt" else plain.as_posix()
        parent, name = hosts.rsplit("/", 1)
        nested = f"cat {hosts}"
        for _ in range(6):
            nested = "sh -c " + json.dumps(nested)
        foreign = (
            (f"cat {plain}", plain),
            (f'read "{path}"', path), (f"read '{path}'", path),
            (f"sh -c 'cat {plain}'", plain), (f'bash -lc "cat {plain}"', plain),
            (f'bash -lc "cat \'{path}\'"', path),
            (f'sh -c "/bin/cat {hosts}"', hosts),
            (rf'bash -lc "cat \"{hosts}\""', hosts),
            (f'sh -c "cat <{hosts}"', hosts),
            (f'sh -c "cat >{hosts}"', hosts),
            (f"sh -c 'cmd --file={hosts}'", hosts),
            (f"""sh -c 'cat "{parent}"/{name}'""", hosts),
            (f"""sh -c 'cat {hosts[:-2]}""{hosts[-2:]}'""", hosts),
            (rf'bash -lc "cat \"{parent}\"/{name}"', hosts),
            (f"""sh -c 'p={hosts}; cat "$p"'""", hosts),
            (f"""sh -c 'p={hosts[:-2]}""{hosts[-2:]}; cat "$p"'""", hosts),
            (f"sh -c 'p={hosts} env'", hosts),
            (f"sh -c 'p={hosts} /bin/true'", hosts),
            (f"exec_command cmd=p={hosts} env", hosts),
            (f'exec_command cmd=p="{hosts}"; cat "$p"', hosts),
            (f'exec_command cmd=p={hosts}; cat "$p"', hosts),
            (f'exec_command cmd="p={hosts} env"', hosts),
            (f"file://{hosts}#L1" if hosts.startswith("/") else f"file:///{hosts}#L1", hosts),
            (f"file://{hosts}?line=1" if hosts.startswith("/") else f"file:///{hosts}?line=1", hosts),
            (f"{hosts}#L1", hosts),
            (f"{hosts}?line=1", hosts),
            (nested, hosts),
        )
        for evidence, expected in foreign:
            paths = list(sessions._evidence_paths(evidence))
            if evidence.startswith('sh -c "/bin/cat '):
                self.assertEqual(paths, [f"/bin/cat {hosts}", hosts])
            elif evidence.startswith(("sh -c 'p=", "exec_command cmd=")):
                self.assertIn(str(expected), paths, evidence)
            elif evidence.endswith(("#L1", "?line=1")) and not evidence.startswith("file://"):
                self.assertEqual(paths, [evidence], evidence)
            else:
                self.assertEqual(paths, [str(expected)], evidence)
            if not evidence.endswith((" env'", " env", ' env"', "#L1", "?line=1")):
                self.assertIn(str(expected), sessions._evidence_paths(evidence, for_match=True), evidence)
        from urllib.parse import quote as urlquote
        from agent_taskboard.adapters import antigravity as agy_adapter
        from agent_taskboard.adapters import base as adapter_base

        def _pb_bytes(field_no: int, data: bytes) -> bytes:
            tag = (field_no << 3) | 2
            out = bytearray([tag])
            n = len(data)
            while True:
                byte = n & 0x7F
                n >>= 7
                out.append(byte | (0x80 if n else 0))
                if not n:
                    break
            return bytes(out) + data

        for uri_suffix in ("", "#L1", "?line=1"):
            raw_uri = (f"file://{hosts}" if hosts.startswith("/") else f"file:///{hosts}") + uri_suffix
            cleaned = agy_adapter._clean_text(raw_uri)
            self.assertEqual(cleaned, hosts, raw_uri)
            no_branch_sess = Session(
                "antigravity", "agy-uri", branch="", started_at=now, last_active_at=now,
                usage={"total": 42}, events=[SessionEvent(now, cleaned, {"total": 42})],
            )
            self.assertTrue(sessions.has_off_repo_evidence(no_branch_sess, [self.repo]))
            self.assertEqual(
                sessions.segment_session(
                    no_branch_sess, [], {}, {task.id: (0, None)}, {task.id},
                    allowed_roots=[self.repo],
                ),
                [],
            )
        # Native protobuf structured path containing spaces + URI fragment.
        spaced_uri = "file://" + ("/" if not path.as_posix().startswith("/") else "") + urlquote(path.as_posix()) + "#L1"
        tool_msg = _pb_bytes(2, b"view_file") + _pb_bytes(3, json.dumps({"TargetFile": spaced_uri}).encode("utf-8"))
        _, pb_evidence = agy_adapter._step_info(_pb_bytes(4, tool_msg))
        self.assertEqual(list(sessions._evidence_paths(pb_evidence)), [path.as_posix()])
        self.assertEqual(
            agy_adapter._clean_text("file:///C%3A/My%20Repo/my%20file%232.md#L1"),
            "C:/My Repo/my file#2.md",
        )
        pb_sess = Session(
            "antigravity", "agy-spaced", branch="", started_at=now, last_active_at=now,
            usage={"total": 42}, events=[SessionEvent(now, pb_evidence, {"total": 42})],
        )
        self.assertTrue(sessions.has_off_repo_evidence(pb_sess, [self.repo]))
        self.assertEqual(
            sessions.segment_session(pb_sess, [], {}, {task.id: (0, None)}, {task.id}, allowed_roots=[self.repo]),
            [],
        )
        # Nested double-quoted & standalone CommandLine file:// URI with spaces (incl. LOCALHOST / FILE:// / && / &).
        localhost_uri = spaced_uri.replace("file:///", "file://LOCALHOST/", 1)
        upper_uri = "FILE://" + spaced_uri[7:]
        upper_host_no_frag = localhost_uri.replace("file://LOCALHOST/", "FILE://LocalHost/", 1).removesuffix("#L1")
        for cmd_payload in (
            f'sh -c "open {spaced_uri}"',
            spaced_uri,
            f'sh -c "open {localhost_uri}"',
            localhost_uri,
            upper_uri,
            f"open {upper_host_no_frag}&&echo hi",
            f"open {upper_host_no_frag}&",
        ):
            cmd_tool = _pb_bytes(2, b"run_command") + _pb_bytes(3, json.dumps({"CommandLine": cmd_payload}).encode("utf-8"))
            _, cmd_ev = agy_adapter._step_info(_pb_bytes(4, cmd_tool))
            self.assertEqual(list(sessions._evidence_paths(cmd_ev)), [path.as_posix()], cmd_payload)
            for branch_val in ("", "topic"):
                cmd_sess = Session(
                    "antigravity", "agy-cmd-uri", branch=branch_val, started_at=now, last_active_at=now,
                    usage={"total": 42}, events=[SessionEvent(now, cmd_ev, {"total": 42})],
                )
                self.assertTrue(sessions.has_off_repo_evidence(cmd_sess, [self.repo]), (cmd_payload, branch_val))
                self.assertIsNone(
                    sessions.map_session_to_task(cmd_sess, [], {"topic": task.id}, repo_root=self.repo),
                    (cmd_payload, branch_val),
                )
                self.assertEqual(
                    sessions.segment_session(
                        cmd_sess, [], {"topic": task.id}, {task.id: (0, None)}, {task.id},
                        allowed_roots=[self.repo],
                    ),
                    [],
                    (cmd_payload, branch_val),
                )
                self.assertEqual(
                    usage.task_usage(self.repo, self.cfg, [task], usage_sessions=[cmd_sess]),
                    {},
                    (cmd_payload, branch_val),
                )
                with (patch.object(sessions, "collect_sessions", return_value=([cmd_sess], [])),
                      patch.object(cache, "open_cache", return_value=None)):
                    self.assertEqual(list(cli._session_activity_by_task(self.cfg, self.repo, [task])), [])
                    self.assertEqual(list(live.linked_activity(self.cfg, [task])), [])
                    rec, = export.build_export(self.repo, self.cfg, [task])["tasks"]
                    self.assertEqual(rec["sessions"], [])
        # Filenames containing spaces and '&' (with or without preceding space) stay exact singletons.
        for amp_name in ("App Cleaner & Uninstaller.md", "App&Cleaner Pro.md"):
            amp_path = other / amp_name
            amp_path.touch()
            amp_uri = "file://" + ("/" if not amp_path.as_posix().startswith("/") else "") + urlquote(amp_path.as_posix()) + "#L1"
            amp_tool = _pb_bytes(2, b"view_file") + _pb_bytes(3, json.dumps({"TargetFile": amp_uri}).encode("utf-8"))
            _, amp_pb_ev = agy_adapter._step_info(_pb_bytes(4, amp_tool))
            self.assertEqual(list(sessions._evidence_paths(amp_pb_ev)), [amp_path.as_posix()], amp_name)
            self.assertEqual(
                list(sessions._evidence_paths(adapter_base.evidence_text("read_file", {"file_path": str(amp_path)}))),
                [str(amp_path)],
                amp_name,
            )
            self.assertEqual(
                list(sessions._evidence_paths(f'exec_command cmd=p="{amp_path}"; cat "$p"')),
                [str(amp_path)],
                amp_name,
            )
            if os.name != "nt":
                esc_uri = (
                    "FILE://LocalHost"
                    + urlquote(amp_path.as_posix(), safe="/&").replace("&", r"\&")
                )
                esc_cmd = f"open {esc_uri}&&echo hi"
                esc_tool = _pb_bytes(2, b"run_command") + _pb_bytes(3, json.dumps({"CommandLine": esc_cmd}).encode("utf-8"))
                _, esc_ev = agy_adapter._step_info(_pb_bytes(4, esc_tool))
                self.assertEqual(list(sessions._evidence_paths(esc_ev)), [str(amp_path)], esc_cmd)
                for branch_val in ("", "topic"):
                    esc_sess = Session(
                        "antigravity", "agy-esc-amp", branch=branch_val, started_at=now, last_active_at=now,
                        usage={"total": 42}, events=[SessionEvent(now, esc_ev, {"total": 42})],
                    )
                    self.assertTrue(sessions.has_off_repo_evidence(esc_sess, [self.repo]), (esc_cmd, branch_val))
                    self.assertEqual(
                        sessions.segment_session(
                            esc_sess, [], {"topic": task.id}, {task.id: (0, None)}, {task.id},
                            allowed_roots=[self.repo],
                        ),
                        [],
                    )
        # Parse cache version bump invalidates v4 cached unquoted evidence.
        self.assertGreaterEqual(cache.CACHE_VERSION, 5)
        cache_dir = self.base / "cache-v4-check"
        cache_dir.mkdir()
        stale_db = self.base / "stale.db"
        with patch.object(cache, "CACHE_VERSION", 4):
            old_cache = cache.ParseCache(cache_dir)
            meta = cache.encode_meta(session_id="stale")
            old_cache.put(
                "antigravity", stale_db, None, meta,
                events=[SessionEvent(now, f"view_file {path}")], stamp=[1],
            )
            old_cache.flush()
        current_cache = cache.ParseCache(cache_dir)
        self.assertIsNone(current_cache.get("antigravity", stale_db, None, stamp=[1]))
        # Malformed / IPv6 / root-only file URIs (incl. multi-param queries) emit zero phantom evidence.
        for empty_cmd in (
            "cat file://[::1/etc/hosts#L1",
            "open file://[::1]/",
            'open "file://[::1]/"',
            'open "file://[::1]/?a=1&b=2"',
            "cat file:////",
            'open "file:////?a=1&b=2"',
        ):
            bad_tool = _pb_bytes(2, b"run_command") + _pb_bytes(3, json.dumps({"CommandLine": empty_cmd}).encode("utf-8"))
            _, bad_ev = agy_adapter._step_info(_pb_bytes(4, bad_tool))
            self.assertEqual(list(sessions._evidence_paths(bad_ev)), [], empty_cmd)
        ipv6_local_uri = "file://[::1]" + ("" if local.as_posix().startswith("/") else "/") + urlquote(local.as_posix()) + "#L1"
        for root_prefix in ('"file://[::1]/"', '"file://[::1]/?a=1&b=2"', '"file:////?a=1&b=2"'):
            ipv6_tool = _pb_bytes(2, b"run_command") + _pb_bytes(
                3, json.dumps({"CommandLine": f"open {root_prefix} {ipv6_local_uri}"}).encode("utf-8")
            )
            _, ipv6_ev = agy_adapter._step_info(_pb_bytes(4, ipv6_tool))
            self.assertEqual(list(sessions._evidence_paths(ipv6_ev)), [local.as_posix()], root_prefix)
            ipv6_sess = Session(
                "antigravity", "agy-ipv6-local", branch="", started_at=now, last_active_at=now,
                usage={"total": 42}, events=[SessionEvent(now, ipv6_ev, {"total": 42})],
            )
            self.assertFalse(sessions.has_off_repo_evidence(ipv6_sess, [self.repo]), root_prefix)
            self.assertEqual(
                [s.task_id for s in sessions.segment_session(
                    ipv6_sess, [], {}, {task.id: (0, None)}, {task.id}, allowed_roots=[self.repo],
                )],
                [task.id],
                root_prefix,
            )
        # Structured path in adapters.base preserves spaces as a single token.
        base_ev = adapter_base.evidence_text("read_file", {"file_path": str(path)})
        self.assertEqual(list(sessions._evidence_paths(base_ev)), [str(path)])
        if os.name != "nt" and Path("/opt/homebrew/bin").is_dir() and Path("/etc/hosts").is_file():
            trav = Session(
                "test", "trav", branch="topic", started_at=now, last_active_at=now,
                events=[SessionEvent(now, "cat /opt/homebrew/bin/../../../etc/hosts")],
            )
            self.assertTrue(sessions.has_off_repo_evidence(trav, [self.repo]))
        special = self.repo / path.name
        special.touch()
        controls = [f'read "{special}"']
        if os.name != "nt":
            controls.extend((f'/bin/cat "{local}"', f'cat "{local}" 2>/dev/null'))
            for interp in ("/opt/homebrew/bin/python3.14", "/usr/local/bin/python3", "/usr/bin/python3"):
                if os.path.isfile(interp) and os.access(interp, os.X_OK):
                    controls.append(f'{interp} "{local}"')
        else:
            controls.append(f'"{os.environ["SystemRoot"]}\\System32\\cmd.exe" /c type "{local}"')
        cases = [(evidence, None) for evidence, _ in foreign]
        cases.extend((evidence, task.id) for evidence in controls)
        for evidence, mapped in cases:
            with self.subTest(evidence=evidence):
                event = SessionEvent(now, evidence, {"total": 42})
                session = Session("test", "id", branch="topic", started_at=now, last_active_at=now,
                                  usage={"total": 42}, events=[event])
                ids = [mapped] if mapped else []
                self.assertEqual(sessions.has_off_repo_evidence(session, [self.repo]), not mapped)
                self.assertEqual(sessions.map_session_to_task(
                    session, [], {"topic": task.id}, repo_root=self.repo), mapped)
                segments = sessions.segment_session(
                    session, [], {"topic": task.id}, {task.id: (0, None)}, {task.id},
                    allowed_roots=[self.repo])
                self.assertEqual([s.task_id for s in segments], ids)
                totals = usage.task_usage(self.repo, self.cfg, [task], usage_sessions=[session])
                self.assertEqual({k: v["total"] for k, v in totals.items()}, {mapped: 42} if mapped else {})
                with (patch.object(sessions, "collect_sessions", return_value=([session], [])),
                      patch.object(cache, "open_cache", return_value=None)):
                    self.assertEqual(list(cli._session_activity_by_task(self.cfg, self.repo, [task])), ids)
                    self.assertEqual(list(live.linked_activity(self.cfg, [task])), ids)
                    record, = export.build_export(self.repo, self.cfg, [task])["tasks"]
                    self.assertEqual([s["id"] for s in record["sessions"]], ["id"] if mapped else [])
        ignored = sessions.ignored_evidence_roots([self.base / "scratch/local"])
        self.assertIn(self.base / "brain", ignored)
        self.assertNotIn(self.base, ignored)
        self.assertNotIn(self.base / "brain", sessions.ignored_evidence_roots([self.base / "brain/local"]))
        self.assertIn(self.base, sessions.ignored_evidence_roots([self.base.parent]))
        if os.name != "nt":
            binary = Path("/bin").resolve()
            self.assertIn(binary, ignored)
            self.assertNotIn(binary, sessions.ignored_evidence_roots([binary / "local"]))
        self.assertEqual(list(sessions._evidence_paths('"C:/a b/?#file"')), ["C:/a b/?#file"])

    def test_tag_collisions_on_both_sides(self):
        self.git("switch", "-qc", "topic")
        Path("change").write_text("task\n", encoding="utf-8")
        self.git("add", "change")
        self.git("commit", "-qm", "new file")
        self.git("switch", "-q", "main")
        self.git("tag", "topic", self.tip)
        self.git("tag", "main", self.tip)
        task = sheet.Sheet("T001", "Demo", "review", branch="topic", base=self.tip)
        diff = diffview.task_diff(self.repo, self.cfg, task)
        self.assertEqual(diff["base"], "main")
        files = diff["files"]
        self.assertEqual([f["path"] for f in files], ["change"])
        self.git("merge", "--no-ff", "-qm", "Merge topic (T001: Demo)", "refs/heads/topic")
        sha = self.git("rev-parse", "HEAD")
        event, = history._merge_events(self.repo, self.cfg, task.id, task.branch)
        self.assertTrue(sha.startswith(event["commit"]))
        self.cfg.sessions = False
        row, = export.build_export(self.repo, self.cfg, [task])["tasks"]
        self.assertEqual(row["merge_commit"], sha)
        self.assertEqual(diffview.task_diff(self.repo, self.cfg, task)["files"], [])

    def test_custom_merge_squash_and_reused_branches(self):
        self.cfg.merge_message = "Ship {branch} - {title}"
        old = datetime.now(timezone.utc) - timedelta(days=10)
        tasks = [sheet.Sheet(f"T{i:03}", "Demo", "done", created=old, branch=branch)
                 for i, branch in enumerate(("custom", "two", "three", "same", "same", "six"), 1)]
        expected = {}
        for item, subject in zip(tasks, ("Ship custom - Demo", "feat(T002): API", "Docs (#42 / T003)")):
            self.git("commit", "--allow-empty", "-qm", subject)
            expected[item.id] = self.git("rev-parse", "HEAD")
        for subject in ("add T006", "Ship same - Demo", "feat(T0060): other", "fix(X-T006): other", "T004 and T005"):
            self.git("commit", "--allow-empty", "-qm", subject)
        self.git("switch", "-qc", "same")
        self.git("commit", "--allow-empty", "-qm", "topic work")
        self.git("switch", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "Merge branch 'same'", "same")
        self.assertEqual(export._merge_map(self.repo, self.cfg, tasks), expected)
        shipped = standup.collect_standup(self.repo, self.cfg, tasks, since="1d")["shipped"]
        self.assertEqual({row["id"] for row in shipped}, set(expected))

    def test_merge_markers_exclude_prose_types_and_destinations(self):
        self.cfg.merge_message = "Ship {branch} - {title}"
        self.cfg.sessions = False
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=10)
        tasks = [sheet.Sheet(tid, "Demo", "done", branch=branch, created=old) for tid, branch in (
            ("ZZ001", "custom"), ("ZZ002", "two"), ("fix", "same"), ("main", "same"),
            ("ZZ003", "fix"), ("two", "unrelated-two"), ("same", "unrelated-same"),
        )]
        for subject, expected, parents in (
            ("Ship custom - Demo", "ZZ001", "a"),
            ("feat(ZZ002): API", "ZZ002", "a"), ("fix(ZZ002): API", "ZZ002", "a"),
            ("Docs (#42 / ZZ002)", "ZZ002", "a"), ("[ZZ002] API", "ZZ002", "a"),
            ("squash branch 'ZZ002'", "ZZ002", "a"), ("merge ZZ002", "ZZ002", "a"),
            ("add ZZ002", None, "a"), ("refs ZZ002", None, "a"),
            ("docs: refs task ZZ002", None, "a"), ("ZZ002 is still blocked", None, "a"),
            ("fix: typo in README", None, "a"), ("fix(ZZ002): [ZZ001]", None, "a"),
            ("Merge branch 'same'", None, "a b"), ("Merge branch 'other' into main", None, "a b"),
            ("Merge branch 'two' into main", "ZZ002", "a b"),
            ("Merge remote-tracking branch 'two'", "ZZ002", "a b"),
            ("Merge pull request #5 from owner/two", "ZZ002", "a b"),
            ("Merge 'two'", "ZZ002", "a b"),
            ("Merge 'two' (ZZ001: summary)", "ZZ001", "a b"),
            ("Merge 'same' [ZZ002]", "ZZ002", "a b"),
            ("Merge 'other' (ZZ002) [ZZ001]", None, "a b"),
            ("docs: still blocked (ZZ002 is a dependency)", None, "a"),
            ("docs: update (main branch)", None, "a"),
            ("docs: refs [ZZ002 is a dependency]", None, "a"),
            ("docs: refs (ZZ002 / main)", None, "a"),
            ("docs: refs (ZZ002: incomplete", None, "a"),
            ("docs: refs (#42 / ZZ002 #43)", None, "a"),
            ("docs: refs ( ZZ002 )", "ZZ002", "a"),
            ("docs: refs [ ZZ002 ]", "ZZ002", "a"),
            ("docs: refs (#42, ZZ002)", "ZZ002", "a"),
            ("docs: refs (#42; ZZ002)", "ZZ002", "a"),
            ("docs: refs (ZZ002 / #42)", "ZZ002", "a"),
            ("docs: refs (ZZ002 #42)", "ZZ002", "a"),
            ("docs: refs [#42 / ZZ002]", "ZZ002", "a"),
            ("feat(ZZ002)!: change", "ZZ002", "a"),
            ("[ZZ002]: change", "ZZ002", "a"),
            ("Merge two", "ZZ002", "a b"),
            ("Merge two into main", "ZZ002", "a b"),
            ("Merge ZZ002: summary", "ZZ002", "a"),
            ("Merge ZZ002: summary", None, "a b"),
            ("Merge branch 'two'", "ZZ002", "a b"),
            ("Merge branch 'fix'", "ZZ003", "a b"),
            ("Merge branch 'fix' (#42 / ZZ002) into main", "ZZ002", "a b"),
            ("Merge branch 'two' (unrelated note)", "ZZ002", "a b"),
            ("Merge branch 'two' (unknown)", "ZZ002", "a b"),
            ("Merge branch 'two' (ZZ001) [ZZ002]", None, "a b"),
        ):
            line = f"sha\t{now.isoformat()}\t{parents}\t{subject}"
            with (self.subTest(subject=subject), patch.object(gitops, "log_lines", return_value=[line]),
                  patch.object(export, "_branch_heads", return_value={})):
                rows = export.build_export(self.repo, self.cfg, tasks)["tasks"]
                self.assertEqual({r["id"]: r["merge_commit"] for r in rows if r["merged"]},
                                 {expected: "sha"} if expected else {})
                shipped = standup.collect_standup(self.repo, self.cfg, tasks, since="1d", now=now)["shipped"]
                self.assertEqual({r["id"] for r in shipped}, {expected} if expected else set())

    def test_init_warns_without_local_default(self):
        self.git("update-ref", "refs/remotes/origin/main", self.tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("branch", "-m", "feature/demo")
        out, err = self.atb("init", "--json")
        self.assertEqual(json.loads(out)["target"], "feature/demo")
        for part in ("warning", "origin/HEAD", "origin/main", "--target main", ".taskboard/config.toml"):
            self.assertIn(part, err)
        self.assertNotRegex(err, r"[\u3400-\u9fff\uff00-\uffef]")
        self.toml.unlink()
        with patch.dict(os.environ, LANG="C"):
            _, legacy = self.atb("init", "--json")
            self.assertIn("warning", legacy)
            self.assertIn("警告", legacy)
        self.toml.unlink()
        explicit, err = self.atb("init", "--target", "feature/demo", "--json")
        self.assertEqual(json.loads(out).keys(), json.loads(explicit).keys())
        self.assertNotIn("warning", err)

    def test_first_init_and_reinit_preserve_user_settings(self):
        self.git("update-ref", "refs/remotes/origin/main", self.tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("switch", "-qc", "feature/demo")
        out, err = self.atb("init", "--lang", "en", "--json")
        self.assertEqual(json.loads(out)["target"], "feature/demo")
        for part in ("warning", "feature/demo", "origin/HEAD", "--target main", ".taskboard/config.toml"):
            self.assertIn(part, err)
        self.assertNotIn("警告", err)
        self.assertEqual(config.load_config(self.repo).lang, "en")
        text = self.toml.read_text(encoding="utf-8").replace(
            'lang = "en"', '"lang" = "en" # board\n[custom]\nlang = "private"')
        self.toml.write_text(text, encoding="utf-8")
        before = self.toml.read_bytes()
        with patch.object(config, "detect_test_command", side_effect=AssertionError):
            self.atb("init")
            self.assertEqual(self.toml.read_bytes(), before)
            self.atb("init", "--lang", "zh")
        self.assertEqual(self.toml.read_bytes(), before.replace(b'"en"', b'"zh"'))
        with patch.object(config, "detect_test_command", return_value=("pytest", "python-pytest")):
            out, _ = self.atb("init", "--json")
            self.assertEqual(json.loads(out)["detected_stack"], "python-pytest")
        self.toml.unlink()
        _, err = self.atb("init", "--target", "main", "--lang", "zh")
        self.assertNotIn("origin/HEAD", err)
        self.assertEqual(config.load_config(self.repo).target, "main")
        self.assertEqual(config.load_config(self.repo).lang, "zh")

    def test_locale_precedence_and_dispatch(self):
        self.atb("init")
        self.assertEqual(config.load_config(self.repo).lang, "")
        self.atb("new", "Translate", "--agent", "dev")
        for flags in ((), ("--lang", "en")):
            self.assertIn("atb prompt T001 --lang en", self.atb("dispatch", *flags)[0])
        os.environ.update(LANG="zh_CN.UTF-8", LC_ALL="en_US.UTF-8")
        self.assertEqual(config.resolve_lang(), "en")
        self.assertEqual(config.resolve_lang(cfg=config.Config(lang="zh")), "zh")
        self.atb("init", "--lang", "zh")
        self.assertEqual(config.resolve_lang(cfg=config.load_config(self.repo)), "zh")
        os.environ["ATB_LANG"] = "en"
        self.assertIn("atb prompt T001 --lang en", self.atb("dispatch")[0])
        self.assertIn("全程中文", self.atb("dispatch", "--lang", "zh")[0])

    def test_locale_inheritance_without_overrides(self):
        self.atb("init")
        self.atb("new", "Translate", "--agent", "dev")
        self.atb("start", "T001")
        for locale in ("en_US.UTF-8", "zh_CN.UTF-8", "C", "C.UTF-8"):
            with self.subTest(locale=locale), patch.dict(os.environ, LANG=locale):
                os.environ.pop("ATB_LANG", None)
                english = locale == "en_US.UTF-8"
                self.assertEqual(config.resolve_lang(), "en" if english else "zh")
                self.assertEqual(config.resolve_lang(default=""), "en" if english else "")
                self.assertEqual(config.resolve_lang(default="en"), "en")
                self.assertIn("STATUS", self.atb("status")[0])
                if english:
                    for args in (("dispatch",), ("prompt", "T001"), ("status",), ("stats",),
                                 ("pr", "T001"), ("next",)):
                        out, err = self.atb(*args)
                        self.assertNotRegex(out + err, r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]")
                else:
                    dispatch = self.atb("dispatch")[0]
                    self.assertIn("全程中文", dispatch)
                    self.assertIn("atb prompt T001 --lang zh", dispatch)
                os.environ["ATB_LANG"] = ""
                self.assertEqual(config.resolve_lang(), "zh")
                self.assertEqual(config.resolve_lang(default=""), "")
        os.environ.update(LANG="en_US.UTF-8", LC_MESSAGES="zh_CN.UTF-8")
        self.assertEqual(config.resolve_lang(), "zh")
        os.environ["LC_ALL"] = "en_US.UTF-8"
        self.assertEqual(config.resolve_lang(), "en")

    def test_chinese_dispatch_preserves_overrides(self):
        self.atb("init", "--lang", "en")
        for i, status in enumerate(("todo", "doing", "rework"), 1):
            task = sheet.Sheet(f"T00{i}", "Demo", status, agent="dev")
            (self.toml.parent / "tasks" / f"{task.id}.md").write_text(sheet.dump(task), encoding="utf-8")
        explicit = self.atb("dispatch", "--lang", "zh")[0]
        with patch.dict(os.environ, ATB_LANG="zh"):
            inherited = self.atb("dispatch")[0]
        for i in range(1, 4):
            for text in (explicit, inherited):
                self.assertIn(f"atb prompt T00{i} --lang zh", text)
        self.atb("init", "--lang", "zh")
        self.assertNotIn("--lang zh", self.atb("dispatch")[0])
        self.assertIn("--lang zh", self.atb("dispatch", "--lang", "zh")[0])

    def test_check_shell_hint_uses_resolved_language(self):
        self.atb("init", "--test", "missing-atb29 && next")
        self.atb("new", "Check", "--agent", "dev")
        self.atb("start", "T001")
        for locale, flags, english in (("en_US.UTF-8", (), True),
                                       ("en_US.UTF-8", ("--lang", "zh"), False),
                                       ("zh_CN.UTF-8", ("--lang", "en", "--isolate-home"), True)):
            with self.subTest(flags=flags), patch.dict(os.environ, LANG=locale):
                output, _ = self.atb("check", "T001", "--test", "--json", *flags, expected=1)
                diagnostic = json.loads(output)["test"]["output"]
                self.assertEqual("Tests run without a shell" in diagnostic, english)
                self.assertEqual("测试命令直接执行" in diagnostic, not english)
                if english:
                    self.assertTrue(diagnostic.startswith("command not found: missing-atb29\n"))
                    self.assertNotRegex(diagnostic, r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]")
                else:
                    self.assertTrue(diagnostic.startswith("找不到命令：missing-atb29\n"))
                    self.assertNotIn("command not found", diagnostic)

    def test_persisted_history_trims_only_complete_utf8_characters(self):
        self.toml.parent.mkdir()
        for text, expected in (("测" * 350000, "测" * 1365),
                               ("🚀" * 300000, "🚀" * 1024),
                               ("🚀" * 300000 + "x", "🚀" * 1023 + "x")):
            cli._append_run(self.repo, "T001", "test", {"exit_code": 0, "duration": 1, "output": text})
            saved = list(history.run_history(self.repo, "T001"))[-1]["output"]
            self.assertNotIn("\ufffd", saved)
            self.assertLessEqual(len(saved.encode("utf-8")), 4096)
            self.assertEqual(saved, expected)

    def test_worktree_identity(self):
        standalone = self.base / "standalone"
        admin = self.base / "worktrees/metadata"
        admin.parent.mkdir()
        self.git("init", "-q", "--separate-git-dir", str(admin), str(standalone))
        self.assertFalse(workspace._is_linked_worktree(standalone))
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked))
        self.assertTrue(workspace._is_linked_worktree(linked))
        alternate = self.base / "alt metadata"
        alternate.mkdir()
        (alternate / "commondir").write_text("../sample repo/.git\n", encoding="utf-8")
        # Git marks .git hidden on Windows; unlink before rewriting to avoid PermissionError.
        (linked / ".git").unlink()
        (linked / ".git").write_text("gitdir: ../alt metadata\n", encoding="utf-8")
        with patch.object(subprocess, "Popen", side_effect=AssertionError):
            self.assertFalse(workspace._is_linked_worktree(linked))
            (alternate / "HEAD").write_text(self.tip + "\n", encoding="utf-8")
            (alternate / "gitdir").write_text("../linked/.git\n", encoding="utf-8")
            self.assertTrue(workspace._is_linked_worktree(linked))
            self.assertFalse(workspace._is_linked_worktree(self.repo))

    def test_reject_corrupt_and_indirect_git_metadata(self):
        checkout = self.base / "checkout"
        checkout.mkdir()
        admin = self.base / "external admin"
        admin.mkdir()
        (admin / "gitdir").write_text("../checkout/.git\n", encoding="utf-8")
        (admin / "HEAD").write_text(self.tip + "\n", encoding="utf-8")
        docs = self.repo / "docs"
        docs.mkdir()
        common = admin / "commondir"
        common.write_text("../sample repo/.git\n", encoding="utf-8")
        dot = checkout / ".git"
        valid = f"gitdir: {admin}\r\n".encode("utf-8")
        for record in (valid + b"junk\n", valid + b"\0", valid + b"\n" * 4097, valid + b"\xff",
                       valid + b"\n", valid + b"\r\n", valid[:-1]):
            dot.write_bytes(record)
            self.assertFalse(workspace._is_linked_worktree(checkout))
        dot.write_bytes(valid)
        common.write_text("../sample repo/docs\n", encoding="utf-8")
        self.assertFalse(workspace._is_linked_worktree(checkout))
        (docs / "HEAD").write_text(self.tip + "\n", encoding="utf-8")
        self.assertFalse(workspace._is_linked_worktree(checkout))
        for record in (b"../missing\n", b"../sample repo/.git/HEAD\n", b"..\n\n",
                       b"..\r\n\r\n", b"..\r", b"..\0", b".." + b"/" * 4095):
            common.write_bytes(record)
            self.assertFalse(workspace._is_linked_worktree(checkout))
        common.write_bytes(b"../sample repo/.git\r\n")
        self.assertTrue(workspace._is_linked_worktree(checkout))
        for path in (dot, common):
            original = path.rename(path.with_suffix(".saved"))
            try:
                path.symlink_to(original)
            except OSError as exc:
                self.skipTest(f"symlink unavailable: {exc}")
            self.assertFalse(workspace._is_linked_worktree(checkout))
            path.unlink()
            original.rename(path)

    def test_mcp_command_preview_and_apply(self):
        for client, command in (("generic", "/home/my venv/bin/atb"),
                                ("codex", r"C:\Program Files\atb.exe"),
                                ("opencode", r"C:\My Tools\atb.exe")):
            target = self.base / f"{client} config"
            args = ("mcp", "install", "--client", client, "--config", str(target), "--json")
            plan = json.loads(self.atb(*args, "--command", command, "--dry-run")[0])
            self.assertFalse(target.exists())
            entry = plan["entry"]["command"]
            self.assertEqual(entry[0] if isinstance(entry, list) else entry, command)
            self.assertIn(json.dumps(command), plan["preview"])
            self.atb(*args, "--command", command, "--apply")
            raw = target.read_text(encoding="utf-8")
            parser = tomllib.loads if client == "codex" else json.loads
            self.assertIn(json.dumps(command), json.dumps(parser(raw)))
        plan = json.loads(self.atb("mcp", "--install", "generic", "--config",
                                   str(self.base / "default.json"), "--json")[0])
        self.assertEqual(plan["entry"]["command"], "atb")

    def test_mcp_command_validation_and_client_alias(self):
        target = self.base / "claude.json"
        flags = ("--client", "claude-code", "--config", str(target), "--json")
        for value in ("", "   ", "a\nb", "a\rb", "a\tb", "a\0b", "a\x7fb", "\tatb"):
            with self.subTest(value=value):
                with self.assertRaises(AtbError):
                    mcp_install.validate_command(value)
                _, err = self.atb("mcp", "install", *flags, "--command", value, "--apply", expected=2)
                self.assertIn("--command", err)
                self.assertFalse(target.exists())
        self.assertEqual(json.loads(self.atb("mcp", "status", *flags)[0])["action"], "absent")
        self.assertFalse(target.exists())
        for command in (r"C:\Program Files\atb\atb.exe", "/Applications/My Tools/atb"):
            plan = json.loads(self.atb("mcp", "install", *flags, "--command", command, "--apply")[0])
            self.assertEqual(plan["client"], "claude")
            self.assertEqual(plan["entry"]["command"], command)
            before = target.read_bytes()
            self.assertEqual(json.loads(self.atb("mcp", "status", *flags)[0])["action"], "installed")
            self.atb("mcp", "status", *flags, "--apply", expected=2)
            self.assertEqual(target.read_bytes(), before)
            removed = json.loads(self.atb("mcp", "uninstall", *flags, "--apply")[0])
            self.assertEqual((removed["client"], removed["action"]), ("claude", "remove"))

    def test_cold_task_enumeration(self):
        self.atb("init")
        for tid in ("T10", "T2"):
            path = self.toml.parent / "tasks" / f"{tid}.md"
            path.write_text(sheet.dump(sheet.Sheet(tid, "Demo", "todo")), encoding="utf-8")
        code = """
import sys
from pathlib import Path
from agent_taskboard import cli
assert [task.id for task in cli._load_tasks(Path.cwd())] == ["T2", "T10"]
assert "agent_taskboard.completion" not in sys.modules
"""
        subprocess.run([sys.executable, "-W", "error::ResourceWarning", "-c", code],
                       env={**os.environ, "PYTHONPATH": str(SRC)}, check=True)


class LightweightTests(unittest.TestCase):
    def test_shell_words_join_adjacent_segments_and_preserve_escapes(self):
        for evidence, expected in (
            (r'''cat '/etc'/ho""sts''', "/etc/hosts"),
            (r'cat /etc/ho\sts', "/etc/hosts"),
            (r'cat /other/repo/my\ file?1#2.md', "/other/repo/my file?1#2.md"),
            (r'cmd --file="/other/repo/my file?1#2.md"', "/other/repo/my file?1#2.md"),
            (r'exec_command cmd=p="/other/repo/my file?1#2.md"; cat "$p"', "/other/repo/my file?1#2.md"),
            (r'cat "C:\other repo\file.txt"', r"C:\other repo\file.txt"),
            (r'cat "\\server\share\my file.txt"', r"\\server\share\my file.txt"),
        ):
            with self.subTest(evidence=evidence):
                self.assertEqual(list(sessions._evidence_paths(evidence)), [expected])
                self.assertIn(expected, sessions._evidence_paths(evidence, for_match=True))
        nested = "cat /etc/hosts"
        for _ in range(12):
            nested = "sh -c " + json.dumps(nested)
        self.assertEqual(list(sessions._evidence_paths(nested)), ["/etc/hosts"])

    def test_shell_path_boundaries_and_escaped_payloads(self):
        for delimiter in "<>=:;|&(), \t'\"":
            for path in ("/etc/hosts", r"C:\repo\file", "~/repo/file"):
                with self.subTest(delimiter=delimiter, path=path):
                    evidence = "read" + delimiter + path
                    self.assertIn(os.path.expanduser(path), sessions._evidence_paths(evidence))
        for evidence in ('sh -c "/bin/cat /etc/hosts"', r'bash -lc "cat \"/etc/hosts\""',
                         'sh -c "cat </etc/hosts"'):
            self.assertEqual(sessions._worktree_hit(evidence, [(Path("/etc"), "T001")]), "T001")
        self.assertIn(r"C:\repo\file", sessions._evidence_paths(r'bash -lc "cat \"C:\\repo\\file\""'))

    def test_repeated_paths_copy_at_most_linear_input(self):
        # Count sliced characters instead of timing a busy CI host.
        class MeasuredText(str):
            copied = 0

            def __getitem__(self, key):
                value = super().__getitem__(key)
                if isinstance(key, slice):
                    self.copied += len(value)
                return value

        matchers = sessions._prepare_worktrees([(Path("/repo"), "T001")])
        for unit in ("/repo/file.py ", '"/repo/file.py" '):
            for size in (8000, 16000, 32000):
                evidence = MeasuredText(unit * size)
                self.assertEqual(sum(1 for _ in sessions._evidence_paths(evidence, for_match=True)), size)
                self.assertEqual(sessions._worktree_hit(evidence, matchers), "T001")
                self.assertLessEqual(evidence.copied, 2 * len(evidence))
        for size in (8000, 16000, 32000):
            chained = MeasuredText("a=" * size + "/repo/file.py")
            self.assertEqual(list(sessions._evidence_paths(chained, for_match=True)), ["/repo/file.py"])
            self.assertLessEqual(chained.copied, 2 * len(chained))

    def test_budget_punctuation(self):
        entries = [dict(agent="claude-code", tokens_per_day=1000, used_today=250, day_ratio=.25)]
        self.assertIn("- claude-code: today 250 / 1k", stats.render_budgets(entries, lang="en"))
        self.assertIn("- claude-code：今日", stats.render_budgets(entries, lang="zh"))

    def test_live_no_discovery_in_human_mode(self):
        with (patch.object(cache, "open_cache", side_effect=AssertionError),
              patch.object(adapters, "load_adapters", side_effect=AssertionError),
              patch.object(sessions, "collect_sessions", side_effect=AssertionError)):
            for setting, override in ((False, ""), (True, "1")):
                with patch.dict(os.environ, ATB_NO_SESSIONS=override):
                    self.assertEqual(live.linked_activity(config.Config(sessions=setting), []), {})

    def test_real_line_regions_only_and_id_parity(self):
        tid = sheet.validate_task_id("DEV-" + "9" * 90)
        for line in (23, None, 0, -1, True, "2", "4\n::error::"):
            item = dict(id=tid, rule="scope", level="error", message="Check", line=line)
            payload = {"findings": [item]}
            text = ci_format.render_lint_github(payload)
            self.assertIn(f"file=.taskboard/tasks/{tid}.md,", text)
            result, = json.loads(ci_format.render_lint_sarif(payload))["runs"][0]["results"]
            loc = result["locations"][0]["physicalLocation"]
            self.assertEqual("line=" in text, line == 23)
            self.assertEqual(loc.get("region"), {"startLine": 23} if line == 23 else None)
        check = {"id": tid, "denied": [{"path": "a.py", "line": 9}, {"path": "../x", "line": 7}]}
        self.assertIn("file=a.py,line=9,", ci_format.render_check_github(check))
        self.assertNotIn("line=7", ci_format.render_check_github(check))

    def test_direct_argv_and_shell_hint(self):
        for command in ("missing-atb29 && next", "FOO=1 missing-atb29", "missing-atb29 || other",
                        "missing-atb29; next", f'"{sys.executable}" -c "exit(127)" | next'):
            for lang, hint in (("en", "Tests run without a shell. Use a wrapper script or sh -c '...'."),
                               ("zh", "测试命令直接执行。请使用包装脚本或 sh -c '...'。")):
                result = cli._execute_test(command, Path.cwd(), 10, None, lang=lang)
                self.assertEqual(result["exit_code"], 127)
                self.assertEqual(result["output"].splitlines()[-1], hint)
                self.assertEqual(result["output"].count("sh -c"), 1)
                if lang == "en":
                    self.assertNotRegex(result["output"], r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]")
                else:
                    self.assertNotIn("command not found", result["output"])
        with patch.object(cli, "os", wraps=os) as platform:
            platform.name = "nt"
            for lang, prefix, hint in (
                ("en", "test executable not found in worktree: ./missing-atb29",
                 "Tests run without a shell. Use a wrapper script or sh -c '...'."),
                ("zh", "工作树中找不到测试可执行文件：./missing-atb29",
                 "测试命令直接执行。请使用包装脚本或 sh -c '...'。"),
            ):
                result = cli._execute_test("./missing-atb29 && next", Path.cwd(), 10, None, lang=lang)
                self.assertEqual(result["exit_code"], 127)
                self.assertEqual(result["output"].splitlines(), [prefix, hint])
                if lang == "en":
                    self.assertNotRegex(result["output"], r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]")
                else:
                    self.assertNotIn("test executable not found", result["output"])
        for command in ("missing-atb29", 'missing-atb29 "a;b"', r"missing-atb29 foo\;bar",
                        r"missing-atb29 foo\|bar"):
            self.assertNotIn("sh -c", cli._execute_test(command, Path.cwd(), 10, None)["output"])
        result = cli._execute_test(f'"{sys.executable}" -c "import sys; print(sys.argv[1])" &&',
                                   Path.cwd(), 10, None)
        self.assertEqual(result["output"], "&&\n")

    def test_windows_pipe_waits_for_data_and_closes_on_eof(self):
        proc = Mock(returncode=None, stderr=None)
        proc.stdout = io.BytesIO(b"first\r\nlast")
        proc.stdout.fileno = lambda: 42

        def wait(timeout):
            proc.returncode = 0
            return 0

        proc.wait.side_effect = wait
        winapi = Mock()
        winapi.PeekNamedPipe.side_effect = [(0, 0), (7, 0), (4, 0), BrokenPipeError()]
        with (patch.object(cli, "os", wraps=os) as platform,
              patch.dict(sys.modules, {"_winapi": winapi, "msvcrt": Mock()})):
            platform.name = "nt"
            self.assertEqual(cli._test_output(proc, 5), (0, "first\nlast"))
        self.assertTrue(proc.stdout.closed)
        proc.kill.assert_not_called()

    def test_descriptorless_process_uses_bounded_communicate(self):
        raw = "测".encode("utf-8") * 350000
        for proc in (Mock(stdout=io.BytesIO(raw), stderr=io.BytesIO(), returncode=0),
                     MagicMock(returncode=0)):
            proc.communicate.return_value = (raw, b"\r\nEND")
            with (patch.object(subprocess, "Popen", return_value=proc),
                  patch("locale.getpreferredencoding", return_value="cp1252")):
                result = cli._execute_test("test", Path.cwd(), 5, None)
            proc.communicate.assert_called_once_with(timeout=5)
            self.assertEqual(result["exit_code"], 0)
            head, marker, tail, end = result["output"].splitlines()
            self.assertIn("truncated", marker)
            self.assertEqual(end, "END")
            self.assertEqual(set(head), {"测"})
            self.assertEqual(set(tail), {"测"})
            self.assertLessEqual(len(result["output"].encode("utf-8")), 1024**2 + 100)

    def test_descriptorless_process_with_unconfigured_communicate(self):
        proc = Mock(stdout=io.BytesIO(b"ok\n"), stderr=None, returncode=0)
        with patch.object(subprocess, "Popen", return_value=proc):
            result = cli._execute_test("test", Path.cwd(), 5, None)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["output"], "ok\n")
        self.assertTrue(proc.stdout.closed)

    def test_real_pipe_truncation_preserves_utf8(self):
        command = f'''"{sys.executable}" -c "import sys; sys.stdout.buffer.write(chr(27979).encode() * 350000)"'''
        with patch("locale.getpreferredencoding", return_value="cp1252"):
            result = cli._execute_test(command, Path.cwd(), 10, None)
        self.assertEqual(result["exit_code"], 0)
        head, marker, tail = result["output"].splitlines()
        self.assertIn("truncated", marker)
        self.assertEqual(head, "测" * (524288 // 3))
        self.assertEqual(tail, head)

    def test_noisy_stdout_bounded_and_keeps_tail(self):
        command = f'''"{sys.executable}" -c "import sys; sys.stdout.write('x' * (16 * 1024**2) + 'END')"'''
        tracemalloc.start()
        try:
            result = cli._execute_test(command, Path.cwd(), 30, None)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(result["exit_code"], 0)
        self.assertLess(peak, 8 * 1024**2)
        self.assertIn("truncated", result["output"])
        self.assertTrue(result["output"].endswith("END"))
        self.assertLessEqual(len(result["output"]), 1024**2 + 100)

    def test_startup_budgets(self):
        counts = doctor._startup_modules()
        self.assertEqual([counts[k] for k in ("cli_parser", "mcp_server", "mcp_scan",
                                              "top_tui", "adapters_load")], [6, 3, 3, 11, 3])
        self.assertIs(counts["sqlite3_loaded"], False)
