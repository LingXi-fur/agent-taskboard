"""Optional browser verification on synthetic checkouts. Playwright is test-only."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
SRC_DIR = REPO_ROOT / "src"
for _entry in (str(SRC_DIR), str(SCRIPTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover - Playwright is optional/test-only
    expect = None  # type: ignore[assignment]
    sync_playwright = None  # type: ignore[assignment]

from browser_wait import wait_for_state, wait_until  # noqa: E402
from build_scan_demo import build, sample  # noqa: E402
from agent_taskboard import config, demo, gitops, notes, scan_report, serve, sheet, workspace  # noqa: E402

DEFAULT_ENGINES: tuple[str, ...] = ("chromium", "firefox")
_UI_TIMEOUT_MS = 20000

_CSP_VIOLATION_MARKERS: tuple[str, ...] = (
    "content security policy",
    "content-security-policy",
    "violates the following content security policy",
    "csp violation",
)

_CSP_VIOLATION_INIT_SCRIPT = """
(() => {
  if (!Array.isArray(window.__atbCspViolations)) {
    window.__atbCspViolations = [];
  }
  document.addEventListener("securitypolicyviolation", (event) => {
    window.__atbCspViolations.push({
      effectiveDirective: event.effectiveDirective || event.violatedDirective || "",
      blockedURI: event.blockedURI || "",
      sourceFile: event.sourceFile || "",
      lineNumber: event.lineNumber || 0,
    });
  });
})();
"""


def _require_playwright() -> None:
    if sync_playwright is None or expect is None:
        raise RuntimeError(
            "Playwright is required to run browser_smoke checks "
            "(install playwright and browser binaries first)."
        )


def parse_csp_directives(header_value: str) -> dict[str, tuple[str, ...]]:
    """Parse a Content-Security-Policy header into directive -> token tuples."""
    directives: dict[str, tuple[str, ...]] = {}
    for raw_part in (header_value or "").split(";"):
        part = raw_part.strip()
        if not part:
            continue
        tokens = part.split()
        name = tokens[0].lower()
        if name == "script-src" and name in directives:
            raise AssertionError("CSP contains duplicate script-src directives")
        if name not in directives:
            directives[name] = tuple(tokens[1:])
    return directives


def assert_strict_csp_header(header_value: str) -> None:
    """Assert the live console serves the expected strict Content-Security-Policy."""
    directives = parse_csp_directives(header_value)
    required = {
        "default-src": "'self'",
        "script-src": "'self'",
        "connect-src": "'self'",
        "object-src": "'none'",
        "base-uri": "'none'",
        "frame-ancestors": "'none'",
    }
    for directive, token in required.items():
        tokens = tuple(tok.lower() for tok in directives.get(directive, ()))
        if token not in tokens:
            raise AssertionError(
                f"CSP missing required directive token {directive} {token}: {header_value!r}"
            )
    script_tokens = directives.get("script-src", ())
    if script_tokens != ("'self'",):
        raise AssertionError(
            f"CSP script-src must strictly be \"'self'\": {header_value!r}"
        )


def is_csp_violation_text(text: str) -> bool:
    """Return True when a console message reports a CSP violation (Chromium or Firefox)."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _CSP_VIOLATION_MARKERS)


def is_expected_synthetic_503(text: str) -> bool:
    """Match only the browser's synthetic 503 network log during the intentional 503 test."""
    if is_csp_violation_text(text):
        return False
    lowered = (text or "").lower()
    return bool(re.search(r"\b503\b", lowered)) and (
        "failed to load resource" in lowered
        or "status of 503" in lowered
        or "service unavailable" in lowered
        or "/api/v1/tasks/t005/note" in lowered
    )


def query_param(url: str, key: str) -> str | None:
    """Extract a single query-string value from ``url``."""
    values = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get(key)
    return values[0] if values else None


class PageDiagnostics:
    """Collect page errors, console errors, and CSP violations for a browser page."""

    def __init__(self) -> None:
        self.page_errors: list[str] = []
        self.console_errors: list[str] = []
        self.csp_console_violations: list[str] = []
        self._synthetic_503_path: str | None = None

    def attach(self, page: Any) -> None:
        page.add_init_script(_CSP_VIOLATION_INIT_SCRIPT)
        page.on("pageerror", self.record_pageerror)
        page.on("console", lambda msg: self.record_console(msg.type, msg.text, msg.location.get("url", "")))

    def record_pageerror(self, exc: Any) -> None:
        self.page_errors.append(str(exc))

    def record_console(self, msg_type: str, text: str, url: str = "") -> None:
        if is_csp_violation_text(text):
            self.csp_console_violations.append(f"[{msg_type}] {text}")
            return
        if msg_type == "error":
            if (
                self._synthetic_503_path
                and (not url or urllib.parse.urlsplit(url).path == self._synthetic_503_path)
                and is_expected_synthetic_503(text)
            ):
                return
            self.console_errors.append(text)

    @contextmanager
    def allow_synthetic_503(self, path: str = "/api/v1/tasks/T005/note") -> Iterator[None]:
        previous = self._synthetic_503_path
        self._synthetic_503_path = path
        try:
            yield
        finally:
            self._synthetic_503_path = previous

    def assert_clean(self, page: Any | None = None, *, context: str = "") -> None:
        dom_csp: list[Any] = []
        if page is not None:
            dom_csp = page.evaluate(
                "() => Array.isArray(window.__atbCspViolations) ? window.__atbCspViolations : []"
            )
        issues: list[str] = []
        if self.page_errors:
            issues.append(f"page_errors={self.page_errors!r}")
        if self.console_errors:
            issues.append(f"console_errors={self.console_errors!r}")
        if self.csp_console_violations:
            issues.append(f"csp_console_violations={self.csp_console_violations!r}")
        if dom_csp:
            issues.append(f"dom_csp_violations={dom_csp!r}")
        if issues:
            prefix = f"{context}: " if context else ""
            raise AssertionError(f"{prefix}browser diagnostics not clean: " + "; ".join(issues))


