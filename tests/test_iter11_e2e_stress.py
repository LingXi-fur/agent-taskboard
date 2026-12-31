"""Iteration 11 CLI workflows against isolated, local Git repositories."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from agent_taskboard import config, sheet


SRC = Path(__file__).resolve().parents[1] / "src"
ATB = [sys.executable, "-m", "agent_taskboard"]
TEST_COMMAND = f'"{Path(sys.executable).as_posix()}" -c pass'
BRANCH = "codex/ext-feature"


def snapshot(root):
    """Catch new directories, content changes and same-content file rewrites."""
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
        for p in root.rglob("*")
    }


class Iteration11E2EStressTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.board = self.repo / ".taskboard"
        self.tasks = self.board / "tasks"
        self.wt = self.root / "external worktree"
        self.env = {
            k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "ATB_"))
        }
        self.env.update(
            HOME=str(self.root), USERPROFILE=str(self.root),
            XDG_CONFIG_HOME=str(self.root / ".config"),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
            PYTHONPATH=str(SRC), PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.name", "Fixture")
        self.git(self.repo, "config", "user.email", "fixture@example.invalid")
        self.base = self.import_commit(self.repo, "main", "README.md", "base")

    def git(self, cwd, *args, data=None):
        proc = subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, input=data, capture_output=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, (args, proc.stderr))
        return proc.stdout.decode("utf-8").strip()

    def import_commit(self, cwd, branch, path, line, parent=None):
        # All fixture commits share a timestamp so only HEAD can distinguish the runs.
        history = (
            f"commit refs/heads/{branch}\n"
            "committer Fixture <fixture@example.invalid> 1700000000 +0000\n"
            f"data <<END\n{line}\nEND\n"
            + (f"from {parent}\n" if parent else "")
            + f"M 100644 inline {path}\ndata <<END\n{line}\nEND\n\ndone\n"
        )
        self.git(cwd, "fast-import", "--quiet", data=history.encode("utf-8"))
        self.git(cwd, "read-tree", "-m", "-u", "HEAD")
        return self.git(cwd, "rev-parse", "HEAD")

    def atb(self, *args, success=True):
        proc = subprocess.run(
            [*ATB, *args], cwd=self.repo, env=self.env, capture_output=True,
            encoding="utf-8", timeout=60,
        )
        self.assertEqual(proc.returncode == 0, success, (proc.args, proc.returncode, proc.stdout, proc.stderr))
        return proc

    def atb_json(self, *args):
        return json.loads(self.atb(*args, "--json").stdout)

    def init_board(self, extra=""):
        result = self.atb_json("init", "--test", TEST_COMMAND)
        self.assertIs(result["initialized"], True)
        if extra:
            with (self.board / "config.toml").open("a", encoding="utf-8") as f:
                f.write("\n" + extra + "\n")

    def external_worktree(self):
        cfg = config.load_config(self.repo)
        self.assertFalse(self.wt.is_relative_to(config.resolve_worktree_root(cfg)))
        self.git(self.repo, "worktree", "add", "-q", "-b", BRANCH, str(self.wt), "main")
        return self.import_commit(self.wt, BRANCH, "src/ext.py", "value = 1", self.base)

    def check_heads(self, tid, expected):
        result = self.atb_json("check", tid, "--test")
        self.assertIs(result["ok"], True, result)
        runs = self.board / "runs" / f"{tid}.jsonl"
        records = [json.loads(line) for line in runs.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([record["head_sha"] for record in records], expected)
        self.assertEqual(records[-1]["command"], TEST_COMMAND)
        self.assertIs(records[-1]["passed"], True)

    def test_golden_scan_adopt_evidence_freshness_no_autopush_archive_loop(self):
        origin = self.root / "origin.git"
        self.git(self.root, "init", "--bare", "-q", "-b", "main", str(origin))
        self.git(self.repo, "remote", "add", "origin", str(origin))
        self.git(self.repo, "push", "-u", "origin", "main")
        self.assertEqual(self.git(origin, "rev-parse", "main"), self.base)
        self.init_board("push_after_done = true")
        first = self.external_worktree()
        before = snapshot(self.wt)

        scan = self.atb_json("scan")
        linked = [row for row in scan["worktrees"] if row["branch"] == BRANCH]
        self.assertEqual(len(linked), 1, scan)
        self.assertEqual(linked[0]["name"], self.wt.name)
        self.assertEqual(linked[0]["head"], first)
        self.assertEqual(linked[0]["committed"], ["src/ext.py"])

        adopt = ("adopt", str(self.wt), "--agent", "codex")
        preview = self.atb_json(*adopt, "--dry-run")
        self.assertIs(preview["adopted"], False)
        self.assertEqual(list(self.tasks.glob("*.md")), [])
        self.assertEqual(snapshot(self.wt), before)
        receipt = self.atb_json(*adopt)
        self.assertIs(receipt["adopted"], True)
        tid = receipt["id"]
        path = self.tasks / f"{tid}.md"
        self.assertEqual(list(self.tasks.glob("*.md")), [path])
        task = sheet.parse(path.read_text(encoding="utf-8"))
        self.assertEqual((task.id, task.status, task.agent, task.branch), (tid, "doing", "codex", BRANCH))
        self.assertEqual((self.repo / task.extra["worktree"]).resolve(), self.wt.resolve())
        self.assertEqual(snapshot(self.wt), before)
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), first)
        self.assertEqual(self.git(self.wt, "branch", "--show-current"), BRANCH)

        self.check_heads(tid, [first])
        diff = self.atb_json("diff", tid, "--stat")
        self.assertEqual([(f["path"], f["scope"]) for f in diff["files"]], [("src/ext.py", "ok")])
        second = self.import_commit(self.wt, BRANCH, "src/ext.py", "value = 2", first)
        self.assertNotEqual(first, second)
        step = f"atb check {tid} --test"
        for command in ("review", "pr"):
            with self.subTest(command=command):
                report = self.atb_json(command, tid)
                self.assertIs(report["ready"], False)
                evidence = report["test"]
                self.assertEqual(evidence["state"], "stale")
                self.assertIs(evidence["passed"], False)
                self.assertEqual(evidence["tested_head"], first)
                self.assertEqual(evidence["current_head"], second)
                self.assertEqual(evidence["next_step"], step)
                self.assertIn(
                    ("test_not_passed", step),
                    [(b["code"], b.get("next_step")) for b in report["blockers"]],
                )
        blocked = self.atb("done", tid, "--merge", success=False)
        self.assertIn(step, blocked.stderr)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.base)
        self.assertEqual(sheet.parse(path.read_text(encoding="utf-8")).status, "review")

        self.check_heads(tid, [first, second])
        pr = self.atb_json("pr", tid)
        self.assertIs(pr["ready"], True, pr["blockers"])
        self.assertEqual(pr["test"]["tested_head"], second)
        done = self.atb("done", tid, "--merge", "--clean")
        self.assertRegex(done.stderr, r"push_after_done.*deprecated")
        self.assertEqual(self.git(self.repo, "rev-parse", "main^2"), second)
        self.assertEqual(self.git(self.repo, "show", "main:src/ext.py"), "value = 2")
        self.assertFalse(self.wt.exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", BRANCH), "")
        self.assertEqual(self.git(self.repo, "rev-parse", "origin/main"), self.base)
        self.assertEqual(self.git(origin, "rev-parse", "main"), self.base)

        finished = path.read_bytes()
        self.assertEqual(sheet.parse(finished.decode("utf-8")).status, "done")
        result = self.atb_json("archive", "--apply")
        self.assertIs(result["applied"], True)
        self.assertEqual([item["id"] for item in result["moved"]], [tid], result)
        self.assertFalse(path.exists())
        self.assertEqual((self.board / "archive" / path.name).read_bytes(), finished)
        listing = self.atb_json("archive", "--list")
        self.assertEqual([(item["id"], item["status"]) for item in listing["archived"]], [(tid, "done")])

    def test_concurrent_cli_atb_new_stress(self):
        self.init_board()
        titles = [f"Concurrent task {i}" for i in range(12)]
        start = Barrier(len(titles))

        def create(title):
            start.wait(timeout=60)
            with subprocess.Popen(
                [*ATB, "new", title, "--agent", "codex", "--json"],
                cwd=self.repo, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                encoding="utf-8",
            ) as proc:
                try:
                    stdout, stderr = proc.communicate(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise
                return proc.returncode, stdout, stderr

        with ThreadPoolExecutor(max_workers=len(titles)) as pool:
            results = list(pool.map(create, titles))
        self.assertEqual([r for r in results if r[0] != 0], [])
        receipts = [json.loads(stdout) for _, stdout, _ in results]
        ids = [f"T{i:03d}" for i in range(1, 13)]
        self.assertCountEqual([r["id"] for r in receipts], ids)
        self.assertEqual([r["title"] for r in receipts], titles)
        paths = sorted(self.tasks.glob("*.md"))
        self.assertEqual([p.stem for p in paths], ids)
        by_id = {r["id"]: r["title"] for r in receipts}
        for path in paths:
            task = sheet.parse(path.read_text(encoding="utf-8"))
            self.assertEqual(task.id, path.stem)
            self.assertEqual(task.title, by_id[task.id])
            self.assertEqual((task.status, task.agent), ("todo", "codex"))

    def test_adopted_worktree_dry_run_and_status_cli(self):
        self.init_board(f"[runners.codex]\ncommand = {json.dumps(TEST_COMMAND, ensure_ascii=False)}")
        self.external_worktree()
        tid = self.atb_json("adopt", str(self.wt), "--agent", "codex")["id"]
        before = snapshot(self.root)
        plan = self.atb_json("run", tid, "--start", "--dry-run")
        self.assertIs(plan["dry_run"], True)
        self.assertIs(plan["started"], False)
        self.assertEqual(Path(plan["worktree"]), self.wt)
        self.assertIs(plan["worktree_exists"], True)
        self.assertFalse((self.board / "agent-runs").exists())
        self.assertEqual(snapshot(self.root), before)
        status = self.atb_json("run", tid, "--status")
        self.assertIs(status["running"], False)
        self.assertEqual(snapshot(self.root), before)
