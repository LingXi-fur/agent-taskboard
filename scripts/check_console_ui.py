"""Interactive console checks for the isolated Playwright fixtures."""

from __future__ import annotations

import os
import re
from pathlib import Path

from browser_wait import wait_for_state
from check_inbox import assert_inbox_contrast, inbox_check
from check_pr_checks import lookup_check, sample_check
from playwright.sync_api import expect


def capture(page, name):
    if out := os.environ.get("ATB_SMOKE_ARTIFACTS"):
        directory = Path(out)
        directory.mkdir(parents=True, exist_ok=True)
        engine = page.context.browser.browser_type.name
        page.screenshot(path=directory / f"saver-{engine}-{name}.png")


def assert_fits(page, selector):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    loc = page.locator(selector)
    box = loc.bounding_box()
    assert box and box["x"] >= -1 and box["x"] + box["width"] <= page.viewport_size["width"] + 1, box


def palette_check(page):
    page.locator("#cmdk-btn").focus()
    page.keyboard.press("Control+k")
    field = page.locator("#cmdk-input")
    expect(field).to_be_focused()
    expect(page.locator(".cmd-group")).to_have_count(2)
    expect(page.locator('.cmdk-item[aria-selected="true"]')).to_have_count(1)
    capture(page, "commands")
    for query in ("> inbox", "> radar", "> doctor", "> table"):
        field.fill(query)
        expect(page.locator(".cmdk-item")).to_have_count(1)
    field.fill("")
    field.press("Tab")
    expect(page.locator("#cmdk-close")).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(field).to_be_focused()
    field.fill("@opencode #review")
    expect(page.locator(".cmdk-item")).to_have_count(1)
    expect(page.locator(".cmd-code")).to_have_text("T002")
    field.fill(".taskboard/tasks/T003.md")
    expect(page.locator(".cmd-code")).to_have_text("T003")
    field.evaluate("""el => el.dispatchEvent(new KeyboardEvent("keydown", {
        key: "Enter", isComposing: true, bubbles: true, cancelable: true
    }))""")
    expect(field).to_be_focused()
    expect(page.locator("#detail-sec")).to_be_hidden()
    field.fill("not-a-task-4510000")
    expect(page.locator("#cmdk-results .empty-state")).to_be_visible()
    assert field.get_attribute("aria-activedescendant") is None
    field.press("ArrowDown")
    field.fill("")
    page.locator('[data-scope="actions"]').click()
    expect(page.locator(".cmd-code")).to_have_count(0)
    field.press("ArrowUp")
    total = page.locator(".cmdk-item").count()
    expect(field).to_have_attribute("aria-activedescendant", f"cmd-option-{total - 1}")
    expect(page.locator(".cmdk-item").last).to_have_attribute("aria-selected", "true")
    field.press("ArrowDown")
    expect(field).to_have_attribute("aria-activedescendant", "cmd-option-0")
    field.press("Escape")
    expect(page.locator("#cmdk-btn")).to_be_focused()
    page.keyboard.press("Control+k")
    field.fill("> table")
    expect(page.locator(".cmdk-item")).to_have_count(1)
    field.press("Enter")
    expect(page.locator("#view-table-btn")).to_have_attribute("aria-pressed", "true")
    assert "view=table" in page.url and "live=0" in page.url


