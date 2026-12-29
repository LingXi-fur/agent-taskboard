"""Optional browser verification on synthetic checkouts. Playwright is test-only."""

from __future__ import annotations

import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from build_scan_demo import build, sample
from check_console_ui import interaction_check, large_board_check, touch_check
from playwright.sync_api import expect, sync_playwright

# isort: split
# Import from this checkout after build_scan_demo adds its source directory.
from agent_taskboard import demo, notes, scan_report, serve, sheet, workspace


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


def preview_check(browser, preview: Path) -> None:
    for width, locale in [(1360, "en-US"), (390, "zh-CN"), (320, "en-US")]:
        page = browser.new_page(viewport={"width": width, "height": 900}, locale=locale,
                                color_scheme="dark" if width == 390 else "light")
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
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors and not network, (errors, network)
        page.close()


def restricted_report_check(browser, report: Path) -> None:
    """Use a real scan with injected path metadata to cover the static report UI."""
    page = browser.new_page(viewport={"width": 320, "height": 700})
    errors, network = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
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
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#reviewClose").click()
    page.locator('[data-kind="conflicts"]').click()
    page.locator(".review").click()
    expect(page.locator("#compose")).to_be_visible()
    expect(page.locator("#ownerOptions button")).to_have_count(2)
    expect(page.locator("#suggestion")).to_contain_text("Only one")
    expect(page.locator("#suggestion.blocked")).to_have_count(0)
    assert not errors and not network, (errors, network)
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


def console_check(browser, *, touch_only: bool = False) -> None:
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
                run_console(browser, server.server_port, env.root)
                server.low_resource = True
                resource_check(browser, server.server_port, env.repo_root)
                interaction_check(browser, server.server_port)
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
    note.press("Enter")
    expect(page.locator("#copy-result")).to_contain_text("test unavailable")
    expect(note).to_have_value("preserve this draft")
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
    page.wait_for_function("window.stored")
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
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#lang-toggle").click()
    expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#summary").bounding_box()["height"] < 110
    assert not errors, errors
    page.close()


def resource_check(browser, port: int, repo: Path) -> None:
    """Exercise saver, draft retention, and a simulated page visibility change."""
    requests, errors = [], []
    page = browser.new_page(viewport={"width": 1320, "height": 840}, locale="zh-CN")
    page.set_default_timeout(20000)
    page.on("request", lambda req: requests.append(req.url.split("/api/v1/")[-1])
            if "/api/v1/" in req.url else None)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    path = repo / ".taskboard/tasks/T005.md"
    original = path.read_text(encoding="utf-8")
    try:
        page.goto(f"http://127.0.0.1:{port}/?lang=zh&view=board", wait_until="domcontentloaded")
        toggle = page.locator("#resource-toggle")
        live = page.locator("#live-indicator")
        card = page.locator('#task-rows [data-id="T005"]').first
        expect(toggle).to_have_attribute("aria-checked", "true")
        expect(live).to_have_attribute("data-state", "live")
        expect(page.locator(".liquid-stage")).to_be_hidden()
        page.wait_for_function('!state.syncBatch && state.overview.activityState === "paused"')
        for width, height in ((1320, 840), (390, 844), (320, 740)):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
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
        page.wait_for_function("!state.detailRefresh && !state.syncBatch")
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
        page.wait_for_function('state.tasks.some(t => t.title === "Changed while the reader was away")')
        expect(live).to_have_attribute("data-state", "live")
        expect(draft).to_have_value("unsent while hidden")
        assert page.evaluate("state.stream !== window.oldStream && !state.suspended")
        page.locator("#detail-close").click()
        expect(card).to_contain_text(updated.title)
        note_update_check(page, repo, card, draft, requests)
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", "false")
        page.wait_for_function('state.sessions !== null && !state.sessionsLoading && !state.syncBatch')
        assert any(url.startswith("sessions") for url in requests)
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", "true")
        page.wait_for_function('state.sessions === null && state.overview.activityState === "paused"')
        page.reload(wait_until="domcontentloaded")
        expect(toggle).to_have_attribute("aria-checked", "true")
        expect(live).to_have_attribute("data-state", "live")
        assert not errors, errors
    finally:
        page.close()
        path.write_text(original, encoding="utf-8")


