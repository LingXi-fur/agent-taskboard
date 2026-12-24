"""Validation guard for the README architecture diagram (docs/assets/architecture.svg).

Ensures the pure-SVG diagram stays valid XML, self-contained (zero scripts or
external http(s) URLs), and accurately reflects agent-taskboard's core
4-stage git-worktree control plane.
"""

from __future__ import annotations

import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SVG_PATH = ROOT / "docs" / "assets" / "architecture.svg"
SVG_XMLNS = 'xmlns="http://www.w3.org/2000/svg"'


class ArchitectureSvgTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SVG_PATH.is_file(), f"Missing architecture SVG: {SVG_PATH}")
        self.raw = SVG_PATH.read_text(encoding="utf-8")
        self.root = ET.fromstring(self.raw)

    def test_valid_svg_root_and_viewbox(self):
        self.assertTrue(
            self.root.tag.endswith("svg"),
            f"Expected root tag ending with 'svg', got {self.root.tag!r}",
        )
        view_box = self.root.attrib.get("viewBox", "")
        self.assertEqual(view_box, "0 0 1200 420")
        self.assertEqual(self.root.attrib.get("width"), "1200")
        self.assertEqual(self.root.attrib.get("height"), "420")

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

    def test_mentions_key_architecture_concepts(self):
        text_content = " ".join(
            chunk.strip()
            for elem in self.root.iter()
            for chunk in (elem.text, elem.tail)
            if chunk and chunk.strip()
        )
        lower_text = text_content.lower()

        for concept in ("worktree", "mcp", "merge-tree", "atb"):
            self.assertIn(
                concept,
                lower_text,
                f"Expected architecture concept {concept!r} in SVG text",
            )

        for stage in (
            "Spec & Intake",
            "Isolated Execution",
            "Verification & Observability",
            "Human Control & Merge",
        ):
            self.assertIn(stage, text_content)


if __name__ == "__main__":
    unittest.main()
