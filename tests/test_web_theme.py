"""Guardrails for the console's Apple-style dark-first & soft-light palettes (T069).

Aligned with tokens ``spec.md``:
- Default ``:root`` and ``:root[data-theme="dark"]`` define identical Apple dark
  neutral tokens (``#000000`` / ``#1C1C1E`` / ``#2C2C2E`` / ``#0A84FF``).
- ``:root[data-theme="light"]`` and ``@media (prefers-color-scheme: light)``
  ``:root[data-theme="auto"]`` define identical soft-light tokens with zero
  large-area pure white ``#FFFFFF`` (``#E8E8ED`` / ``#F6F6F8`` / ``#E2E2E8`` /
  ``#0066CC``).
- Zero monospace fonts, zero CSS gradients, zero external CDN URLs, and full
  ``prefers-reduced-motion: reduce`` support.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "src" / "agent_taskboard" / "web"
STYLE_CSS = WEB_DIR / "style.css"
INDEX_HTML = WEB_DIR / "index.html"
APP_JS = WEB_DIR / "app.js"

EXPECTED_DARK_CORE = {
    "--bg-page": "#000000",
    "--bg-surface": "#1C1C1E",
    "--bg-surface-alt": "#2C2C2E",
    "--bg-elevated": "#2C2C2E",
    "--fill-control": "#3A3A3C",
    "--text-primary": "#F5F5F7",
    "--text-secondary": "#98989D",
    "--text-tertiary": "#6E6E73",
    "--text-on-accent": "#FFFFFF",
    "--separator": "rgba(84, 84, 88, 0.58)",
    "--accent": "#0A84FF",
    "--accent-soft": "#64D2FF",
    "--status-success": "#30D158",
    "--status-warning": "#FF9F0A",
    "--status-error": "#FF453A",
}

EXPECTED_LIGHT_CORE = {
    "--bg-page": "#E8E8ED",
    "--bg-surface": "#F6F6F8",
    "--bg-surface-alt": "#E2E2E8",
    "--bg-elevated": "#F8F8FA",
    "--fill-control": "#FAFAFC",
    "--card-top-highlight": "none",
    "--text-primary": "#1D1D1F",
    "--text-secondary": "#5A5A5F",
    "--text-tertiary": "#6E6E73",
    "--text-on-accent": "#FFFFFF",
    "--separator": "rgba(60, 60, 67, 0.16)",
    "--accent": "#0066CC",
    "--accent-soft": "#0E7490",
    "--status-success": "#1D7E36",
    "--status-warning": "#A84A00",
    "--status-error": "#C91224",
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
        self.html = INDEX_HTML.read_text(encoding="utf-8")
        self.js = APP_JS.read_text(encoding="utf-8")

    def _light_blocks(self) -> tuple[dict[str, str], dict[str, str]]:
        pinned_light = _extract_block(self.css, r':root\[data-theme="light"\]')
        media_outer = _extract_block(
            self.css, r"@media\s*\(\s*prefers-color-scheme\s*:\s*light\s*\)"
        )
        media_inner = _extract_block(media_outer, r':root\[data-theme="auto"\]')
        return _parse_vars(pinned_light), _parse_vars(media_inner)

    def test_dark_first_default_and_pinned_dark_match_spec(self):
        root_vars = _parse_vars(_extract_block(self.css, r"(?:^|\n):root"))
        pinned_dark = _parse_vars(
            _extract_block(self.css, r':root\[data-theme="dark"\]')
        )
        for key, expected in EXPECTED_DARK_CORE.items():
            self.assertEqual(root_vars.get(key), expected, f":root {key}")
            self.assertEqual(pinned_dark.get(key), expected, f"[data-theme=dark] {key}")
        for key, value in pinned_dark.items():
            self.assertEqual(
                root_vars.get(key),
                value,
                f":root and [data-theme='dark'] differ on {key}",
            )

    def test_soft_light_blocks_identical_and_no_large_pure_white(self):
        pinned_light, media_light = self._light_blocks()
        self.assertGreater(len(pinned_light), 20)
        self.assertEqual(
            pinned_light,
            media_light,
            "[data-theme='light'] and prefers-color-scheme: light auto block must match",
        )
        for key, expected in EXPECTED_LIGHT_CORE.items():
            self.assertEqual(pinned_light.get(key), expected, f"light {key}")
        for surface in ("--bg-page", "--bg-surface", "--bg-surface-alt", "--bg-elevated"):
            self.assertNotEqual(
                pinned_light[surface].upper(),
                "#FFFFFF",
                f"soft light {surface} must not use pure #FFFFFF",
            )

    def test_default_theme_is_dark_and_three_state_cycle(self):
        self.assertIn('data-theme="dark"', self.html)
        self.assertIn('themes: ["dark", "light", "auto"]', self.js)

    def test_lightweight_liquid_glass_gpu_budget(self):
        self.assertNotIn("liquidDrift", self.css)
        self.assertNotIn("livePulse", self.css)

        chrome = {
            ".topbar", ".detail-panel", ".detail-backdrop",
            ".modal-card", ".cmdk-card", ".toast",
        }
        active_filters = []
        # Read leaf blocks so @supports conditions never count as declarations.
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", self.css.lower()):
            if ".liquid-orb" in selectors:
                self.assertNotRegex(body, r"will-change\s*:[^;]*\btransform\b")

            for prefix, value in re.findall(
                r"(?:^|;)\s*(-webkit-)?backdrop-filter\s*:\s*([^;]+)", body
            ):
                if re.fullmatch(r"none\s*(!important\s*)?", value):
                    continue
                for selector in selectors.split(","):
                    self.assertIn(selector.strip(), chrome)
                if not prefix:
                    active_filters.append(selectors.strip())
                # Check the radius of both standard and WebKit declarations.
                for radius in re.findall(r"blur\(\s*(\d*\.?\d+)px\s*\)", value):
                    self.assertLessEqual(float(radius), 32, selectors.strip())

        self.assertLessEqual(len(active_filters), 5, active_filters)

    def test_no_monospace_gradients_or_external_urls_and_reduced_motion(self):
        lowered_css = self.css.lower()
        for forbidden in (
            "monospace",
            "sf mono",
            "menlo",
            "consolas",
            "linear-gradient",
            "radial-gradient",
            "http://",
            "https://",
        ):
            self.assertNotIn(forbidden, lowered_css, f"forbidden CSS token: {forbidden}")
        for forbidden_url in ("http://", "https://"):
            self.assertNotIn(forbidden_url, self.html.lower())
        self.assertIn("prefers-reduced-motion: reduce", lowered_css)
        self.assertIn('[data-theme="contrast"]', self.css)


if __name__ == "__main__":
    unittest.main()