def note_update_check(page, repo: Path, card, draft, requests) -> None:
    """Use real note writes, and hold responses to force both race orderings."""
    page.wait_for_function("state.noteUpdates && !state.syncBatch && state.liveState === 'live'")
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
    page.wait_for_function("!state.noteRead && !state.detailRefresh && !state.syncBatch")
    # A history error offers a targeted retry. The editor and cards survive.
    begin = len(requests)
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
    page.wait_for_function("window.snapshotReady")
    notes.append_note(repo, "T005", "newer than snapshot", "demo")
    expect(card.locator(".latest-note")).to_contain_text("newer than snapshot")
    expect(history).to_contain_text("newer than snapshot")
    page.evaluate("window.releaseSnapshot()")
    page.wait_for_function("!state.syncBatch && !state.noteRead")
    expect(card.locator(".latest-note")).to_contain_text("newer than snapshot")
    expect(draft).to_have_value("save while hidden")
    # An ordinary save should refresh neither the list nor the Git detail.
    begin = len(requests)
    draft.fill("visible save")
    draft.press("Enter")
    expect(draft).to_have_value("")
    expect(card.locator(".latest-note")).to_contain_text("visible save")
    page.wait_for_function("!state.actionBusy && !state.noteRead")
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
    page.wait_for_function("window.writeStored")
    expect(history).to_contain_text("save while hidden")
    draft.fill("next draft survives")
    page.evaluate("window.changeVisibility(true); window.releaseWrite()")
    page.wait_for_function("!state.actionBusy")
    expect(page.locator("#copy-result")).to_have_text("备注已保存。")
    expect(draft).to_have_value("next draft survives")
    expect(history.locator("li").filter(has_text="save while hidden")).to_have_count(1)
    notes.append_note(repo, "T005", "written while away", "demo")
    page.evaluate("window.changeVisibility(false)")
    page.wait_for_function("state.noteUpdates && !state.syncBatch && state.liveState === 'live'")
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
    url = f"http://127.0.0.1:{port}/?lang=zh&view=board&repo=alpha"
    reader, writer = browser.new_page(), browser.new_page()
    reader.set_default_timeout(20000)
    errors, visits = [], []
    reader.on("pageerror", lambda exc: errors.append(str(exc)))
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
        reader.goto(url, wait_until="domcontentloaded")
        live = reader.locator("#live-indicator")
        done = reader.locator('#summary [data-status="done"]')
        expect(done.locator(".stat-num")).to_have_text("75", timeout=20000)
        expect(done.locator(".percent")).to_have_text("100")
        expect(done).to_contain_text("共 75 项任务")
        expect(live).to_have_attribute("data-state", "live", timeout=20000)
        reader.wait_for_function("window.oldPending && !state.syncBatch")
        reader.evaluate("window.initialBoard = document")
        large_board_check(reader)
        writer.goto(url + "&live=0", wait_until="domcontentloaded")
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
        reader.wait_for_function("typeof window.releaseTasks === 'function'")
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
        reader.wait_for_function("!state.syncBatch")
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
        reader.wait_for_function('state.activeRepo === "beta" && state.tasks.length === 1')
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
        reader.wait_for_function("state.sessions !== null && !state.sessionsLoading && !state.syncBatch")
        expect(draft).to_have_value("keep this draft")
        expect(reader.locator("#detail-heading")).to_have_text("beta ticket 1")
        assert reader.evaluate('state.activeRepo === "beta" && !state.sessions.old')
        assert reader.evaluate("window.initialBoard === document")
        assert len(visits) == 1 and not errors, (visits, errors)
    finally:
        reader.close()
        writer.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        preview = Path(tmp) / "index.html"
        preview.write_text(build(), encoding="utf-8")
        restricted = Path(tmp) / "report.html"
        restricted.write_text(restricted_report(), encoding="utf-8")
        desktop = [value for value in sys.argv[1:] if value != "--touch-webkit"]
        if "--touch-webkit" in sys.argv:
            mobile = pw.webkit.launch(timeout=30000)
            try:
                console_check(mobile, touch_only=True)
            finally:
                mobile.close()
        for engine in desktop if sys.argv[1:] else ["chromium", "firefox"]:
            browser = getattr(pw, engine).launch(timeout=30000)
            try:
                preview_check(browser, preview)
                restricted_report_check(browser, restricted)
                console_check(browser)
                two_window_check(browser)
                print(f"{engine}: standalone preview and live console passed", flush=True)
            finally:
                browser.close()
