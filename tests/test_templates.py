"""Tests for named task templates (``[templates.<name>]`` in config.toml)."""

from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import config


def _load_cfg(tmp: Path, toml_body: str) -> config.Config:
    repo = tmp / "repo"
    (repo / ".taskboard").mkdir(parents=True, exist_ok=True)
    (repo / ".taskboard" / "config.toml").write_text(toml_body, encoding="utf-8")
    return config.load_config(repo)


class TaskTemplateTests(unittest.TestCase):
    def test_missing_and_empty_templates(self):
        self.assertEqual(config.parse_templates(None), ({}, []))
        self.assertEqual(config.parse_templates({}), ({}, []))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _load_cfg(Path(tmp), 'target = "main"\n')
            self.assertEqual(config.configured_templates(cfg), ({}, []))

    def test_valid_templates_and_defaults(self):
        toml_body = """\
target = "main"

[templates.backend]
agent = "claude"
allow = ["src/api/**", "tests/test_api*.py"]
deny = ["src/web/**"]
test = "pytest tests/test_api.py"
body = "## Goal\\n\\nImplement API endpoint.\\n"

[templates.docs-v2_0]
allow = ["docs/**"]

[templates.minimal]
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _load_cfg(Path(tmp), toml_body)
            templates, errors = config.configured_templates(cfg)

        self.assertEqual(errors, [])
        self.assertEqual(set(templates), {"backend", "docs-v2_0", "minimal"})

        backend = templates["backend"]
        self.assertIsInstance(backend, config.TaskTemplate)
        self.assertEqual(backend.name, "backend")
        self.assertEqual(backend.agent, "claude")
        self.assertEqual(backend.allow, ("src/api/**", "tests/test_api*.py"))
        self.assertEqual(backend.deny, ("src/web/**",))
        self.assertEqual(backend.test, "pytest tests/test_api.py")
        self.assertEqual(backend.body, "## Goal\n\nImplement API endpoint.\n")

        docs = templates["docs-v2_0"]
        self.assertEqual(docs.name, "docs-v2_0")
        self.assertEqual(docs.agent, "")
        self.assertEqual(docs.allow, ("docs/**",))
        self.assertEqual(docs.deny, ())
        self.assertEqual(docs.test, "")
        self.assertEqual(docs.body, "")

        minimal = templates["minimal"]
        self.assertEqual(
            minimal,
            config.TaskTemplate(
                name="minimal", agent="", allow=(), deny=(), test="", body=""
            ),
        )

    def test_template_is_frozen_and_to_dict(self):
        tpl = config.TaskTemplate(
            name="api",
            agent="codex",
            allow=("src/**",),
            deny=("src/secret/**",),
            test="pytest",
            body="## Acceptance\n- [ ] ok\n",
        )
        with self.assertRaises(dataclasses.FrozenInstanceError):
            tpl.agent = "other"  # type: ignore[misc]

        as_dict = tpl.to_dict()
        self.assertEqual(
            as_dict,
            {
                "name": "api",
                "agent": "codex",
                "allow": ["src/**"],
                "deny": ["src/secret/**"],
                "test": "pytest",
                "body": "## Acceptance\n- [ ] ok\n",
            },
        )
        # Mutating returned lists does not affect the frozen dataclass.
        as_dict["allow"].append("extra/**")
        self.assertEqual(tpl.allow, ("src/**",))
        # JSON round-trip succeeds cleanly.
        self.assertEqual(json.loads(json.dumps(tpl.to_dict())), tpl.to_dict())

    def test_empty_allow_and_deny_lists_are_valid(self):
        templates, errors = config.parse_templates(
            {"clean": {"allow": [], "deny": [], "agent": "", "test": "", "body": ""}}
        )
        self.assertEqual(errors, [])
        self.assertEqual(templates["clean"].allow, ())
        self.assertEqual(templates["clean"].deny, ())

    def test_invalid_root_type(self):
        templates, errors = config.parse_templates(["not", "a", "table"])
        self.assertEqual(templates, {})
        self.assertEqual(len(errors), 1)
        self.assertIn("[templates]", errors[0])

    def test_invalid_template_names(self):
        raw = {
            "-dash": {"agent": "claude"},
            "_under": {"agent": "claude"},
            "": {"agent": "claude"},
            "with space": {"agent": "claude"},
            "with.dot": {"agent": "claude"},
            "a/b": {"agent": "claude"},
            "newline\n": {"agent": "claude"},
            123: {"agent": "claude"},
            "valid_1-ok": {"agent": "claude"},
        }
        templates, errors = config.parse_templates(raw)
        self.assertEqual(list(templates.keys()), ["valid_1-ok"])
        self.assertEqual(len(errors), 8)
        for bad in ("-dash", "_under", "with space", "with.dot", "a/b"):
            self.assertTrue(any(bad in err for err in errors), errors)

    def test_non_string_allow_deny_and_empty_items(self):
        templates, errors = config.parse_templates(
            {
                "str_allow": {"allow": "src/**"},
                "int_deny": {"deny": 42},
                "non_str_item": {"allow": ["src/**", 123]},
                "bool_item": {"deny": [True]},
                "empty_item": {"allow": ["src/**", ""]},
                "blank_item": {"deny": ["   "]},
                "good": {"allow": ["src/**"], "deny": ["src/gen/**"]},
            }
        )
        self.assertEqual(list(templates.keys()), ["good"])
        self.assertGreaterEqual(len(errors), 6)
        joined = " | ".join(errors)
        for name in (
            "str_allow",
            "int_deny",
            "non_str_item",
            "bool_item",
            "empty_item",
            "blank_item",
        ):
            self.assertIn(name, joined)

    def test_non_string_scalar_fields_and_unknown_keys(self):
        templates, errors = config.parse_templates(
            {
                "bad_agent": {"agent": 99},
                "bad_test": {"test": ["pytest"]},
                "bad_body": {"body": False},
                "extra_key": {"agent": "claude", "priority": 1},
                "not_a_table": "invalid",
                "ok": {"agent": "opencode", "test": "python3 -m unittest"},
            }
        )
        self.assertEqual(list(templates.keys()), ["ok"])
        joined = " | ".join(errors)
        for token in (
            "bad_agent.agent",
            "bad_test.test",
            "bad_body.body",
            "extra_key.priority",
            "not_a_table",
        ):
            self.assertIn(token, joined)

    def test_fault_tolerant_load_config_with_mixed_templates(self):
        toml_body = """\
target = "main"

[templates.good]
agent = "claude"
allow = ["src/**"]

[templates.broken]
allow = "should-be-list"
unknown = 123

[templates."-badname"]
agent = "codex"
"""
        with tempfile.TemporaryDirectory() as tmp:
            # load_config must never crash on invalid [templates.*] entries.
            cfg = _load_cfg(Path(tmp), toml_body)
            templates, errors = config.configured_templates(cfg)

        self.assertEqual(list(templates.keys()), ["good"])
        self.assertEqual(templates["good"].agent, "claude")
        self.assertEqual(templates["good"].allow, ("src/**",))
        self.assertEqual(len(errors), 3)


if __name__ == "__main__":
    unittest.main()
