"""Validation tests for adopter-ready examples and CI templates under ``examples/``."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import textwrap
import tomllib
import unittest
from pathlib import Path

from agent_taskboard import runner, workspace

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def _extract_python_heredocs(text: str) -> list[str]:
    """Extract ``python - <<'PY' ... PY`` blocks from a workflow YAML file."""
    blocks: list[str] = []
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        if re.search(r"python3?\s+-\s+<<'PY'\s*$", lines[idx]):
            idx += 1
            body: list[str] = []
            while idx < len(lines) and lines[idx].strip() != "PY":
                body.append(lines[idx])
                idx += 1
            blocks.append(textwrap.dedent("\n".join(body)))
        idx += 1
    return blocks


class ExamplesTests(unittest.TestCase):
    def test_workspace_toml_parses_cleanly(self):
        path = EXAMPLES / "workspace.toml"
        self.assertTrue(path.is_file(), "missing examples/workspace.toml")
        data = tomllib.loads(path.read_text(encoding="utf-8"))

        repos = data.get("repos")
        self.assertIsInstance(repos, list)
        self.assertGreater(len(repos), 0)
        names: list[str] = []
        for entry in repos:
            self.assertIsInstance(entry, dict)
            self.assertIsInstance(entry.get("path"), str)
            self.assertTrue(entry["path"].strip())
            if "name" in entry:
                self.assertIsInstance(entry["name"], str)
                self.assertTrue(entry["name"].strip())
                names.append(entry["name"])
        self.assertEqual(len(names), len(set(names)), "workspace repo names must be unique")

        parsed = workspace.load_workspace(path)
        self.assertEqual([repo.name for repo in parsed], names)

    def test_runners_toml_parses_cleanly(self):
        path = EXAMPLES / "runners.toml"
        self.assertTrue(path.is_file(), "missing examples/runners.toml")
        data = tomllib.loads(path.read_text(encoding="utf-8"))

        raw_runners = data.get("runners")
        self.assertIsInstance(raw_runners, dict)
        self.assertGreater(len(raw_runners), 0)

        specs, errors = runner.parse_runners(raw_runners)
        self.assertEqual(errors, [], f"unexpected runner config errors: {errors}")
        self.assertEqual(set(specs), set(raw_runners))

        sample_ctx = {
            "prompt_file": ".taskboard/agent-runs/T001.prompt.md",
            "worktree": "/tmp/demo-tasks/T001",
            "branch": "claude/t001-demo",
            "id": "T001",
            "title": "Demo task",
        }
        for agent, spec in specs.items():
            self.assertGreater(spec.timeout, 0, f"{agent} timeout must be positive")
            rendered = runner.render_command(spec.command, sample_ctx, is_windows=False)
            self.assertTrue(rendered.strip(), f"{agent} rendered command is empty")

    def test_runner_presets_render_with_shell_sensitive_paths(self):
        data = tomllib.loads((EXAMPLES / "runners.toml").read_text(encoding="utf-8"))
        context = {
            "prompt_file": "/tmp/Sam's project/T001 prompt.md",
            "worktree": "/tmp/Sam's project/T001",
            "branch": "codex/t001-demo",
            "id": "T001",
            "title": "Sam's demo & tests",
        }
        for agent, preset in data["runners"].items():
            with self.subTest(agent=agent):
                rendered = runner.render_command(preset["command"], context, is_windows=False)
                self.assertIn(shlex.quote(context["prompt_file"]), rendered)

    def test_github_actions_workflow_template(self):
        path = EXAMPLES / "github-actions" / "taskboard-lint.yml"
        self.assertTrue(path.is_file(), "missing examples/github-actions/taskboard-lint.yml")
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.strip())

        for lineno, line in enumerate(text.splitlines(), start=1):
            self.assertFalse(
                line.startswith("\t"),
                f"YAML indentation must use spaces, found tab on line {lineno}",
            )

        # Triggers: pull_request touching .taskboard/** + workflow_dispatch.
        self.assertRegex(text, r"(?m)^on:\s*$")
        self.assertRegex(text, r"(?m)^\s+pull_request:\s*$")
        self.assertIn(".taskboard/**", text)
        self.assertRegex(text, r"(?m)^\s+workflow_dispatch:\s*$")

        # Least-privilege permissions: contents: read only.
        self.assertRegex(text, r"(?ms)^permissions:\s*\n\s+contents:\s*read\s*$")
        self.assertNotRegex(text, r"(?m)^\s+[a-z-]+:\s*write\s*$")

        # Installs agent-taskboard, runs lint & doctor, writes step summary.
        self.assertIn("pip install", text)
        self.assertIn("agent-taskboard", text)
        self.assertIn("atb lint", text)
        self.assertIn("atb doctor", text)
        self.assertIn("GITHUB_STEP_SUMMARY", text)

        # Every embedded Python heredoc must compile cleanly.
        blocks = _extract_python_heredocs(text)
        self.assertGreaterEqual(len(blocks), 1)
        for idx, code in enumerate(blocks, start=1):
            compile(code, f"{path.name}:heredoc-{idx}", "exec")

    def test_walkthrough_bash_syntax(self):
        path = EXAMPLES / "walkthrough.sh"
        self.assertTrue(path.is_file(), "missing examples/walkthrough.sh")
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env bash"))

        if os.name != "nt":
            proc = subprocess.run(
                ["bash", "-n", str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"bash -n failed for examples/walkthrough.sh:\n{proc.stderr}",
            )

    def test_examples_readme_references_every_example_file(self):
        readme_path = EXAMPLES / "README.md"
        self.assertTrue(readme_path.is_file(), "missing examples/README.md")
        readme_text = readme_path.read_text(encoding="utf-8")

        example_files = sorted(
            p.relative_to(EXAMPLES).as_posix()
            for p in EXAMPLES.rglob("*")
            if p.is_file()
            and p.name != "README.md"
            and not any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(EXAMPLES).parts)
        )
        self.assertGreater(len(example_files), 0)
        for expected in (
            "walkthrough.sh",
            "workspace.toml",
            "runners.toml",
            "github-actions/taskboard-lint.yml",
        ):
            self.assertIn(expected, example_files)

        missing = [rel for rel in example_files if rel not in readme_text]
        self.assertEqual(
            missing,
            [],
            f"examples/README.md does not reference: {missing}",
        )

        # Verify every local relative markdown link inside examples/README.md exists.
        broken_links: list[str] = []
        for raw in re.findall(r"\[[^\]]*\]\(([^)]+)\)", readme_text):
            target = raw.strip()
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target = target.split("#", 1)[0]
            if not target:
                continue
            resolved = (readme_path.parent / target).resolve()
            if not resolved.is_file():
                broken_links.append(raw)
        self.assertEqual(broken_links, [], f"broken links in examples/README.md: {broken_links}")


if __name__ == "__main__":
    unittest.main()
