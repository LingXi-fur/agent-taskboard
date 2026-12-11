"""Guardrails for the console's theme palettes in ``web/style.css``.

Both dark-theme variable blocks (``@media (prefers-color-scheme: dark)`` and
``[data-theme="dark"]``) must stay identical and adhere to the Apple-style dark
neutral palette, while the light (``:root``) and high-contrast
(``[data-theme="contrast"]``) theme blocks remain unchanged.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STYLE_CSS = ROOT / "src" / "agent_taskboard" / "web" / "style.css"

EXPECTED_LIGHT = {
    "--bg": "#f4f7f9",
    "--panel": "#ffffff",
    "--panel-2": "#f8fafb",
    "--ink": "#17242e",
    "--muted": "#5b7080",
    "--line": "#dbe5ec",
    "--line-strong": "#c3d2dd",
    "--accent": "#0f766e",
    "--accent-2": "#2563eb",
    "--slate": "#475569",
    "--ok": "#0e8a6c",
    "--warn": "#b7791f",
    "--bad": "#c0392b",
    "--chip-bg": "#eef4f3",
    "--lane-bg": "#edf2f5",
    "--focus": "#075e56",
    "--seg-doing": "#0f766e",
    "--seg-review": "#2563eb",
    "--seg-rework": "#b7791f",
    "--seg-done": "#64748b",
    "--seg-test": "#7c8ea0",
    "--seg-merge": "#334155",
    "--seg-note": "#0e7490",
    "--radius": "14px",
    "--shadow": "0 1px 2px rgba(23, 36, 46, 0.06), 0 4px 14px rgba(23, 36, 46, 0.04)",
}

EXPECTED_CONTRAST = {
    "--bg": "#ffffff",
    "--panel": "#ffffff",
    "--panel-2": "#f4f4f4",
    "--ink": "#000000",
    "--muted": "#1f1f1f",
    "--line": "#000000",
    "--line-strong": "#000000",
    "--accent": "#005048",
    "--accent-2": "#1d4ed8",
    "--slate": "#333333",
    "--ok": "#005c00",
    "--warn": "#7a4800",
    "--bad": "#a80000",
    "--chip-bg": "#f0f0f0",
    "--lane-bg": "#f6f6f6",
    "--focus": "#000000",
    "--seg-doing": "#00695c",
    "--seg-review": "#1d4ed8",
    "--seg-rework": "#7a4800",
    "--seg-done": "#333333",
    "--seg-test": "#555555",
    "--seg-merge": "#111111",
    "--seg-note": "#005f73",
    "--shadow": "none",
}

ALLOWED_DARK_VALUES = {
    "#000000",
    "#1C1C1E",
    "#2C2C2E",
    "#3A3A3C",
    "#F5F5F7",
    "#98989D",
    "#6E6E73",
    "rgba(84, 84, 88, 0.60)",
    "rgba(84, 84, 88, 0.85)",
    "#0A84FF",
    "#30D158",
    "#FF9F0A",
    "#FF453A",
    "none",
}


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _extract_braced(css: str, open_brace_index: int) -> str:
    """Return the content inside matching ``{ ... }`` starting at open_brace_index."""
    depth = 0
    for idx in range(open_brace_index, len(css)):
        ch = css[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return css[open_brace_index + 1 : idx]
    raise AssertionError("unclosed CSS block")


def _extract_block(css: str, selector_pattern: str) -> str:
    match = re.search(selector_pattern + r"\s*\{", css)
    if not match:
        raise AssertionError(f"missing CSS block for {selector_pattern!r}")
    return _extract_braced(css, match.end() - 1)


def _parse_vars(block: str) -> dict[str, str]:
    found = {}
    for name, value in re.findall(r"(--[a-zA-Z0-9-]+)\s*:\s*([^;]+);", block):
        found[name.strip()] = re.sub(r"\s+", " ", value.strip())
    return found


class WebThemeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.css = _strip_comments(STYLE_CSS.read_text(encoding="utf-8"))

    def _dark_blocks(self) -> tuple[dict[str, str], dict[str, str]]:
        media_outer = _extract_block(
            self.css, r"@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)"
        )
        media_inner = _extract_block(
            media_outer,
            r':root:not\(\[data-theme="light"\]\):not\(\[data-theme="contrast"\]\)',
        )
        pinned_dark = _extract_block(self.css, r'\[data-theme="dark"\]')
        return _parse_vars(media_inner), _parse_vars(pinned_dark)

    def test_dark_theme_blocks_have_identical_variables(self):
        media_vars, pinned_vars = self._dark_blocks()
        self.assertGreater(len(media_vars), 20, "sanity: dark block defines theme tokens")
        self.assertEqual(
            media_vars,
            pinned_vars,
            "prefers-color-scheme: dark and [data-theme='dark'] must define identical values",
        )

    def test_dark_theme_uses_apple_spec_palette(self):
        _, dark_vars = self._dark_blocks()
        self.assertEqual(dark_vars["--bg"], "#000000")
        self.assertEqual(dark_vars["--panel"], "#1C1C1E")
        self.assertEqual(dark_vars["--panel-2"], "#2C2C2E")
        self.assertEqual(dark_vars["--ink"], "#F5F5F7")
        self.assertEqual(dark_vars["--muted"], "#98989D")
        self.assertEqual(dark_vars["--line"], "rgba(84, 84, 88, 0.60)")
        self.assertEqual(dark_vars["--accent"], "#0A84FF")
        self.assertEqual(dark_vars["--ok"], "#30D158")
        self.assertEqual(dark_vars["--warn"], "#FF9F0A")
        self.assertEqual(dark_vars["--bad"], "#FF453A")
        self.assertEqual(dark_vars["--shadow"], "none")
        for key, value in dark_vars.items():
            self.assertIn(
                value,
                ALLOWED_DARK_VALUES,
                f"dark token {key}={value!r} is outside the Apple dark spec palette",
            )

    def test_light_theme_unchanged(self):
        light_block = _extract_block(self.css, r"(?:^|\n):root")
        self.assertEqual(_parse_vars(light_block), EXPECTED_LIGHT)

    def test_contrast_theme_unchanged(self):
        contrast_block = _extract_block(self.css, r'\[data-theme="contrast"\]')
        self.assertEqual(_parse_vars(contrast_block), EXPECTED_CONTRAST)


if __name__ == "__main__":
    unittest.main()
