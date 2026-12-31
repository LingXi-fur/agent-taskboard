"""Tests for worktree-aware git hooks (``agent_taskboard.hooks``)."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import hooks, sheet as sheet_mod
from agent_taskboard.errors import AtbError, GitError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class HooksTests(unittest.TestCase):
    """Install/uninstall/status and end-to-end git commit/push hook tests."""

    def _make_atb_shim(self, base: Path) -> Path:
        """Create an isolated ``atb`` shim on PATH backed by ``agent_taskboard.hooks``."""
        bin_dir = base / "bin"
        bin_dir.mkdir(exist_ok=True)
        shim = bin_dir / "atb"
        content = (
            "#!/bin/sh\n"
            f'exec {shlex.quote(Path(sys.executable).as_posix())} -m agent_taskboard.hooks "$@"\n'
        )
        with shim.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if os.name != "nt":
            shim.chmod(0o755)
        return bin_dir

    def _env(self, base: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        for var in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
            "GIT_PREFIX",
            "ATB_SKIP_HOOKS",
            "ATB_ALLOW_TASK_PUSH",
        ):
            env.pop(var, None)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        bin_dir = self._make_atb_shim(base)
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        if extra:
            env.update(extra)
        return env

    def _git(
        self,
        cwd: Path,
        base: Path,
        *args: str,
        check: bool = True,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(base, env_extra),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=check,
        )

    def _setup_repo(self, base: Path, *, with_remote: bool = False) -> tuple[Path, Path | None]:
        repo = base / "repo"
        repo.mkdir()
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "Tester")
        self._git(repo, base, "config", "user.email", "tester@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
        (repo / "src" / "secret.py").write_text("KEY = 'base'\n", encoding="utf-8")
        (repo / "docs").mkdir()
        (repo / "docs" / "readme.md").write_text("# Docs\n", encoding="utf-8")
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "initial commit")

        bare: Path | None = None
        if with_remote:
            bare = base / "remote.git"
            subprocess.run(
                ["git", "init", "--bare", "-q", "-b", "main", str(bare)],
                env=self._env(base),
                check=True,
                capture_output=True,
            )
            self._git(repo, base, "remote", "add", "origin", str(bare))
            self._git(repo, base, "push", "-q", "-u", "origin", "main")

        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'target = "main"\nworktree_root = "../wts"\n',
            encoding="utf-8",
        )
        return repo, bare

    def _create_task_worktree(
        self,
        base: Path,
        repo: Path,
        *,
        tid: str = "T001",
        status: str = "doing",
        branch: str = "agent/t001",
        allow: list[str] | None = None,
        deny: list[str] | None = None,
        folder_name: str | None = None,
    ) -> Path:
        head = self._git(repo, base, "rev-parse", "main").stdout.strip()
        task_sheet = sheet_mod.Sheet(
            id=tid,
            title="Hook task",
            agent="codex",
            status=status,
            base=head,
            branch=branch,
            allow=["src/**"] if allow is None else allow,
            deny=["src/secret.py"] if deny is None else deny,
            body="\n## 验收\n\n- [ ] ok\n",
        )
        (repo / ".taskboard" / "tasks" / f"{tid}.md").write_text(
            sheet_mod.dump(task_sheet),
            encoding="utf-8",
        )
        wt = base / "wts" / (folder_name or tid)
        wt.parent.mkdir(parents=True, exist_ok=True)
        self._git(repo, base, "worktree", "add", "-q", "-b", branch, str(wt), "main")
        return wt

    # ------------------------------------------------------------------ #
    # Installation, idempotency, chaining, force, uninstall, status
    # ------------------------------------------------------------------ #

    def test_install_idempotent_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)

            # Remove default hooks dir to verify auto-creation
            default_hooks = hooks.resolve_hooks_dir(repo)
            if default_hooks.exists():
                shutil.rmtree(default_hooks)

            before = hooks.hooks_status(repo)
            self.assertEqual(before["installed_count"], 0)
            for name in hooks.MANAGED_HOOKS:
                self.assertFalse(before["hooks"][name]["installed"])
                self.assertFalse(before["hooks"][name]["custom_present"])
                self.assertFalse(before["hooks"][name]["executable"])

            res1 = hooks.install_hooks(repo)
            self.assertEqual(Path(res1["hooks_dir"]).resolve(), default_hooks.resolve())
            self.assertEqual(res1["installed"], list(hooks.MANAGED_HOOKS))
            self.assertEqual(res1["updated"], [])
            self.assertEqual(res1["unchanged"], [])

            for name in hooks.MANAGED_HOOKS:
                hook_path = default_hooks / name
                raw = hook_path.read_bytes()
                self.assertNotIn(b"\r\n", raw, "hook must use LF line endings")
                text = raw.decode("utf-8")
                self.assertTrue(text.startswith("#!/bin/sh\n"))
                self.assertIn(hooks.MARKER_START, text)
                self.assertIn(hooks.MARKER_END, text)
                self.assertIn("command -v atb", text)
                self.assertIn(f"atb hooks run {name}", text)
                self.assertIn(f"python3 -m agent_taskboard hooks run {name}", text)
                self.assertIn(f"python -m agent_taskboard hooks run {name}", text)
                if os.name != "nt":
                    mode = stat.S_IMODE(hook_path.stat().st_mode)
                    self.assertEqual(mode, 0o755)
                    # Verify valid POSIX /bin/sh syntax
                    syntax = subprocess.run(
                        ["/bin/sh", "-n", str(hook_path)],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(syntax.returncode, 0, syntax.stderr)

            # Second install is idempotent
            res2 = hooks.install_hooks(repo)
            self.assertEqual(res2["installed"], [])
            self.assertEqual(res2["updated"], [])
            self.assertEqual(res2["unchanged"], list(hooks.MANAGED_HOOKS))

            after = hooks.hooks_status(repo)
            self.assertEqual(after["installed_count"], 2)
            for name in hooks.MANAGED_HOOKS:
                self.assertTrue(after["hooks"][name]["installed"])
                self.assertFalse(after["hooks"][name]["custom_present"])
                self.assertTrue(after["hooks"][name]["executable"])

            # Modifying managed block + clearing +x causes clean in-place update
            pc = default_hooks / "pre-commit"
            pc.write_text(
                f"#!/bin/sh\n{hooks.MARKER_START}\necho stale\n{hooks.MARKER_END}\n",
                encoding="utf-8",
            )
            if os.name != "nt":
                pc.chmod(0o644)
            res3 = hooks.install_hooks(repo)
            self.assertEqual(res3["updated"], ["pre-commit"])
            self.assertEqual(res3["unchanged"], ["pre-push"])
            self.assertNotIn("echo stale", pc.read_text(encoding="utf-8"))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(pc.stat().st_mode), 0o755)

            # Uninstall deletes atb-only hook files cleanly
            un = hooks.uninstall_hooks(repo)
            self.assertEqual(un["removed"], list(hooks.MANAGED_HOOKS))
            self.assertEqual(un["stripped"], [])
            self.assertEqual(un["not_installed"], [])
            for name in hooks.MANAGED_HOOKS:
                self.assertFalse((default_hooks / name).exists())

            un2 = hooks.uninstall_hooks(repo)
            self.assertEqual(un2["not_installed"], list(hooks.MANAGED_HOOKS))

    def test_resolve_hooks_dir_respects_core_hooks_path_and_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            wt = self._create_task_worktree(base, repo)

            # Default: linked worktree resolves to main repo's common .git/hooks
            self.assertEqual(
                hooks.resolve_hooks_dir(wt),
                hooks.resolve_hooks_dir(repo),
            )

            # Relative core.hooksPath
            self._git(repo, base, "config", "core.hooksPath", ".githooks")
            self.assertEqual(
                hooks.resolve_hooks_dir(repo),
                (repo / ".githooks").resolve(),
            )

            # Absolute core.hooksPath
            custom_dir = base / "shared-hooks"
            self._git(repo, base, "config", "core.hooksPath", str(custom_dir))
            self.assertEqual(hooks.resolve_hooks_dir(repo), custom_dir.resolve())
            self.assertEqual(hooks.resolve_hooks_dir(wt), custom_dir.resolve())

            res = hooks.install_hooks(repo)
            self.assertEqual(Path(res["hooks_dir"]).resolve(), custom_dir.resolve())
            self.assertTrue((custom_dir / "pre-commit").is_file())
            self.assertTrue((custom_dir / "pre-push").is_file())

    def test_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)

            with self.assertRaises(AtbError):
                hooks.install_hooks(repo, hooks=("post-merge",))
            with self.assertRaises(AtbError):
                hooks.uninstall_hooks(repo, hooks=("commit-msg",))
            with self.assertRaises(AtbError):
                hooks.install_hooks(repo, force=True, append=True)
            with self.assertRaises(AtbError):
                hooks.run_hook("unknown-hook")

    def test_refuses_existing_custom_hook_without_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            hooks_dir = hooks.resolve_hooks_dir(repo)
            hooks_dir.mkdir(parents=True, exist_ok=True)

            custom_script = "#!/bin/sh\necho custom-push\n"
            pp = hooks_dir / "pre-push"
            pp.write_text(custom_script, encoding="utf-8")
            if os.name != "nt":
                pp.chmod(0o755)

            status = hooks.hooks_status(repo)
            self.assertEqual(status["installed_count"], 0)
            self.assertFalse(status["hooks"]["pre-push"]["installed"])
            self.assertTrue(status["hooks"]["pre-push"]["custom_present"])
            self.assertTrue(status["hooks"]["pre-push"]["executable"])

            with self.assertRaises(AtbError) as ctx:
                hooks.install_hooks(repo)
            msg = str(ctx.exception)
            self.assertIn("--append", msg)
            self.assertIn("--force", msg)
            # Atomic: neither pre-commit nor pre-push was touched on refusal
            self.assertFalse((hooks_dir / "pre-commit").exists())
            self.assertEqual(pp.read_text(encoding="utf-8"), custom_script)

    def test_append_refuses_non_shell_shebang_before_writing_any_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            directory = hooks.resolve_hooks_dir(repo)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / "pre-push"
            for interpreter in ("/usr/bin/env python3", "/usr/bin/env node", "/usr/bin/ruby"):
                with self.subTest(interpreter=interpreter):
                    original = f"#!{interpreter}\r\n# existing code\r\n".encode()
                    path.write_bytes(original)
                    with self.assertRaisesRegex(AtbError, "--append.*POSIX shell.*shebang"):
                        hooks.install_hooks(repo, append=True)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertFalse((directory / "pre-commit").exists())

    def test_main_hook_skips_python_without_agent_taskboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            # Simulate an installer environment that was removed after install.
            with mock.patch.object(hooks.shutil, "which", return_value=None), \
                    mock.patch.object(sys, "executable", str(base / "missing python")):
                hooks.install_hooks(repo)
            path = hooks.resolve_hooks_dir(repo) / "pre-commit"
            text = path.read_text(encoding="utf-8")
            for python in ("python3", "python"):
                probe = f'{python} -c "import agent_taskboard" 2>/dev/null'
                self.assertLess(text.index(probe), text.index(f"{python} -m agent_taskboard"))
            if os.name != "nt":
                stripped = base / "stripped"
                stripped.mkdir()
                for name in ("python3", "python"):
                    shim = stripped / name
                    shim.write_text(
                        '#!/bin/sh\necho "$*" >> "$PROBES"\nexit 1\n', encoding="utf-8"
                    )
                    shim.chmod(0o755)
                log = base / "probes"
                result = subprocess.run(
                    ["/bin/sh", str(path)], cwd=repo, capture_output=True, text=True,
                    env=self._env(base, {"PATH": str(stripped), "PROBES": str(log)}),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["-c import agent_taskboard"] * 2)

    def test_stripped_path_uses_quoted_installer_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            wt = self._create_task_worktree(base, repo)
            installer = base / "agent's bin"
            installer.mkdir()
            atb = self._make_atb_shim(installer) / "atb"
            with mock.patch.object(hooks.shutil, "which", return_value=str(atb)):
                hooks.install_hooks(repo)
            path = hooks.resolve_hooks_dir(repo) / "pre-push"
            text = path.read_text(encoding="utf-8")
            self.assertIn(shlex.quote(atb.as_posix()), text)
            self.assertIn(shlex.quote(Path(sys.executable).as_posix()), text)
            if os.name != "nt":
                stripped = base / "stripped"
                stripped.mkdir()
                (stripped / "git").symlink_to(shutil.which("git"))
                for source in ("installer atb", "installer python"):
                    with self.subTest(source=source):
                        if source == "installer python":
                            atb.unlink()
                        result = subprocess.run(
                            ["/bin/sh", str(path)], cwd=wt, capture_output=True, text=True,
                            env=self._env(base, {"PATH": str(stripped)}),
                        )
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn("T001", result.stderr)

    def test_append_chains_custom_hook_and_uninstall_preserves_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            wt = self._create_task_worktree(base, repo)
            hooks_dir = hooks.resolve_hooks_dir(repo)
            hooks_dir.mkdir(parents=True, exist_ok=True)

            marker_file = base / "custom_ran.txt"
            custom_script = f'#!/bin/sh\necho ran >> {shlex.quote(marker_file.as_posix())}\n'
            pc = hooks_dir / "pre-commit"
            pc.write_text(custom_script, encoding="utf-8")
            if os.name != "nt":
                pc.chmod(0o755)

            res = hooks.install_hooks(repo, append=True)
            self.assertEqual(res["installed"], ["pre-push"])
            self.assertEqual(res["updated"], ["pre-commit"])

            # Re-running with append=True is idempotent (no duplicate block)
            res_again = hooks.install_hooks(repo, append=True)
            self.assertEqual(res_again["unchanged"], ["pre-commit", "pre-push"])
            text = pc.read_text(encoding="utf-8")
            self.assertEqual(text.count(hooks.MARKER_START), 1)
            self.assertEqual(text.count(hooks.MARKER_END), 1)

            st = hooks.hooks_status(repo)
            self.assertEqual(st["installed_count"], 2)
            self.assertTrue(st["hooks"]["pre-commit"]["installed"])
            self.assertTrue(st["hooks"]["pre-commit"]["custom_present"])
            self.assertTrue(st["hooks"]["pre-push"]["installed"])
            self.assertFalse(st["hooks"]["pre-push"]["custom_present"])

            # Real commit runs custom hook AND blocks out-of-scope file
            (wt / "docs" / "readme.md").write_text("# blocked\n", encoding="utf-8")
            self._git(wt, base, "add", "docs/readme.md")
            blocked = self._git(wt, base, "commit", "-m", "bad", check=False)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertTrue(marker_file.exists(), "custom hook should still run before atb block")
            self.assertIn("T001", blocked.stderr)

            # Preserve lines both before and after managed block on re-install
            pc.write_text(
                custom_script
                + f"\n{hooks.MARKER_START}\necho old\n{hooks.MARKER_END}\n"
                + "# trailing custom line\n",
                encoding="utf-8",
            )
            upd = hooks.install_hooks(repo, hooks=("pre-commit",))
            self.assertEqual(upd["updated"], ["pre-commit"])
            updated_text = pc.read_text(encoding="utf-8")
            self.assertIn("echo ran >>", updated_text)
            self.assertIn("# trailing custom line", updated_text)
            self.assertNotIn("echo old", updated_text)

            # Uninstall strips managed block but preserves surrounding custom hook
            un = hooks.uninstall_hooks(repo)
            self.assertEqual(un["stripped"], ["pre-commit"])
            self.assertEqual(un["removed"], ["pre-push"])
            self.assertFalse((hooks_dir / "pre-push").exists())
            remaining = pc.read_text(encoding="utf-8")
            self.assertNotIn(hooks.MARKER_START, remaining)
            self.assertNotIn(hooks.MARKER_END, remaining)
            self.assertIn("echo ran >>", remaining)
            self.assertIn("# trailing custom line", remaining)

    def test_append_preserves_failing_custom_hook_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            hooks_dir = hooks.resolve_hooks_dir(repo)
            hooks_dir.mkdir(parents=True, exist_ok=True)

            # Custom hook fails WITHOUT set -e or explicit exit
            pc = hooks_dir / "pre-commit"
            pc.write_text("#!/bin/sh\nfalse\n", encoding="utf-8")
            if os.name != "nt":
                pc.chmod(0o755)
            hooks.install_hooks(repo, hooks=("pre-commit",), append=True)

            (repo / "src" / "app.py").write_text("print('main')\n", encoding="utf-8")
            self._git(repo, base, "add", "src/app.py")
            res = self._git(repo, base, "commit", "-m", "should fail", check=False)
            self.assertNotEqual(
                res.returncode,
                0,
                "atb block must not swallow a preceding custom hook's failure",
            )

    def test_force_overwrites_existing_custom_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            hooks_dir = hooks.resolve_hooks_dir(repo)
            hooks_dir.mkdir(parents=True, exist_ok=True)

            pc = hooks_dir / "pre-commit"
            pc.write_text("#!/bin/sh\necho custom-only\n", encoding="utf-8")
            if os.name != "nt":
                pc.chmod(0o755)

            res = hooks.install_hooks(repo, force=True)
            self.assertEqual(res["updated"], ["pre-commit"])
            self.assertEqual(res["installed"], ["pre-push"])

            content = pc.read_text(encoding="utf-8")
            self.assertNotIn("custom-only", content)
            self.assertTrue(content.startswith("#!/bin/sh\n"))
            self.assertIn(hooks.MARKER_START, content)
            self.assertFalse(hooks.hooks_status(repo)["hooks"]["pre-commit"]["custom_present"])

    # ------------------------------------------------------------------ #
    # Real git commit tests (pre-commit scope guard)
    # ------------------------------------------------------------------ #

    def test_staged_inspection_failure_blocks_only_managed_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            wt = self._create_task_worktree(base, repo, folder_name="renamed")
            with mock.patch.object(hooks, "_staged_files", side_effect=GitError("bad index")) as inspect:
                self.assertEqual(hooks.run_pre_commit(repo), (0, ""))
                self.assertEqual(hooks.run_pre_commit(base), (0, ""))
                with mock.patch.dict(os.environ, {"ATB_SKIP_HOOKS": "1"}):
                    self.assertEqual(hooks.run_pre_commit(wt), (0, ""))
                inspect.assert_not_called()
                code, message = hooks.run_pre_commit(wt / "src")
                self.assertEqual(code, 1)
                self.assertIn("staged", message)
                self.assertIn("T001", message)
                self.assertIn("bad index", message)

    def test_matching_corrupt_sheet_blocks_both_hooks_and_preserves_bypasses(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            wt = self._create_task_worktree(base, repo)
            other = self._create_task_worktree(
                base, repo, tid="T002", branch="codex/custom", folder_name="custom-folder"
            )
            tasks = repo / ".taskboard" / "tasks"
            (tasks / "T001.md").write_bytes(b"\xffbroken")
            (tasks / "T002.md").write_text(
                '+++\nbranch = "codex/custom"\nstatus = "doing"\ntitle = [\n+++\n',
                encoding="utf-8",
            )
            for run in (hooks.run_pre_commit, hooks.run_pre_push):
                self.assertEqual(run(repo), (0, ""))
                for worktree, tid in ((wt, "T001"), (other, "T002")):
                    with self.subTest(hook=run.__name__, task=tid):
                        code, message = run(worktree)
                        self.assertEqual(code, 1)
                        self.assertIn(tid, message)
                        self.assertIn("task sheet", message)
                        with mock.patch.dict(os.environ, {"ATB_SKIP_HOOKS": "1"}):
                            self.assertEqual(run(worktree), (0, ""))
            with mock.patch.dict(os.environ, {"ATB_ALLOW_TASK_PUSH": "1"}):
                self.assertEqual(hooks.run_pre_push(wt), (0, ""))
                self.assertEqual(hooks.run_pre_commit(wt)[0], 1)

    def test_pre_commit_real_git_commit_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            wt = self._create_task_worktree(
                base,
                repo,
                tid="T001",
                allow=["src/**"],
                deny=["src/secret.py"],
            )
            hooks.install_hooks(repo)

            # 1. In-scope staged file commits cleanly
            (wt / "src" / "app.py").write_text("print('updated')\n", encoding="utf-8")
            self._git(wt, base, "add", "src/app.py")
            ok = self._git(wt, base, "commit", "-m", "in scope", check=False)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

            # 2. Denied file (even matching allow="src/**") is blocked
            (wt / "src" / "secret.py").write_text("KEY = 'leaked'\n", encoding="utf-8")
            self._git(wt, base, "add", "src/secret.py")
            denied = self._git(wt, base, "commit", "-m", "touch secret", check=False)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("T001", denied.stderr)
            self.assertIn("src/secret.py", denied.stderr)
            self.assertIn("denied", denied.stderr)
            self.assertIn("git reset HEAD", denied.stderr)
            self.assertIn("atb edit T001", denied.stderr)
            self.assertIn("ATB_SKIP_HOOKS=1", denied.stderr)
            self.assertIn("--no-verify", denied.stderr)
            self._git(wt, base, "reset", "HEAD", "src/secret.py")

            # 3. Outside-scope file is blocked (both via git add and git commit -a)
            (wt / "docs" / "readme.md").write_text("# Edited outside\n", encoding="utf-8")
            outside_a = self._git(wt, base, "commit", "-a", "-m", "commit -a outside", check=False)
            self.assertNotEqual(outside_a.returncode, 0)
            self.assertIn("T001", outside_a.stderr)
            self.assertIn("docs/readme.md", outside_a.stderr)

            self._git(wt, base, "add", "docs/readme.md")
            outside = self._git(wt, base, "commit", "-m", "touch docs", check=False)
            self.assertNotEqual(outside.returncode, 0)
            self.assertIn("T001", outside.stderr)
            self.assertIn("docs/readme.md", outside.stderr)
            self.assertIn("outside", outside.stderr)

            # Direct Python API check (including ATB_SKIP_HOOKS=1 in Python)
            code, msg = hooks.run_pre_commit(cwd=wt)
            self.assertEqual(code, 1)
            self.assertIn("docs/readme.md", msg)
            with mock.patch.dict(os.environ, {"ATB_SKIP_HOOKS": "1"}):
                self.assertEqual(hooks.run_pre_commit(cwd=wt), (0, ""))

            # 4. ATB_SKIP_HOOKS=1 bypasses cleanly
            bypassed = self._git(
                wt,
                base,
                "commit",
                "-m",
                "emergency bypass",
                check=False,
                env_extra={"ATB_SKIP_HOOKS": "1"},
            )
            self.assertEqual(bypassed.returncode, 0, bypassed.stdout + bypassed.stderr)

            # 5. Main worktree is an instant no-op for ANY file (denied & outside)
            (repo / "src" / "secret.py").write_text("KEY = 'human-main'\n", encoding="utf-8")
            (repo / "docs" / "readme.md").write_text("# Human main edit\n", encoding="utf-8")
            self._git(repo, base, "add", "src/secret.py", "docs/readme.md")
            main_ok = self._git(repo, base, "commit", "-m", "human commit on main", check=False)
            self.assertEqual(main_ok.returncode, 0, main_ok.stdout + main_ok.stderr)

    def test_pre_commit_catches_staged_renames_on_both_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)
            wt = self._create_task_worktree(
                base,
                repo,
                tid="T002",
                status="rework",
                branch="agent/t002",
                allow=["src/**"],
                deny=["src/secret.py"],
            )
            hooks.install_hooks(repo)

            # Rename in-scope file to outside-scope destination -> blocked on new path
            self._git(wt, base, "mv", "src/app.py", "docs/moved.py")
            res1 = self._git(wt, base, "commit", "-m", "rename out", check=False)
            self.assertNotEqual(res1.returncode, 0)
            self.assertIn("docs/moved.py", res1.stderr)
            self._git(wt, base, "reset", "--hard", "HEAD")

            # Rename denied file into allowed destination -> blocked on old path
            self._git(wt, base, "mv", "src/secret.py", "src/renamed.py")
            res2 = self._git(wt, base, "commit", "-m", "rename denied", check=False)
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("src/secret.py", res2.stderr)

    def test_pre_commit_matches_by_branch_and_ignores_inactive_or_non_task_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _ = self._setup_repo(base)

            # Folder name != sheet.id, matched via branch name (status="review")
            wt_branch = self._create_task_worktree(
                base,
                repo,
                tid="T003",
                status="review",
                branch="codex/custom-dir",
                allow=["src/**"],
                deny=[],
                folder_name="custom-folder",
            )
            # Done task worktree -> inactive, should be no-op
            wt_done = self._create_task_worktree(
                base,
                repo,
                tid="T004",
                status="done",
                branch="codex/done-task",
                allow=["src/**"],
                deny=["docs/**"],
            )
            # Human linked worktree unrelated to any task sheet -> no-op
            wt_human = base / "wts" / "human-hotfix"
            self._git(repo, base, "worktree", "add", "-q", "-b", "hotfix/1", str(wt_human), "main")

            hooks.install_hooks(repo)

            # Branch-matched active task blocks outside-scope file
            (wt_branch / "docs" / "readme.md").write_text("# nope\n", encoding="utf-8")
            self._git(wt_branch, base, "add", "docs/readme.md")
            blocked = self._git(wt_branch, base, "commit", "-m", "blocked", check=False)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("T003", blocked.stderr)

            # Done task worktree allows committing freely
            (wt_done / "docs" / "readme.md").write_text("# done ok\n", encoding="utf-8")
            self._git(wt_done, base, "add", "docs/readme.md")
            done_ok = self._git(wt_done, base, "commit", "-m", "done ok", check=False)
            self.assertEqual(done_ok.returncode, 0, done_ok.stdout + done_ok.stderr)

            # Unrelated human linked worktree allows committing freely
            (wt_human / "docs" / "readme.md").write_text("# hotfix\n", encoding="utf-8")
            self._git(wt_human, base, "add", "docs/readme.md")
            human_ok = self._git(wt_human, base, "commit", "-m", "hotfix", check=False)
            self.assertEqual(human_ok.returncode, 0, human_ok.stdout + human_ok.stderr)

    def test_parse_name_status_z_normalizes_backslashes_and_copies(self):
        sample = "M\x00src\\a.py\x00R100\x00old\\x.py\x00new\\y.py\x00C090\x00src\\a.py\x00copy\\b.py\x00"
        self.assertEqual(
            hooks._parse_name_status_z(sample),
            ["src/a.py", "old/x.py", "new/y.py", "copy/b.py"],
        )
        self.assertEqual(hooks._parse_name_status_z(""), [])
        for broken in ("M\x00path", "R100\x00old\x00", "M\x00\x00"):
            with self.subTest(broken=broken), self.assertRaises(GitError):
                hooks._parse_name_status_z(broken)

    # ------------------------------------------------------------------ #
    # Real git push tests (pre-push no-push guard)
    # ------------------------------------------------------------------ #

    def test_pre_push_real_git_push_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, bare = self._setup_repo(base, with_remote=True)
            assert bare is not None
            wt = self._create_task_worktree(
                base,
                repo,
                tid="T010",
                status="doing",
                branch="codex/feature-x",
                allow=["src/**"],
                deny=[],
            )
            hooks.install_hooks(repo)

            # Commit an in-scope change inside the task worktree
            (wt / "src" / "app.py").write_text("print('feature x')\n", encoding="utf-8")
            self._git(wt, base, "add", "src/app.py")
            self._git(wt, base, "commit", "-qm", "feature x")

            # 1. Direct push from task worktree is blocked by pre-push
            blocked = self._git(wt, base, "push", "origin", "codex/feature-x", check=False)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("T010", blocked.stderr)
            self.assertIn("atb review T010", blocked.stderr)
            self.assertIn("atb done T010 --merge", blocked.stderr)
            self.assertIn("ATB_ALLOW_TASK_PUSH=1", blocked.stderr)

            # Verify bare remote did NOT receive the branch
            check_ref = subprocess.run(
                ["git", "--git-dir", str(bare), "show-ref", "--verify", "refs/heads/codex/feature-x"],
                env=self._env(base),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(check_ref.returncode, 0)

            # 2. Explicit ATB_ALLOW_TASK_PUSH=1 allows pushing from task worktree
            allowed = self._git(
                wt,
                base,
                "push",
                "origin",
                "codex/feature-x",
                check=False,
                env_extra={"ATB_ALLOW_TASK_PUSH": "1"},
            )
            self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
            check_ref2 = subprocess.run(
                ["git", "--git-dir", str(bare), "show-ref", "--verify", "refs/heads/codex/feature-x"],
                env=self._env(base),
                capture_output=True,
                text=True,
            )
            self.assertEqual(check_ref2.returncode, 0)

            # 3. Pushing from main worktree succeeds cleanly (no-op on main)
            (repo / "docs" / "readme.md").write_text("# main update\n", encoding="utf-8")
            self._git(repo, base, "add", "docs/readme.md")
            self._git(repo, base, "commit", "-qm", "main update")
            main_push = self._git(repo, base, "push", "origin", "main", check=False)
            self.assertEqual(main_push.returncode, 0, main_push.stdout + main_push.stderr)
            self.assertEqual(
                subprocess.run(
                    ["git", "--git-dir", str(bare), "rev-parse", "main"],
                    env=self._env(base),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip(),
                self._git(repo, base, "rev-parse", "main").stdout.strip(),
            )

    def test_pre_push_allows_non_task_worktree_and_python_api_returns_tuples(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, bare = self._setup_repo(base, with_remote=True)
            assert bare is not None
            wt = self._create_task_worktree(base, repo, tid="T011", branch="codex/t11")
            wt_human = base / "wts" / "human-wt"
            self._git(repo, base, "worktree", "add", "-q", "-b", "human/branch", str(wt_human), "main")
            hooks.install_hooks(repo)

            # Direct Python API checks (including corrupt sibling sheet resilience)
            (repo / ".taskboard" / "tasks" / "T999.md").write_text(
                "not a valid sheet\n", encoding="utf-8"
            )
            self.assertEqual(hooks.run_pre_push(cwd=repo), (0, ""))
            code, msg = hooks.run_pre_push(cwd=wt)
            self.assertEqual(code, 1)
            self.assertIn("T011", msg)
            self.assertIn("ATB_ALLOW_TASK_PUSH=1", msg)
            with mock.patch.dict(os.environ, {"ATB_ALLOW_TASK_PUSH": "1"}):
                self.assertEqual(hooks.run_pre_push(cwd=wt), (0, ""))
            with mock.patch.dict(os.environ, {"ATB_SKIP_HOOKS": "1"}):
                self.assertEqual(hooks.run_pre_push(cwd=wt), (0, ""))
            self.assertEqual(hooks.run_pre_push(cwd=wt_human), (0, ""))
            self.assertEqual(hooks.run_pre_commit(cwd=repo), (0, ""))
            self.assertEqual(hooks.run_pre_commit(cwd=wt), (0, ""))  # nothing staged

            # Real push from unrelated human worktree succeeds
            (wt_human / "docs" / "readme.md").write_text("# human push\n", encoding="utf-8")
            self._git(wt_human, base, "add", "docs/readme.md")
            self._git(wt_human, base, "commit", "-qm", "human commit")
            push_ok = self._git(wt_human, base, "push", "origin", "human/branch", check=False)
            self.assertEqual(push_ok.returncode, 0, push_ok.stdout + push_ok.stderr)


if __name__ == "__main__":
    unittest.main()
