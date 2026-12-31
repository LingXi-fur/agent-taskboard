"""Pure-stdlib unit tests for scripts/browser_smoke.py (no Playwright required)."""

from __future__ import annotations

import ast
import importlib.util
import py_compile
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from agent_taskboard import serve


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "browser_smoke.py"


def _load_browser_smoke_without_playwright() -> ModuleType:
    spec = importlib.util.spec_from_file_location("atb_browser_smoke_no_pw", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    blocked = {
        "playwright": None,
        "playwright.sync_api": None,
    }
    with patch.dict(sys.modules, blocked):
        spec.loader.exec_module(module)
    return module


class BrowserSmokeUnitTests(unittest.TestCase):
    def test_script_compiles_and_ast_exposes_expected_symbols(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"missing {SCRIPT_PATH}")
        with tempfile.TemporaryDirectory() as tmp:
            compiled = Path(tmp) / "browser_smoke.pyc"
            py_compile.compile(str(SCRIPT_PATH), cfile=str(compiled), doraise=True)
            self.assertTrue(compiled.is_file())

        source = SCRIPT_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SCRIPT_PATH))
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        expected = {
            "main",
            "preview_check",
            "console_check",
            "run_console",
            "workspace_race_check",
            "run_workspace_race",
            "build_workspace_smoke_repos",
            "assert_strict_csp_header",
            "assert_zero_horizontal_overflow",
            "is_csp_violation_text",
            "is_expected_synthetic_503",
            "query_param",
            "PageDiagnostics",
        }
        self.assertTrue(expected.issubset(defined), f"missing symbols: {expected - defined}")

    def test_imports_cleanly_without_playwright_and_guards_runtime(self) -> None:
        mod = _load_browser_smoke_without_playwright()
        self.assertIsNone(mod.sync_playwright)
        self.assertIsNone(mod.expect)
        self.assertEqual(mod.DEFAULT_ENGINES, ("chromium", "firefox"))
        for attr in (
            "main",
            "preview_check",
            "console_check",
            "run_console",
            "workspace_race_check",
            "run_workspace_race",
            "build_workspace_smoke_repos",
            "assert_strict_csp_header",
            "assert_zero_horizontal_overflow",
            "PageDiagnostics",
        ):
            self.assertTrue(callable(getattr(mod, attr)), f"{attr} should be callable")

        with self.assertRaisesRegex(RuntimeError, "Playwright is required"):
            mod.main(["chromium"])

    def test_wait_for_state_pumps_events_and_keeps_failures_visible(self) -> None:
        mod = _load_browser_smoke_without_playwright()
        page = Mock(spec=["evaluate", "wait_for_timeout"])
        page.evaluate.side_effect = [False, True, False, ValueError("bad selector")]
        mod.wait_for_state(page, "() => ready")
        page.wait_for_timeout.assert_called_once_with(25)
        with self.assertRaisesRegex(AssertionError, "ready"):
            mod.wait_for_state(page, "ready", timeout_ms=0)
        with self.assertRaisesRegex(ValueError, "bad selector"):
            mod.wait_for_state(page, "bad")

    def test_strict_csp_header_validation_matches_serve_policy(self) -> None:
        mod = _load_browser_smoke_without_playwright()
        headers = dict(serve._SECURITY_HEADERS)
        csp = headers["Content-Security-Policy"]
        mod.assert_strict_csp_header(csp)

        for bad in (
            "",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            "default-src 'self'; script-src 'self' 'unsafe-eval'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            "default-src 'self'; script-src 'self' *; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            "default-src 'self'; script-src 'self' https://cdn.example.com; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            "default-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'",
            "frame-ancestors 'none'",
        ):
            with self.assertRaises(AssertionError, msg=f"expected rejection for {bad!r}"):
                mod.assert_strict_csp_header(bad)

    def test_page_diagnostics_tracks_csp_console_and_page_errors(self) -> None:
        mod = _load_browser_smoke_without_playwright()

        # Clean diagnostics pass.
        diag = mod.PageDiagnostics()
        diag.record_console("log", "normal startup log")
        diag.assert_clean()

        # Synthetic 503 network log is ignored ONLY inside allow_synthetic_503().
        msg_503 = "Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
        with diag.allow_synthetic_503():
            diag.record_console("error", msg_503)
        diag.assert_clean()

        # Outside allow_synthetic_503(), even a 503 console error fails.
        diag_err = mod.PageDiagnostics()
        diag_err.record_console("error", msg_503)
        with self.assertRaisesRegex(AssertionError, "console_errors"):
            diag_err.assert_clean()

        # CSP violations fail even at warning level and even inside allow_synthetic_503().
        for csp_msg in (
            "Refused to execute inline script because it violates the following Content Security Policy directive: \"script-src 'self'\".",
            "Content-Security-Policy: The page's settings blocked an inline script (script-src-elem).",
        ):
            diag_csp = mod.PageDiagnostics()
            with diag_csp.allow_synthetic_503():
                diag_csp.record_console("warning", csp_msg)
            with self.assertRaisesRegex(AssertionError, "csp_console_violations"):
                diag_csp.assert_clean()

        # Uncaught page errors fail.
        diag_page = mod.PageDiagnostics()
        diag_page.record_pageerror(RuntimeError("boom"))
        with self.assertRaisesRegex(AssertionError, "page_errors"):
            diag_page.assert_clean()

        # Query helper extracts repo query parameters cleanly.
        self.assertEqual(
            mod.query_param("http://127.0.0.1:8766/api/v1/tasks?repo=repo-a&lang=en", "repo"),
            "repo-a",
        )
        self.assertIsNone(mod.query_param("http://127.0.0.1:8766/api/v1/tasks", "repo"))


if __name__ == "__main__":
    unittest.main()