def table_check(page):
    table = page.locator("table.task-table")
    rows = table.locator("tbody tr")
    expect(rows).to_have_count(8)
    expect(rows.first.locator(".table-task")).to_have_attribute("data-id", "T008")
    order = table.locator('[data-sort="id"]')
    order.click()
    expect(order).to_be_focused()
    expect(table.locator("th").first).to_have_attribute("aria-sort", "ascending")
    expect(rows.first.locator(".table-task")).to_have_attribute("data-id", "T001")
    page.locator('[data-sort="status"]').click()
    expect(rows.first).to_have_attribute("data-status", "review")
    page.locator('[data-sort="changed_files"]').click()
    values = rows.locator("td:nth-child(5)").all_text_contents()
    assert values == sorted(values, key=lambda s: -1 if s == "—" else int(s), reverse=True), values
    page.locator('[data-sort="created_at"]').click()
    page.locator("#last-week").click()
    expect(rows).to_have_count(8)
    capture(page, "table")
    # A live note updates just the preview, including on a sorted view.
    task = page.locator('.table-task[data-id="T005"]')
    task.focus()
    handle = task.element_handle()
    page.evaluate("window.previousNote = state.tasks.find(t => t.id === 'T005').latest_note")
    page.evaluate("""applyNoteUpdates([{id:'T005', latest_note:{
      text:'Table note <b>text</b>',timestamp:'2026-01-01T00:00:00Z'
    }}])""")
    expect(task).to_contain_text("Table note <b>text</b>")
    expect(task.locator("b")).to_have_count(0)
    assert handle.evaluate("el => el.isConnected && document.activeElement === el")
    page.evaluate("applyNoteUpdates([{ id: 'T005', latest_note: previousNote }])")
    end = page.locator("#date-to")
    start = page.locator("#date-from")
    start.fill("2099-03-01")
    expect(page.locator("#date-error")).to_be_visible()
    expect(rows).to_have_count(0)
    end.fill("2099-04-01")
    expect(page.locator("#date-error")).to_be_hidden()
    expect(page.locator("#task-rows .empty-state")).to_be_visible()
    page.locator("#clear-dates").click()
    today = rows.first.locator("td").last.inner_text()
    assert today and today != "—"
    start.fill(today)
    end.fill(today)
    assert rows.count() > 0 and set(rows.locator("td:last-child").all_text_contents()) == {today}
    page.locator("#last-week").click()
    query = page.locator("#task-search")
    query.fill("@opencode #review")
    expect(rows).to_have_count(1)
    date = start.input_value()
    page.locator("#task-filter-clear").click()
    expect(start).to_have_value("")
    expect(rows).to_have_count(8)
    page.locator(".toast-action").click()
    expect(query).to_have_value("@opencode #review")
    expect(start).to_have_value(date)
    expect(rows).to_have_count(1)
    rows.first.locator(".table-task").click()
    expect(page.locator("#detail-sec")).to_be_visible()
    page.locator("#detail-close").click()
    page.locator("#task-filter-clear").click()
    page.locator(".toast-close").last.click()
    for width in (390, 320):
        page.set_viewport_size({"width": width, "height": 840})
        assert_fits(page, ".table-frame")
        assert_fits(page, "#date-to")
        frame = page.locator(".table-frame")
        frame.evaluate("el => el.scrollLeft = el.scrollWidth")
        assert frame.evaluate("el => el.scrollLeft > 0")
        assert_fits(page, ".task-table th:first-child")
    page.set_viewport_size({"width": 1320, "height": 880})


def move_check(page):
    page.locator("#view-board-btn").click()
    task = page.locator('.kanban-card[data-id="T003"]')
    task.focus()
    task.press("Alt+ArrowDown")
    menu = page.locator("#move-menu")
    expect(menu).to_be_visible()
    expect(menu.locator(".move-option")).to_have_count(2)
    expect(menu.locator('[data-to="rework"]')).to_be_focused()
    page.keyboard.press("End")
    expect(menu.locator('[data-to="done"]')).to_be_focused()
    page.keyboard.press("Home")
    page.keyboard.press("Enter")
    expect(page.locator("#dnd-rework-note")).to_be_focused()
    page.keyboard.press("Escape")
    trigger = page.locator('[data-move="T003"]')
    expect(trigger).to_be_focused()
    expect(menu).to_be_hidden()
    trigger.click()
    expect(menu).to_be_visible()
    page.keyboard.press("Escape")
    # A text or file drag from another window is never a task transition.
    page.locator('.kanban-col[data-status="doing"]').evaluate("""el => {
      const transfer = new DataTransfer();
      transfer.setData('text/plain', 'T008');
      el.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:transfer}));
    }""")
    # Mouse drag and keyboard menu should reach the same confirmation.
    task.drag_to(page.locator('.kanban-col[data-status="rework"]'))
    expect(page.locator("#dnd-rework-note")).to_be_focused()
    page.locator("#dnd-cancel").click()
    page.set_viewport_size({"width": 390, "height": 844})
    lane = page.locator('.lane-step[data-status="review"]')
    lane.click()
    expect(lane).to_have_attribute("aria-pressed", "true")
    expect(task).to_be_in_viewport()
    trigger.click()
    expect(menu).to_be_visible()
    assert_fits(page, "#move-menu")
    # Pending scroll events after focus must not dismiss the menu.
    page.evaluate("window.scrollBy(0, 85)")
    wait_for_state(page, """() => {
        const menu = document.getElementById("move-menu");
        const button = document.querySelector('[data-move="T003"]');
        const pop = menu.getBoundingClientRect(), anchor = button.getBoundingClientRect();
        return !menu.hidden && Math.min(Math.abs(pop.bottom + 7 - anchor.top),
          Math.abs(anchor.bottom + 7 - pop.top)) < 2;
    }""")
    capture(page, "move")
    expect(menu).to_be_visible()
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    expect(menu).to_be_hidden()
    trigger.hover()
    tip = page.locator("#board-tip")
    expect(tip).to_contain_text("T003")
    expect(tip).to_be_visible()
    assert_fits(page, "#board-tip")
    page.keyboard.press("Escape")
    expect(tip).to_be_hidden()
    grid = page.locator(".kanban-grid")
    grid.evaluate("el => el.scrollLeft = el.scrollWidth")
    expect(page.locator('.lane-step[data-status="done"]')).to_have_attribute("aria-pressed", "true")
    page.evaluate("renderTaskList()")
    expect(page.locator('.kanban-col[data-status="done"]')).to_be_in_viewport()
    grid.evaluate("el => el.scrollLeft = 0")
    expect(page.locator(".lane-step").first).to_have_attribute("aria-pressed", "true")
    page.set_viewport_size({"width": 1320, "height": 880})


