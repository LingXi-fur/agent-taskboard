"""Tests for the zero-dependency terminal live dashboard (atb top)."""

from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import config, demo, sheet, standup, top_tui
from agent_taskboard.errors import AtbError, GitError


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

        with mock.patch.dict(os.environ, {"NO_COLOR": ""}):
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

        snap["conflicts"]["pending"] = [{"a": "T003", "b": "T005", "files": ["work.py"]}]
        frame = top_tui.render_frame(snap, width=100, height=28, lang="en", color=False)
        self.assertIn("PENDING", frame)
        self.assertIn("work.py", frame)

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

            # Enriched snapshot metadata from already-loaded sheets/checks/notes
            snap = top_tui.collect_snapshot(env.repo_root, cfg, lang="en")
            by_id = {row["id"]: row for row in snap["tasks"]}

            t002 = by_id["T002"]
            self.assertEqual(t002["allow"], ["src/api/ratelimit.py", "tests/**"])
            self.assertEqual(t002["deny"], ["src/auth/tokens.py"])
            self.assertEqual(t002["depends"], ["T001"])
            self.assertTrue(t002["issue"] is None or isinstance(t002["issue"], str))
            self.assertEqual(t002["test_exit_code"], 0)
            self.assertAlmostEqual(t002["test_duration"], 0.42, places=2)
            self.assertIn("unittest", t002["test_cmd"])
            self.assertGreaterEqual(len(t002["recent_notes"]), 1)
            self.assertIn("RPM cap", t002["recent_notes"][-1]["text"])

            # Every enriched row carries consistent types for detail inspector fields
            for row in snap["tasks"]:
                self.assertIsInstance(row["allow"], list)
                self.assertIsInstance(row["deny"], list)
                self.assertIsInstance(row["depends"], list)
                self.assertIsInstance(row["recent_notes"], list)
                self.assertLessEqual(len(row["recent_notes"]), 3)
                self.assertIn("issue", row)
                self.assertIn("test_cmd", row)
                self.assertIn("test_duration", row)
                self.assertIn("test_exit_code", row)

            # Detail overlay on real demo snapshot (T002 is first in review rank)
            frame_detail = top_tui.render_frame(
                snap, width=80, height=26, selected_idx=0, lang="en", color=False, show_detail=True
            )
            self.assertIn("T002", frame_detail)
            self.assertIn("src/api/ratelimit.py", frame_detail)
            self.assertIn("0.42s", frame_detail)
            if t002["issue"]:
                self.assertIn(t002["issue"], frame_detail)
            for line in frame_detail.splitlines():
                self.assertLessEqual(top_tui._display_width(line), 80)

            # Live standup payload + overlay render on real demo repo
            payload = top_tui._collect_standup_payload(env.repo_root, cfg)
            standup_en = standup.render_standup(payload, lang="en", fmt="text")
            frame_standup = top_tui.render_frame(
                snap,
                width=80,
                height=26,
                lang="en",
                color=False,
                show_standup=True,
                standup_text=standup_en,
            )
            self.assertIn("Daily Standup (24h)", frame_standup)
            self.assertIn("T002", frame_standup)
            for line in frame_standup.splitlines():
                self.assertLessEqual(top_tui._display_width(line), 80)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            env.cleanup()

    def _rich_detail_snapshot(self) -> dict:
        snap = self._sample_snapshot()
        snap["tasks"][0].update(
            {
                "title": "为登录接口增加限流器并校验中文字符宽度截断边界",
                "issue": "#42",
                "allow": ["src/api/ratelimit.py", "tests/**"],
                "deny": ["src/auth/tokens.py"],
                "depends": ["T001"],
                "test_cmd": "python3 -m unittest discover -s tests",
                "test_duration": 0.42,
                "test_exit_code": 0,
                "ready": False,
                "blockers": [
                    {
                        "code": "scope_violation",
                        "message": "touched denied src/auth/tokens.py",
                    }
                ],
                "stale": True,
                "stale_reason": "waiting on reviewer sign-off for 4h",
                "recent_notes": [
                    {
                        "timestamp": "2026-12-24T06:00:00Z",
                        "by": "opencode",
                        "text": "完成限流器初版实现",
                    },
                    {
                        "timestamp": "2026-12-24T07:15:00Z",
                        "by": "reviewer",
                        "text": "请撤回对 tokens.py 的越界修改",
                    },
                    {
                        "timestamp": "2026-12-24T08:00:00Z",
                        "by": "opencode",
                        "text": "All 18 unit tests passing after cleanup",
                    },
                ],
            }
        )
        return snap

    def test_render_frame_detail_overlay_bilingual_and_cjk_narrow(self):
        snap = self._rich_detail_snapshot()

        en_detail = top_tui.render_frame(
            snap, width=100, height=28, selected_idx=0, lang="en", color=False, show_detail=True
        )
        self.assertIn("Task Detail", en_detail)
        self.assertIn("Press d / Enter / Esc to close", en_detail)
        self.assertIn("T002", en_detail)
        self.assertIn("#42", en_detail)
        self.assertIn("opencode/ratelimit", en_detail)
        self.assertIn("+2/-0", en_detail)
        self.assertIn("src/api/ratelimit.py, tests/**", en_detail)
        self.assertIn("src/auth/tokens.py", en_detail)
        self.assertIn("T001", en_detail)
        self.assertIn("PASS", en_detail)
        self.assertIn("0.42s", en_detail)
        self.assertIn("scope_violation", en_detail)
        self.assertIn("waiting on reviewer sign-off", en_detail)
        self.assertIn("完成限流器初版实现", en_detail)
        self.assertIn("All 18 unit tests passing after cleanup", en_detail)

        zh_detail = top_tui.render_frame(
            snap, width=100, height=28, selected_idx=0, lang="zh", color=False, show_detail=True
        )
        self.assertIn("任务详情", zh_detail)
        self.assertIn("按 d / Enter / Esc 返回列表", zh_detail)
        self.assertIn("允许范围", zh_detail)
        self.assertIn("禁止范围", zh_detail)
        self.assertIn("前置依赖", zh_detail)
        self.assertIn("关联 Issue", zh_detail)
        self.assertIn("阻塞项", zh_detail)
        self.assertIn("最近备注", zh_detail)
        self.assertIn("完成限流器初版实现", zh_detail)

        # Strict width & height clamping at width=60 with CJK text in both EN and ZH
        for lang in ("en", "zh"):
            for height in (24, 18):
                narrow = top_tui.render_frame(
                    snap,
                    width=60,
                    height=height,
                    selected_idx=0,
                    lang=lang,
                    color=False,
                    show_detail=True,
                )
                narrow_lines = narrow.splitlines()
                self.assertLessEqual(len(narrow_lines), height)
                for line in narrow_lines:
                    self.assertLessEqual(top_tui._display_width(line), 60)

        # Switching selected_idx renders the second task cleanly
        second = top_tui.render_frame(
            snap, width=90, height=26, selected_idx=1, lang="en", color=False, show_detail=True
        )
        self.assertIn("[2/2]", second)
        self.assertIn("T005", second)
        self.assertIn("cursor/cache-sqlite", second)

        # Empty task list in detail view does not crash
        empty_snap = {**snap, "tasks": [], "conflicts": {"conflicts": [], "drift": []}}
        empty_detail = top_tui.render_frame(
            empty_snap, width=60, height=18, lang="en", color=False, show_detail=True
        )
        self.assertIn("No task selected", empty_detail)
        for line in empty_detail.splitlines():
            self.assertLessEqual(top_tui._display_width(line), 60)

    def test_render_frame_standup_overlay_bilingual_and_narrow(self):
        snap = self._sample_snapshot()
        standup_en = (
            "Daily Agent Standup (24h)\n"
            "shipped:1  ready:1  blocked:1  in-progress:2  stale:1  conflicts:1\n\n"
            "Ready to merge:\n"
            "  [ready]  T002 @opencode  Add rate limiter for /api/v1/login (+2, 2 files)\n\n"
            "Blocked / Conflicts:\n"
            "  [block]  T003 @codex  Refactor user profile serializer (scope_violation)\n"
            "  [conf]   T003 <-> T004  (src/api/routes.py)\n\n"
            "In progress:\n"
            "  [doing ] T005 @cursor  Migrate export cache to SQLite [STALE:idle 5h, dirty=1]"
        )
        standup_zh = (
            "每日 Agent 进展简报（最近 24h）\n"
            "已交付:1  可合并:1  阻塞:1  进行中:2  卡住:1  冲突:1\n\n"
            "已就绪（可合并）:\n"
            "  [ready]  T002 @opencode  为登录接口增加限流器并校验超长中文标题截断 (+2, 2 files)\n\n"
            "阻塞与冲突:\n"
            "  [block]  T003 @codex  重构用户资料序列化并排查范围越界告警 (scope_violation)\n"
            "  [conf]   T003 <-> T004  (src/api/routes.py)"
        )

        en_frame = top_tui.render_frame(
            snap,
            width=60,
            height=22,
            lang="en",
            color=False,
            show_standup=True,
            standup_text=standup_en,
        )
        self.assertIn("Daily Standup (24h)", en_frame)
        self.assertIn("T002", en_frame)
        self.assertLessEqual(len(en_frame.splitlines()), 22)
        for line in en_frame.splitlines():
            self.assertLessEqual(top_tui._display_width(line), 60)

        zh_frame = top_tui.render_frame(
            snap,
            width=60,
            height=22,
            lang="zh",
            color=False,
            show_standup=True,
            standup_text=standup_zh,
        )
        self.assertIn("每日站会摘要 (24h)", zh_frame)
        self.assertIn("按 u / Esc 返回列表", zh_frame)
        self.assertLessEqual(len(zh_frame.splitlines()), 22)
        for line in zh_frame.splitlines():
            self.assertLessEqual(top_tui._display_width(line), 60)

        # Empty standup text renders graceful placeholder
        empty_frame = top_tui.render_frame(
            snap, width=60, height=18, lang="en", color=False, show_standup=True, standup_text=None
        )
        self.assertIn("no standup digest", empty_frame)
        for line in empty_frame.splitlines():
            self.assertLessEqual(top_tui._display_width(line), 60)

    def test_radar_scans_tracked_and_unmanaged_worktrees(self):
        with demo.scan_repository() as repo:
            board = repo / ".taskboard"
            (board / "tasks").mkdir(parents=True)
            (board / "config.toml").write_text('target = "refs/heads/main"\n', encoding="utf-8")
            for task in (
                sheet.Sheet("T001", "Payments", "doing", branch="codex/payments"),
                sheet.Sheet("T002", "Setup", "todo", extra={"worktree": "../setup"}),
                sheet.Sheet("T003", "Old checkout", "done", branch="claude/checkout"),
            ):
                (board / "tasks" / f"{task.id}.md").write_text(sheet.dump(task), encoding="utf-8")

            payload = top_tui._collect_radar_payload(repo, config.load_config(repo))
            self.assertNotIn("error", payload)
            self.assertNotIn(str(repo.parent), str(payload))
            self.assertEqual(payload["target"]["ref"], "main")
            self.assertEqual(payload["counts"], {
                "worktrees": 5, "conflicts": 1, "pending": 1,
                "mergeable": 1, "adoptable": 2, "errors": 0,
            })
            trees = {r["branch"]: r for r in payload["worktrees"]}
            self.assertFalse(trees["main"]["adoptable"])
            self.assertEqual(trees["codex/payments"]["task_id"], "T001")
            self.assertFalse(trees["codex/payments"]["adoptable"])
            self.assertEqual(trees["docs/setup"]["task_id"], "T002")
            self.assertFalse(trees["docs/setup"]["adoptable"])
            self.assertIsNone(trees["claude/checkout"]["task_id"])
            self.assertTrue(trees["claude/checkout"]["adoptable"])
            conflict = next(r for r in payload["reviews"] if r["kind"] == "conflicts")
            self.assertEqual(conflict["file"], "src/routes.ts")
            self.assertEqual(conflict["shared"], [[1, 1]])
            self.assertEqual({conflict["a"], conflict["b"]}, {
                trees["codex/payments"]["id"], trees["claude/checkout"]["id"],
            })
            self.assertRegex(conflict["id"], r"^[0-9a-f]{20}$")
            frame = top_tui.render_frame({}, show_radar=True, radar_payload=payload, color=False)
            self.assertNotIn(str(repo.parent), frame)
            self.assertIn(f"--file src/routes.ts --handoff {conflict['id']}", frame)
            self.assertIn("Shared base line 1", frame)
            self.assertIn("[PENDING]", frame)
            self.assertIn("[MERGEABLE]", frame)

    def test_render_radar_bilingual_color_and_terminal_bounds(self):
        payload = {
            "counts": {"worktrees": 3, "conflicts": 1, "adoptable": 1, "pending": 0},
            "reviews": [{
                "kind": "conflicts", "file": "src/入口.py", "a": "W2", "b": "W3",
                "shared": [[12, 3]], "id": "0123456789abcdef0123",
            }],
            "worktrees": [
                {"id": "W1", "name": "repo", "branch": "main"},
                {"id": "W2", "name": "tracked", "branch": "codex/ui", "task_id": "T123"},
                {"id": "W3", "name": "修复", "branch": "fix/入口", "adoptable": True},
            ],
        }
        for lang, title, where, tag in (
            ("en", "Worktree Radar", "Shared base lines 12–14", "[adoptable]"),
            ("zh", "工作树雷达", "共同基准第 12–14 行", "[可接管]"),
        ):
            for color, no_color in ((False, ""), (True, ""), (True, "1")):
                with self.subTest(lang=lang, color=color, no_color=no_color), mock.patch.dict(
                    os.environ, {"NO_COLOR": no_color}
                ):
                    for width, height in ((80, 20), (60, 14), (37, 8), (2, 2), (1, 1)):
                        frame = top_tui.render_frame(
                            self._sample_snapshot(), width=width, height=height, lang=lang,
                            color=color, show_radar=True, radar_payload=payload,
                        )
                        self.assertEqual("\033[" in frame, color and not no_color)
                        plain = re.sub(r"\033\[[0-9;]*m", "", frame)
                        self.assertLessEqual(len(plain.splitlines()), height)
                        for line in plain.splitlines():
                            self.assertEqual(top_tui._display_width(line), width)
                        if width >= 60:
                            for expected in (
                                title, "[CONFLICT]", "W2 ↔ W3", where, "T123", tag,
                                "--file 'src/入口.py' --handoff 0123456789abcdef0123",
                                "fix/入口", "修复", "atb adopt",
                            ):
                                self.assertIn(expected, plain)

    def test_radar_empty_incomplete_and_failed_scans(self):
        for lang, clean, failure in (
            ("en", "No conflicts", "Scan failed"),
            ("zh", "未发现冲突", "扫描失败"),
        ):
            empty = top_tui.render_frame({}, lang=lang, show_radar=True, color=False)
            self.assertIn(clean, empty)
            for error in (AtbError, GitError, OSError, ValueError):
                with (
                    mock.patch.object(top_tui.gitops, "branch_exists", return_value=False),
                    mock.patch.object(top_tui.scan, "collect_scan", side_effect=error("/private/repo")) as scan,
                ):
                    payload = top_tui._collect_radar_payload(Path("/private/repo"), config.Config())
                self.assertIsNone(scan.call_args.kwargs["target"])
                self.assertIn("error", payload)
                self.assertNotIn("/private/repo", str(payload))
                frame = top_tui.render_frame({}, lang=lang, show_radar=True, radar_payload=payload)
                self.assertIn(failure, frame)
                self.assertNotIn(clean, frame)
                self.assertNotIn("/private/repo", frame)

        partial = {
            "target": {"ref": "main"}, "reviews": [], "unreviewed": 0,
            "conflicts": [], "pending": [], "mergeable": [],
            "errors": [{"code": "worktrees_changed"}],
            "worktrees": [{"id": "W2", "branch": "feature", "name": "bad\n\033[2J"}],
        }
        with (
            mock.patch.object(top_tui.scan, "collect_scan", return_value=partial),
            mock.patch.object(top_tui._cli(), "_load_tasks", return_value=[]),
        ):
            payload = top_tui._collect_radar_payload(Path("."), config.Config(target=""))
        self.assertEqual(payload["counts"]["adoptable"], 0)
        frame = top_tui.render_frame({}, show_radar=True, radar_payload=payload, color=False)
        self.assertIn("Incomplete scan", frame)
        self.assertNotIn("No conflicts", frame)
        self.assertNotIn("atb adopt", frame)
        self.assertNotIn("\033", frame)

    def test_help_overlay_documents_detail_standup_and_radar_shortcuts(self):
        snap = self._sample_snapshot()
        en_help = top_tui.render_frame(snap, width=80, height=24, lang="en", show_help=True, color=False)
        self.assertIn("d / Enter", en_help)
        self.assertIn("detail", en_help.lower())
        self.assertIn("standup", en_help.lower())
        self.assertIn("[d/Enter] detail", en_help)
        self.assertIn("[u] standup", en_help)
        self.assertIn("[r] radar", en_help)
        self.assertIn("Toggle Worktree Radar & line overlaps", en_help)
        self.assertIn("R / Space", en_help)

        zh_help = top_tui.render_frame(snap, width=80, height=24, lang="zh", show_help=True, color=False)
        self.assertIn("d / Enter", zh_help)
        self.assertIn("任务详情", zh_help)
        self.assertIn("每日站会", zh_help)
        self.assertIn("[r] 雷达", zh_help)
        self.assertIn("切换工作树雷达与行级重叠", zh_help)
        for line in zh_help.splitlines():
            self.assertLessEqual(top_tui._display_width(line), 80)

    def test_interactive_key_loop_overlays_navigation_and_refresh(self):
        snap = self._rich_detail_snapshot()
        cfg = config.Config()
        fake_payload = {
            "window": {"since_spec": "24h", "agent_filter": None},
            "summary": {"shipped": 1, "ready": 1, "blocked": 0, "in_progress": 1, "stale": 1, "conflicts": 0},
            "shipped": [],
            "ready": [{"id": "T002", "agent": "opencode", "title": "Rate limiter", "ahead": 2, "files_changed": 2}],
            "blocked": [],
            "in_progress": [],
            "up_next": [],
            "waiting_on_deps": 0,
            "conflicts": {"conflicts": [], "drift": []},
        }

        rendered_calls: list[dict] = []
        orig_render = top_tui.render_frame

        def spy_render(*args, **kwargs):
            rendered_calls.append(dict(kwargs))
            return orig_render(*args, **kwargs)

        keys = iter([
            "\r", "j", "u", "l", "R", "?", "ESC", "d", "ESC",
            "r", "R", " ", "r", "r", "ESC", "u", "r", "?", "r", "d", "r", "u", "q",
        ])

        class _FakeTtyStream(io.StringIO):
            def isatty(self) -> bool:
                return True

            def fileno(self) -> int:
                return 0

        fake_out = _FakeTtyStream()
        fake_in = _FakeTtyStream()

        patches = [
            mock.patch.object(sys, "stdout", fake_out),
            mock.patch.object(sys, "stdin", fake_in),
            mock.patch.object(top_tui, "collect_snapshot", return_value=snap),
            mock.patch.object(top_tui, "render_frame", side_effect=spy_render),
            mock.patch.object(top_tui, "_read_key_posix", side_effect=lambda _t: next(keys)),
            mock.patch.object(top_tui, "_read_key_windows", side_effect=lambda _t: next(keys)),
        ]
        if os.name != "nt":
            import termios
            import tty

            patches.extend(
                [
                    mock.patch.object(termios, "tcgetattr", return_value=[]),
                    mock.patch.object(termios, "tcsetattr"),
                    mock.patch.object(tty, "setcbreak"),
                ]
            )

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            mock_standup = stack.enter_context(
                mock.patch.object(top_tui, "_collect_standup_payload", return_value=fake_payload)
            )
            mock_radar = stack.enter_context(
                mock.patch.object(top_tui, "_collect_radar_payload", side_effect=[
                    {"counts": {"pending": n}} for n in range(7)
                ])
            )
            rc = top_tui.run_top(Path("/tmp/fake-repo"), cfg, interval=60.0, lang="en", color=False)

        self.assertEqual(rc, 0)
        # 0: initial board
        self.assertFalse(rendered_calls[0]["show_detail"])
        self.assertFalse(rendered_calls[0]["show_standup"])
        # 1: Enter opens detail on idx 0
        self.assertTrue(rendered_calls[1]["show_detail"])
        self.assertEqual(rendered_calls[1]["selected_idx"], 0)
        # 2: j moves selection to idx 1 while detail stays open
        self.assertTrue(rendered_calls[2]["show_detail"])
        self.assertEqual(rendered_calls[2]["selected_idx"], 1)
        # 3: u opens standup (closes detail) and lazily collects standup once
        self.assertTrue(rendered_calls[3]["show_standup"])
        self.assertFalse(rendered_calls[3]["show_detail"])
        self.assertIn("Daily Agent Standup", rendered_calls[3]["standup_text"] or "")
        # 4: l switches language to zh and updates standup text to Chinese
        self.assertEqual(rendered_calls[4]["lang"], "zh")
        self.assertTrue(rendered_calls[4]["show_standup"])
        self.assertIn("每日 Agent 进展简报", rendered_calls[4]["standup_text"] or "")
        # 5: R refreshes standup while standup overlay is active
        self.assertTrue(rendered_calls[5]["show_standup"])
        self.assertEqual(mock_standup.call_count, 3)  # initial, R, reopen after board refresh
        # 6: ? opens help (closes standup)
        self.assertTrue(rendered_calls[6]["show_help"])
        self.assertFalse(rendered_calls[6]["show_standup"])
        # 7: ESC closes help
        self.assertFalse(rendered_calls[7]["show_help"])
        # 8: d opens detail
        self.assertTrue(rendered_calls[8]["show_detail"])
        # 9: ESC closes detail
        self.assertFalse(rendered_calls[9]["show_detail"])

        # Open, refresh twice, close with r, reopen, close with Esc, then switch overlays.
        self.assertTrue(all(c["radar_payload"] is None for c in rendered_calls[:10]))
        overlays = []
        for call in rendered_calls[10:]:
            visible = [k for k in ("help", "detail", "standup", "radar") if call[f"show_{k}"]]
            self.assertLessEqual(len(visible), 1)
            overlays.append(visible[0] if visible else "board")
        self.assertEqual(overlays, [
            "radar", "radar", "radar", "board", "radar", "board",
            "standup", "radar", "help", "radar", "detail", "radar", "standup",
        ])
        self.assertEqual(mock_radar.call_count, 7)
        self.assertEqual(
            [c["radar_payload"]["counts"]["pending"] for c in rendered_calls if c["show_radar"]],
            list(range(7)),
        )


if __name__ == "__main__":
    unittest.main()
