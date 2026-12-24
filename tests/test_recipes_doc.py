"""Validation tests for the Multi-Agent Cookbook (``docs/recipes.md``).

Pure stdlib regression guard verifying:
- ``docs/recipes.md`` exists, is valid UTF-8, and documents all 6 recipes.
- Every relative Markdown link resolves to an existing file (matching CI), and
  every internal ``#anchor`` link resolves to a real heading slug.
- Every ``atb <subcommand> ...`` command in fenced shell code blocks uses a
  real subcommand and valid options accepted by ``cli.build_parser()``.
- Every ``atb_<tool>`` MCP tool name cited in the cookbook exists in
  ``McpServer``'s live ``tools/list`` output.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import re
import shlex
import unittest
from pathlib import Path

from agent_taskboard.cli import build_parser
from agent_taskboard.mcp_server import McpServer

ROOT = Path(__file__).resolve().parents[1]
RECIPES = ROOT / "docs" / "recipes.md"

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([^\s`~]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_MCP_TOOL_RE = re.compile(r"`(atb_[a-z][a-z0-9_]*)`")
_SHELL_LANGS = frozenset({"", "bash", "sh", "zsh", "shell", "console"})
_CMD_SEPARATORS = frozenset({"&&", "||", ";", "|"})


def _subparsers() -> dict[str, argparse.ArgumentParser]:
    parser = build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    raise AssertionError("atb parser has no subcommands")


def _github_slug(heading: str) -> str:
    """Compute the GitHub Flavored Markdown anchor slug for a heading."""
    cleaned = heading.strip().lower()
    # Keep ASCII letters, digits, CJK/Unicode word chars, spaces, and hyphens.
    cleaned = re.sub(r"[^\w\s-]", "", cleaned)
    return cleaned.replace(" ", "-")


def _heading_slugs(text: str) -> set[str]:
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            base = _github_slug(hm.group(2))
            idx = counts.get(base, 0)
            counts[base] = idx + 1
            slugs.add(base if idx == 0 else f"{base}-{idx}")
    return slugs


def _extract_shell_blocks(text: str) -> list[tuple[int, str]]:
    """Return ``(start_lineno, body)`` for every shell-like fenced code block."""
    blocks: list[tuple[int, str]] = []
    lines = text.splitlines()
    in_fence = False
    fence_char = ""
    fence_len = 0
    lang = ""
    start_line = 0
    buf: list[str] = []

    for lineno, line in enumerate(lines, start=1):
        m = _FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            info = m.group(2).lower()
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                lang = info
                start_line = lineno + 1
                buf = []
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and not info:
                if lang in _SHELL_LANGS:
                    blocks.append((start_line, "\n".join(buf)))
                in_fence = False
                continue
        if in_fence:
            buf.append(line)

    if in_fence:
        raise AssertionError(f"unclosed fenced code block starting at line {start_line - 1}")
    return blocks


def _join_continuations(block: str) -> list[tuple[int, str]]:
    """Collapse backslash line continuations within a shell code block."""
    joined: list[tuple[int, str]] = []
    acc = ""
    acc_offset = 0
    for offset, raw in enumerate(block.splitlines()):
        stripped = raw.strip()
        if not acc:
            if not stripped or stripped.startswith("#"):
                continue
            acc_offset = offset
        if stripped.endswith("\\") and not stripped.endswith("\\\\"):
            acc += stripped[:-1] + " "
        else:
            acc += stripped
            joined.append((acc_offset, acc))
            acc = ""
    if acc:
        joined.append((acc_offset, acc))
    return joined


def _extract_atb_invocations(text: str) -> list[tuple[int, list[str]]]:
    """Extract ``(lineno, argv)`` for every ``atb ...`` command in shell blocks."""
    invocations: list[tuple[int, list[str]]] = []
    for block_start, body in _extract_shell_blocks(text):
        for offset, cmdline in _join_continuations(body):
            lineno = block_start + offset
            cleaned = cmdline[2:].lstrip() if cmdline.startswith("$ ") else cmdline
            lex = shlex.shlex(cleaned, posix=True, punctuation_chars=";|&")
            lex.whitespace_split = True
            lex.commenters = "#"
            tokens = list(lex)

            segments: list[list[str]] = []
            current: list[str] = []
            for tok in tokens:
                if tok in _CMD_SEPARATORS:
                    if current:
                        segments.append(current)
                        current = []
                else:
                    current.append(tok)
            if current:
                segments.append(current)

            for seg in segments:
                if seg[0] == "atb":
                    invocations.append((lineno, seg[1:]))
                elif "--" in seg:
                    dash_idx = seg.index("--")
                    if dash_idx + 1 < len(seg) and seg[dash_idx + 1] == "atb":
                        invocations.append((lineno, seg[dash_idx + 2 :]))
    return invocations


class RecipesDocTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(RECIPES.is_file(), f"missing {RECIPES}")
        self.text = RECIPES.read_text(encoding="utf-8")

    def test_recipes_doc_exists_and_contains_all_six_recipes(self):
        self.assertTrue(self.text.strip(), "docs/recipes.md must not be empty")
        for n in range(1, 7):
            self.assertRegex(
                self.text,
                rf"(?m)^## Recipe {n}\b",
                f"docs/recipes.md is missing '## Recipe {n}' heading",
            )

    def test_every_relative_and_anchor_link_resolves(self):
        slugs = _heading_slugs(self.text)
        relative_count = 0
        anchor_count = 0
        broken_files: list[str] = []
        broken_anchors: list[str] = []

        for raw in _LINK_RE.findall(self.text):
            target = raw.strip()
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            if target.startswith("#"):
                anchor_count += 1
                if target[1:] not in slugs:
                    broken_anchors.append(raw)
                continue
            file_part = target.split("#", 1)[0]
            if not file_part:
                continue
            relative_count += 1
            resolved = (RECIPES.parent / file_part).resolve()
            if not resolved.is_file():
                broken_files.append(raw)

        self.assertGreater(relative_count, 0, "expected relative links in docs/recipes.md")
        self.assertGreater(anchor_count, 0, "expected internal #anchor links in docs/recipes.md")
        self.assertEqual(broken_files, [], f"broken relative links in docs/recipes.md: {broken_files}")
        self.assertEqual(broken_anchors, [], f"broken #anchor links in docs/recipes.md: {broken_anchors}")

    def test_every_atb_command_in_code_blocks_is_valid(self):
        subs = _subparsers()
        parser = build_parser()
        invocations = _extract_atb_invocations(self.text)

        self.assertGreaterEqual(
            len(invocations),
            20,
            f"expected at least 20 atb commands in docs/recipes.md, found {len(invocations)}",
        )

        unknown_subcommands: list[str] = []
        parse_failures: list[str] = []

        for lineno, argv in invocations:
            if not argv:
                unknown_subcommands.append(f"line {lineno}: bare 'atb' without subcommand")
                continue
            head = argv[0]
            if head not in ("--version", "--help", "-h") and head not in subs:
                unknown_subcommands.append(f"line {lineno}: unknown subcommand {head!r} (atb {' '.join(argv)})")
                continue

            err_buf = io.StringIO()
            out_buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(out_buf):
                    parser.parse_args(argv)
            except SystemExit as exc:
                if exc.code != 0:
                    detail = err_buf.getvalue().strip() or f"exit {exc.code}"
                    parse_failures.append(f"line {lineno}: atb {' '.join(argv)} -> {detail}")

        self.assertEqual(
            unknown_subcommands,
            [],
            "docs/recipes.md invokes unknown atb subcommands:\n" + "\n".join(unknown_subcommands),
        )
        self.assertEqual(
            parse_failures,
            [],
            "docs/recipes.md invokes atb commands rejected by build_parser():\n"
            + "\n".join(parse_failures),
        )

    def test_every_cited_mcp_tool_exists_in_mcp_server(self):
        server = McpServer(ROOT, read_only=False)
        resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertIsNotNone(resp)
        live_tools = {tool["name"] for tool in resp["result"]["tools"]}

        cited_tools = sorted(set(_MCP_TOOL_RE.findall(self.text)))
        self.assertGreater(len(cited_tools), 0, "expected MCP tool references in docs/recipes.md")

        missing = [name for name in cited_tools if name not in live_tools]
        self.assertEqual(
            missing,
            [],
            f"docs/recipes.md references non-existent MCP tools: {missing}",
        )


if __name__ == "__main__":
    unittest.main()
