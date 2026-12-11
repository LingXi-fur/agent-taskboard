"""Tests for the Apple-style dark/light theme in ``atb board --html``."""

from __future__ import annotations

import re
import unittest

from agent_taskboard import render


def _extract_style(html_text: str) -> str:
    match = re.search(r"<style>(.*?)</style>", html_text, re.DOTALL)
    if not match:
        raise AssertionError("<style> block not found in rendered HTML")
    return match.group(1)


def _extract_root_vars(block: str) -> dict[str, str]:
    return {
        name: value.strip()
        for name, value in re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", block)
    }


def _sample_board_html() -> str:
    tasks = [
        {
            "id": "T001",
            "status": "doing",
            "agent": "opencode",
            "title": "Sample task",
            "branch": "opencode/sample",
            "missing": False,
            "ahead": 1,
            "behind": 0,
            "changed_files": 2,
            "dirty": 1,
            "violations": 0,
            "idle_seconds": 14400,
            "idle_text": "4h",
            "test": "ok",
            "ready": None,
            "blockers": [],
        },
        {
            "id": "T002",
            "status": "done",
            "agent": "claude",
            "title": "Completed task",
            "branch": "",
            "missing": False,
            "ahead": None,
            "behind": None,
            "changed_files": None,
            "dirty": None,
            "violations": None,
            "idle_seconds": None,
            "idle_text": None,
            "test": "",
            "ready": None,
            "blockers": [],
        },
    ]
    summary = {"todo": 0, "doing": 1, "review": 0, "rework": 0, "done": 1, "dropped": 0}
    conflicts = {"conflicts": [], "mergeable": [], "drift": [], "errors": []}
    return render.render_board_html(
        tasks,
        summary,
        conflicts,
        stall_minutes=120,
        generated_at="2026-12-11 08:00",
        lang="zh",
    )


class BoardThemeTests(unittest.TestCase):
    def test_dark_root_tokens_match_apple_spec(self):
        style = _extract_style(_sample_board_html())
        # First :root block is the dark-first default theme.
        root_match = re.search(r"(?m)^:root\s*\{([^}]*)\}", style)
        self.assertIsNotNone(root_match, "default :root block not found")
        dark_vars = _extract_root_vars(root_match.group(1))

        expected_dark = {
            "--bg": "#000000",
            "--panel": "#1C1C1E",
            "--panel-2": "#2C2C2E",
            "--fg": "#F5F5F7",
            "--muted": "#98989D",
            "--faint": "#6E6E73",
            "--border": "rgba(84, 84, 88, 0.60)",
            "--accent": "#0A84FF",
            "--ok": "#30D158",
            "--warn": "#FF9F0A",
            "--bad": "#FF453A",
        }
        for key, value in expected_dark.items():
            self.assertEqual(dark_vars.get(key), value, f"dark token {key} mismatch")

        # Keep existing variable names plus at most --panel-2 and --faint.
        self.assertEqual(set(dark_vars.keys()), set(expected_dark.keys()))

    def test_light_media_block_exists_with_apple_spec_tokens(self):
        style = _extract_style(_sample_board_html())
        light_match = re.search(
            r"@media\s*\(prefers-color-scheme:\s*light\)\s*\{\s*:root\s*\{([^}]*)\}",
            style,
            re.DOTALL,
        )
        self.assertIsNotNone(light_match, "prefers-color-scheme: light :root block not found")
        light_vars = _extract_root_vars(light_match.group(1))

        expected_light = {
            "--bg": "#F5F5F7",
            "--panel": "#FFFFFF",
            "--fg": "#1D1D1F",
            "--muted": "#6E6E73",
            "--border": "rgba(60, 60, 67, 0.29)",
            "--accent": "#0071E3",
            "--ok": "#248A3D",
            "--warn": "#B25000",
            "--bad": "#D70015",
        }
        for key, value in expected_light.items():
            self.assertEqual(light_vars.get(key), value, f"light token {key} mismatch")

    def test_no_gradients_shadows_or_legacy_github_colors(self):
        html_text = _sample_board_html()
        style = _extract_style(html_text)
        lowered = style.lower()

        for forbidden in (
            "linear-gradient",
            "radial-gradient",
            "box-shadow",
            "#0e1116",
            "#161b22",
            "#58a6ff",
            "#f6f8fa",
            "#0969da",
            "rgba(207, 34, 46",
        ):
            self.assertNotIn(forbidden, lowered, f"unexpected forbidden CSS token: {forbidden}")

        self.assertNotIn("http://", html_text)
        self.assertNotIn("https://", html_text)

    def test_typography_radii_and_stall_indicator_rules(self):
        style = _extract_style(_sample_board_html())
        self.assertIn(
            '-apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif',
            style,
        )
        self.assertIn("font-variant-numeric: tabular-nums", style)
        self.assertIn("border-radius: 12px", style)
        self.assertIn("border-radius: 6px", style)
        self.assertNotIn("border-radius: 999px", style)
        # Stalled row uses a 3px --bad leading bar without whole-row red tint.
        self.assertIn("tr.stall-row td:first-child::before", style)
        self.assertIn("width: 3px", style)


if __name__ == "__main__":
    unittest.main()