def assert_zero_horizontal_overflow(page: Any, *, context: str = "") -> None:
    """Assert 0px horizontal overflow on the document root."""
    metrics = page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          clientWidth: document.documentElement.clientWidth,
          innerWidth: window.innerWidth,
        })"""
    )
    overflow_px = metrics["scrollWidth"] - metrics["clientWidth"]
    if metrics["scrollWidth"] > metrics["innerWidth"] or overflow_px != 0:
        label = f" ({context})" if context else ""
        raise AssertionError(
            f"Expected 0px horizontal overflow{label}, got "
            f"scrollWidth={metrics['scrollWidth']}, "
            f"clientWidth={metrics['clientWidth']}, "
            f"innerWidth={metrics['innerWidth']}"
        )


def handoff_check(page, zh: bool) -> None:
    trigger = page.locator(".review")
    trigger.focus()
    trigger.press("Enter")
    dialog = page.locator("#review")
    expect(dialog).to_be_visible()
    expect(page.locator("#reviewClose")).to_be_focused()
    expect(page.locator("#reviewTitle")).to_have_text("src/cart.ts")
    expect(page.locator(".rail .shared")).to_have_count(2)
    expect(page.locator("#coordinates")).to_contain_text("11–12")
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
    draft = page.locator("#draft")
    first = draft.input_value()
    assert ("保留" in first) == zh and "11–12" in first
    page.locator("#ownerOptions button").nth(1).click()
    assert first != draft.input_value()
    page.locator("#reviewLang").click()
    expect(page.locator("#ownerOptions button").nth(1)).to_have_attribute("aria-pressed", "true")
    assert ("保留" in draft.input_value()) != zh
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.evaluate("""Object.defineProperty(navigator, 'clipboard', {configurable: true,
        value: {writeText: async () => {throw Error("clipboard blocked")}}})""")
    page.locator("#copyDraft").click()
    expect(draft).to_be_focused()
    assert draft.evaluate("e => e.selectionStart === 0 && e.selectionEnd === e.value.length")
    page.evaluate("""Object.defineProperty(navigator, 'clipboard', {configurable: true,
        value: {writeText: async value => window.lastCopy = value}})""")
    page.locator("#copyDraft").click()
    assert page.evaluate("window.lastCopy") == draft.input_value()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(trigger).to_be_focused()
    trigger.click()
    expect(draft).to_have_value(first)
    page.locator("#reviewClose").click()


def preview_check(browser: Any, preview: Path) -> None:
    _require_playwright()
    for width, locale in [(1360, "en-US"), (390, "zh-CN"), (320, "en-US")]:
        page = browser.new_page(viewport={"width": width, "height": 900}, locale=locale,
                                color_scheme="dark" if width == 390 else "light")
        diag = PageDiagnostics()
        diag.attach(page)
        network: list[str] = []
        page.on("request", lambda req: network.append(req.url) if req.url.startswith("http") else None)
        page.goto(preview.as_uri())
        expect(page.locator(".tree")).to_have_count(5)
        expect(page.locator(".finding")).to_have_count(3)
        assert ("--lang zh" in page.locator("#command").inner_text()) == locale.startswith("zh")
        assert_zero_horizontal_overflow(page, context=f"preview {width}px {locale}")
        page.locator('[data-kind="pending"]').click()
        expect(page.locator(".path")).to_have_text("src/cart.ts")
        handoff_check(page, locale.startswith("zh"))
        page.locator("#copy").click()
        assert "11–12" in page.evaluate("window.lastCopy")
        page.locator("#lang").click()
        expect(page.locator(".finding")).to_have_count(1)
        page.locator("#clear").click()
        page.locator(".tree").filter(has_text="codex/payments").click()
        expect(page.locator(".path")).to_have_text("src/routes.ts")
        page.locator(".review").click()
        expect(page.locator("#signal .badge.conflicts")).to_be_visible()
        page.locator("#reviewClose").click()
        page.locator("#copy").click()
        assert "src/routes.ts" in page.evaluate("window.lastCopy")
        page.locator("#counts").click()
        counts = page.evaluate("window.lastCopy")
        assert not any(s in counts for s in ("src/", "payments", "claude", "main", "W1"))
        assert [int(line.split()[-1]) for line in counts.splitlines()[1:]] == [
            5, 1, 1, 1, 0, 0,  # worktrees, three pair counts, unresolved, errors
            2, 0, 0, 1, 0, 0,  # five position categories and unreviewed
        ]
        page.locator("#method").select_option(label="uvx")
        expect(page.locator("#command")).to_contain_text("uvx")
        assert ("--lang zh" in page.locator("#command").inner_text()) != locale.startswith("zh")
        page.locator("#host").select_option("claude")
        page.locator("#copyConfig").click()
        command = page.evaluate("window.lastCopy")
        assert command.startswith("pipx install ") and command.endswith("atb mcp --demo --print-config claude")
        for host in ("opencode", "opencode-v1"):
            page.locator("#host").select_option(host)
            assert page.locator("#configCommand").inner_text().endswith("--print-config " + host)
        page.locator("#copyPrompt").click()
        prompt = page.evaluate("window.lastCopy")
        expect(page.locator("#templateTip")).to_contain_text("atb_review_file")
        assert "atb_review_file" not in prompt
        assert all(word in prompt for word in ("atb_scan", "src/cart.ts", "atb_handoff"))
        assert ("lang=zh" in prompt) != locale.startswith("zh")
        assert_zero_horizontal_overflow(page, context=f"preview setup {width}px {locale}")
        assert not network, network
        diag.assert_clean(page, context=f"preview {width}px {locale}")
        page.close()


def restricted_report_check(browser, report: Path) -> None:
    """Use a real scan with injected path metadata to cover the static report UI."""
    page = browser.new_page(viewport={"width": 320, "height": 700})
    diag = PageDiagnostics()
    diag.attach(page)
    network: list[str] = []
    page.on("request", lambda req: network.append(req.url) if req.url.startswith("http") else None)
    page.goto(report.as_uri())
    expect(page.locator("#setup")).to_be_hidden()
    page.locator('[data-kind="pending"]').click()
    page.locator(".review").click()
    expect(page.locator("#reviewTitle")).to_contain_text("</script>")
    expect(page.locator("#compose")).to_be_hidden()
    expect(page.locator("#baseLabel")).to_have_text("Binary file")
    expect(page.locator("#suggestion.blocked")).to_be_visible()
    expect(page.locator("#suggestion")).to_contain_text("Pause edits")
    page.locator("#reviewLang").click()
    expect(page.locator("#suggestion")).to_contain_text("暂停编辑")
    assert page.locator("#review").evaluate("e => e.scrollWidth <= e.clientWidth")
    assert_zero_horizontal_overflow(page, context="restricted report 320px")
    page.locator("#reviewClose").click()
    page.locator('[data-kind="conflicts"]').click()
    page.locator(".review").click()
    expect(page.locator("#compose")).to_be_visible()
    expect(page.locator("#ownerOptions button")).to_have_count(2)
    expect(page.locator("#suggestion")).to_contain_text("Only one")
    expect(page.locator("#suggestion.blocked")).to_have_count(0)
    assert not network, network
    diag.assert_clean(page, context="restricted report")
    page.close()


def restricted_report() -> str:
    data = sample()
    data.pop("demo")
    pending, conflict, _ = data["reviews"]
    path = "long/" * 40 + "</script><script>throw Error('unsafe')</script>"
    pending.update(file=path, position="unknown", reason="binary", owners=[], action="compare")
    pending.update(scope_blocked=True, tasks={
        pending["a"]: {"id": "T003", "agent": "third", "scope": "outside"},
        pending["b"]: {"id": "T004", "agent": "fourth", "scope": "denied"},
    })
    data["pending"][0]["files"] = [path]
    for key in ("id", "a_ranges", "b_ranges", "shared"):
        pending.pop(key)
    a, b = conflict["a"], conflict["b"]
    conflict.update(owners=[a], suggested_owner=a, tasks={
        a: {"id": "T001", "agent": "first", "scope": "ok"},
        b: {"id": "T002", "agent": "second", "scope": "denied"},
    })
    return scan_report.render_report(data, "en")


def console_check(browser: Any, *, touch_only: bool = False) -> None:
    _require_playwright()
    from check_console_ui import interaction_check, touch_check

    env = demo.create_demo_env()
    try:
        with demo.isolated_git_environment(), patch.dict(os.environ, env.sessions_env):
            server = serve.build_server(
                env.repo_root, host="127.0.0.1", port=0, poll=0.5, read_only=False, demo=True
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                if touch_only:
                    server.low_resource = True
                    touch_check(browser, server.server_port)
                    return
                run_console(browser, server.server_port, env.root, env.repo_root)
                server.low_resource = True
                resource_check(browser, server.server_port, env.repo_root)
                interaction_check(browser, server.server_port)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
    finally:
        env.cleanup()


def run_console(browser: Any, port: int, root: Path, repo: Path | None = None) -> None:
    _require_playwright()
    page = browser.new_page()
    page.set_default_timeout(20000)
    diag = PageDiagnostics()
    diag.attach(page)
    response = page.goto(f"http://127.0.0.1:{port}/?lang=en&view=board")
    assert response is not None and response.status == 200
    assert_strict_csp_header(response.headers.get("content-security-policy", ""))

    # Existing demo tour checks.
    page.locator("#demo-badge").click()
    page.locator("#demo-pr").click()
    page.locator("#pr-body").get_by_text("Closes #42", exact=False).first.wait_for()
    page.locator("#pr-close").click()
    page.locator("#demo-conflict").click()
    expect(page.locator("#detail")).to_contain_text("src/auth/tokens.py", timeout=20000)
    page.locator("#detail-close").click()
    page.locator("#demo-close").click()

    # Change only the linked checkout. No sheet or primary HEAD update.
    file = root / "showcase-app-tasks/T005/src/api/stream.py"
    file.write_text("# draft\n", encoding="utf-8")
    pending = page.locator("#conflicts-list .conflict-item").filter(has_text="Uncommitted overlap")
    pending.get_by_text("T005").click()
    # Save a tracked file twice with the same Git status and the same byte
    # count, while the drawer and inline diff stay open.
    tracked = root / "showcase-app-tasks/T005/src/cache/store.py"
    item = page.locator('[data-diff-path="src/cache/store.py"]')
    item.locator("button").click()
    tracked.write_text("# edit A\n", encoding="utf-8")
    expect(item.locator(".diff-viewer")).to_contain_text("edit A", timeout=20000)
    tracked.write_text("# edit B\n", encoding="utf-8")
    expect(item.locator(".diff-viewer")).to_contain_text("edit B", timeout=20000)
    note = page.locator("#detail-note-input")
    note.fill("preserve this draft")
    file.unlink()
    pending.wait_for(state="detached")
    # Sessions can finish after the task refresh. Exercise this order explicitly.
    page.evaluate("fetchSessionsAsync()")
    expect(note).to_have_value("preserve this draft")

    # Fail one save, exercise an edit alongside the draft, then retry for real.
    page.route("**/api/v1/tasks/T005/note*", lambda route: route.fulfill(
        status=503, json={"error": "test unavailable"}
    ), times=1)
    with diag.allow_synthetic_503():
        note.press("Enter")
        expect(page.locator("#copy-result")).to_contain_text("test unavailable", timeout=_UI_TIMEOUT_MS)
    expect(note).to_have_value("preserve this draft", timeout=_UI_TIMEOUT_MS)
    edit = page.locator("#detail-actions").get_by_text("Edit sheet", exact=True)
    edit.click()
    page.locator("#edit-title").fill("unsaved task title")
    page.evaluate("fetchSessionsAsync()")
    expect(page.locator("#edit-title")).to_have_value("unsaved task title")
    expect(edit).to_have_attribute("aria-expanded", "true")
    # Cancellation must work even when a new task detail request would fail.
    detail_url = re.compile(r"/api/v1/tasks/T005(?:\?.*)?$")
    page.route(detail_url, lambda route: route.fulfill(status=503, json={"error": "offline"}))
    before = page.evaluate("state.detailRequest")
    page.locator("#edit-cancel").click()
    expect(page.locator("#edit-title")).to_have_count(0)
    expect(edit).to_be_focused()
    expect(edit).to_have_attribute("aria-expanded", "false")
    assert page.evaluate("state.detailRequest") == before
    page.unroute(detail_url)
    expect(note).to_have_value("preserve this draft")
    # The acknowledgement is the stored entry, independent of the next
    # board refresh. Hold that refresh and enter the next note mid-save.
    page.evaluate("""() => {
      const original = window.fetch;
      const wait = new Promise(resolve => { window.releaseBoard = resolve; });
      const saving = new Promise(resolve => { window.releaseNote = resolve; });
      window.fetch = async (...args) => {
        const url = String(args[0]);
        if (url.includes('/tasks?')) await wait;
        const result = await original(...args);
        if (new URL(url, location.href).pathname.endsWith('/T005/note')) {
          window.stored = true;
          await saving;
        }
        return result;
      };
    }""")
    note.press("Enter")
    wait_for_state(page, "() => Boolean(window.stored)")
    note.fill("next draft")
    page.evaluate("window.releaseNote()")
    expect(page.locator("#copy-result")).to_have_text("Note saved.", timeout=20000)
    expect(note).to_have_value("next draft")
    expect(page.locator("#detail-note-history")).to_contain_text("preserve this draft")
    page.evaluate("window.releaseBoard()")
    note.press("Enter")
    expect(page.locator("#detail-note-history")).to_contain_text("next draft")
    expect(note).to_have_value("")
    page.locator("#detail-close").click()
    expect(page.locator("#detail-sec")).to_be_hidden(timeout=_UI_TIMEOUT_MS)

    # Iteration 11: j/k + Enter keyboard navigation on the board.
    focused = page.locator("#task-rows .is-kbd-focused")
    page.keyboard.press("j")
    expect(focused).to_have_count(1, timeout=_UI_TIMEOUT_MS)
    first_id = focused.get_attribute("data-id")
    assert first_id, "expected j to focus first visible task"
    page.keyboard.press("j")
    expect(focused).to_have_count(1, timeout=_UI_TIMEOUT_MS)
    second_id = focused.get_attribute("data-id")
    assert second_id and second_id != first_id, (first_id, second_id)
    page.keyboard.press("k")
    expect(focused).to_have_attribute("data-id", first_id, timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("Enter")
    expect(page.locator("#detail-sec")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#detail-id-badge")).to_have_text(first_id, timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("Escape")
    expect(page.locator("#detail-sec")).to_be_hidden(timeout=_UI_TIMEOUT_MS)

    # Iteration 11: PR Preview Modal opened via 'p' inside the task drawer.
    page.locator('#task-rows [data-id="T002"]').click()
    expect(page.locator("#detail-sec")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#detail-id-badge")).to_have_text("T002", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#copy-pr")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("p")
    expect(page.locator("#pr-modal")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-task-id")).to_have_text("T002", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-md-pre")).to_contain_text("Closes #42", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-md-pre")).to_contain_text("src/api/ratelimit.py", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-gh-cmd")).to_contain_text("gh pr create", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-copy-md")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-copy-gh")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    page.locator("#pr-lang-zh").click()
    expect(page.locator("#pr-lang-zh")).to_have_attribute("aria-pressed", "true", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-copy-md")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-md-pre")).to_contain_text("Closes #42", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#pr-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("Escape")
    expect(page.locator("#pr-modal")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#detail-sec")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("Escape")
    expect(page.locator("#detail-sec")).to_be_hidden(timeout=_UI_TIMEOUT_MS)

    # Iteration 11: Standup Modal opened via 's'.
    page.keyboard.press("s")
    expect(page.locator("#standup-modal")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#standup-kpis .standup-kpi")).to_have_count(6, timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#standup-copy-btn")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#standup-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#standup-preview")).to_contain_text("T002", timeout=_UI_TIMEOUT_MS)
    page.locator('#standup-windows [data-since="7d"]').click()
    expect(page.locator('#standup-windows [data-since="7d"]')).to_have_attribute(
        "aria-pressed", "true", timeout=_UI_TIMEOUT_MS
    )
    expect(page.locator("#standup-copy-btn")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#standup-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("Escape")
    expect(page.locator("#standup-modal")).to_be_hidden(timeout=_UI_TIMEOUT_MS)

    # Iteration 11: Archive Modal opened via 'a' sends explicit candidate IDs.
    page.keyboard.press("a")
    expect(page.locator("#archive-modal")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-content")).to_contain_text("T007", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-content .archive-skipped-note")).to_contain_text(
        "T001", timeout=_UI_TIMEOUT_MS
    )
    expect(page.locator("#archive-apply-btn")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-apply-btn")).to_contain_text("(1)", timeout=_UI_TIMEOUT_MS)
    with page.expect_request(
        lambda req: req.method == "POST" and urllib.parse.urlsplit(req.url).path == "/api/v1/archive"
    ) as archive_req_info:
        page.locator("#archive-apply-btn").click()
    assert archive_req_info.value.post_data_json == {"ids": ["T007"]}, archive_req_info.value.post_data_json
    restore_t007 = page.locator('#archive-content [data-restore-id="T007"]')
    expect(restore_t007).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-apply-btn")).to_be_disabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-content .archive-skipped-note")).to_contain_text(
        "T001", timeout=_UI_TIMEOUT_MS
    )
    restore_t007.click()
    expect(restore_t007).to_have_count(0, timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-apply-btn")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#archive-apply-btn")).to_contain_text("(1)", timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("Escape")
    expect(page.locator("#archive-modal")).to_be_hidden(timeout=_UI_TIMEOUT_MS)

    # Iteration 13: Worktree Radar & Handoff Studio opened via 'r' + live Preview & Adopt.
    page.keyboard.press("r")
    expect(page.locator("#radar-modal")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#radar-kpis .standup-kpi")).to_have_count(4, timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#radar-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#radar-findings")).to_contain_text("src/api/routes.py", timeout=_UI_TIMEOUT_MS)
    page.locator("#radar-findings .radar-action").first.click()
    handoff_panel = page.locator("#radar-handoff-panel")
    expect(handoff_panel).to_be_visible(timeout=_UI_TIMEOUT_MS)
    handoff_pre = handoff_panel.locator(".radar-handoff-pre")
    expect(handoff_pre).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(handoff_pre).to_contain_text("src/api/routes.py", timeout=_UI_TIMEOUT_MS)
    handoff_panel.locator(".pr-lang-btn", has_text="中文").click()
    expect(handoff_pre).to_contain_text("请保留双方改动", timeout=_UI_TIMEOUT_MS)

    if repo is not None:
        adopt_wt = root / "wt-radar-smoke"
        adopt_branch = "claude/radar-adopt-smoke"
        adopted_sheet: Path | None = None
        try:
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", adopt_branch, str(adopt_wt), "main"],
                cwd=str(repo), check=True, capture_output=True, text=True,
            )
            (adopt_wt / "src").mkdir(exist_ok=True)
            (adopt_wt / "src" / "radar_smoke.py").write_text("RADAR_OK = True\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/radar_smoke.py"], cwd=str(adopt_wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "feat: radar smoke"], cwd=str(adopt_wt), check=True, capture_output=True)

            page.locator("#radar-refresh-btn").click()
            wt_row = page.locator("#radar-worktrees .radar-row", has_text=adopt_branch)
            expect(wt_row).to_be_visible(timeout=_UI_TIMEOUT_MS)
            wt_row.locator(".radar-action").click()
            adopt_panel = page.locator("#radar-adopt-panel")
            expect(adopt_panel).to_be_visible(timeout=_UI_TIMEOUT_MS)
            with page.expect_request(
                lambda req: req.method == "POST" and urllib.parse.urlsplit(req.url).path == "/api/v1/adopt"
            ) as preview_req_info:
                adopt_panel.get_by_role("button", name="Preview Scope").click()
            assert preview_req_info.value.post_data_json["dry_run"] is True
            expect(adopt_panel.locator(".radar-scope")).to_be_visible(timeout=_UI_TIMEOUT_MS)
            expect(adopt_panel.locator(".radar-scope")).to_contain_text("src/**", timeout=_UI_TIMEOUT_MS)

            with page.expect_response(
                lambda resp: resp.request.method == "POST" and urllib.parse.urlsplit(resp.url).path == "/api/v1/adopt"
            ) as adopt_resp_info:
                adopt_panel.get_by_role("button", name="Confirm Adopt").click()
            adopt_body = adopt_resp_info.value.request.post_data_json
            assert adopt_body["dry_run"] is False
            assert adopt_body["allow"] == ["src/**"], adopt_body
            assert adopt_body.get("expected_head"), adopt_body
            assert adopt_resp_info.value.status == 201
            adopted_id = adopt_resp_info.value.json()["id"]
            adopted_sheet = repo / ".taskboard" / "tasks" / f"{adopted_id}.md"
            expect(page.locator("#radar-worktrees .radar-row", has_text=adopt_branch)).to_contain_text(
                adopted_id, timeout=_UI_TIMEOUT_MS
            )
        finally:
            if adopted_sheet is not None and adopted_sheet.exists():
                adopted_sheet.unlink()
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(adopt_wt)],
                cwd=str(repo), capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "branch", "-D", adopt_branch],
                cwd=str(repo), capture_output=True, text=True,
            )

    page.keyboard.press("Escape")
    expect(page.locator("#radar-modal")).to_be_hidden(timeout=_UI_TIMEOUT_MS)

    # Iteration 14: Health & MCP Setup Studio opened via 'd'.
    page.keyboard.press("d")
    expect(page.locator("#doctor-modal")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#doctor-kpis .standup-kpi")).to_have_count(4, timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#doctor-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#doctor-adapters .radar-row")).to_have_count(8, timeout=_UI_TIMEOUT_MS)
    page.locator("#doctor-tab-mcp").click()
    expect(page.locator("#doctor-tab-mcp")).to_have_attribute("aria-selected", "true", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#doctor-panel-mcp")).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#mcp-snippet-pre")).to_contain_text("claude mcp add", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#mcp-copy-btn")).to_be_enabled(timeout=_UI_TIMEOUT_MS)
    page.locator("#mcp-client-pills button", has_text="Codex").click()
    expect(page.locator("#mcp-snippet-pre")).to_contain_text("[mcp_servers.agent-taskboard]", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#mcp-error")).to_be_hidden(timeout=_UI_TIMEOUT_MS)
    page.keyboard.press("Escape")
    expect(page.locator("#doctor-modal")).to_be_hidden(timeout=_UI_TIMEOUT_MS)

    # Mobile 390px: 0px horizontal overflow in both board and list views.
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#lang-toggle").click()
    expect(page.locator("html")).to_have_attribute("lang", "zh-CN", timeout=_UI_TIMEOUT_MS)
    assert_zero_horizontal_overflow(page, context="console 390px board zh-CN")
    assert page.locator("#summary").bounding_box()["height"] < 110
    page.locator("#view-list-btn").click()
    expect(page.locator("#view-list-btn")).to_have_attribute("aria-pressed", "true", timeout=_UI_TIMEOUT_MS)
    assert_zero_horizontal_overflow(page, context="console 390px list zh-CN")

    diag.assert_clean(page, context="live console")
    page.close()


def resource_check(browser, port: int, repo: Path) -> None:
    """Exercise saver, draft retention, and a simulated page visibility change."""
    requests: list[str] = []
    page = browser.new_page(viewport={"width": 1320, "height": 840}, locale="zh-CN")
    page.set_default_timeout(20000)
    page.on("request", lambda req: requests.append(req.url.split("/api/v1/")[-1])
            if "/api/v1/" in req.url else None)
    diag = PageDiagnostics()
    diag.attach(page)
    path = repo / ".taskboard/tasks/T005.md"
    original = path.read_text(encoding="utf-8")
    try:
        response = page.goto(f"http://127.0.0.1:{port}/?lang=zh&view=board", wait_until="domcontentloaded")
        assert response is not None and response.status == 200
        assert_strict_csp_header(response.headers.get("content-security-policy", ""))
        toggle = page.locator("#resource-toggle")
        live = page.locator("#live-indicator")
        card = page.locator('#task-rows [data-id="T005"]').first
        expect(toggle).to_have_attribute("aria-checked", "true")
        expect(live).to_have_attribute("data-state", "live")
        expect(page.locator(".liquid-stage")).to_be_hidden()
        wait_for_state(page, '() => !state.syncBatch && state.overview.activityState === "paused"')
        for width, height in ((1320, 840), (390, 844), (320, 740)):
            page.set_viewport_size({"width": width, "height": height})
            assert_zero_horizontal_overflow(page, context=f"low-resource {width}px zh-CN")
            assert toggle.bounding_box()["x"] >= 0
            picker = page.locator("#agent-picker")
            if width < 760:
                expect(picker).to_be_visible()
                assert page.locator("#quick-filters").evaluate("el => el.scrollWidth <= el.clientWidth")
            else:
                expect(picker).to_be_hidden()
                expect(page.locator(".agent-pills button").first).to_be_visible()
            if output := os.environ.get("ATB_SMOKE_ARTIFACTS"):
                directory = Path(output)
                directory.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=directory / f"saver-{browser.browser_type.name}-{width}.png")
        picker.select_option("antigravity")
        expect(picker).to_have_value("antigravity")
        expect(page.locator('#task-rows [data-id="T008"]')).to_be_visible()
        expect(page.locator('#task-rows [data-id="T002"]')).to_have_count(0)
        page.set_viewport_size({"width": 1320, "height": 840})
        active = page.locator(".agent-pills button[aria-pressed=true]")
        expect(active).to_have_text("antigravity")
        active.click()
        expect(picker).to_have_value("")
        assert not [url for url in requests if url.startswith(("templates", "runners"))], requests
        card.click()
        draft = page.locator("#detail-note-input")
        draft.wait_for(state="visible")
        wait_for_state(page, "() => !state.detailRefresh && !state.syncBatch")
        # Hold only the automatic drawer refresh. Backgrounding should abort
        # this GET without changing the editor or the agent.
        page.evaluate("""() => {
          document.activeElement?.blur();
          const original = window.fetch;
          window.fetch = (url, options) => {
            if (!String(url).includes('/tasks/T005?')) return original(url, options);
            window.fetch = original;
            window.drawerSignal = options.signal;
            return new Promise((resolve, reject) => {
              options.signal.addEventListener("abort", () => reject(options.signal.reason), {once: true});
            });
          };
          refreshOpenDetail();
        }""")
        assert page.evaluate("!!window.drawerSignal && !window.drawerSignal.aborted")
        draft.fill("unsent while hidden")
        assert page.evaluate('state.detail.usage_state === "paused"')
        assert not [url for url in requests if url.startswith(("events", "stats", "sessions"))], requests
        # Headless engines can keep several windows visible at once. Dispatch
        # the same visibility events and verify the actual EventSource closes.
        page.evaluate("""() => {
          window.oldStream = state.stream;
          window.changeVisibility = value => {
            Object.defineProperty(document, "hidden", {configurable: true, value});
            document.dispatchEvent(new Event("visibilitychange"));
          };
          window.changeVisibility(true);
        }""")
        assert page.evaluate("""state.suspended && state.stream === null && !state.syncBatch &&
          !state.runPollTimer && !state.panels.size && !state.detailRefresh && window.drawerSignal.aborted &&
          window.oldStream.readyState === EventSource.CLOSED""")
        updated = sheet.parse(original)
        updated.title = "Changed while the reader was away"
        path.write_text(sheet.dump(updated), encoding="utf-8")
        before = len(requests)
        page.evaluate("""() => {
          window.dispatchEvent(new Event('online'));
          window.oldStream.dispatchEvent(new Event('refresh'));
          return fetchAll();
        }""")
        assert not [u for u in requests[before:] if u.startswith(("stream", "tasks?", "overview"))]
        page.evaluate("window.changeVisibility(false)")
        wait_for_state(page, '() => state.tasks.some(t => t.title === "Changed while the reader was away")')
        expect(live).to_have_attribute("data-state", "live", timeout=20000)
        expect(draft).to_have_value("unsent while hidden")
        assert page.evaluate("state.stream !== window.oldStream && !state.suspended")
        page.locator("#detail-close").click()
        expect(card).to_contain_text(updated.title)
        note_update_check(page, repo, card, draft, requests, diag)
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", "false")
        wait_for_state(page, '() => state.sessions !== null && !state.sessionsLoading && !state.syncBatch')
        assert any(url.startswith("sessions") for url in requests)
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", "true")
        wait_for_state(page, '() => state.sessions === null && state.overview.activityState === "paused"')
        diag.assert_clean(page, context="low-resource console")
        page.reload(wait_until="domcontentloaded")
        expect(toggle).to_have_attribute("aria-checked", "true")
        expect(live).to_have_attribute("data-state", "live")
        diag.assert_clean(page, context="low-resource reload")
    finally:
        page.close()
        path.write_text(original, encoding="utf-8")


def note_update_check(page, repo: Path, card, draft, requests, diag: PageDiagnostics) -> None:
    """Use real note writes, and hold responses to force both race orderings."""
    wait_for_state(page, "state.noteUpdates && !state.syncBatch && state.liveState === 'live'")
    page.evaluate("""() => {
      window.originalCard = document.querySelector('#task-rows [data-id="T005"]');
    }""")
    begin = len(requests)
    marker = "From another window <strong>literal</strong>"
    notes.append_note(repo, "T005", marker, "demo")
    expect(card.locator(".latest-note")).to_contain_text(marker, timeout=15000)
    expect(card.locator(".latest-note strong")).to_have_count(0)
    assert page.evaluate("window.originalCard.isConnected")
    assert not [u for u in requests[begin:] if u.startswith(("tasks", "overview", "workspace"))]
    latest = page.locator("#latest-update")
    expect(latest).to_contain_text("最新备注 · T005")
    latest.click()
    history = page.locator("#detail-note-history")
    expect(history).to_contain_text(marker, timeout=20000)
    draft.fill("save while hidden")
    wait_for_state(page, "!state.noteRead && !state.detailRefresh && !state.syncBatch")
    # A history error offers a targeted retry. The editor and cards survive.
    begin = len(requests)
    with diag.allow_synthetic_503("/api/v1/tasks/T005/notes"):
        page.route("**/api/v1/tasks/T005/notes*", lambda r: r.fulfill(status=503, json={"error": "busy"}), times=1)
        notes.append_note(repo, "T005", "retry the drawer only", "demo")
        expect(card.locator(".latest-note")).to_contain_text("retry the drawer only")
        retry = history.locator("button")
        expect(retry).to_be_visible()
    retry.click()
    expect(history).to_contain_text("retry the drawer only")
    expect(draft).to_have_value("save while hidden")
    assert not [u for u in requests[begin:] if u.startswith(("tasks?", "tasks/T005?", "overview"))]
    # Hold a full response from before a note arrives. Releasing it cannot
    # roll back the live preview or the open history.
    page.evaluate("""() => {
      const original = window.fetch;
      const held = new Promise(resolve => { window.releaseSnapshot = resolve; });
      window.fetch = async (...args) => {
        const response = await original(...args);
        if (new URL(args[0], location.href).pathname.endsWith('/tasks')) {
          window.fetch = original;
          window.snapshotReady = true;
          await held;
        }
        return response;
      };
      fetchAll();
    }""")
    wait_for_state(page, "window.snapshotReady")
    notes.append_note(repo, "T005", "newer than snapshot", "demo")
    expect(card.locator(".latest-note")).to_contain_text("newer than snapshot")
    expect(history).to_contain_text("newer than snapshot")
    page.evaluate("window.releaseSnapshot()")
    wait_for_state(page, "!state.syncBatch && !state.noteRead")
    expect(card.locator(".latest-note")).to_contain_text("newer than snapshot")
    expect(draft).to_have_value("save while hidden")
    # An ordinary save should refresh neither the list nor the Git detail.
    begin = len(requests)
    draft.fill("visible save")
    draft.press("Enter")
    expect(draft).to_have_value("")
    expect(card.locator(".latest-note")).to_contain_text("visible save")
    wait_for_state(page, "!state.actionBusy && !state.noteRead")
    expect(history.locator("li").filter(has_text="visible save")).to_have_count(1)
    assert not [u for u in requests[begin:] if u.startswith(("tasks?", "tasks/T005?", "overview"))]
    draft.fill("save while hidden")
    # Deliver the stream update first, type a new draft and let the saved
    # POST return while the stream is closed. The entry must appear once.
    page.evaluate("""() => {
      const original = window.fetch;
      const held = new Promise(resolve => { window.releaseWrite = resolve; });
      window.fetch = async (...args) => {
        const response = await original(...args);
        if (new URL(args[0], location.href).pathname.endsWith('/note')) {
          window.fetch = original;
          window.writeStored = true;
          await held;
        }
        return response;
      };
    }""")
    draft.press("Enter")
    wait_for_state(page, "window.writeStored")
    expect(history).to_contain_text("save while hidden")
    draft.fill("next draft survives")
    page.evaluate("window.changeVisibility(true); window.releaseWrite()")
    wait_for_state(page, "!state.actionBusy")
    expect(page.locator("#copy-result")).to_have_text("备注已保存。")
    expect(draft).to_have_value("next draft survives")
    expect(history.locator("li").filter(has_text="save while hidden")).to_have_count(1)
    notes.append_note(repo, "T005", "written while away", "demo")
    page.evaluate("window.changeVisibility(false)")
    wait_for_state(page, "state.noteUpdates && !state.syncBatch && state.liveState === 'live'")
    expect(history).to_contain_text("written while away")
    expect(draft).to_have_value("next draft survives")
    expect(history.locator("li")).to_have_count(3)
    page.locator("#detail-close").click()
    page.locator("#view-list-btn").click()
    preview = card.locator(".task-item-body .latest-note")
    expect(preview).to_contain_text("written while away")
    notes.append_note(repo, "T005", "also visible in list view", "demo")
    expect(preview).to_contain_text("also visible in list view")
    expect(card.locator(".latest-note")).to_have_count(1)
    page.locator("#view-board-btn").click()


def two_window_check(browser) -> None:
    """Reproduce a board that looks stuck at 75 completed tasks."""
    with tempfile.TemporaryDirectory() as tmp, demo.isolated_git_environment():
        root = Path(tmp).resolve()
        repos = []
        for name, count in (("alpha", 75), ("beta", 1)):
            repo = root / name
            (repo / ".taskboard/tasks").mkdir(parents=True)
            cfg = 'target = "main"\n'
            if name == "alpha":
                cfg += '[runners.antigravity]\ncommand = "agy --mode plan"\nprotocol = "agy"\n'
            (repo / ".taskboard/config.toml").write_text(cfg, encoding="utf-8")
            for i in range(1, count + 1):
                task = sheet.Sheet(id=f"T{i:03}", title=f"{name} ticket {i}", status="done", agent="team")
                if name == "beta":
                    task.extra["pr_url"] = "https://github.com/example/project/pull/17"
                (repo / ".taskboard/tasks" / f"{task.id}.md").write_text(sheet.dump(task), encoding="utf-8")
            demo._git(repo, os.environ.copy(), "init", "-q", "-b", "main")
            demo._git(repo, os.environ.copy(), "-c", "user.name=Test", "-c", "user.email=t@example.org",
                      "commit", "-qm", "Start", "--allow-empty")
            repos.append(workspace.WorkspaceRepo(name=name, path=repo, available=True))
        # No local session stores. A controllable delay tests the old-repo response.
        isolated = {k: str(root / "empty") for k in serve._ADAPTER_ENV_KEYS if k.endswith(("_DIR", "_HOME"))}
        with patch.dict(os.environ, isolated):
            server = serve.build_server(None, workspace=repos, poll=0.25, port=0, read_only=False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                cross_window(browser, server.server_port)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)


def cross_window(browser, port: int) -> None:
    from check_console_ui import large_board_check

    url = f"http://127.0.0.1:{port}/?lang=zh&view=board&repo=alpha"
    reader, writer = browser.new_page(), browser.new_page()
    reader.set_default_timeout(20000)
    visits: list[str] = []
    reader_diag, writer_diag = PageDiagnostics(), PageDiagnostics()
    reader_diag.attach(reader)
    writer_diag.attach(writer)
    # Updating ?view= via replaceState is same-document navigation. Count
    # document requests and keep a marker on the original window across edits.
    reader.on("request", lambda req: visits.append(req.url)
              if req.is_navigation_request() and req.frame == reader.main_frame else None)
    reader.add_init_script("""const realFetch = window.fetch;
        let release;
        const slow = new Promise(resolve => { release = resolve; });
        window.releaseOld = release;
        window.fetch = async (...args) => {
          if (window.holdTasks && String(args[0]).includes('/tasks?')) {
            window.holdTasks = false;
            const snapshot = await realFetch(...args);
            await new Promise(resolve => { window.releaseTasks = resolve; });
            return snapshot;
          }
          if (String(args[0]).includes('/sessions?repo=alpha')) {
            window.oldPending = true;
            await slow;
            return new Response(JSON.stringify({sessions: [], old: true}));
          }
          return realFetch(...args);
        };""")
    try:
        response = reader.goto(url, wait_until="domcontentloaded")
        assert response is not None and response.status == 200
        assert_strict_csp_header(response.headers.get("content-security-policy", ""))
        live = reader.locator("#live-indicator")
        done = reader.locator('#summary [data-status="done"]')
        expect(done.locator(".stat-num")).to_have_text("75", timeout=20000)
        expect(done.locator(".percent")).to_have_text("100")
        expect(done).to_contain_text("共 75 项任务")
        expect(live).to_have_attribute("data-state", "live", timeout=20000)
        wait_for_state(reader, "() => Boolean(window.oldPending) && !state.syncBatch")
        reader.evaluate("window.initialBoard = document")
        large_board_check(reader)
        response = writer.goto(url + "&live=0", wait_until="domcontentloaded")
        assert response is not None and response.status == 200
        assert_strict_csp_header(response.headers.get("content-security-policy", ""))
        writer.locator("#new-task-btn").click()
        writer.locator("#inp-title").fill("New work from a second window")
        writer.locator("#agent-presets").get_by_text("Antigravity (agy)", exact=True).click()
        expect(writer.locator("#inp-agent")).to_have_value("antigravity")
        writer.locator("#inp-depends").fill("t001, #T001")
        writer.locator("#body-file").set_input_files({
            "name": "request.md", "mimeType": "text/markdown", "buffer": b"Inspect <tag> & data"
        })
        writer.locator("#file-append").click()
        expect(writer.locator("#inp-body")).to_have_value("Inspect <tag> & data")
        # Keep the previous 75-task Git response in flight during the edit.
        reader.evaluate("window.holdTasks = true")
        live.click()
        wait_for_state(reader, "() => typeof window.releaseTasks === 'function'")
        writer.locator("#create-submit").click()
        expect(reader.locator('#task-rows .table-task[data-id="T076"]')).to_be_visible(timeout=20000)
        expect(reader.locator(".table-task")).to_have_count(25)
        assert reader.evaluate("""() => {
            const row = state.tasks.find(r => r.id === "T076");
            return row.created_at && row.depends.length === 1 && row.depends[0] === "T001";
        }""")
        reader.locator("#view-board-btn").click()
        expect(reader.locator('.kanban-card[data-id="T076"]')).to_be_visible()
        expect(done.locator(".stat-num")).to_have_text("75")
        expect(done.locator(".percent")).to_have_text("99")
        expect(done).to_contain_text("共 76 项任务")
        expect(reader.locator('#summary [data-status="todo"] .stat-num')).to_have_text("1")
        expect(live).to_have_attribute("data-state", "syncing")
        reader.locator("#inbox-toggle").click()
        inbox = reader.locator("#inbox-view")
        expect(inbox).to_be_hidden()
        reader.evaluate("window.releaseTasks()")
        wait_for_state(reader, "() => !state.syncBatch")
        expect(done).to_contain_text("共 76 项任务")
        expect(inbox.locator(".inbox-info")).to_have_attribute("data-task", "T076")
        inbox.locator('[data-key="preview"]').click()
        expect(inbox.locator(".inbox-brief")).to_be_visible()
        # A single 503 can be followed immediately by a successful SSE-
        # triggered reconciliation. Hold the outage until we have actually
        # observed the stale state while the event stream remains connected.
        tasks_url = re.compile(r"/api/v1/tasks\?[^#]*$")
        failed_reads = []

        def unavailable(route):
            failed_reads.append(route.request.method)
            route.fulfill(status=503, json={"error": "offline"})

        with reader_diag.allow_synthetic_503("/api/v1/tasks"):
            reader.route(tasks_url, unavailable)
            try:
                live.click()
                expect(live).to_have_attribute("data-state", "stale", timeout=10000)
                expect(done).to_contain_text("共 76 项任务")
                expect(inbox).to_be_hidden()
                expect(inbox.locator(".inbox-brief")).to_have_count(0)
                assert failed_reads and set(failed_reads) == {"GET"}
                assert reader.evaluate("state.stream?.readyState === EventSource.OPEN")
            finally:
                reader.unroute(tasks_url, unavailable)
        # No click, reload or synthetic reconnect. The console must retry.
        expect(live).to_have_attribute("data-state", "live", timeout=20000)
        expect(done).to_contain_text("共 76 项任务")
        expect(inbox).to_be_visible()
        expect(inbox.locator(".inbox-brief")).to_have_count(0)
        reader.evaluate('window.dispatchEvent(new Event("offline"))')
        expect(live).to_have_attribute("data-state", "reconnecting")
        expect(inbox).to_be_hidden()
        reader.evaluate('window.dispatchEvent(new Event("online"))')
        expect(live).to_have_attribute("data-state", "live", timeout=20000)
        reader.locator('#task-rows [data-id="T076"]').first.click()
        reader.locator("#runner-preview-btn").click()
        expect(reader.locator(".run-preview-cmd").first).to_contain_text("agy --mode plan")
        reader.locator(".run-prompt summary").click()
        expect(reader.locator(".run-prompt pre")).to_contain_text("Inspect <tag> & data")
        expect(reader.locator(".run-prompt tag")).to_have_count(0)
        reader.locator("#detail-close").click()
        inbox.locator('[data-key="preview"]').click()
        reader.locator("#workspace-select").select_option("beta")
        wait_for_state(reader, '() => state.activeRepo === "beta" && state.tasks.length === 1')
        expect(inbox.locator(".inbox-brief")).to_have_count(0)
        expect(inbox).not_to_contain_text("T076")
        reader.evaluate("""() => {
          const original = window.fetch;
          const wait = new Promise(resolve => { window.releaseDetail = resolve; });
          window.fetch = async (...args) => {
            if (String(args[0]).includes('/tasks/T001?')) await wait;
            return original(...args);
          };
          openDetail("T001");
        }""")
        expect(reader.locator("#detail-heading")).to_have_text("beta ticket 1", timeout=20000)
        link = reader.locator("#detail-pr-link")
        expect(link).to_have_attribute("href", "https://github.com/example/project/pull/17")
        expect(reader.locator("#copy-handoff")).to_be_hidden()
        expect(reader.locator("#detail-actions button")).to_have_count(0)
        reader.locator("#detail-close").click()
        reader.evaluate("window.releaseDetail()")
        expect(reader.locator("#detail-sec")).to_be_hidden()
        reader.evaluate('openDetail("T001")')
        draft = reader.locator("#detail-note-input")
        draft.fill("keep this draft")
        reader.evaluate("window.releaseOld()")
        wait_for_state(reader, "() => state.sessions !== null && !state.sessionsLoading && !state.syncBatch")
        expect(draft).to_have_value("keep this draft")
        expect(reader.locator("#detail-heading")).to_have_text("beta ticket 1")
        assert reader.evaluate('state.activeRepo === "beta" && !state.sessions.old')
        assert reader.evaluate("window.initialBoard === document")
        assert len(visits) == 1, visits
        reader_diag.assert_clean(reader, context="cross-window reader")
        writer_diag.assert_clean(writer, context="cross-window writer")
    finally:
        reader.close()
        writer.close()


def _init_smoke_repo(
    repo: Path,
    env: dict[str, str],
    sheets: Sequence[sheet.Sheet],
) -> None:
    def run_git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    repo.mkdir(parents=True, exist_ok=True)
    run_git("init", "-q", "-b", "main")
    run_git("config", "user.name", "Smoke Runner")
    run_git("config", "user.email", "smoke@example.com")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / ".taskboard" / "tasks").mkdir(parents=True, exist_ok=True)
    (repo / ".taskboard" / "config.toml").write_text(
        config.render_config_toml(target="main", test="python3 -c 'pass'"),
        encoding="utf-8",
    )
    for item in sheets:
        (repo / ".taskboard" / "tasks" / f"{item.id}.md").write_text(
            sheet.dump(item), encoding="utf-8"
        )
    run_git("add", "-A")
    run_git("commit", "-qm", "chore: initial smoke workspace repo")


def build_workspace_smoke_repos(root: Path) -> tuple[Path, Path, dict[str, str]]:
    """Build two isolated repos + isolated session env for workspace race E2E checks."""
    now = datetime.now(timezone.utc)
    env = gitops.git_env()
    env["HOME"] = str(root)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull

    repo_a = root / "repo-a"
    repo_b = root / "repo-b"
    _init_smoke_repo(
        repo_a,
        env,
        [
            sheet.Sheet(
                id="T001",
                title="Alpha auth token migration",
                agent="claude",
                status="doing",
                allow=["src/**"],
                created=now - timedelta(minutes=30),
                body="\n## Context\n\nRepo A task.\n",
            ),
        ],
    )
    _init_smoke_repo(
        repo_b,
        env,
        [
            sheet.Sheet(
                id="T001",
                title="Beta billing webhook retry",
                agent="codex",
                status="doing",
                allow=["src/**"],
                created=now - timedelta(minutes=20),
                body="\n## Context\n\nRepo B primary task.\n",
            ),
            sheet.Sheet(
                id="T002",
                title="Beta invoice PDF export",
                agent="gemini",
                status="todo",
                allow=["src/**"],
                created=now - timedelta(minutes=10),
                body="\n## Context\n\nRepo B secondary task.\n",
            ),
        ],
    )

    stores = root / "ws-stores"
    empty_store = stores / "empty"
    empty_store.mkdir(parents=True, exist_ok=True)
    claude_project = stores / "claude" / "projects" / "ws-smoke"
    claude_project.mkdir(parents=True, exist_ok=True)
    start = (now - timedelta(minutes=8)).isoformat().replace("+00:00", "Z")
    end = (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    session_lines = [
        {
            "type": "user",
            "timestamp": start,
            "cwd": str(repo_b.resolve()),
            "gitBranch": "main",
            "sessionId": "ws-beta-session",
            "message": {"role": "user", "content": "Work on Repo B billing retry"},
        },
        {
            "type": "assistant",
            "timestamp": end,
            "cwd": str(repo_b.resolve()),
            "gitBranch": "main",
            "sessionId": "ws-beta-session",
            "requestId": "req-ws-beta",
            "message": {
                "role": "assistant",
                "id": "msg-ws-beta",
                "model": "beta-live-model",
                "content": [{"type": "text", "text": "Implemented retry backoff for Repo B."}],
                "usage": {"input_tokens": 1200, "output_tokens": 300},
            },
        },
    ]
    (claude_project / "ws-beta-session.jsonl").write_text(
        "\n".join(json.dumps(line) for line in session_lines) + "\n",
        encoding="utf-8",
    )
    sessions_env = {
        "ATB_CLAUDE_HOME": str(stores / "claude"),
        "ATB_ANTIGRAVITY_DIR": str(empty_store),
        "ATB_CLINE_HOME": str(empty_store),
        "ATB_CODEX_HOME": str(empty_store),
        "ATB_CURSOR_HOME": str(empty_store),
        "ATB_GEMINI_HOME": str(empty_store),
        "ATB_OPENCODE_HOME": str(empty_store),
        "ATB_WINDSURF_HOME": str(empty_store),
        "ATB_CACHE_DIR": str(root / "ws-cache"),
    }
    return repo_a, repo_b, sessions_env


def workspace_race_check(browser: Any) -> None:
    _require_playwright()
    with tempfile.TemporaryDirectory(prefix="atb-ws-smoke-") as tmp:
        root = Path(tmp).resolve()
        with demo.isolated_git_environment():
            repo_a, repo_b, sessions_env = build_workspace_smoke_repos(root)
            ws_repos = [
                workspace.WorkspaceRepo(name="repo-a", path=repo_a, available=True),
                workspace.WorkspaceRepo(name="repo-b", path=repo_b, available=True),
            ]
            with patch.dict(os.environ, sessions_env):
                server = serve.build_server(
                    repo_a,
                    host="127.0.0.1",
                    port=0,
                    poll=0.5,
                    read_only=False,
                    workspace=ws_repos,
                    sessions_ttl=0.0,
                )
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    run_workspace_race(browser, server.server_port, repo_a, repo_b)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)


def run_workspace_race(browser: Any, port: int, repo_a: Path, repo_b: Path) -> None:
    _require_playwright()
    page = browser.new_page()
    page.set_default_timeout(20000)
    diag = PageDiagnostics()
    diag.attach(page)

    response = page.goto(f"http://127.0.0.1:{port}/?lang=en&view=list")
    assert response is not None and response.status == 200
    assert_strict_csp_header(response.headers.get("content-security-policy", ""))

    ws_select = page.locator("#workspace-select")
    active_repo_btn = page.locator("#workspace-repos .workspace-repo-btn.is-active")
    expect(ws_select).to_be_visible(timeout=_UI_TIMEOUT_MS)
    expect(ws_select).to_have_value("repo-a", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#workspace-heading")).to_have_text("Workspace repositories", timeout=_UI_TIMEOUT_MS)
    expect(active_repo_btn).to_contain_text("repo-a", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#task-rows")).to_contain_text("Alpha auth token migration", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#task-rows")).not_to_contain_text("Beta billing webhook retry", timeout=_UI_TIMEOUT_MS)

    # Simulate a transport that delivers a response despite cancellation.
    # Only the two Repo A GETs held by the routes below ignore abort. The
    # application must still reject their results after the repository switch.
    page.evaluate("""() => {
      const original = window.fetch;
      window.fetch = (url, options) => {
        const target = new URL(url, location.href);
        if (target.searchParams.get("repo") === "repo-a" &&
            ["/api/v1/tasks", "/api/v1/sessions"].includes(target.pathname) &&
            (options?.method || "GET") === "GET") {
          return original(url, {...options, signal: undefined});
        }
        return original(url, options);
      };
    }""")

    # Phase 1: Delay Repo A's /api/v1/tasks response while switching to Repo B
    # via #workspace-select, then release Repo A's real response and assert Repo B
    # remains rendered (never overwritten by stale Repo A data).
    held_tasks: list[Any] = []
    hold_tasks = True

    def intercept_tasks(route: Any) -> None:
        if hold_tasks and query_param(route.request.url, "repo") == "repo-a":
            held_tasks.append(route)
            return
        route.continue_()

    tasks_url = re.compile(r"/api/v1/tasks\?[^#]*$")
    page.route(tasks_url, intercept_tasks)
    try:
        page.locator("#workspace-repos .workspace-repo-btn").filter(has_text="repo-a").click()
        wait_until(
            page,
            lambda: len(held_tasks) >= 1,
            timeout_ms=_UI_TIMEOUT_MS,
            description="held /api/v1/tasks?repo=repo-a request",
        )
        # Switch immediately to Repo B while Repo A's tasks fetch is still in flight.
        with page.expect_response(
            lambda resp: (
                urllib.parse.urlsplit(resp.url).path == "/api/v1/tasks"
                and query_param(resp.url, "repo") == "repo-b"
                and resp.status == 200
            ),
            timeout=_UI_TIMEOUT_MS,
        ):
            ws_select.select_option("repo-b")
        expect(ws_select).to_have_value("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(active_repo_btn).to_contain_text("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).to_contain_text("Beta billing webhook retry", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).to_contain_text("Beta invoice PDF export", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-list-sub")).to_contain_text("2 total", timeout=_UI_TIMEOUT_MS)

        # Release Repo A's delayed /api/v1/tasks response(s) from the real server.
        hold_tasks = False
        released_tasks = 0
        while held_tasks:
            held = held_tasks.pop(0)
            target_url = held.request.url
            with page.expect_response(
                lambda resp, url=target_url: resp.url == url and resp.status == 200,
                timeout=_UI_TIMEOUT_MS,
            ):
                held.continue_()
            released_tasks += 1
        assert released_tasks >= 1

        page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        expect(ws_select).to_have_value("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#workspace-heading")).to_have_text("Workspace repositories", timeout=_UI_TIMEOUT_MS)
        expect(active_repo_btn).to_contain_text("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).to_contain_text("Beta billing webhook retry", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).to_contain_text("Beta invoice PDF export", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).not_to_contain_text("Alpha auth token migration", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-list-sub")).to_contain_text("2 total", timeout=_UI_TIMEOUT_MS)
    finally:
        hold_tasks = False
        while held_tasks:
            held_tasks.pop(0).continue_()
        page.unroute(tasks_url, intercept_tasks)

    # Phase 2: Delay Repo A's /api/v1/sessions response while switching to Repo B,
    # then fulfill Repo A's delayed response with a distinguishable stale session and
    # assert Repo B's rendered tasks and sessions are never overwritten.
    held_sessions: list[Any] = []
    hold_sessions = True

    def intercept_sessions(route: Any) -> None:
        if hold_sessions and query_param(route.request.url, "repo") == "repo-a":
            held_sessions.append(route)
            return
        route.continue_()

    page.route("**/api/v1/sessions*", intercept_sessions)
    try:
        ws_select.select_option("repo-a")
        expect(page.locator("#task-rows")).to_contain_text("Alpha auth token migration", timeout=_UI_TIMEOUT_MS)
        wait_until(
            page,
            lambda: len(held_sessions) >= 1,
            timeout_ms=_UI_TIMEOUT_MS,
            description="held /api/v1/sessions?repo=repo-a request",
        )
        with page.expect_response(
            lambda resp: (
                urllib.parse.urlsplit(resp.url).path == "/api/v1/sessions"
                and query_param(resp.url, "repo") == "repo-b"
                and resp.status == 200
            ),
            timeout=_UI_TIMEOUT_MS,
        ):
            ws_select.select_option("repo-b")
        expect(ws_select).to_have_value("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(active_repo_btn).to_contain_text("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).to_contain_text("Beta billing webhook retry", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#sessions")).to_contain_text("beta-live-model", timeout=_UI_TIMEOUT_MS)

        now_iso = datetime.now(timezone.utc).isoformat()
        stale_sessions_payload = {
            "since": now_iso,
            "since_spec": "24h",
            "redacted": False,
            "adapters": [],
            "sessions": [
                {
                    "adapter": "claude-code",
                    "state": "working",
                    "model": "alpha-stale-model",
                    "task": "T001",
                    "mapped": True,
                    "cwd": str(repo_a.resolve()),
                    "last_active_at": now_iso,
                    "started_at": now_iso,
                }
            ],
            "unmapped": 0,
        }
        hold_sessions = False
        released_sessions = 0
        while held_sessions:
            held = held_sessions.pop(0)
            target_url = held.request.url
            with page.expect_response(
                lambda resp, url=target_url: resp.url == url and resp.status == 200,
                timeout=_UI_TIMEOUT_MS,
            ):
                held.fulfill(
                    status=200,
                    content_type="application/json; charset=utf-8",
                    body=json.dumps(stale_sessions_payload),
                )
            released_sessions += 1
        assert released_sessions >= 1

        page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        expect(ws_select).to_have_value("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#workspace-heading")).to_have_text("Workspace repositories", timeout=_UI_TIMEOUT_MS)
        expect(active_repo_btn).to_contain_text("repo-b", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).to_contain_text("Beta billing webhook retry", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#task-rows")).not_to_contain_text("Alpha auth token migration", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#sessions")).to_contain_text("beta-live-model", timeout=_UI_TIMEOUT_MS)
        expect(page.locator("#sessions")).not_to_contain_text("alpha-stale-model", timeout=_UI_TIMEOUT_MS)
    finally:
        hold_sessions = False
        while held_sessions:
            held_sessions.pop(0).continue_()
        page.unroute("**/api/v1/sessions*", intercept_sessions)

    # Multi-repo workspace view must also have 0px horizontal overflow at 390px mobile.
    page.set_viewport_size({"width": 390, "height": 844})
    assert_zero_horizontal_overflow(page, context="workspace 390px list en")

    page.unroute_all(behavior="ignoreErrors")
    diag.assert_clean(page, context="workspace race")
    page.close()


def main(argv: Sequence[str] | None = None) -> int:
    _require_playwright()
    engines = list(argv) if argv is not None else list(sys.argv[1:])
    if not engines:
        engines = list(DEFAULT_ENGINES)
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        preview = Path(tmp) / "index.html"
        preview.write_text(build(), encoding="utf-8")
        restricted = Path(tmp) / "report.html"
        restricted.write_text(restricted_report(), encoding="utf-8")
        failures: list[Exception] = []
        desktop = [value for value in engines if value != "--touch-webkit"]
        if "--touch-webkit" in engines:
            mobile = pw.webkit.launch(timeout=30000)
            try:
                console_check(mobile, touch_only=True)
            except Exception as exc:
                exc.add_note("WebKit touch")
                failures.append(exc)
            finally:
                mobile.close()
        for engine in desktop:
            browser = getattr(pw, engine).launch(timeout=30000)
            try:
                preview_check(browser, preview)
                restricted_report_check(browser, restricted)
                console_check(browser)
                two_window_check(browser)
                workspace_race_check(browser)
                print(
                    f"{engine}: preview, restricted report, live console, low-resource, "
                    "cross-window and workspace race checks passed",
                    flush=True,
                )
            except Exception as exc:
                exc.add_note(f"Desktop engine: {engine}")
                failures.append(exc)
            finally:
                browser.close()
        if failures:
            raise ExceptionGroup("Console checks failed", failures)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
