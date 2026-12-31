"""Check bilingual lightweight runtime instructions and local Markdown links."""

import re
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

from tests.test_recipes_doc import _heading_slugs, _LINK_RE

ROOT = Path(__file__).resolve().parents[1]
DOCS = [
    ROOT / f"{stem}{lang}.md"
    for stem in ("README", "docs/guide", "docs/release-notes-0.2.0")
    for lang in ("", ".zh-CN")
] + [ROOT / "CHANGELOG.md"]


def _prose(text: str) -> str:
    """Exclude fenced examples from both link and heading discovery."""
    lines = []
    fence = ""
    for line in text.splitlines():
        if fence:
            if re.fullmatch(r" {0,3}" + fence[0] + "{%d,}" % len(fence) + r"[ \t]*", line):
                fence = ""
        elif match := re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            fence = match[1]
        else:
            lines.append(line)
    return "\n".join(lines)


class RuntimeDocsTests(unittest.TestCase):
    def test_shortcuts_and_scan_only(self):
        for path in DOCS:
            with self.subTest(document=path.name):
                text = path.read_text(encoding="utf-8")
                if path.name == "CHANGELOG.md":
                    text = text.split("### Iteration 16", 1)[1].split("\n### ", 1)[0]
                for token in ("`atb top`", "`p`", "`R`", "`Space`", "`atb mcp --scan-only`"):
                    self.assertIn(token, text)
                self.assertIn("暂停" if ".zh-CN." in path.name else "pause", text.lower())
                if path.parent == ROOT / "docs":
                    self.assertIn(".taskboard/runs/", text)
                    self.assertIn(".taskboard/agent-runs/", text)
                    self.assertNotIn(".taskboard/checks/", text)

    def test_fenced_examples_and_duplicate_anchors(self):
        prose = _prose("""# 标题
~~~~text extra
# 标题
[example](missing.md)
~~~
# Invisible
~~~~
```sh
# Invisible
```
## 标题
### 标题
# Name
## Name-1
### Name
[real](#标题-2)""")
        self.assertEqual(
            _heading_slugs(prose),
            {"标题", "标题-1", "标题-2", "name", "name-1", "name-2"},
        )
        self.assertEqual(_LINK_RE.findall(prose), ["#标题-2"])

    def test_local_links(self):
        anchors = {}
        for path in DOCS:
            for link in _LINK_RE.findall(_prose(path.read_text(encoding="utf-8"))):
                url = urlsplit(link.strip())
                if url.scheme or url.netloc:
                    continue
                with self.subTest(document=path.name, link=link):
                    name = unquote(url.path)
                    base = ROOT if name.startswith("/") else path.parent
                    target = (base / name.lstrip("/")).resolve() if name else path
                    self.assertTrue(target.is_relative_to(ROOT), target)
                    self.assertTrue(target.exists(), target)
                    if url.fragment and target.suffix.lower() == ".md":
                        if target not in anchors:
                            text = _prose(target.read_text(encoding="utf-8"))
                            anchors[target] = _heading_slugs(text)
                        self.assertIn(unquote(url.fragment), anchors[target])
