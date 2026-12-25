"""Release-readiness tests: version consistency and friendly error messages."""

import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class _Base(unittest.TestCase):
    def _env(self, cwd: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(cwd)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _run(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cwd), env=self._env(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args], cwd=str(cwd), env=self._env(cwd),
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )

    def _committed_repo(self, tmp: Path) -> None:
        self._git(tmp, "init", "-q", "-b", "main")
        self._git(tmp, "config", "user.name", "t")
        self._git(tmp, "config", "user.email", "t@t")
        (tmp / "f.txt").write_text("x\n", encoding="utf-8")
        self._git(tmp, "add", "-A")
        self._git(tmp, "commit", "-qm", "base")


class VersionTests(unittest.TestCase):
    def test_pyproject_matches_dunder_version(self):
        import tomllib

        from agent_taskboard import __version__

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")
        self.assertEqual(data["project"]["version"], __version__)

    def test_get_version_matches_dunder(self):
        from agent_taskboard import __version__
        from agent_taskboard.cli import get_version

        self.assertEqual(get_version(), __version__)

    def test_cli_version(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        result = subprocess.run(
            [sys.executable, "-m", "agent_taskboard", "--version"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        from agent_taskboard import __version__

        self.assertEqual(result.stdout.strip(), f"atb {__version__}")


class PackagingTests(unittest.TestCase):
    def test_build_requirements(self):
        """setuptools>=77.0 bundles bdist_wheel and supports PEP 639 license expressions."""
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        requires = data["build-system"]["requires"]

        self.assertFalse(
            any("wheel" in req.lower() for req in requires),
            f"build-system.requires must not list wheel: {requires}",
        )
        setuptools_reqs = [r for r in requires if r.lower().startswith("setuptools")]
        self.assertEqual(len(setuptools_reqs), 1, requires)
        match = re.search(r">=\s*(\d+)\.(\d+)", setuptools_reqs[0])
        self.assertIsNotNone(match, setuptools_reqs[0])
        self.assertGreaterEqual(
            (int(match.group(1)), int(match.group(2))), (77, 0), setuptools_reqs[0]
        )


class ReleaseWorkflowTests(unittest.TestCase):
    workflows = ROOT / ".github" / "workflows"
    release = (workflows / "release.yml").read_text(encoding="utf-8")

    def test_actions_match_ci_and_checkouts_drop_credentials(self):
        ci = (self.workflows / "ci.yml").read_text(encoding="utf-8")
        for action in ("checkout", "setup-python"):
            pattern = rf"uses: actions/{action}@(\S+)"
            expected = re.findall(pattern, ci)
            actual = re.findall(pattern, self.release)
            self.assertTrue(actual)
            self.assertEqual(set(actual), set(expected))
        checkouts = self.release.split("uses: actions/checkout@")[1:]
        for checkout in checkouts:
            step = checkout.split("\n      - ", 1)[0]
            self.assertRegex(step, r"(?m)^ +persist-credentials: false$")

    def test_publication_requires_matching_tag(self):
        from agent_taskboard import __version__

        # Execute the workflow's own Python guard, without GitHub or a YAML dependency.
        step = self.release.split("- name: Verify tag matches package version", 1)[1]
        step = step.split("\n      - ", 1)[0]
        condition = "github.event_name == 'push' || inputs.publish_pypi == true"
        self.assertIn(f"if: {condition}", step)
        script = step.split("python - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
        for ref, allowed in (
            (f"refs/tags/v{__version__}", True),
            ("refs/heads/main", False),
            (f"refs/heads/v{__version__}", False),
            (f"refs/tags/{__version__}", False),
            ("refs/tags/v1.2", False),
            (f"refs/tags/v{__version__}-rc1", False),
            (f"refs/tags/v1{__version__}", False),
        ):
            with self.subTest(ref=ref):
                result = subprocess.run(
                    [sys.executable, "-c", textwrap.dedent(script)],
                    cwd=ROOT, env={**os.environ, "GITHUB_REF": ref},
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode == 0, allowed, result.stderr)
        for name in ("publish-pypi", "github-release"):
            job = self.release.split(f"\n  {name}:\n", 1)[1].split("    steps:", 1)[0]
            self.assertIn("needs: verify-and-build", job)
            self.assertIn("startsWith(github.ref, 'refs/tags/v') &&", job)
            self.assertIn(f"({condition})", job)

    def test_github_release_includes_formula_on_create_and_retry(self):
        job = self.release.split("\n  github-release:", 1)[1]
        self.assertIn("scripts/gen_homebrew_formula.py", job)
        self.assertIn("--output dist/agent-taskboard.rb", job)
        self.assertIn("dist/SHA256SUMS.txt dist/agent-taskboard.rb)", job)
        self.assertIn("gh release view", job)
        self.assertIn('gh release create "$GITHUB_REF_NAME" "${assets[@]}"', job)
        self.assertIn('gh release upload "$GITHUB_REF_NAME" "${assets[@]}" --clobber', job)


class FormulaTests(unittest.TestCase):
    def test_version_only_omitted_for_matching_sdist(self):
        from scripts.gen_homebrew_formula import render_formula

        pypi = "https://files.pythonhosted.org/packages/source/a/agent-taskboard"
        github = "https://github.com/org/repo/releases/download/v1.2.3"
        for url, explicit in (
            (f"{pypi}/agent_taskboard-1.2.3.tar.gz", False),
            (f"{pypi}/agent-taskboard-1.2.3.tar.gz", False),
            (f"{github}/agent_taskboard-1.2.3.tar.gz", False),
            (f"{pypi}/agent_taskboard-1.2.30.tar.gz", True),
            ("https://example.org/latest.tar.gz", True),
        ):
            with self.subTest(url=url):
                formula = render_formula(url=url, sha256="a" * 64, version="1.2.3")
                self.assertEqual('  version "1.2.3"' in formula.splitlines(), explicit)
                self.assertIn(f'  url "{url}"', formula)


class FriendlyErrorTests(_Base):
    def _assert_friendly(self, result: subprocess.CompletedProcess) -> None:
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Traceback", result.stdout)
        self.assertIn("atb: error:", result.stderr)

    def test_not_a_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            result = self._run(tmp, "status")
            self._assert_friendly(result)
            self.assertIn("git repository", result.stderr.lower())

    def test_no_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._git(tmp, "init", "-q", "-b", "main")
            self._git(tmp, "config", "user.name", "t")
            self._git(tmp, "config", "user.email", "t@t")
            self.assertEqual(self._run(tmp, "init").returncode, 0)
            self.assertEqual(self._run(tmp, "new", "Task", "--agent", "opencode").returncode, 0)

            result = self._run(tmp, "start", "T001")
            self._assert_friendly(result)
            self.assertIn("no commits", result.stderr.lower())

    def test_not_initialized(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._committed_repo(tmp)
            result = self._run(tmp, "status")
            self._assert_friendly(result)
            self.assertIn("atb init", result.stderr)

    def test_task_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._committed_repo(tmp)
            self.assertEqual(self._run(tmp, "init").returncode, 0)
            result = self._run(tmp, "show", "T999")
            self._assert_friendly(result)
            self.assertIn("not found", result.stderr.lower())

    def test_corrupt_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._committed_repo(tmp)
            self.assertEqual(self._run(tmp, "init").returncode, 0)
            (tmp / ".taskboard" / "tasks" / "T001.md").write_text(
                '+++\nid = "T001"\ntitle = "x"\nstatus = "todo"\n'
                "this is not valid toml\n+++\n\nbody\n",
                encoding="utf-8",
            )
            result = self._run(tmp, "show", "T001")
            self._assert_friendly(result)
            self.assertIn("T001.md", result.stderr)
            self.assertIn("line", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