def import_check(page):
    page.locator("#new-task-btn").click()
    page.locator("#inp-title").fill("Review the API change")
    page.locator("#inp-agent").fill("codex")
    dep = page.locator("#inp-depends")
    dep.focus()
    dep.evaluate("""el => {
      const paste = new Event('paste',{bubbles:true,cancelable:true});
      Object.defineProperty(paste,'clipboardData',{value:{
        getData: () => 't001，#T002 .taskboard/tasks/T001.md T999'
      }});
      el.dispatchEvent(paste);
    }""")
    expect(dep).to_have_value("T001, T002, T999")
    expect(page.locator(".dep-chip")).to_have_count(3)
    page.locator(".dep-chip.is-unknown").click()
    expect(dep).to_have_value("T001, T002")
    body = page.locator("#inp-body")
    body.fill("Existing draft")
    file = page.locator("#body-file")
    for name, payload in (("big.md", b"x" * 16385), ("bad.html", b"hello"),
                          ("broken.txt", b"\xff"), ("binary.md", b"a\x00b"), ("blank.md", b" ")):
        file.set_input_files({"name": name, "mimeType": "text/plain", "buffer": payload})
        expect(page.locator("#file-feedback.is-error")).to_be_visible()
        expect(page.locator("#file-review")).to_be_hidden()
        expect(body).to_have_value("Existing draft")
    file.set_input_files({"name": "draft.txt", "mimeType": "text/plain", "buffer": b"second"})
    page.locator("#file-discard").click()
    expect(body).to_have_value("Existing draft")
    drop = page.locator("#body-drop")
    drop.evaluate("""el => {
      const transfer = new DataTransfer();
      transfer.items.add(new File(['## Checklist\\n- [ ] 检查 <b>API</b>'], 'task.md'));
      el.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:transfer}));
    }""")
    preview = page.locator("#file-excerpt")
    expect(preview).to_contain_text("检查 <b>API</b>")
    expect(preview.locator("b")).to_have_count(0)
    expect(body).to_have_value("Existing draft")
    page.locator("#create-cancel").scroll_into_view_if_needed()
    capture(page, "create")
    page.locator("#create-submit").click()
    expect(page.locator("#file-append")).to_be_focused()
    expect(page.locator("#create-modal")).to_be_visible()
    page.locator("#file-append").click()
    expect(body).to_have_value("Existing draft\n\n## Checklist\n- [ ] 检查 <b>API</b>")
    expect(preview).to_be_hidden()
    # A pending File read from a dismissed modal cannot affect another draft.
    page.evaluate("""() => {
      File.prototype.arrayBuffer = () => new Promise(resolve => {
        window.finishRead = () => resolve(new TextEncoder().encode("OLD").buffer);
      });
    }""")
    file.set_input_files({"name": "late.md", "mimeType": "text/plain", "buffer": b"x"})
    wait_for_state(page, "typeof window.finishRead === 'function'")
    page.keyboard.press("Escape")
    page.locator("#new-task-btn").click()
    page.evaluate("window.finishRead()")
    expect(page.locator("#file-review")).to_be_hidden()
    expect(dep).to_have_value("")
    expect(page.locator(".dep-chip")).to_have_count(0)
    page.keyboard.press("Escape")


