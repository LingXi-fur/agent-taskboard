"""Tests for ``atb init`` stack/branch auto-detection and ``--agent-rules``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import config

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class InitAutoDetectTests(unittest.TestCase):
    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, repo: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=self._env(repo),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def _atb(self, repo: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo),
            env=self._env(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def test_detect_test_command_by_stack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Default fallback
            self.assertEqual(
                config.detect_test_command(root),
                ("python3 -m unittest discover -s tests", "python-unittest"),
            )

            # Rust
            rust = root / "rust"
            rust.mkdir()
            (rust / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
            self.assertEqual(config.detect_test_command(rust), ("cargo test", "rust"))

            # Go
            go_dir = root / "go"
            go_dir.mkdir()
            (go_dir / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            self.assertEqual(config.detect_test_command(go_dir), ("go test ./...", "go"))

            # Node / pnpm / yarn / bun
            node_dir = root / "node"
            node_dir.mkdir()
            (node_dir / "package.json").write_text(
                json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8"
            )
            self.assertEqual(config.detect_test_command(node_dir), ("npm test", "node"))
            (node_dir / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
            self.assertEqual(config.detect_test_command(node_dir), ("pnpm test", "pnpm"))

            bun_dir = root / "bun"
            bun_dir.mkdir()
            (bun_dir / "package.json").write_text("{}", encoding="utf-8")
            (bun_dir / "bun.lock").write_text("", encoding="utf-8")
            self.assertEqual(config.detect_test_command(bun_dir), ("bun test", "bun"))

            # Pytest via pyproject.toml
            py_dir = root / "pytest_repo"
            py_dir.mkdir()
            (py_dir / "pyproject.toml").write_text(
                '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
            )
            self.assertEqual(config.detect_test_command(py_dir), ("pytest", "python-pytest"))

            # Makefile fallback
            mk_dir = root / "make_repo"
            mk_dir.mkdir()
            (mk_dir / "Makefile").write_text("test:\n\t./run-tests.sh\n", encoding="utf-8")
            self.assertEqual(config.detect_test_command(mk_dir), ("make test", "make"))

    def test_init_detects_branch_and_stack_and_supports_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-q", "-b", "master")
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")

            res = self._atb(repo, "init", "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["initialized"])
            self.assertEqual(payload["target"], "master")
            self.assertEqual(payload["test"], "cargo test")
            self.assertEqual(payload["detected_stack"], "rust")
            cfg = config.load_config(repo)
            self.assertEqual(cfg.target, "master")
            self.assertEqual(cfg.test, "cargo test")

    def test_init_explicit_target_test_and_idempotent_agent_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-q", "-b", "main")
            (repo / "CLAUDE.md").write_text("# Existing Project Notes\n", encoding="utf-8")

            res = self._atb(
                repo, "init",
                "--target", "develop",
                "--test", "pytest -q",
                "--agent-rules", "CLAUDE.md",
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["target"], "develop")
            self.assertEqual(payload["test"], "pytest -q")
            self.assertEqual(payload["agent_rules"]["action"], "appended")
            text = (repo / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("# Existing Project Notes", text)
            self.assertEqual(text.count(config.AGENT_RULES_START), 1)

            # Re-running updates in place without duplicating
            res2 = self._atb(repo, "init", "--agent-rules", "CLAUDE.md", "--json")
            self.assertEqual(res2.returncode, 0, res2.stderr)
            payload2 = json.loads(res2.stdout)
            self.assertTrue(payload2["already_exists"])
            self.assertEqual(payload2["agent_rules"]["action"], "updated")
            text2 = (repo / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertEqual(text2.count(config.AGENT_RULES_START), 1)

            # Reject path traversal outside repository
            res3 = self._atb(repo, "init", "--agent-rules", "../escape.md")
            self.assertEqual(res3.returncode, 2)


if __name__ == "__main__":
    unittest.main()
