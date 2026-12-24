"""Optional browser verification on synthetic checkouts. Playwright is test-only."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from build_scan_demo import build
from agent_taskboard import demo, serve


def preview_check(browser, preview: Path) -> None:
    for width, locale in [(1360, "en-US"), (390, "zh-CN"), (320, "en-US")]:
        page = browser.new_page(viewport={"width": width, "height": 900}, locale=locale)
        errors, network = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda req: network.append(req.url) if req.url.startswith("http") else None)
        page.goto(preview.as_uri())
        expect(page.locator(".tree")).to_have_count(5)
        expect(page.locator(".finding")).to_have_count(3)
        assert ("--lang zh" in page.locator("#command").inner_text()) == locale.startswith("zh")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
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
        assert [line.split()[-1] for line in counts.splitlines()[1:]] == ["5","1","1","1","0","0"]
        page.locator("#method").select_option(label="uvx")
        expect(page.locator("#command")).to_contain_text("uvx")
        assert ("--lang zh" in page.locator("#command").inner_text()) != locale.startswith("zh")
        assert not errors and not network, (errors, network)
        page.close()


def console_check(browser) -> None:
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


def run_console(browser, port: int, root: Path) -> None:
    page = browser.new_page()
    page.set_default_timeout(20000)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"http://127.0.0.1:{port}/?lang=en&view=board")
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
    note.press("Enter")
    expect(page.locator("#copy-result")).to_contain_text("test unavailable")
    expect(note).to_have_value("preserve this draft")
    page.locator("#detail-actions").get_by_text("Edit sheet", exact=True).click()
    page.locator("#edit-title").fill("unsaved task title")
    page.evaluate("fetchSessionsAsync()")
    expect(page.locator("#edit-title")).to_have_value("unsaved task title")
    page.locator("#edit-cancel").click()
    expect(page.locator("#edit-title")).to_have_count(0)
    expect(note).to_have_value("preserve this draft")
    note.press("Enter")
    expect(page.locator("#copy-result")).to_have_text("Note saved.", timeout=20000)
    expect(note).to_have_value("")
    expect(page.locator("#detail")).to_contain_text("preserve this draft")
    page.locator("#detail-close").click()
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#lang-toggle").click()
    expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#summary").bounding_box()["height"] < 110
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        preview = Path(tmp) / "index.html"
        preview.write_text(build(), encoding="utf-8")
        for engine in sys.argv[1:] or ["chromium", "firefox"]:
            browser = getattr(pw, engine).launch(timeout=30000)
            try:
                preview_check(browser, preview)
                console_check(browser)
                print(f"{engine}: standalone preview and live console passed", flush=True)
            finally:
                browser.close()