def motion_check(page):
    """Use the read-only fixture state for rapid changes, never post a move."""
    picker = page.locator("#motion-mode")
    expect(picker).to_have_value("auto")
    assert page.evaluate("state.lowResource && !BoardUI.canAnimate()")
    picker.select_option("full")
    assert page.evaluate("state.lowResource && BoardUI.canAnimate()")
    assert page.evaluate("""() => {
      const done = document.querySelector('#summary [data-status="done"]');
      const unit = done.querySelector('.unit');
      const x = unit.getBoundingClientRect().left;
      const stable = [9, 10, 99, 100, 99, 9].every(count => {
        BoardUI.progress(done, count, 100);
        return Math.abs(unit.getBoundingClientRect().left - x) < .5 &&
          done.querySelector('.percent').textContent === String(count);
      });
      BoardUI.progress(done, 1999, 2000);
      const pending = done.querySelector('.percent').textContent === "99";
      BoardUI.progress(done, 0, 0);
      const empty = done.querySelector('.completion').hidden;
      BoardUI.progress(done, 2, 8);
      return stable && pending && empty && [...document.querySelectorAll('.stat-card')].every(card => {
        const bar = card.querySelector('.stat-track').getBoundingClientRect();
        const sub = card.querySelector('.stat-sub').getBoundingClientRect();
        return bar.top >= sub.bottom + 2 && Math.abs(bar.left - sub.left) <= 1;
      });
    }""")
    # The switch moves a single indicator. Reversing it must not queue effects.
    assert page.evaluate("""() => {
      for (const view of ['table', 'board', 'list', 'board']) setViewMode(view);
      const lens = document.querySelector('.view-lens');
      syncAllSegmentedThumbs(true);
      return !document.querySelector("#view-modes .seg-thumb") &&
        lens.parentElement.id === 'view-board-btn' &&
        lens.getAnimations().length === 1 && document.querySelectorAll('.view-lens').length === 1;
    }""")
    page.locator("#task-list-sec").scroll_into_view_if_needed()
    page.evaluate("""() => {
      window.testDrag = (selector, name) => document.querySelector(selector)
        .dispatchEvent(new Event(name, { bubbles: true, cancelable: true }));
      testDrag('.kanban-card[data-id="T003"]', 'dragstart');
      testDrag('.kanban-col[data-status="rework"]', 'dragover');
    }""")
    slot = page.locator(".drop-slot")
    expect(page.locator(".drop-slot, .kanban-drop-slot")).to_have_count(1)
    expect(slot).to_contain_text("T003")
    expect(page.locator('.drop-slot + .card-shell [data-id="T006"]')).to_have_count(1)
    handle = slot.element_handle()
    page.evaluate("""testDrag('.kanban-col[data-status="rework"]', 'dragover')""")
    assert handle.evaluate("node => node.isConnected")
    wait_for_state(page, "document.getAnimations().length === 0")
    capture(page, "drop")
    page.evaluate("""testDrag('.kanban-col[data-status="todo"]', 'dragover')""")
    expect(slot).to_have_count(0)
    page.evaluate("""testDrag('.kanban-card[data-id="T003"]', 'dragend')""")
    assert page.evaluate("!state.dragTask && !document.querySelector('.is-dragging, .is-drop-invalid')")
    expect(page.locator('.kanban-col[data-status="review"] [data-id="T003"]')).to_have_count(1)
    # Keep the summary mounted and the final accessible count readable.
    assert page.evaluate("""() => {
      const done = document.querySelector('#summary [data-status="done"]');
      const value = done.querySelector('.percent');
      const from = done.querySelector('.stat-num');
      const unit = done.querySelector('.unit');
      const previous = state.overview.summary;
      const unitX = unit.getBoundingClientRect().left;
      state.overview.summary = { ...previous, done: 3 };
      renderSummary();
      const reel = done.querySelector('.digit-up');
      const success = from.isConnected && from.textContent === "3" && value.textContent === "38"
        && reel?.dataset.from === "2" && Math.abs(unit.getBoundingClientRect().left - unitX) < .5;
      renderSummary();
      const stable = reel?.isConnected;
      state.overview.summary = previous;
      renderSummary();
      return success && stable && from.textContent === "2" && !!from.querySelector('.digit-down');
    }""")
    page.emulate_media(reduced_motion="reduce")
    wait_for_state(page, "!BoardUI.canAnimate() && !document.getAnimations().length")
    expect(picker).to_have_value("full")
    page.locator("#view-table-btn").click()
    expect(page.locator("#view-table-btn .view-lens")).to_have_count(1)
    assert page.evaluate("!document.getAnimations().length")
    page.emulate_media(reduced_motion="no-preference")
    wait_for_state(page, "BoardUI.canAnimate()")
    picker.select_option("off")
    page.locator("#view-board-btn").click()
    assert page.evaluate("!BoardUI.canAnimate() && !document.getAnimations().length")
    picker.select_option("auto")
    assert page.evaluate("state.lowResource && !BoardUI.canAnimate()")
    print("Motion preferences, interrupted views, drop order and live digits passed", flush=True)


