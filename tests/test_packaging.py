"""PyPI packaging metadata and MANIFEST checks (no network or slow build)."""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

from agent_taskboard import __version__

ROOT = Path(__file__).resolve().parents[1]


class PackagingMetadataTests(unittest.TestCase):
    def test_pyproject_metadata_fields_complete_and_valid(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = data["project"]

        self.assertEqual(project["name"], "agent-taskboard")
        self.assertEqual(project["version"], __version__)
        self.assertTrue(project["description"].strip())
        self.assertEqual(project["readme"], "README.md")
        self.assertTrue((ROOT / project["readme"]).is_file())
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["license"], "MIT")
        self.assertEqual(project["license-files"], ["LICENSE"])
        self.assertTrue(project.get("authors"))
        self.assertTrue(project.get("keywords"))
        self.assertTrue(project.get("classifiers"))
        # PEP 639: a license expression replaces License :: classifiers.
        self.assertFalse(any(c.startswith("License ::") for c in project["classifiers"]))
        urls = project.get("urls", {})
        self.assertTrue(urls.get("Repository", "").startswith("https://github.com/"))

        scripts = project.get("scripts", {})
        self.assertEqual(scripts.get("atb"), "agent_taskboard.cli:main")

        requires = data["build-system"]["requires"]
        self.assertIn("setuptools>=77.0", requires)

        find_cfg = data.get("tool", {}).get("setuptools", {}).get("packages", {}).get("find", {})
        self.assertEqual(find_cfg.get("where"), ["src"])

    def test_manifest_includes_core_files_and_prunes_repo_artifacts(self):
        manifest_path = ROOT / "MANIFEST.in"
        self.assertTrue(manifest_path.is_file())
        lines = {
            line.strip()
            for line in manifest_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        self.assertIn("include LICENSE", lines)
        self.assertIn("include README.md", lines)
        self.assertIn("recursive-include src *.py", lines)
        self.assertIn("prune tests", lines)
        self.assertIn("prune .taskboard", lines)
        self.assertIn("prune examples", lines)

    def test_readme_links_are_absolute_for_pypi(self):
        for filename in ("README.md", "README.zh-CN.md"):
            with self.subTest(filename=filename):
                text = (ROOT / filename).read_text(encoding="utf-8")
                targets = re.findall(r"\]\(\s*<?([^)>\s]+)", text)
                targets += re.findall(r"^\s*\[[^\]]+\]:\s*<?([^>\s]+)", text, re.M)
                targets += re.findall(r"""\b(?:href|src)\s*=\s*["']([^"']+)["']""", text, re.I)
                self.assertTrue(targets)
                relative = [t for t in targets if not t.startswith(("http://", "https://", "#"))]
                self.assertEqual(relative, [], f"Use absolute links in {filename}")

    def test_ci_matrix_python_versions_match_pyproject_classifiers(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        prefix = "Programming Language :: Python :: "
        classifier_versions = {
            c[len(prefix):]
            for c in data["project"]["classifiers"]
            if re.fullmatch(r"3\.\d+", c[len(prefix):]) and c.startswith(prefix)
        }
        ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_versions = set(re.findall(r'python-version:\s*"(3\.\d+)"', ci_text))
        self.assertIn("3.14", classifier_versions)
        self.assertEqual(ci_versions, classifier_versions)


if __name__ == "__main__":
    unittest.main()
