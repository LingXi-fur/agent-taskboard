"""Tests for the zero-dependency terminal live dashboard (atb top)."""

from __future__ import annotations

import contextlib
import io
import os
import unittest

from agent_taskboard import config, demo, top_tui


class TopTuiTests(unittest.TestCase):
    def _sample_snapshot(self) -> dict:
        return {
            "repo_name": "demo-app",
            "target": "main",
            "upstream": {"target": "main", "upstream": "origin/main", "ahead": 1, "behind": 0},
            "summary": {"todo": 1, "doing": 2, "review": 1, "rework": 0, "done": 1, "dropped": 0},
            "tasks": [
                {
                    "id": "T002",
                    "status": "review",
                    "agent": "opencode",
                    "title": "为登录接口增加限流器",
                    "branch": "opencode/ratelimit",
                    "ahead": 2,
                    "behind": 0,
                    "changed_files": 2,
                    "violations": 0,
                    "dirty": 0,
                    "idle_seconds": 120,
                    "last_test": "ok",
                    "ready": True,
                    "blockers": [],
                    "stale": False,
                },
                {
                    "id": "T005",
                    "status": "doing",
                    "agent": "cursor",
                    "title": "Migrate export cache to SQLite",
                    "branch": "cursor/cache-sqlite",
                    "ahead": 1,
                    "behind": 1,
                    "changed_files": 1,
                    "violations": 0,
                    "dirty": 1,
                    "idle_seconds": 18000,
                    "last_test": None,
                    "ready": None,
                    "blockers": [],
                    "stale": True,
                    "stale_reason": "commits exist but no check --test record",
                },
            ],
            "conflicts": {
                "conflicts": [{"a": "T003", "b": "T004", "files": ["src/api/routes.py"]}],
                "drift": [],
            },
            "notes_by_id": {
                "T002": {"by": "opencode", "text": "All 18 unit tests passing"},
            },
            "generated_at": "12:34:56",
        }

    def test_render_frame_bilingual_colors_filters_help_and_narrow_width(self):
        snap = self._sample_snapshot()

        en_plain = top_tui.render_frame(snap, width=100, height=28, lang="en", color=False)
        self.assertNotIn("\033[", en_plain)
        self.assertIn("demo-app", en_plain)
        self.assertIn("CONFLICTS", en_plain)
        self.assertIn("STALE", en_plain)
        self.assertIn("T002", en_plain)
        self.assertIn("READY", en_plain)
        self.assertIn("All 18 unit tests passing", en_plain)

        zh_colored = top_tui.render_frame(snap, width=100, height=28, lang="zh", color=True)
        self.assertIn("\033[", zh_colored)
        self.assertIn("冲突告警", zh_colored)
        self.assertIn("可合并", zh_colored)

        # NO_COLOR disables ANSI even when color=True
        prev = os.environ.get("NO_COLOR")
        os.environ["NO_COLOR"] = "1"
        try:
            no_color_out = top_tui.render_frame(snap, width=100, height=28, lang="en", color=True)
            self.assertNotIn("\033[", no_color_out)
        finally:
            if prev is None:
                os.environ.pop("NO_COLOR", None)
            else:
                os.environ["NO_COLOR"] = prev

        # Stale-only filter hides non-stale T002
        stale_out = top_tui.render_frame(snap, width=90, height=24, stale_only=True, color=False)
        self.assertIn("T005", stale_out)
        self.assertNotIn("T002", stale_out)

        # Help overlay
        help_out = top_tui.render_frame(snap, width=80, height=24, show_help=True, color=False)
        self.assertIn("Keyboard Shortcuts", help_out)

        # Narrow terminal width (60 cols) + CJK characters must not crash
        narrow = top_tui.render_frame(snap, width=60, height=18, lang="zh", color=False)
        for line in narrow.splitlines():
            self.assertLessEqual(top_tui._display_width(line), 60)

        # Empty board
        empty_snap = {**snap, "tasks": [], "conflicts": {"conflicts": [], "drift": []}}
        empty_out = top_tui.render_frame(empty_snap, width=80, height=20, color=False)
        self.assertIn("no tasks", empty_out)

    def test_collect_snapshot_and_run_top_once_on_demo_repo(self):
        env = demo.create_demo_env()
        saved = {k: os.environ.get(k) for k in env.sessions_env}
        os.environ.update(env.sessions_env)
        try:
            cfg = config.load_config(env.repo_root)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = top_tui.run_top(env.repo_root, cfg, once=True, lang="en", color=False)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("T002", out)
            self.assertIn("T005", out)
            self.assertIn("CONFLICTS", out)
            self.assertIn("STALE", out)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            env.cleanup()


if __name__ == "__main__":
    unittest.main()