def move_result_check(page):
    """Control the write and refresh results without sending a POST."""
    page.locator("#motion-mode").select_option("full")
    page.evaluate("""() => {
      window.originalRows = state.tasks;
      const recent = Array.from({ length: RECENT_DONE_LIMIT }, (_, i) =>
        ({ id: "T09" + i, title: "Recent task", status: "done" }));
      state.tasks = [...state.tasks, ...recent];
      state.showCompleted = false;
      renderTaskList();
      testDrag('.kanban-card[data-id="T003"]', 'dragstart');
      testDrag('.kanban-col[data-status="done"]', 'dragover');
    }""")
    expect(page.locator(".drop-slot")).to_contain_text("隐藏")
    page.keyboard.press("Escape")
    expect(page.locator(".drop-slot, .is-dragging")).to_have_count(0)
    page.evaluate("""() => {
      state.tasks = originalRows;
      renderTaskList();
      const submit = window.postJSON, refresh = window.fetchAll;
      window.restoreBoard = () => {
        window.postJSON = submit;
        window.fetchAll = refresh;
        state.tasks = originalRows;
        renderTaskList();
        document.querySelectorAll('.toast-close').forEach(b => b.click());
      };
      window.attempts = [];
      window.postJSON = async url => {
        attempts.push(url);
        if (attempts.length === 1) throw new Error("test rejection");
        return {};
      };
      window.fetchAll = async () => {
        state.tasks = originalRows.map(row => row.id === 'T008' ? { ...row, status: 'doing' } : row);
        renderTaskList();
      };
      document.querySelector('.kanban-grid').scrollIntoView({ block: "center" });
    }""")
    task = page.locator('.kanban-card[data-id="T008"]')
    trigger = page.locator('[data-move="T008"]')
    task.press("Alt+ArrowDown")
    page.keyboard.press("Enter")
    expect(page.locator(".toast.is-error")).to_contain_text("test rejection")
    expect(trigger).to_be_enabled()
    expect(trigger).to_be_focused()
    expect(task).to_have_attribute("data-status", "todo")
    expect(page.locator(".drop-slot")).to_have_count(0)
    trigger.press("Enter")
    page.keyboard.press("Enter")
    expect(task).to_have_attribute("data-status", "doing")
    expect(task).to_be_focused()
    expect(trigger).to_be_enabled()
    assert page.evaluate("""attempts.length === 2 && attempts.every(
      url => url.split('?')[0] === '/api/v1/tasks/T008/start')""")
    page.evaluate("restoreBoard()")
    page.locator("#motion-mode").select_option("auto")
    print("Collapsed destination, Escape, keyboard rejection and retry passed", flush=True)


def copy_check(page):
    """Control the browser clipboard, including denial, retry and late results."""
    page.locator('.kanban-card[data-id="T003"]').click()
    btn = page.locator("#copy-handoff")
    expect(btn).to_be_visible()
    page.evaluate("""() => {
      window.samples = [];
      Object.defineProperty(navigator, "clipboard", {
        configurable: true, value: { writeText: value => new Promise((resolve, reject) => {
          samples.push(value);
          window.failCopy = () => reject(new Error("clipboard denied"));
          window.finishCopy = resolve;
        }) }
      });
      document.queryCommandSupported = () => false;
    }""")
    btn.focus()
    width = btn.bounding_box()["width"]
    btn.press("Enter")
    wait_for_state(page, "samples.length === 1")
    expect(btn).to_have_attribute("aria-busy", "true")
    expect(btn).to_have_attribute("data-copy-state", "busy")
    btn.press("Enter")
    page.evaluate("failCopy()")
    expect(btn).to_have_attribute("data-copy-state", "error")
    expect(page.locator("#copy-result")).to_contain_text("clipboard denied")
    assert page.evaluate("samples.length === 1 && samples[0].length > 0")
    btn.press("Enter")
    wait_for_state(page, "samples.length === 2")
    page.evaluate("finishCopy()")
    expect(btn).to_have_attribute("data-copy-state", "ok")
    expect(btn).to_have_attribute("aria-busy", "false")
    expect(btn).to_be_focused()
    assert abs(width - btn.bounding_box()["width"]) < 1
    assert page.evaluate("samples[0] === samples[1]")
    expect(page.locator("#copy-result")).not_to_contain_text("denied")
    expect(page.locator(".toast")).to_have_count(0)
    wait_for_state(page, '!document.querySelector("#copy-handoff svg").getAnimations().length')
    capture(page, "copy")
    # Closing the drawer before a handoff resolves must not copy old text.
    page.evaluate("""() => {
      const read = window.fetch;
      window.fetch = (url, ...args) => String(url).includes('/prompt') ?
        new Promise(resolve => { window.releaseCopy = () => resolve(
          new Response(JSON.stringify({ text: 'stale' }))); }) : read(url, ...args);
      window.restoreFetch = () => { window.fetch = read; };
      window.pendingCopy = copyHandoff();
    }""")
    expect(btn).to_have_attribute("data-copy-state", "busy")
    page.keyboard.press("Escape")
    expect(page.locator("#detail-sec")).to_be_hidden()
    page.evaluate("""async () => {
      releaseCopy();
      await window.pendingCopy;
      restoreFetch();
      delete navigator.clipboard;
      delete document.queryCommandSupported;
      document.querySelectorAll('.toast-close').forEach(b => b.click());
    }""")
    assert page.evaluate('samples.length === 2 && !document.querySelector("[data-copy-state]")')
    print("Clipboard busy, denial, retry, focus and cancelled handoff passed", flush=True)


