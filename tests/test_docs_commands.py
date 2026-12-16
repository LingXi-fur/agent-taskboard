"""Docs drift guard: every CLI subcommand (and its long options) must be
documented in both docs/guide.md and docs/guide.zh-CN.md."""

from __future__ import annotations

import argparse
import re
import unittest
from pathlib import Path

from agent_taskboard.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("docs/guide.md", "docs/guide.zh-CN.md")


def _subparsers() -> dict[str, argparse.ArgumentParser]:
    parser = build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    raise AssertionError("atb parser has no subcommands")


def _long_options(sub: argparse.ArgumentParser) -> set[str]:
    return {
        opt
        for action in sub._actions
        for opt in action.option_strings
        if opt.startswith("--") and opt != "--help"
    }


class GuideCoversCliTests(unittest.TestCase):
    def setUp(self):
        self.subs = _subparsers()
        self.guides = {name: (ROOT / name).read_text(encoding="utf-8") for name in GUIDES}

    def test_every_subcommand_appears_in_both_guides(self):
        self.assertGreater(len(self.subs), 10)
        for name, text in self.guides.items():
            missing = [
                cmd for cmd in self.subs
                if not re.search(rf"`atb {re.escape(cmd)}(?![\w-])", text)
            ]
            self.assertEqual(missing, [], f"{name} does not mention `atb <cmd>` for: {missing}")

    def test_every_long_option_appears_in_both_guides(self):
        for name, text in self.guides.items():
            missing = sorted(
                f"{cmd} {opt}"
                for cmd, sub in self.subs.items()
                for opt in _long_options(sub)
                if not re.search(rf"{re.escape(opt)}(?![\w-])", text)
            )
            self.assertEqual(missing, [], f"{name} is missing options: {missing}")


if __name__ == "__main__":
    unittest.main()
