"""Optional browser verification on synthetic checkouts. Playwright is test-only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence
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

from build_scan_demo import build  # noqa: E402
from agent_taskboard import config, demo, gitops, serve, sheet as sheet_mod, workspace  # noqa: E402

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
    script_tokens = tuple(tok.lower() for tok in directives.get("script-src", ()))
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
    return "503" in lowered and (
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
        self._allow_synthetic_503 = 0

    def attach(self, page: Any) -> None:
        page.add_init_script(_CSP_VIOLATION_INIT_SCRIPT)
        page.on("pageerror", self.record_pageerror)
        page.on("console", lambda msg: self.record_console(msg.type, msg.text))

    def record_pageerror(self, exc: Any) -> None:
        self.page_errors.append(str(exc))

    def record_console(self, msg_type: str, text: str) -> None:
        if is_csp_violation_text(text):
            self.csp_console_violations.append(f"[{msg_type}] {text}")
            return
        if msg_type == "error":
            if self._allow_synthetic_503 > 0 and is_expected_synthetic_503(text):
                return
            self.console_errors.append(text)

    @contextmanager
    def allow_synthetic_503(self) -> Iterator[None]:
        self._allow_synthetic_503 += 1
        try:
            yield
        finally:
            self._allow_synthetic_503 -= 1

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


def _wait_until(
    page: Any,
    predicate: Callable[[], bool],
    *,
    timeout_ms: int = 10000,
    description: str = "condition",
) -> None:
    """Pump Playwright's sync loop until ``predicate()`` becomes truthy."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {description}")
        page.wait_for_timeout(25)


def preview_check(browser: Any, preview: Path) -> None:
    _require_playwright()
    for width, locale in [(1360, "en-US"), (390, "zh-CN"), (320, "en-US")]:
        page = browser.new_page(viewport={"width": width, "height": 900}, locale=locale)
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
        page.locator("#lang").click()
        expect(page.locator(".finding")).to_have_count(1)
        page.locator("#clear").click()
        page.locator(".tree").filter(has_text="codex/payments").click()
        expect(page.locator(".path")).to_have_text("src/routes.ts")
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
          value: {writeText: async value => window.lastCopy = value}
        })""")
        page.locator("#copy").click()
        assert "src/routes.ts" in page.evaluate("window.lastCopy")
        page.locator("#counts").click()
        counts = page.evaluate("window.lastCopy")
        assert not any(s in counts for s in ("src/", "payments", "claude", "main", "W1"))
        assert [line.split()[-1] for line in counts.splitlines()[1:]] == ["5", "1", "1", "1", "0", "0"]
        page.locator("#method").select_option(label="uvx")
        expect(page.locator("#command")).to_contain_text("uvx")
        assert ("--lang zh" in page.locator("#command").inner_text()) != locale.startswith("zh")
        assert not network, network
        diag.assert_clean(page, context=f"preview {width}px {locale}")
        page.close()


def console_check(browser: Any) -> None:
    _require_playwright()
    env = demo.create_demo_env()
    try:
        with demo.isolated_git_environment(), patch.dict(os.environ, env.sessions_env):
            server = serve.build_server(
                env.repo_root, host="127.0.0.1", port=0, poll=0.5, read_only=False, demo=True
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                run_console(browser, server.server_port, env.root)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
    finally:
        env.cleanup()


def run_console(browser: Any, port: int, root: Path) -> None:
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
    page.locator("#detail-actions").get_by_text("Edit sheet", exact=True).click()
    page.locator("#edit-title").fill("unsaved task title")
    page.evaluate("fetchSessionsAsync()")
    expect(page.locator("#edit-title")).to_have_value("unsaved task title", timeout=_UI_TIMEOUT_MS)
    page.locator("#edit-cancel").click()
    expect(page.locator("#edit-title")).to_have_count(0, timeout=_UI_TIMEOUT_MS)
    expect(note).to_have_value("preserve this draft", timeout=_UI_TIMEOUT_MS)
    note.press("Enter")
    expect(page.locator("#copy-result")).to_have_text("Note saved.", timeout=_UI_TIMEOUT_MS)
    expect(note).to_have_value("", timeout=_UI_TIMEOUT_MS)
    expect(page.locator("#detail")).to_contain_text("preserve this draft", timeout=_UI_TIMEOUT_MS)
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


def _init_smoke_repo(
    repo: Path,
    env: dict[str, str],
    sheets: Sequence[sheet_mod.Sheet],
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
            sheet_mod.dump(item), encoding="utf-8"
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
            sheet_mod.Sheet(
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
            sheet_mod.Sheet(
                id="T001",
                title="Beta billing webhook retry",
                agent="codex",
                status="doing",
                allow=["src/**"],
                created=now - timedelta(minutes=20),
                body="\n## Context\n\nRepo B primary task.\n",
            ),
            sheet_mod.Sheet(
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

    page.route("**/api/v1/tasks*", intercept_tasks)
    try:
        page.locator("#workspace-repos .workspace-repo-btn").filter(has_text="repo-a").click()
        _wait_until(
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
        page.unroute("**/api/v1/tasks*", intercept_tasks)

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
        _wait_until(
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
        for engine in engines:
            browser = getattr(pw, engine).launch(timeout=30000)
            try:
                preview_check(browser, preview)
                console_check(browser)
                workspace_race_check(browser)
                print(
                    f"{engine}: standalone preview, live console, and workspace race checks passed",
                    flush=True,
                )
            finally:
                browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
