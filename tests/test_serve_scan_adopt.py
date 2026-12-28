"""HTTP API and security tests for /api/v1/scan, /api/v1/handoff, and /api/v1/adopt."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from agent_taskboard import adopt, cli, config, demo, gitops, serve
from agent_taskboard.sheet import parse


def _git_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["HOME"] = str(home)
    return env


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo_with_worktrees(root: Path) -> tuple[Path, Path, Path]:
    """Create a repo with tracked T001 (W2) and unmanaged linked worktree (W3)."""
    env = _git_env(root)
    repo = root / "repo"
    repo.mkdir()
    _git(repo, env, "init", "-b", "main")
    _git(repo, env, "config", "user.name", "Tester")
    _git(repo, env, "config", "user.email", "tester@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        "    prefix = 'Hello'\n"
        "    suffix = '!'\n"
        "    return f'{prefix}, {name}{suffix}'\n",
        encoding="utf-8",
    )
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-qm", "init")

    # Initialize .taskboard and create + start T001 (tracked worktree W2)
    prev_cwd = Path.cwd()
    try:
        os.chdir(repo)
        cli.main(["init", "--target", "main"])
        cli.main([
            "new", "Update greeting prefix",
            "--agent", "codex", "--allow", "src/**",
        ])
        cli.main(["start", "T001"])
    finally:
        os.chdir(prev_cwd)

    cfg = config.load_config(repo)
    sheet = cli._load_task(repo, "T001")
    wt_t001 = config.resolve_worktree_root(cfg, repo) / sheet.id
    (wt_t001 / "src" / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        "    prefix = 'Hi'\n"
        "    suffix = '!'\n"
        "    return f'{prefix}, {name}{suffix}'\n",
        encoding="utf-8",
    )
    _git(wt_t001, env, "add", "-A")
    _git(wt_t001, env, "commit", "-qm", "t001 prefix change")

    # Create an unmanaged linked worktree (W3) that overlaps the same lines in src/app.py
    wt_unmanaged = root / "wt-claude-hotfix"
    _git(repo, env, "worktree", "add", "-q", "-b", "claude/hotfix", str(wt_unmanaged), "main")
    (wt_unmanaged / "src" / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        "    prefix = 'Welcome'\n"
        "    suffix = '!!'\n"
        "    return f'{prefix}, {name}{suffix}'\n",
        encoding="utf-8",
    )
    _git(wt_unmanaged, env, "add", "-A")
    _git(wt_unmanaged, env, "commit", "-qm", "unmanaged hotfix")

    return repo, wt_t001, wt_unmanaged


class _ServerMixin:
    def _start_server(
        self,
        repo: Path | None,
        *,
        read_only: bool = False,
        observe: bool = False,
        demo_mode: bool = False,
    ) -> tuple[serve.TaskboardServer, str, str]:
        server = serve.build_server(
            repo,
            host="127.0.0.1",
            port=0,
            poll=0.5,
            read_only=read_only,
            observe=observe,
            demo=demo_mode,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        return server, base, server.csrf_token

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: dict | None = None,
        token: str | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["X-ATB-Token"] = token
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))


class ServeScanHandoffAdoptTests(_ServerMixin, unittest.TestCase):
    def test_scan_handoff_and_adopt_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _wt_t001, wt_unmanaged = _init_repo_with_worktrees(root)
            _srv, base, token = self._start_server(repo)

            # 1. GET /api/v1/scan returns worktrees, line-level conflicts, and zero local host paths
            status, payload = self._request(f"{base}/api/v1/scan")
            self.assertEqual(status, 200, payload)
            raw_json = json.dumps(payload)
            self.assertNotIn(str(root), raw_json)
            self.assertNotIn(str(wt_unmanaged), raw_json)

            self.assertEqual(payload["counts"]["worktrees"], 3)
            self.assertEqual(payload["counts"]["tracked"], 1)
            self.assertEqual(payload["counts"]["adoptable"], 1)
            self.assertEqual(payload["counts"]["conflicts"], 1)

            by_branch = {w["branch"]: w for w in payload["worktrees"]}
            self.assertFalse(by_branch["main"]["adoptable"])
            self.assertEqual(by_branch["main"]["adopt_reason"], "main")

            t001_wt = next(w for w in payload["worktrees"] if w["task_id"] == "T001")
            self.assertFalse(t001_wt["adoptable"])
            self.assertEqual(t001_wt["adopt_reason"], "tracked")

            unmanaged = by_branch["claude/hotfix"]
            self.assertTrue(unmanaged["adoptable"])
            self.assertIsNone(unmanaged["adopt_reason"])
            self.assertIsNone(unmanaged["task_id"])

            # Review finding has localized line locations & a 20-hex finding ID
            self.assertTrue(payload["reviews"])
            finding = next(r for r in payload["reviews"] if r["file"] == "src/app.py")
            self.assertRegex(finding["id"], r"^[0-9a-f]{20}$")
            self.assertIn("location_en", finding)
            self.assertIn("location_zh", finding)
            self.assertTrue(finding["owners"])

            # 2. GET /api/v1/handoff revalidates finding in EN and ZH (joint & owner-specific)
            qs_en = urllib.parse.urlencode({
                "finding": finding["id"],
                "file": finding["file"],
                "lang": "en",
            })
            h_status, h_payload = self._request(f"{base}/api/v1/handoff?{qs_en}")
            self.assertEqual(h_status, 200, h_payload)
            self.assertEqual(h_payload["id"], finding["id"])
            self.assertFalse(h_payload["sent"])
            self.assertIn("src/app.py", h_payload["draft"])

            chosen_owner = finding["owners"][0]
            qs_zh = urllib.parse.urlencode({
                "finding": finding["id"],
                "file": finding["file"],
                "owner": chosen_owner,
                "lang": "zh",
            })
            zh_status, zh_payload = self._request(f"{base}/api/v1/handoff?{qs_zh}")
            self.assertEqual(zh_status, 200, zh_payload)
            self.assertEqual(zh_payload["owner"], chosen_owner)
            self.assertEqual(zh_payload["lang"], "zh")
            self.assertIn(chosen_owner, zh_payload["draft"])

            # 3. POST /api/v1/adopt dry_run=true previews without creating a task sheet
            dry_status, dry_payload = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                token=token,
                body={
                    "worktree_id": unmanaged["id"],
                    "expected_branch": "claude/hotfix",
                    "agent": "claude",
                    "title": "Adopt hotfix checkout",
                    "dry_run": True,
                },
            )
            self.assertEqual(dry_status, 200, dry_payload)
            self.assertTrue(dry_payload["dry_run"])
            self.assertFalse(dry_payload["adopted"])
            self.assertIsNone(dry_payload["id"])
            self.assertEqual(dry_payload["allow"], ["src/**"])
            self.assertNotIn(str(root), json.dumps(dry_payload))
            self.assertFalse((repo / ".taskboard" / "tasks" / "T002.md").exists())

            # 4. POST /api/v1/adopt dry_run=false creates T002 linked to the worktree
            ad_status, ad_payload = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                token=token,
                body={
                    "worktree_id": unmanaged["id"],
                    "expected_branch": "claude/hotfix",
                    "agent": "claude",
                    "title": "Adopt hotfix checkout",
                    "dry_run": False,
                },
            )
            self.assertEqual(ad_status, 201, ad_payload)
            self.assertTrue(ad_payload["adopted"])
            self.assertEqual(ad_payload["id"], "T002")
            self.assertEqual(ad_payload["sheet_path"], ".taskboard/tasks/T002.md")
            self.assertEqual(ad_payload["worktree_name"], wt_unmanaged.name)
            self.assertNotIn(str(root), json.dumps(ad_payload))

            created_sheet = parse((repo / ".taskboard" / "tasks" / "T002.md").read_text(encoding="utf-8"))
            self.assertEqual(created_sheet.branch, "claude/hotfix")
            self.assertEqual(created_sheet.agent, "claude")
            self.assertEqual(created_sheet.status, "doing")

            # Re-adopting the same worktree returns 409 Conflict
            dup_status, _dup_payload = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                token=token,
                body={
                    "worktree_id": unmanaged["id"],
                    "expected_branch": "claude/hotfix",
                    "agent": "claude",
                },
            )
            self.assertEqual(dup_status, 409)

            # Subsequent scan marks claude/hotfix as tracked & adoptable == 0
            s2_status, s2_payload = self._request(f"{base}/api/v1/scan")
            self.assertEqual(s2_status, 200)
            self.assertEqual(s2_payload["counts"]["adoptable"], 0)
            self.assertEqual(s2_payload["counts"]["tracked"], 2)

            # Old finding ID is now stale (tasks metadata changed!) -> 409 stale=True
            stale_status, stale_payload = self._request(f"{base}/api/v1/handoff?{qs_en}")
            self.assertEqual(stale_status, 409, stale_payload)
            self.assertTrue(stale_payload.get("stale"))

    def test_security_guards_and_input_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _wt_t001, _wt_unmanaged = _init_repo_with_worktrees(root)
            _srv, base, token = self._start_server(repo)

            _, scan_data = self._request(f"{base}/api/v1/scan")
            unmanaged = next(w for w in scan_data["worktrees"] if w["adoptable"])

            # Invalid /api/v1/scan parameters -> 400
            for bad_qs in ("lines=2", "file=../etc/passwd", "file=a\\b.py"):
                st, _ = self._request(f"{base}/api/v1/scan?{bad_qs}")
                self.assertEqual(st, 400, bad_qs)

            # Invalid /api/v1/handoff parameters -> 400
            for bad_qs in (
                "finding=nothex&file=src/app.py",
                "finding=0123456789abcdef0123&file=../secret",
                "finding=0123456789abcdef0123&file=src/app.py&owner=W0",
                "finding=0123456789abcdef0123&file=src/app.py&lang=fr",
            ):
                st, _ = self._request(f"{base}/api/v1/handoff?{bad_qs}")
                self.assertEqual(st, 400, bad_qs)

            # Missing / invalid CSRF token on POST /api/v1/adopt -> 403
            st_nocsrf, _ = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                body={"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix"},
            )
            self.assertEqual(st_nocsrf, 403)

            # Reject arbitrary filesystem path, custom test override, main worktree, and non-bool dry_run
            bad_bodies = [
                {"worktree": str(root), "worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix"},
                {"path": "/etc/passwd", "worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix"},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "test": "echo pwn"},
                {"worktree_id": "W1", "expected_branch": "main"},
                {"worktree_id": "W0", "expected_branch": "claude/hotfix"},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "dry_run": "false"},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "dry_run": None},
                {"worktree_id": unmanaged["id"], "expected_branch": ""},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "title": "bad\nline"},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "allow": ["src/**\n"]},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "deny": ["\tprivate/**"]},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "deny": "one\ntwo"},
                {"worktree_id": unmanaged["id"], "expected_branch": "claude/hotfix", "allow": [""]},
            ]
            for bad in bad_bodies:
                st, payload = self._request(
                    f"{base}/api/v1/adopt", method="POST", token=token, body=bad
                )
                self.assertEqual(st, 400, f"expected 400 for {bad!r}, got {st}: {payload}")

            # TOCTOU expected_branch mismatch -> 409 stale
            st_mismatch, mismatch_payload = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                token=token,
                body={
                    "worktree_id": unmanaged["id"],
                    "expected_branch": "wrong/branch",
                    "dry_run": True,
                },
            )
            self.assertEqual(st_mismatch, 409, mismatch_payload)
            self.assertTrue(mismatch_payload.get("stale"))

    def test_read_only_and_observe_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _wt_t001, _wt_unmanaged = _init_repo_with_worktrees(root)

            # --read-only allows GET /api/v1/scan & GET /api/v1/handoff, blocks POST /api/v1/adopt with 501
            _srv_ro, base_ro, _tok = self._start_server(repo, read_only=True)
            st_scan, scan_payload = self._request(f"{base_ro}/api/v1/scan")
            self.assertEqual(st_scan, 200, scan_payload)
            finding = next(r for r in scan_payload["reviews"] if r.get("id"))
            qs = urllib.parse.urlencode({"finding": finding["id"], "file": finding["file"]})
            st_h, _ = self._request(f"{base_ro}/api/v1/handoff?{qs}")
            self.assertEqual(st_h, 200)

            st_adopt, _ = self._request(
                f"{base_ro}/api/v1/adopt",
                method="POST",
                body={"worktree_id": "W3", "expected_branch": "claude/hotfix"},
            )
            self.assertEqual(st_adopt, 501)

            # --observe blocks all three with 404
            _srv_obs, base_obs, _ = self._start_server(None, observe=True)
            for ep in ("/api/v1/scan", "/api/v1/handoff?finding=0123456789abcdef0123&file=a.py"):
                st, _ = self._request(f"{base_obs}{ep}")
                self.assertEqual(st, 404, ep)
            st_obs_post, _ = self._request(
                f"{base_obs}/api/v1/adopt",
                method="POST",
                body={"worktree_id": "W2", "expected_branch": "x"},
            )
            self.assertEqual(st_obs_post, 404)

    def test_demo_mode_scan_and_handoff(self):
        env = demo.create_demo_env()
        self.addCleanup(env.cleanup)
        _srv, base, _tok = self._start_server(env.repo_root, demo_mode=True)
        st, payload = self._request(f"{base}/api/v1/scan")
        self.assertEqual(st, 200, payload)
        self.assertTrue(payload["demo"])
        self.assertGreaterEqual(payload["counts"]["conflicts"], 1)
        finding = next(r for r in payload["reviews"] if r.get("id"))
        qs = urllib.parse.urlencode({
            "finding": finding["id"],
            "file": finding["file"],
            "lang": "en",
        })
        hst, hpayload = self._request(f"{base}/api/v1/handoff?{qs}")
        self.assertEqual(hst, 200, hpayload)
        self.assertTrue(hpayload.get("demo"))
        self.assertIn("Sample repository", hpayload["draft"])

    def test_adopt_branch_and_head_race_and_scope_pinning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _git_env(root)
            repo, _wt_t001, wt_unmanaged = _init_repo_with_worktrees(root)
            _srv, base, token = self._start_server(repo)

            _, scan_data = self._request(f"{base}/api/v1/scan")
            unmanaged = next(w for w in scan_data["worktrees"] if w["adoptable"])

            # 1. Dependency error must never reflect raw host paths
            dep_st, dep_payload = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                token=token,
                body={
                    "worktree_id": unmanaged["id"],
                    "expected_branch": "claude/hotfix",
                    "depends": ["/Users/secret/path"],
                    "dry_run": True,
                },
            )
            self.assertEqual(dep_st, 400, dep_payload)
            self.assertNotIn("/Users/secret/path", json.dumps(dep_payload))

            # 2. Preview captures exact scope + HEAD
            prev_st, prev_payload = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                token=token,
                body={
                    "worktree_id": unmanaged["id"],
                    "expected_branch": "claude/hotfix",
                    "agent": "claude",
                    "dry_run": True,
                },
            )
            self.assertEqual(prev_st, 200, prev_payload)
            reviewed_allow = prev_payload["allow"]
            reviewed_head = prev_payload["head"]
            self.assertEqual(reviewed_allow, ["src/**"])

            # 3. Concurrent external branch switch between serve.py check and adopt.inspect_worktree -> 409 stale!
            real_wt_list = gitops.worktree_list
            call_count = 0

            def _racy_worktree_list(*, cwd=None):
                nonlocal call_count
                call_count += 1
                entries = real_wt_list(cwd=cwd)
                if call_count >= 2:
                    mutated = []
                    for entry in entries:
                        copy_e = dict(entry)
                        if copy_e.get("branch") == "claude/hotfix":
                            copy_e["branch"] = "other/hijacked"
                        mutated.append(copy_e)
                    return mutated
                return entries

            with mock.patch.object(gitops, "worktree_list", side_effect=_racy_worktree_list):
                race_st, race_payload = self._request(
                    f"{base}/api/v1/adopt",
                    method="POST",
                    token=token,
                    body={
                        "worktree_id": unmanaged["id"],
                        "expected_branch": "claude/hotfix",
                        "expected_head": reviewed_head,
                        "allow": reviewed_allow,
                        "agent": "claude",
                        "dry_run": False,
                    },
                )
            self.assertEqual(race_st, 409, race_payload)
            self.assertTrue(race_payload.get("stale"))
            self.assertFalse((repo / ".taskboard" / "tasks" / "T002.md").exists())

            # 4. Concurrent commit changing HEAD between preview and confirm -> 409 stale!
            (wt_unmanaged / "src" / "extra.py").write_text("X = 2\n", encoding="utf-8")
            _git(wt_unmanaged, env, "add", "-A")
            _git(wt_unmanaged, env, "commit", "-qm", "concurrent commit after preview")

            head_st, head_payload = self._request(
                f"{base}/api/v1/adopt",
                method="POST",
                token=token,
                body={
                    "worktree_id": unmanaged["id"],
                    "expected_branch": "claude/hotfix",
                    "expected_head": reviewed_head,
                    "allow": reviewed_allow,
                    "agent": "claude",
                    "dry_run": False,
                },
            )
            self.assertEqual(head_st, 409, head_payload)
            self.assertTrue(head_payload.get("stale"))
            self.assertFalse((repo / ".taskboard" / "tasks" / "T002.md").exists())

            # 5. Re-preview on new HEAD and confirm with pinned allow (never broadens to '**' or strips spaces)
            new_head = _git(wt_unmanaged, env, "rev-parse", "HEAD")
            with mock.patch.object(adopt, "_suggest_allow", return_value=["**"]):
                ok_st, ok_payload = self._request(
                    f"{base}/api/v1/adopt",
                    method="POST",
                    token=token,
                    body={
                        "worktree_id": unmanaged["id"],
                        "expected_branch": "claude/hotfix",
                        "expected_head": new_head,
                        "allow": [" src/**", "src/**"],
                        "agent": "claude",
                        "dry_run": False,
                    },
                )
            self.assertEqual(ok_st, 201, ok_payload)
            self.assertEqual(ok_payload["allow"], [" src/**", "src/**"])
            sheet = parse((repo / ".taskboard" / "tasks" / "T002.md").read_text(encoding="utf-8"))
            self.assertEqual(sheet.allow, [" src/**", "src/**"])

    def test_custom_target_branch_scan_and_handoff_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _git_env(root)
            repo = root / "repo"
            repo.mkdir()
            _git(repo, env, "init", "-b", "main")
            _git(repo, env, "config", "user.name", "Tester")
            _git(repo, env, "config", "user.email", "tester@example.com")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("VAL = 1\n", encoding="utf-8")
            _git(repo, env, "add", "-A")
            _git(repo, env, "commit", "-qm", "init main")
            _git(repo, env, "checkout", "-q", "-b", "develop")
            (repo / "src" / "app.py").write_text("VAL = 2\n", encoding="utf-8")
            _git(repo, env, "commit", "-qam", "develop base")

            prev_cwd = Path.cwd()
            try:
                os.chdir(repo)
                cli.main(["init", "--target", "develop"])
            finally:
                os.chdir(prev_cwd)

            wt_a = root / "wt-a"
            wt_b = root / "wt-b"
            _git(repo, env, "worktree", "add", "-q", "-b", "codex/a", str(wt_a), "develop")
            _git(repo, env, "worktree", "add", "-q", "-b", "claude/b", str(wt_b), "develop")
            (wt_a / "src" / "app.py").write_text("VAL = 10\n", encoding="utf-8")
            _git(wt_a, env, "commit", "-qam", "change a")
            (wt_b / "src" / "app.py").write_text("VAL = 20\n", encoding="utf-8")
            _git(wt_b, env, "commit", "-qam", "change b")

            _srv, base, _tok = self._start_server(repo)
            st, scan_payload = self._request(f"{base}/api/v1/scan")
            self.assertEqual(st, 200, scan_payload)
            self.assertEqual(scan_payload["target"]["ref"], "develop")
            finding = next(r for r in scan_payload["reviews"] if r.get("id"))
            qs = urllib.parse.urlencode({"finding": finding["id"], "file": finding["file"], "lang": "en"})
            hst, hpayload = self._request(f"{base}/api/v1/handoff?{qs}")
            self.assertEqual(hst, 200, hpayload)
            self.assertEqual(hpayload["id"], finding["id"])


if __name__ == "__main__":
    unittest.main()
