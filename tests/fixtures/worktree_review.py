"""Disposable worktrees shared by review and MCP tests."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import scan, sheet


class WorktreeFixture(unittest.TestCase):
    file = "src/购物车[Sale].ts"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="atb review ")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.repo = self.home / "store"
        (self.repo / "src").mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "ATB_"))}
        env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"), PYTHONUTF8="1")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.name", "Fixture")
        self.git(self.repo, "config", "user.email", "fixture@example.invalid")
        self.git(self.repo, "config", "core.autocrlf", "false")
        self.original = [f"line-{i}\n" for i in range(1, 81)]
        for name in (self.file, "src/购物车S.ts", "src/other.ts"):
            self.write(self.repo, self.original, name)
        (self.repo / "image.bin").write_bytes(b"\0original")
        self.commit(self.repo)
        self.a, self.b = self.checkout("checkout"), self.checkout("coupons")

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              check=True, timeout=60).stdout

    def checkout(self, name, *, detached=False):
        path = self.home / name
        flags = ["--detach"] if detached else ["-b", f"feature/{name}"]
        self.git(self.repo, "worktree", "add", "-q", *flags, str(path), "main")
        return path

    def write(self, tree, lines, name=None):
        (tree / (name or self.file)).write_bytes("".join(lines).encode())

    def edit(self, tree, *lines, text=None, name=None):
        modified = self.original.copy()
        for n in lines:
            modified[n - 1] = (text or f"private-{tree.name}-{n}") + "\n"
        self.write(tree, modified, name)

    def commit(self, tree):
        self.git(tree, "add", "-A")
        self.git(tree, "commit", "-qm", "fixture")

    def indexes(self):
        db = self.repo / ".git"
        indexes = [db / "index", *(db / "worktrees").glob("*/index")]
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in indexes}

    def cli(self, *args, cwd=None, expected=0):
        p = subprocess.run([sys.executable, "-m", "agent_taskboard", *args],
                           cwd=cwd or self.a, capture_output=True, text=True,
                           encoding="utf-8", timeout=90)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, expected, p.stdout + p.stderr)
        return p

    def one(self, **kwargs):
        data = scan.collect_scan(self.repo, lines=True, **kwargs)
        self.assertFalse(data["errors"])
        self.assertEqual(len(data["reviews"]), 1)
        return data["reviews"][0]

    def task(self, tid, branch, **params):
        folder = self.repo / ".taskboard/tasks"
        folder.mkdir(parents=True, exist_ok=True)
        (folder.parent / "config.toml").write_text('target = "main"\n', encoding="utf-8")
        task = sheet.Sheet(id=tid, title="private task title", status="doing", branch=branch,
                           agent=f"agent-{tid}", body="private prompt and instructions\n", **params)
        path = folder / (tid + ".md")
        path.write_text(sheet.dump(task), encoding="utf-8")
        return path