def feedback_check(page):
    page.evaluate("""() => {
      for (const text of ["one", "two", "three", "four", "four"]) showToast(text, "ok");
    }""")
    notices = page.locator(".toast")
    expect(notices).to_have_count(3)
    expect(notices.first).to_contain_text("two")
    page.locator(".toast-close").last.click()
    expect(notices).to_have_count(2)
    page.evaluate("""() => {
      document.querySelectorAll('.toast-close').forEach(btn => btn.click());
      const card = document.querySelector('.stat-card');
      window.animateCount = () => {
        card.querySelector('.stat-num').textContent = "76";
        BoardUI.countChange(card, 75, 76);
        return card.querySelectorAll('.count-digit').length;
      };
    }""")
    assert page.evaluate("state.lowResource && animateCount() === 0")
    page.emulate_media(reduced_motion="reduce")
    assert page.evaluate("() => { state.lowResource = false; return animateCount() === 0; }")
    page.emulate_media(reduced_motion="no-preference")
    assert page.evaluate("animateCount() === 2")
    page.evaluate("""() => {
      state.lowResource = true;
      state.readOnly = true;
      renderSummary();
      renderTaskList();
    }""")
    expect(page.locator(".move-trigger")).to_have_count(0)
    expect(page.locator('.kanban-card[draggable="true"]')).to_have_count(0)
    page.keyboard.press("Control+k")
    page.locator("#cmdk-input").fill("> new task")
    expect(page.locator(".cmdk-item")).to_have_count(0)
    page.keyboard.press("Escape")


def restricted_storage_check(page, port):
    """URL choices survive a reload even if Web Storage throws SecurityError."""
    page.add_init_script("""{
      for (const name of ["localStorage", "sessionStorage"]) {
        Object.defineProperty(window, name, {
          configurable: true,
          get() { throw new DOMException("Storage unavailable", "SecurityError"); },
        });
      }
    }""")
    page.set_viewport_size({"width": 960, "height": 740})
    # One stylesheet outage must leave the ordinary board usable.
    suffix = "**/inbox.css"
    page.route(suffix, lambda route: route.abort())
    page.goto(f"http://127.0.0.1:{port}/?lang=zh&live=0&inbox=1")
    wait_for_state(page, "state.tasks.length === 8 && !state.syncBatch")
    expect(page.locator("#inbox-status")).to_contain_text("协作台未能加载")
    expect(page.locator("#inbox-view")).to_be_hidden()
    page.unroute(suffix)
    page.locator("#inbox-close").click()
    page.locator("#inbox-toggle").press("Enter")
    expect(page.locator(".inbox-info")).to_have_attribute("data-task", "T003")
    root = page.locator("html")
    expect(root).to_have_attribute("lang", "zh-CN")
    page.keyboard.press("Control+k")
    field = page.locator("#cmdk-input")
    field.fill("> theme")
    expect(page.locator(".cmdk-item")).to_have_count(4)
    field.fill("> 高对比")
    expect(page.locator(".cmdk-item")).to_have_count(1)
    field.press("Enter")
    expect(root).to_have_attribute("data-theme", "contrast")
    page.locator("#view-table-btn").click()
    expect(page.locator(".table-task")).to_have_count(8)
    page.locator("#motion-mode").select_option("full")
    page.locator("#lang-toggle").click()
    expect(root).to_have_attribute("lang", "en")
    expect(page.locator("#lang-toggle")).to_be_enabled()
    expect(page.locator("#inbox-title")).to_have_text("Coordination inbox")
    expect(page.locator('.inbox-actions [data-key="preview"]')).to_contain_text("Preview")
    page.locator("#inbox-toggle").press("Escape")
    expect(page.locator("#inbox")).to_be_hidden()
    for param in ("lang=en", "theme=contrast", "view=table", "motion=full", "live=0"):
        assert param in page.url, page.url
    page.reload()
    wait_for_state(page, "state.tasks.length === 8 && !state.syncBatch")
    expect(root).to_have_attribute("lang", "en")
    expect(page.locator("#motion-mode")).to_have_value("full")
    expect(root).to_have_attribute("data-theme", "contrast")
    expect(page.locator(".table-task")).to_have_count(8)
    page.keyboard.press("Control+k")
    field.fill("> 暗色")
    expect(page.locator(".cmdk-item")).to_have_count(1)
    field.press("Enter")
    expect(root).to_have_attribute("data-theme", "dark")
    print("Blocked browser storage: language, view and theme choices passed", flush=True)
    # Browsing did not need creation presets. Opening twice should fetch once.
    def reads():
        return page.evaluate("""performance.getEntriesByType("resource")
          .map(e => new URL(e.name).pathname.split("/").pop())
          .filter(name => ["templates", "runners"].includes(name)).sort()""")
    assert reads() == []
    for _ in range(2):
        page.locator("#new-task-btn").click()
        wait_for_state(page, "state.runners && !state.panels.has(fetchTemplatesAsync)")
        expect(page.locator("#agent-presets button").first).to_be_visible()
        page.locator("#create-cancel").click()
        assert reads() == ["runners", "templates"]
    print("Resource saver: templates and runners fetched once on demand", flush=True)


