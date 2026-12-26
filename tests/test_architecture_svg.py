"""Validation guard for pure-SVG documentation & branding assets.

Validates both:
- ``docs/assets/architecture.svg`` (1200x420 README 4-stage control plane diagram)
- ``docs/assets/social-preview.svg`` (1280x640 GitHub Social Preview banner)

Ensures every SVG asset stays valid XML, matches its exact viewBox/dimensions,
is strictly self-contained (zero scripts, event handlers, ``javascript:``, or
external http(s) URLs), and accurately conveys key ``agent-taskboard`` concepts.
"""

from __future__ import annotations

import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SVG_PATH = ROOT / "docs" / "assets" / "architecture.svg"
SOCIAL_PREVIEW_SVG_PATH = ROOT / "docs" / "assets" / "social-preview.svg"
SVG_XMLNS = 'xmlns="http://www.w3.org/2000/svg"'


class _SafeSvgMixin:
    """Shared XML, dimension, and security invariants for pure-SVG assets."""

    ASSET_PATH: Path
    EXPECTED_WIDTH: str
    EXPECTED_HEIGHT: str

    def setUp(self):
        self.assertTrue(self.ASSET_PATH.is_file(), f"Missing SVG asset: {self.ASSET_PATH}")
        self.raw = self.ASSET_PATH.read_text(encoding="utf-8")
        self.root = ET.fromstring(self.raw)

    def _extracted_text(self) -> str:
        return " ".join(
            chunk.strip()
            for elem in self.root.iter()
            for chunk in (elem.text, elem.tail)
            if chunk and chunk.strip()
        )

    def test_valid_svg_root_and_viewbox(self):
        self.assertTrue(
            self.root.tag.endswith("svg"),
            f"Expected root tag ending with 'svg', got {self.root.tag!r}",
        )
        expected_vb = f"0 0 {self.EXPECTED_WIDTH} {self.EXPECTED_HEIGHT}"
        self.assertEqual(self.root.attrib.get("viewBox", ""), expected_vb)
        self.assertEqual(self.root.attrib.get("width"), self.EXPECTED_WIDTH)
        self.assertEqual(self.root.attrib.get("height"), self.EXPECTED_HEIGHT)

    def test_no_scripts_or_event_handlers(self):
        lower = self.raw.lower()
        self.assertNotIn("<script", lower)
        self.assertNotIn("javascript:", lower)
        for elem in self.root.iter():
            local_tag = elem.tag.rsplit("}", 1)[-1].lower()
            self.assertNotEqual(local_tag, "script")
            for attr in elem.attrib:
                local_attr = attr.rsplit("}", 1)[-1].lower()
                self.assertFalse(
                    local_attr.startswith("on"),
                    f"Disallowed event handler attribute {attr!r} on <{local_tag}>",
                )

    def test_no_external_http_or_https_urls(self):
        # Allow only the standard W3C SVG namespace declaration on <svg>;
        # reject any other http:// or https:// URL anywhere in the file.
        stripped = self.raw.replace(SVG_XMLNS, "")
        urls = re.findall(r"https?://\S+", stripped, flags=re.IGNORECASE)
        self.assertEqual(urls, [], f"Unexpected external URL(s) in SVG: {urls}")
        self.assertNotIn("http://", stripped.lower())
        self.assertNotIn("https://", stripped.lower())


class ArchitectureSvgTests(_SafeSvgMixin, unittest.TestCase):
    ASSET_PATH = SVG_PATH
    EXPECTED_WIDTH = "1200"
    EXPECTED_HEIGHT = "420"

    def test_mentions_key_architecture_concepts(self):
        text_content = self._extracted_text()
        lower_text = text_content.lower()

        for concept in ("worktree", "mcp", "merge-tree", "atb"):
            self.assertIn(
                concept,
                lower_text,
                f"Expected architecture concept {concept!r} in SVG text",
            )

        self.assertIn("24 Native MCP Tools", text_content)

        for stage in (
            "Spec & Intake",
            "Isolated Execution",
            "Verification & Observability",
            "Human Control & Merge",
        ):
            self.assertIn(stage, text_content)


class SocialPreviewSvgTests(_SafeSvgMixin, unittest.TestCase):
    ASSET_PATH = SOCIAL_PREVIEW_SVG_PATH
    EXPECTED_WIDTH = "1280"
    EXPECTED_HEIGHT = "640"

    def test_mentions_key_social_preview_concepts(self):
        text_content = self._extracted_text()
        lower_text = text_content.lower()

        for concept in ("agent-taskboard", "atb", "worktree", "merge-tree", "mcp", "tui"):
            self.assertIn(
                concept,
                lower_text,
                f"Expected social preview concept {concept!r} in SVG text",
            )

        for required_copy in (
            "OPEN SOURCE · ZERO DEPENDENCIES · LOCAL-FIRST",
            "Git-Worktree Control Plane for Parallel AI Coding Agents",
            "Per-Task Worktrees",
            "Isolated branch & pre-commit scope guard",
            "merge-tree Conflict Radar",
            "Zero-touch cross-agent conflict detection",
            "24 Native MCP Tools",
            "Zero-dep stdio server & 8 agent adapters",
            "Liquid Glass Console & TUI",
            "Kanban, inline diff, DAG & atb top",
            "Python 3.11+ Stdlib Only",
            "Never Auto-Pushes",
            "8 Coding Agents",
            "macOS · Linux · Windows",
        ):
            self.assertIn(
                required_copy,
                text_content,
                f"Expected {required_copy!r} in social-preview.svg text",
            )


if __name__ == "__main__":
    unittest.main()
