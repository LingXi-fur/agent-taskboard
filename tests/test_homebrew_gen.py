"""Tests for ``scripts/gen_homebrew_formula.py``."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gen_homebrew_formula.py"
SAMPLE_URL = (
    "https://files.pythonhosted.org/packages/source/a/"
    "agent_taskboard/agent_taskboard-0.2.0.tar.gz"
)
SAMPLE_SHA = "A" * 32 + "0123456789abcdef" * 2


def _load_module():
    spec = importlib.util.spec_from_file_location("gen_homebrew_formula", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class HomebrewFormulaGenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()
        cls.pyproject = tomllib.loads(
            (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]

    def test_render_formula_contains_required_ruby_blocks_and_metadata(self):
        formula = self.mod.render_formula(url=SAMPLE_URL, sha256=SAMPLE_SHA)

        self.assertIn("class AgentTaskboard < Formula", formula)
        self.assertIn("include Language::Python::Virtualenv", formula)
        self.assertIn(f'desc "{self.pyproject["description"]}"', formula)
        self.assertIn(f'homepage "{self.pyproject["urls"]["Homepage"]}"', formula)
        self.assertIn(f'url "{SAMPLE_URL}"', formula)
        self.assertIn(f'sha256 "{SAMPLE_SHA.lower()}"', formula)
        self.assertIn(f'license "{self.pyproject["license"]}"', formula)
        # Standard PyPI sdist URL already encodes the exact version; brew audit --strict forbids redundant version stanzas.
        self.assertNotIn(f'version "{self.pyproject["version"]}"', formula)
        self.assertIn('depends_on "python@3.13"', formula)
        self.assertIn('depends_on "git"', formula)
        self.assertIn("def install", formula)
        self.assertIn("virtualenv_install_with_resources", formula)
        self.assertIn("test do", formula)
        self.assertIn("assert_match", formula)
        self.assertIn("atb --version", formula)
        # Zero third-party runtime deps -> no resource stanzas.
        self.assertNotIn('resource "', formula)
        self.assertTrue(formula.endswith("\n"))

    def test_generated_ruby_syntax_is_valid(self):
        if shutil.which("ruby") is None:
            self.skipTest("ruby not available on PATH")
        formula = self.mod.render_formula(url=SAMPLE_URL, sha256=SAMPLE_SHA)
        with tempfile.TemporaryDirectory() as tmp:
            rb_path = Path(tmp) / "agent-taskboard.rb"
            rb_path.write_text(formula, encoding="utf-8")
            proc = subprocess.run(
                ["ruby", "-c", str(rb_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Syntax OK", proc.stdout)

    def test_ruby_string_escaping_prevents_interpolation(self):
        formula = self.mod.render_formula(
            url=SAMPLE_URL,
            sha256=SAMPLE_SHA,
            version="1.2.3",
            description='Quoted "desc" with #{system("id")} and \\slash',
            homepage="https://example.com/repo",
            license_id="MIT",
        )
        self.assertIn(r'desc "Quoted \"desc\" with \#{system(\"id\")} and \\slash"', formula)
        self.assertIn('version "1.2.3"', formula)

    def test_validation_rejects_bad_url_and_sha256(self):
        with self.assertRaises(ValueError):
            self.mod.render_formula(url="ftp://example.com/a.tar.gz", sha256=SAMPLE_SHA)
        with self.assertRaises(ValueError):
            self.mod.render_formula(url="https://example.com/has space.tar.gz", sha256=SAMPLE_SHA)
        with self.assertRaises(ValueError):
            self.mod.render_formula(url=SAMPLE_URL, sha256="not-hex")
        with self.assertRaises(ValueError):
            self.mod.render_formula(url=SAMPLE_URL, sha256="deadbeef")

    def test_cli_stdout_and_output_file(self):
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--url",
                SAMPLE_URL,
                "--sha256",
                SAMPLE_SHA,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("class AgentTaskboard < Formula", proc.stdout)
        self.assertIn(f'sha256 "{SAMPLE_SHA.lower()}"', proc.stdout)
        self.assertNotIn(f'version "{self.pyproject["version"]}"', proc.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "Formula" / "agent-taskboard.rb"
            proc_out = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--url",
                    SAMPLE_URL,
                    "--sha256",
                    SAMPLE_SHA,
                    "--output",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc_out.returncode, 0, proc_out.stderr)
            self.assertEqual(proc_out.stdout, "")
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.read_text(encoding="utf-8"), proc.stdout)

    def test_cli_custom_pyproject_and_invalid_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom_pyproject = Path(tmp) / "pyproject.toml"
            custom_pyproject.write_text(
                '[project]\n'
                'name = "agent-taskboard"\n'
                'version = "9.8.7"\n'
                'description = "Custom summary"\n'
                'license = "Apache-2.0"\n'
                '[project.urls]\n'
                'Homepage = "https://example.org/atb"\n',
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--url",
                    SAMPLE_URL,
                    "--sha256",
                    SAMPLE_SHA,
                    "--pyproject",
                    str(custom_pyproject),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('version "9.8.7"', proc.stdout)
            self.assertIn('desc "Custom summary"', proc.stdout)
            self.assertIn('license "Apache-2.0"', proc.stdout)
            self.assertIn('homepage "https://example.org/atb"', proc.stdout)

        bad = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--url",
                SAMPLE_URL,
                "--sha256",
                "short",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("invalid sha256", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)


if __name__ == "__main__":
    unittest.main()