def interaction_check(browser, port):
    page = browser.new_page(viewport={"width": 1320, "height": 880}, locale="zh-CN",
                            timezone_id="Asia/Shanghai")
    page.set_default_timeout(12000)
    writes, errors = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("request", lambda req: writes.append(req.url) if req.method != "GET" else None)
    try:
        # Stable demo fixture. The dedicated live checks use real SSE and writes.
        page.goto(f"http://127.0.0.1:{port}/?lang=zh&view=list&theme=light&live=0")
        wait_for_state(page, "state.tasks.length === 8 && !state.syncBatch")
        inbox_check(page, capture, assert_fits)
        page.locator("#inbox-toggle").click()
        page.locator('#inbox [data-key="wait"]').click()
        page.locator('#inbox [data-key="link-T002"]').click()
        sample_check(page, capture, assert_fits)
        page.locator("#inbox-close").click()
        lookup_check(page, capture, assert_fits)
        # Reload discards the intercepted response and the transient lookup.
        page.reload()
        wait_for_state(page, "state.tasks.length === 8 && !state.syncBatch")
        expect(page.locator("#pr-checks")).to_be_empty()
        palette_check(page)
        table_check(page)
        move_check(page)
        motion_check(page)
        move_result_check(page)
        copy_check(page)
        import_check(page)
        feedback_check(page)
        # A narrow English screen with the OS motion setting enabled.
        page.set_viewport_size({"width": 320, "height": 740})
        page.emulate_media(reduced_motion="reduce")
        page.goto(f"http://127.0.0.1:{port}/?lang=en&theme=dark&view=board&live=0&inbox=1")
        wait_for_state(page, "state.tasks.length === 8 && !state.syncBatch")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        for theme in ("light", "auto", "contrast"):
            page.locator("#theme-toggle").click()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            assert f"theme={theme}" in page.url
        expect(page.locator("#theme-toggle")).to_contain_text("Contrast")
        expect(page.locator("#inbox-title")).to_have_text("Coordination inbox")
        assert_fits(page, "#inbox-toggle")
        assert_fits(page, ".inbox-info")
        page.locator('.inbox-actions [data-key="preview"]').click()
        assert_fits(page, ".inbox-brief pre")
        assert_inbox_contrast(page)
        capture(page, "inbox-contrast")
        page.locator('.inbox-actions [data-key="open"]').click()
        page.locator("#check-pr").click()
        expect(page.locator(".checks-history")).to_contain_text("Passed after retry")
        assert_fits(page, ".checks-source")
        assert page.locator(".checks-run").first.evaluate("el => !el.getAnimations().length")
        capture(page, "checks-contrast")
        page.locator("#detail-close").click()
        page.locator("#inbox-close").click()
        assert "inbox=1" not in page.url
        assert_fits(page, "#view-modes")
        expect(page.locator(".lane-caption").first).to_have_text("Todo")
        page.locator("#cmdk-btn").click()
        page.locator("#cmdk-input").fill("> table")
        assert_fits(page, "#cmdk-close")
        page.locator("#cmdk-close").click()
        expect(page.locator("#cmdk-modal")).to_be_hidden()
        page.locator("#view-table-btn").click()
        assert_fits(page, "#date-to")
        page.locator("#last-week").click()
        expect(page.locator(".table-task")).to_have_count(8)
        expect(page.locator(".table-task").first).to_be_in_viewport()
        assert_fits(page, ".task-table tbody tr:first-child .badge")
        capture(page, "contrast")
        if browser.browser_type.name == "chromium":
            page.set_viewport_size({"width": 1320, "height": 920})
            page.goto(f"http://127.0.0.1:{port}/?lang=en&theme=light&view=table&live=0")
            wait_for_state(page, "state.tasks.length === 8 && !state.syncBatch")
            page.locator('[data-sort="status"]').click()
            page.locator("#last-week").click()
            capture(page, "table-en")
            page.locator("#cmdk-btn").click()
            page.locator("#cmdk-input").fill("@opencode")
            expect(page.locator(".cmd-code")).to_have_count(2)
            capture(page, "search-en")
        restricted_storage_check(page, port)
        assert not errors and not writes, (errors, writes)
        print(f"{browser.browser_type.name}: table, search, move, local import and feedback passed", flush=True)
    except Exception:
        print("console errors:", errors, "unexpected requests:", writes, flush=True)
        capture(page, "failed")
        raise
    finally:
        page.close()


