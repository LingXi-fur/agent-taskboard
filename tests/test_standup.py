"""Unit tests for ``agent_taskboard.standup`` (daily multi-agent digest)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_taskboard import config, notes, sheet as sheet_mod, standup
from agent_taskboard.errors import AtbError


class StandupTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> None:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def test_parse_since_variants_and_errors(self):
        fixed = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
        dt, spec = standup.parse_since("24h", now=fixed)
        self.assertEqual(spec, "24h")
        self.assertEqual(dt, fixed - timedelta(hours=24))

        dt3, spec3 = standup.parse_since("3d", now=fixed)
        self.assertEqual(spec3, "3d")
        self.assertEqual(dt3, fixed - timedelta(days=3))

        dt_m, spec_m = standup.parse_since("45m", now=fixed)
        self.assertEqual(spec_m, "45m")
        self.assertEqual(dt_m, fixed - timedelta(minutes=45))

        dt_date, _ = standup.parse_since("2026-11-18", now=fixed)
        self.assertEqual(dt_date, datetime(2026, 11, 18, 0, 0, 0, tzinfo=timezone.utc))

        dt_iso, _ = standup.parse_since("2026-11-19T08:30:00Z", now=fixed)
        self.assertEqual(dt_iso, datetime(2026, 11, 19, 8, 30, 0, tzinfo=timezone.utc))

        with self.assertRaises(AtbError):
            standup.parse_since("not-a-date", now=fixed)
        with self.assertRaises(AtbError):
            standup.parse_since("0h", now=fixed)

    def test_collect_and_render_standup_across_all_buckets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self._git(repo, "init", "-q", "-b", "main")
            self._git(repo, "config", "user.name", "tester")
            self._git(repo, "config", "user.email", "tester@example.com")
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "secret.env").write_text("K=1\n", encoding="utf-8")
            (repo / ".taskboard" / "tasks").mkdir(parents=True)
            test_command = f'"{Path(sys.executable).as_posix()}" -c pass'
            (repo / ".taskboard" / "config.toml").write_text(
                'target = "main"\n'
                'worktree_root = "../wts"\n'
                f"test = {json.dumps(test_command)}\n",
                encoding="utf-8",
            )
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "base")
            base_rev = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=str(repo), text=True
            ).strip()

            cfg = config.load_config(repo)
            now = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)

            # Ready review task (T002)
            wt2 = base / "wts" / "T002"
            wt2.parent.mkdir(parents=True, exist_ok=True)
            self._git(repo, "worktree", "add", "-q", "-b", "claude/ready-work", str(wt2), "main")
            (wt2 / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            self._git(wt2, "add", "-A")
            self._git(wt2, "commit", "-qm", "ready work")
            tested_head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=wt2, text=True
            ).strip()
            runs_dir = repo / ".taskboard" / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            (runs_dir / "T002.jsonl").write_text(
                json.dumps({"timestamp": "2026-11-20T11:30:00Z", "head_sha": tested_head,
                            "passed": True, "exit_code": 0}) + "\n",
                encoding="utf-8",
            )

            # Blocked review task (T003 touches denied secret.env + conflicts with T002 on src/a.py)
            wt3 = base / "wts" / "T003"
            self._git(repo, "worktree", "add", "-q", "-b", "codex/blocked-work", str(wt3), "main")
            (wt3 / "src" / "a.py").write_text("x = 999\n", encoding="utf-8")
            (wt3 / "secret.env").write_text("K=2\n", encoding="utf-8")
            self._git(wt3, "add", "-A")
            self._git(wt3, "commit", "-qm", "blocked work")

            # In-progress task (T004) with note
            wt4 = base / "wts" / "T004"
            self._git(repo, "worktree", "add", "-q", "-b", "claude/in-prog", str(wt4), "main")
            (wt4 / "src" / "wip.py").write_text("wip = True\n", encoding="utf-8")
            notes.append_note(repo, "T004", "Waiting on schema review", "claude")

            sheets = [
                # Recent shipped
                sheet_mod.Sheet(
                    id="T001",
                    status="done",
                    title="Shipped auth",
                    agent="claude",
                    created="2026-11-20T09:00:00Z",
                ),
                # Old shipped (outside 24h window)
                sheet_mod.Sheet(
                    id="T000",
                    status="done",
                    title="Ancient task",
                    agent="claude",
                    created="2026-10-01T09:00:00Z",
                ),
                sheet_mod.Sheet(
                    id="T002",
                    status="review",
                    title="Ready API",
                    agent="claude",
                    base=base_rev,
                    branch="claude/ready-work",
                    allow=["src/**"],
                    deny=["secret.env"],
                ),
                sheet_mod.Sheet(
                    id="T003",
                    status="review",
                    title="Blocked secret edit",
                    agent="codex",
                    base=base_rev,
                    branch="codex/blocked-work",
                    allow=["src/**"],
                    deny=["secret.env"],
                ),
                sheet_mod.Sheet(
                    id="T004",
                    status="doing",
                    title="Refactor queue",
                    agent="claude",
                    base=base_rev,
                    branch="claude/in-prog",
                    allow=["src/**"],
                ),
                sheet_mod.Sheet(
                    id="T005",
                    status="todo",
                    title="Unblocked next task",
                    agent="codex",
                    depends=["T001"],
                ),
                sheet_mod.Sheet(
                    id="T006",
                    status="todo",
                    title="Waiting on T004",
                    agent="codex",
                    depends=["T004"],
                ),
            ]

            payload = standup.collect_standup(repo, cfg, sheets, since="24h", now=now)
            self.assertEqual([s["id"] for s in payload["shipped"]], ["T001"])
            self.assertEqual([s["id"] for s in payload["ready"]], ["T002"])
            self.assertEqual([s["id"] for s in payload["blocked"]], ["T003"])
            self.assertIn("scope_violation", payload["blocked"][0]["blockers"])
            self.assertEqual([s["id"] for s in payload["in_progress"]], ["T004"])
            self.assertEqual(payload["in_progress"][0]["dirty"], 1)
            self.assertEqual(payload["in_progress"][0]["last_note"]["text"], "Waiting on schema review")
            self.assertEqual([s["id"] for s in payload["up_next"]], ["T005"])
            self.assertEqual(payload["waiting_on_deps"], 1)
            self.assertGreaterEqual(payload["summary"]["conflicts"], 1)

            # Agent filter isolates claude tasks cleanly
            claude_only = standup.collect_standup(repo, cfg, sheets, since="24h", agent="claude", now=now)
            self.assertEqual(claude_only["window"]["agent_filter"], "claude")
            self.assertEqual(claude_only["blocked"], [])
            self.assertEqual([s["id"] for s in claude_only["ready"]], ["T002"])

            with self.subTest("new commit invalidates the passing review"):
                (wt2 / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
                self._git(wt2, "commit", "-qam", "untested change")
                updated = standup.collect_standup(repo, cfg, sheets, agent="claude", now=now)
                self.assertEqual(updated["ready"], [])
                self.assertEqual([s["id"] for s in updated["blocked"]], ["T002"])
                self.assertEqual(updated["blocked"][0]["blockers"], ["test_not_passed"])

            # Renderers (text & markdown, EN & ZH)
            md_en = standup.render_standup(payload, lang="en", fmt="markdown")
            self.assertIn("## Daily Agent Standup", md_en)
            self.assertIn("`T001`", md_en)
            self.assertIn("`T002`", md_en)
            self.assertIn("`T003`", md_en)
            self.assertIn("Waiting on schema review", md_en)

            md_zh = standup.render_standup(payload, lang="zh", fmt="markdown")
            self.assertIn("每日 Agent 进展简报", md_zh)
            self.assertIn("已就绪（可合并）", md_zh)

            txt_en = standup.render_standup(payload, lang="en", fmt="text")
            self.assertIn("shipped:1", txt_en)
            txt_zh = standup.render_standup(payload, lang="zh", fmt="text")
            self.assertIn("已交付:1", txt_zh)

            with self.assertRaises(AtbError):
                standup.render_standup(payload, fmt="html")


if __name__ == "__main__":
    unittest.main()