def touch_check(browser, port):
    """Use WebKit's mobile viewport and actual taps. No mouse or keyboard."""
    page = browser.new_page(viewport={"width": 390, "height": 844}, locale="zh-CN",
                            has_touch=True, is_mobile=True, timezone_id="Asia/Shanghai")
    page.set_default_timeout(12000)
    errors, writes = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("request", lambda req: writes.append(req.url) if req.method != "GET" else None)
    try:
        page.goto(f"http://127.0.0.1:{port}/?lang=zh&view=board&live=0")
        wait_for_state(page, "state.tasks.length === 8 && !state.syncBatch")
        expect(page.locator("#resource-toggle")).to_have_attribute("aria-checked", "true")
        assert_fits(page, "#motion-mode")
        motion = page.locator("#motion-mode")
        assert motion.evaluate("""el => {
            const style = getComputedStyle(el);
            return style.appearance === "none" && style.color !== style.backgroundColor &&
              el.selectedOptions[0].label.trim().length > 0;
        }""")
        # Icon-only controls retain names and share one row with New task.
        controls = page.locator(".topbar-controls button:visible")
        assert controls.evaluate_all("""buttons => {
            const tops = buttons.map(button => button.getBoundingClientRect().top);
            return buttons.length >= 6 && Math.max(...tops) - Math.min(...tops) < 2;
        }""")
        for control in controls.all():
            expect(control).to_have_accessible_name(re.compile(r"\S"))
        capture(page, "touch-board")
        page.locator("#inbox-toggle").tap()
        owner = page.locator(".inbox-owner")
        expect(owner).to_be_visible()
        assert owner.evaluate("""el => {
            const style = getComputedStyle(el);
            return style.appearance === 'none' && style.color !== style.backgroundColor;
        }""")
        page.locator('#inbox [data-key="wait"]').tap()
        expect(page.locator(".inbox-info")).to_have_attribute("data-task", "T008")
        assert_fits(page, ".inbox-info")
        page.locator("#inbox").evaluate("el => el.scrollIntoView({block:'center',behavior:'instant'})")
        assert_inbox_contrast(page)
        capture(page, "inbox-mobile")
        page.locator('#inbox [data-key="link-T002"]').tap()
        expect(page.locator(".inbox-info")).to_have_attribute("data-task", "T002")
        sample_check(page, capture, assert_fits, touch=True)
        page.locator("#inbox-close").tap()
        expect(page.locator(".completion")).to_be_hidden()
        page.locator("#motion-mode").select_option("full")
        assert page.evaluate("BoardUI.canAnimate() && state.lowResource")
        page.locator('.lane-step[data-status="review"]').tap()
        card = page.locator('[data-move="T002"]')
        expect(card).to_be_in_viewport()
        picker = page.locator("#agent-picker")
        expect(picker).to_be_visible()
        assert picker.evaluate("""el => {
            const style = getComputedStyle(el);
            return style.appearance === 'none' && style.color !== style.backgroundColor;
        }""")
        card.tap()
        menu = page.locator("#move-menu")
        expect(menu).to_be_visible()
        assert_fits(page, "#move-menu")
        page.locator('.move-option[data-to="rework"]').tap()
        expect(page.locator("#dnd-rework-note")).to_be_visible()
        page.locator("#dnd-cancel").tap()
        expect(page.locator(".drop-slot")).to_have_count(0)
        page.locator("#motion-mode").select_option("auto")
        page.locator("#view-table-btn").tap()
        page.locator("#last-week").tap()
        expect(page.locator(".table-task")).to_have_count(8)
        expect(page.locator(".table-task").first).to_be_in_viewport()
        assert_fits(page, "#date-to")
        assert_fits(page, ".task-table tbody tr:first-child .badge")
        capture(page, "touch-table")
        page.locator("#task-filter-clear").tap()
        page.locator(".toast-action").tap()
        assert page.locator("#date-from").input_value()
        page.locator("#cmdk-btn").tap()
        expect(page.locator("#cmdk-modal")).to_be_visible()
        page.locator('[data-scope="actions"]').tap()
        capture(page, "touch-commands")
        page.locator("#cmdk-close").tap()
        expect(page.locator("#cmdk-modal")).to_be_hidden()
        assert not errors and not writes, (errors, writes)
        print("webkit: touch moves, dates, undo and commands passed", flush=True)
    except Exception:
        print("touch errors:", errors, "unexpected requests:", writes, flush=True)
        capture(page, "failed")
        raise
    finally:
        page.close()


def large_board_check(page):
    # A full page of tasks used to displace every command from the palette.
    page.keyboard.press("Control+k")
    expect(page.locator(".cmd-code")).to_have_count(6)
    expect(page.locator('[data-scope="repos"]')).to_be_visible()
    expect(page.locator(".cmd-group")).to_have_count(3)
    page.locator("#cmdk-input").fill("T001")
    expect(page.locator(".cmd-code").first).to_have_text("T001")
    page.keyboard.press("Escape")
    page.locator("#view-table-btn").click()
    rows = page.locator(".table-task")
    expect(rows).to_have_count(25)
    expect(rows.first).to_have_attribute("data-id", "T075")
    page.locator('[data-page="next"]').click()
    expect(rows.first).to_have_attribute("data-id", "T050")
    field = page.locator("#task-search")
    field.fill("T074")
    expect(rows).to_have_count(1)
    field.fill("")
    expect(rows.first).to_have_attribute("data-id", "T075")
    page.locator("#date-from").fill("2010-01-01")
    expect(rows).to_have_count(0)  # synthetic historical tasks have no creation day
    page.locator("#clear-dates").click()
    expect(rows).to_have_count(25)
