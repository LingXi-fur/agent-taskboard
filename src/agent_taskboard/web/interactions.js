/* Task navigation and editing controls. No framework, external assets or polling. */
"use strict";

const BoardUI = (() => {
  const views = ["list", "board", "table"];
  const pageSize = 25;
  const table = { key: "id", direction: -1, page: 0, filter: "" };
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
  const paths = {
    list: "M6 4h8M6 8h8M6 12h8M2 4h.5M2 8h.5M2 12h.5",
    table: "M2 2.5h12v11H2zM2 6h12M2 10h12M6 6v7.5",
    board: "M2 3h3v8H2zM7 3h2v5H7zM11 3h3v10h-3z",
    search: "M11 11l3 3M12 7a5 5 0 1 1-10 0 5 5 0 0 1 10 0",
    date: "M2 3.5h12V14H2zM5 2v3M11 2v3M2 7h12M5 10h2",
    move: "M2 5h11L10 2M14 11H3l3 3",
    file: "M2.5 10.5v3H14v-3M8 11V2M4.5 5.5 8 2l3.5 3.5",
    next: "m6 3 5 5-5 5", prev: "m10 3-5 5 5 5",
    command: "M5.5 5.5V4a2 2 0 1 0-2 2H12a2 2 0 1 0-2-2v8a2 2 0 1 0 2-2H4a2 2 0 1 0 2 2V6",
    enter: "M13 3v7H3m4-4-4 4 4 4",
  };
  function icon(name, size = 15) {
    if (!Object.hasOwn(paths, name)) return svgIcon(name, size);
    return `<svg width="${size}" height="${size}" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
  }

  function el(tag, cls, label) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (label != null) node.textContent = label;
    return node;
  }

  function button(cls, label, click) {
    const b = el("button", cls, label);
    b.type = "button";
    b.addEventListener("click", click);
    return b;
  }

  function canAnimate() {
    return !state.lowResource && !document.hidden &&
      !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function syncViews() {
    for (const view of views) {
      const btn = $(`view-${view}-btn`);
      const label = t(`view.${view}`);
      btn.setAttribute("aria-pressed", String(view === state.viewMode));
      btn.setAttribute("aria-label", label);
      btn.innerHTML = `${icon(view)}<span>${escapeHTML(label)}</span>`;
      btn.dataset.tip = label;
    }
  }

  // Animate only changed digits. The button's accessible name always
  // contains the final count, even during a transition.
  function countChange(btn, previous, next) {
    const node = btn.querySelector(".stat-num");
    if (previous == null || previous === next || !canAnimate() || !node.animate) return;
    const text = String(next);
    const old = String(previous).padStart(text.length);
    const step = next > previous ? 1 : -1;
    node.replaceChildren();
    node.setAttribute("aria-hidden", "true");
    for (let i = 0; i < text.length; i++) {
      const digit = el("span", "count-digit", text[i]);
      node.append(digit);
      if (text[i] !== old.at(i - text.length)) {
        digit.animate([
          { transform: `translateY(${step * 60}%)`, opacity: 0.1 },
          { transform: "translateY(0)", opacity: 1 },
        ], { duration: 220, easing: "cubic-bezier(.22,.7,.22,1)" });
      }
    }
  }

  // Preserve the recorded calendar day for date-only sheets. Full
  // timestamps use the same local timezone as the rest of the console.
  function day(value) {
    if (!value) return "";
    const date = value instanceof Date ? value : new Date(value);
    if (!Number.isFinite(+date)) return "";
    if (typeof value === "string" && /^\d{4}-\d\d-\d\d$/.test(value)) return value;
    return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
      .map(n => String(n).padStart(2, "0")).join("-");
  }

  // Rows are replaced on a new snapshot. Cache date conversion only
  // for the lifetime of a row so sorting does not parse on every comparison.
  const rowDays = new WeakMap();
  function rowDay(row) {
    if (!rowDays.has(row)) rowDays.set(row, day(row.created_at));
    return rowDays.get(row);
  }

  const order = ["review", "doing", "rework", "todo", "done", "dropped"];
  function compareRows(a, b) {
    const key = table.key;
    let x = a[key], y = b[key];
    if (key === "status") {
      x = order.indexOf(x);
      y = order.indexOf(y);
    } else if (key === "created_at") {
      x = rowDay(a);
      y = rowDay(b);
    }
    // Missing data always follows real values, including in descending order.
    const missingX = x == null || x === "", missingY = y == null || y === "";
    if (missingX !== missingY) return missingX ? 1 : -1;
    const delta = typeof x === "number" ? x - y : collator.compare(x || "", y || "");
    return delta * table.direction || collator.compare(a.id, b.id);
  }

  function resetDates() {
    $("date-from").value = $("date-to").value = "";
    table.page = 0;
  }

  function hasDates() {
    return state.viewMode === "table" && Boolean($("date-from").value || $("date-to").value);
  }

  function byDate(filtered) {
    if (state.viewMode !== "table") return filtered;
    const from = $("date-from").value, to = $("date-to").value;
    const invalid = Boolean(from && to && from > to);
    $("clear-dates").disabled = !from && !to;
    $("date-error").hidden = !invalid;
    $("date-to").setAttribute("aria-invalid", String(invalid));
    $("date-from").setAttribute("aria-invalid", String(invalid));
    const signature = JSON.stringify([
      state.activeRepo, state.searchQuery, state.quickFilter, state.agentFilter, state.statusFilter, from, to,
    ]);
    if (signature !== table.filter) table.page = 0;
    table.filter = signature;
    if (invalid) return [];
    if (!from && !to) return filtered;
    return filtered.filter(row => {
      const key = rowDay(row);
      return key && (!from || key >= from) && (!to || key <= to);
    });
  }

  function renderTable(box, rows) {
    if (!$("date-error").hidden) return;
    if (!rows.length) {
      box.append(el("p", "empty-state", t(hasDates() ? "ui.emptyDates" : "ui.noMatches")));
      return;
    }

    rows.sort(compareRows);
    const last = Math.ceil(rows.length / pageSize) - 1;
    table.page = Math.min(last, Math.max(0, table.page));
    const start = table.page * pageSize;
    const frame = el("div", "table-frame");
    const grid = el("table", "task-table");
    grid.setAttribute("aria-label", t("view.table"));
    const heading = grid.createTHead().insertRow();
    const cols = [
      ["id", "ID"], ["title", t("ui.title")], ["status", t("ui.status")],
      ["agent", t("ui.agent")], ["changed_files", t("ui.files")], ["created_at", t("ui.created")],
    ];
    for (const [key, label] of cols) {
      const cell = el("th");
      cell.scope = "col";
      const sorted = key === table.key;
      if (sorted) cell.setAttribute("aria-sort", table.direction > 0 ? "ascending" : "descending");
      const sort = button("sort-col", label, () => {
        table.direction = sorted ? -table.direction : (["changed_files", "created_at"].includes(key) ? -1 : 1);
        table.key = key;
        table.page = 0;
        renderTaskList();
      });
      sort.dataset.sort = key;
      const arrow = el("span", "sort-dir", sorted ? (table.direction === 1 ? "↑" : "↓") : "↕");
      arrow.setAttribute("aria-hidden", "true");
      sort.append(arrow);
      cell.append(sort);
      heading.append(cell);
    }
    const body = grid.createTBody();
    for (const row of rows.slice(start, start + pageSize)) {
      const tr = body.insertRow();
      tr.dataset.status = row.status;
      tr.insertCell().append(el("span", "num task-id", row.id));
      const open = button("table-task", null, () => openDetail(row.id, open));
      open.dataset.id = row.id;
      open.setAttribute("aria-label", `${row.id} · ${row.title}`);
      const text = el("span", "task-item-body");
      text.append(el("span", "table-title", row.title));
      appendNotePreview(text, row.latest_note);
      open.append(text);
      tr.insertCell().append(open);
      tr.insertCell().append(statusBadge(row.status));
      tr.insertCell().append(el("span", "table-agent", row.agent || "—"));
      tr.insertCell().append(el("span", "num", row.changed_files ?? "—"));
      tr.insertCell().append(el("span", "num", rowDay(row) || "—"));
      tr.addEventListener("click", event => {
        if (!event.target.closest("button") && !window.getSelection()?.toString()) open.click();
      });
    }
    frame.append(grid);
    const footer = el("div", "table-foot");
    const counter = el("span", "num", t("ui.range", {
      start: start + 1, end: Math.min(start + pageSize, rows.length), total: rows.length,
    }));
    counter.setAttribute("role", "status");
    footer.append(counter);
    if (last) {
      for (const [step, id] of [[-1, "prev"], [1, "next"]]) {
        const nav = button("page-step", null, () => {
          table.page += step;
          renderTaskList();
          const first = box.querySelector(".table-task");
          if (first) first.focus();
        });
        nav.innerHTML = icon(id);
        nav.setAttribute("aria-label", t(`ui.${id}`));
        nav.dataset.page = id;
        nav.disabled = step < 0 ? table.page === 0 : table.page === last;
        footer.append(nav);
      }
    }
    box.append(frame, footer);
  }

  // Keep a single native input for IME, paste, selection and backspace.
  // Only turn a pasted reference into a task ID if that ID exists here.
  const reference = /^(?:#|(?:.*[\\/])?\.taskboard[\\/]tasks[\\/])?([a-z\d_-]+)(?:\.md)?$/i;
  function taskReference(text) {
    const input = String(text).trim();
    if (!input || input.length > 512) return input;
    const ref = input.match(reference);
    if (!ref) return input;
    const key = ref[1].toLowerCase();
    const exact = state.tasks.find(row => row.id === ref[1]);
    if (exact) return exact.id;
    const matches = state.tasks.filter(row => row.id.toLowerCase() === key);
    return matches.length === 1 ? matches[0].id : input;
  }

  function queryTerms(text) {
    const input = String(text || "").trim();
    return taskReference(input).toLowerCase().split(/\s+/).filter(Boolean);
  }

  function matches(row, words) {
    if (!words.length) return true;
    const agent = (row.agent || "").toLowerCase();
    const status = t(`summary.${row.status}`).toLowerCase();
    const line = [row.id, row.title, agent, row.status, status, row.branch].join(" ").toLowerCase();
    return words.every(word => {
      if (word.startsWith("@")) return agent.startsWith(word.slice(1));
      if (word.startsWith("#")) {
        const key = word.slice(1);
        return status.includes(key) || row.status.includes(key) || row.id.toLowerCase().startsWith(key);
      }
      return line.includes(word);
    });
  }

  let scope = "all";
  function commands(query, actions) {
    const input = String(query || "").trim();
    const onlyActions = input.startsWith(">");
    const group = onlyActions ? "actions" : scope;
    const words = queryTerms(onlyActions ? input.slice(1) : input);
    const items = [];
    const include = key => group === "all" || group === key;
    if (!state.observe && include("tasks")) {
      const primary = words[0] || "";
      const score = row => {
        const id = row.id.toLowerCase();
        if (primary && id === primary) return 0;
        if (primary && id.startsWith(primary)) return 1;
        return ["review", "doing", "rework", "todo"].includes(row.status) ? 2 : 3;
      };
      const rows = state.tasks.filter(row => matches(row, words));
      rows.sort((a, b) => score(a) - score(b) || collator.compare(b.id, a.id));
      // Bound the DOM and reserve room for actions even on large boards.
      for (const row of rows.slice(0, group === "all" ? 6 : 32)) {
        items.push({
          group: "tasks", icon: row.status, key: row.id,
          title: row.title || row.id,
          meta: `${t(`summary.${row.status}`)} · ${row.agent || t("taskMeta.noAgent")}`,
          run: () => openDetail(row.id, $("cmdk-btn")),
        });
      }
    }
    if (include("actions")) {
      for (const action of actions) {
        const hay = [action.title, action.meta, action.keywords].join(" ").toLowerCase();
        if (words.every(word => hay.includes(word))) items.push({ group: "actions", ...action });
      }
    }
    if (include("repos") && state.workspace?.enabled) {
      for (const repo of state.workspace.repos || []) {
        if (!repo.available || !words.every(word => repo.name.toLowerCase().includes(word))) continue;
        items.push({
          group: "repos", icon: "branch", title: repo.name,
          meta: t("workspace.activeSummary", { active: repo.active, total: repo.total }),
          run: () => switchRepo(repo.name),
        });
      }
    }
    return items;
  }

  function selectCommand(index, scroll = false) {
    if (!state.cmdkItems.length) return;
    const box = $("cmdk-results");
    const current = box.querySelector(".cmdk-item.is-active");
    current?.classList.remove("is-active");
    current?.setAttribute("aria-selected", "false");
    state.cmdkIndex = (index + state.cmdkItems.length) % state.cmdkItems.length;
    const selected = $(`cmd-option-${state.cmdkIndex}`);
    selected.classList.add("is-active");
    selected.setAttribute("aria-selected", "true");
    $("cmdk-input").setAttribute("aria-activedescendant", selected.id);
    if (scroll) selected.scrollIntoView({ block: "nearest" });
  }

  function setScope(next) {
    scope = next;
    const input = $("cmdk-input");
    if (scope !== "actions") input.value = input.value.replace(/^\s*>\s*/, "");
    const bar = $("cmdk-scopes");
    bar.replaceChildren();
    bar.setAttribute("aria-label", t("ui.searchIn"));
    const groups = [["all", t("ui.all")]];
    if (!state.observe) groups.push(["tasks", t("cmdk.groupTasks")]);
    groups.push(["actions", t("cmdk.groupActions")]);
    if (state.workspace?.enabled) groups.push(["repos", t("cmdk.groupRepos")]);
    for (const [key, label] of groups) {
      const tab = button("scope-btn", label, () => setScope(key));
      tab.dataset.scope = key;
      tab.setAttribute("aria-pressed", String(scope === key));
      bar.append(tab);
    }
    input.focus();
    updateCommands();
  }

  function updateCommands() {
    const input = $("cmdk-input");
    const box = $("cmdk-results");
    const group = input.value.trim().startsWith(">") ? "actions" : scope;
    for (const btn of $("cmdk-scopes").children) {
      btn.setAttribute("aria-pressed", String(btn.dataset.scope === group));
    }
    const items = state.cmdkItems = buildCmdkItems(input.value);
    box.replaceChildren();
    box.scrollTop = 0;
    state.cmdkIndex = 0;
    input.removeAttribute("aria-activedescendant");
    if (!items.length) {
      const empty = el("p", "empty-state", t("cmdk.empty"));
      empty.setAttribute("role", "status");
      box.append(empty);
      return;
    }
    const labels = {
      tasks: t("cmdk.groupTasks"), actions: t("cmdk.groupActions"), repos: t("cmdk.groupRepos"),
    };
    let current = null;
    let section;
    for (const [i, item] of items.entries()) {
      if (item.group !== current) {
        current = item.group;
        section = el("div", "cmd-group");
        section.setAttribute("role", "group");
        section.dataset.group = current;
        section.setAttribute("aria-label", labels[current]);
        const label = el("div", "cmdk-group-label", labels[current]);
        label.setAttribute("aria-hidden", "true");
        section.append(label);
        box.append(section);
      }
      const btn = button("cmdk-item", null, () => {
        closeCmdk();
        item.run();
      });
      btn.id = `cmd-option-${i}`;
      btn.tabIndex = -1;
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", "false");
      if (item.group === "tasks") btn.dataset.status = item.icon;
      const mark = el("span", "cmd-mark");
      mark.innerHTML = icon(item.icon || "command");
      const label = el("span", "cmdk-item-main");
      if (item.key) label.append(el("span", "cmd-code num", item.key));
      label.append(el("span", "cmdk-item-title", item.title));
      btn.append(mark, label, el("span", "cmdk-item-meta num", item.meta));
      const enter = el("span", "cmd-enter");
      enter.innerHTML = icon("enter");
      btn.append(enter);
      btn.addEventListener("pointermove", () => {
        if (state.cmdkIndex !== i) selectCommand(i);
      });
      section.append(btn);
    }
    selectCommand(0);
  }

  function commandKey(event) {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Tab") {
      trapFocusInContainer($("cmdk-modal").querySelector(".cmdk-card"), event);
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      closeCmdk();
      return;
    }
    if (event.target !== $("cmdk-input")) return;
    const index = state.cmdkIndex;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      selectCommand(index + (event.key === "ArrowDown" ? 1 : -1), true);
    } else if (event.key === "Enter") {
      event.preventDefault();
      const item = state.cmdkItems[index];
      if (item) {
        closeCmdk();
        item.run();
      }
    }
  }

  // One timer per visible message, paused while it is being read.
  const messages = new Map();
  function toast(message, kind, action) {
    if (!message) return;
    const stack = $("toast-stack");
    const key = `${kind}/${message}`;
    const prior = messages.get(key);
    if (prior && !action) {
      prior.restart();
      return;
    }
    prior?.dismiss();
    while (messages.size >= 3) messages.values().next().value.dismiss();
    const item = el("div", "toast");
    if (["error", "warn", "ok"].includes(kind)) item.classList.add(`is-${kind}`);
    const mark = el("span", "toast-mark");
    mark.innerHTML = icon(kind === "ok" ? "check" : "warn", 16);
    const label = el("span", "toast-msg", String(message));
    item.append(mark, label);
    let timer;
    function dismiss() {
      clearTimeout(timer);
      messages.delete(key);
      item.remove();
    }
    function restart() {
      clearTimeout(timer);
      if (item.matches(":hover, :focus-within")) return;
      timer = setTimeout(dismiss, action || kind === "error" ? 8000 : 4200);
    }
    if (action) {
      item.append(button("toast-action", action.label, () => {
        dismiss();
        action.run();
      }));
    }
    const close = button("toast-close", null, dismiss);
    close.setAttribute("aria-label", t("close"));
    close.innerHTML = icon("close");
    item.append(close);
    item.addEventListener("pointerenter", () => clearTimeout(timer));
    item.addEventListener("pointerleave", restart);
    item.addEventListener("focusin", () => clearTimeout(timer));
    item.addEventListener("focusout", () => queueMicrotask(() => {
      if (item.isConnected) restart();
    }));
    stack.append(item);
    messages.set(key, { dismiss, restart });
    restart();
  }

  function clearFilters() {
    const { statusFilter, agentFilter, quickFilter, searchQuery } = state;
    const saved = { statusFilter, agentFilter, quickFilter, searchQuery };
    const version = state.repoVersion;
    const dates = [$("date-from").value, $("date-to").value];
    function apply(values, from = "", to = "") {
      Object.assign(state, values);
      $("task-search").value = state.searchQuery;
      $("date-from").value = from;
      $("date-to").value = to;
      renderSummary();
      renderQuickFilters();
      renderTaskList();
    }
    apply({ statusFilter: null, agentFilter: null, quickFilter: null, searchQuery: "" });
    toast(t("ui.cleared"), "ok", {
      label: t("ui.undo"),
      run: () => {
        if (version === state.repoVersion) apply(saved, ...dates);
        $("task-search").focus();
      },
    });
  }

  // Both popups live outside scroll containers. Measure only on open and
  // dismiss as soon as the anchor scrolls away or is replaced.
  let anchor = null;
  let tipAnchor = null;
  let tipTimer;
  function place(node, trigger, alignEnd) {
    node.hidden = false;
    const box = trigger.getBoundingClientRect();
    const width = document.documentElement.clientWidth;
    const height = document.documentElement.clientHeight;
    const edge = 9, gap = 7;
    const x = alignEnd ? box.right - node.offsetWidth : box.left + (box.width - node.offsetWidth) / 2;
    const below = box.bottom + gap;
    const y = below + node.offsetHeight > height - edge && box.top > height - box.bottom
      ? box.top - node.offsetHeight - gap : below;
    node.style.left = `${Math.max(edge, Math.min(x, width - edge - node.offsetWidth))}px`;
    node.style.top = `${Math.max(edge, Math.min(y, height - edge - node.offsetHeight))}px`;
  }

  function hideTip() {
    clearTimeout(tipTimer);
    if (!tipAnchor) return;
    tipAnchor.removeAttribute("aria-describedby");
    tipAnchor = null;
    $("board-tip").hidden = true;
  }

  function hint(event) {
    const target = event.target.closest?.("[data-tip]");
    if (!target || anchor || event.pointerType === "touch" || tipAnchor === target) return;
    hideTip();
    tipTimer = setTimeout(() => {
      if (!target.isConnected || !target.matches(":hover, :focus-visible") || anchor) return;
      tipAnchor = target;
      const tip = $("board-tip");
      tip.textContent = target.dataset.tip;
      target.setAttribute("aria-describedby", tip.id);
      place(tip, target, false);
    }, event.type === "focusin" ? 60 : 450);
  }

  function closeMove(restore = false) {
    if (!anchor) return;
    const prev = anchor;
    anchor = null;
    if (placement) cancelAnimationFrame(placement);
    placement = 0;
    prev.setAttribute("aria-expanded", "false");
    $("move-menu").hidden = true;
    $("move-menu").replaceChildren();
    if (restore && prev.isConnected) prev.focus({ preventScroll: true });
  }

  function hidePopups() {
    hideTip();
    closeMove();
  }

  // A queued scroll can arrive just after a pointer click or a keyboard
  // focus change. Re-anchor while the trigger is visible instead of
  // discarding an open menu. No frame runs when the UI is idle.
  let placement = 0;
  function reposition() {
    if (tipAnchor) hideTip();
    if (!anchor || placement) return;
    placement = requestAnimationFrame(() => {
      placement = 0;
      if (!anchor) return;
      const rect = anchor.getBoundingClientRect();
      if (!anchor.isConnected || rect.bottom <= 0 || rect.top >= innerHeight ||
          rect.right <= 0 || rect.left >= innerWidth) {
        closeMove(true);
      } else {
        place($("move-menu"), anchor, true);
      }
    });
  }

  function showMoves(trigger, row) {
    if (trigger === anchor) return closeMove(true);
    hidePopups();
    if (!canDragKanban()) return;
    const menu = $("move-menu");
    const label = t("ui.move", { id: row.id });
    menu.setAttribute("aria-label", label);
    const caption = el("div", "move-label", label);
    caption.setAttribute("role", "presentation");
    menu.append(caption);
    const version = state.repoVersion;
    for (const to of KANBAN_STATUSES) {
      if (!getKanbanTransition(row.status, to)) continue;
      const option = button("move-option", null, () => {
        closeMove(true);
        const current = state.tasks.find(task => task.id === row.id);
        if (version !== state.repoVersion || current?.status !== row.status || !canDragKanban()) return;
        handleKanbanDrop(current, to);
      });
      option.setAttribute("role", "menuitem");
      option.tabIndex = -1;
      option.dataset.to = to;
      option.innerHTML = icon(to, 16) + escapeHTML(t(`summary.${to}`));
      menu.append(option);
    }
    if (!menu.querySelector("button")) return;
    anchor = trigger;
    trigger.setAttribute("aria-expanded", "true");
    place(menu, trigger, true);
    menu.querySelector("button").focus({ preventScroll: true });
  }

  function mountCard(col, card, row) {
    if (!canWriteTasks() || !KANBAN_STATUSES.some(to => getKanbanTransition(row.status, to))) {
      col.append(card);
      return;
    }
    const wrap = el("div", "card-shell");
    const move = button("move-trigger", null, () => showMoves(move, row));
    move.innerHTML = icon("move", 14);
    move.dataset.move = row.id;
    move.disabled = !canDragKanban();
    move.setAttribute("aria-label", t("ui.move", { id: row.id }));
    move.setAttribute("aria-haspopup", "menu");
    move.setAttribute("aria-controls", "move-menu");
    move.setAttribute("aria-expanded", "false");
    move.dataset.tip = t("ui.moveHint", { id: row.id });
    card.setAttribute("aria-keyshortcuts", "Alt+ArrowDown");
    card.addEventListener("keydown", event => {
      if (event.altKey && event.key === "ArrowDown") {
        event.preventDefault();
        event.stopPropagation();
        showMoves(move, row);
      }
    });
    wrap.append(card, move);
    col.append(wrap);
  }

  function popupKey(event) {
    if (event.key === "Escape" && tipAnchor) hideTip();
    if (!anchor) return false;
    if (event.key === "Tab") {
      closeMove(true);
      return true;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      closeMove(true);
    } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      const items = [...$("move-menu").querySelectorAll("button")];
      const pos = items.indexOf(document.activeElement);
      const target = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 :
        (pos + (event.key === "ArrowUp" ? -1 : 1) + items.length) % items.length;
      items[target].focus({ preventScroll: true });
    }
    return true;
  }

  // One native scroll container on small screens. No autoplay or polling.
  const compactBoard = window.matchMedia("(max-width: 760px)");
  let lane = null;
  let laneFilter = "";
  function mountLanes(grid) {
    const track = $("board-lanes");
    const cols = [...grid.children];
    const filter = JSON.stringify([state.searchQuery, state.agentFilter, state.quickFilter]);
    const start = cols.find(col => col.querySelector(".kanban-card"));
    if (!lane || laneFilter !== filter) lane = start?.dataset.status || KANBAN_STATUSES[0];
    laneFilter = filter;
    const tabs = [];
    function update(status) {
      lane = status;
      for (const col of cols) col.classList.toggle("is-current", col.dataset.status === lane);
      for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab.dataset.status === lane));
    }
    function scrollToLane(col, animate) {
      if (!compactBoard.matches || !col) return;
      const left = col.offsetLeft - cols[0].offsetLeft;
      grid.scrollTo({ left, behavior: animate && canAnimate() ? "smooth" : "instant" });
      if (!animate || !canAnimate()) update(col.dataset.status);
    }
    for (const col of cols) {
      const status = col.dataset.status;
      const tab = button("lane-step", null, () => scrollToLane(col, true));
      const count = col.querySelector(".kanban-col-count").textContent;
      tab.dataset.status = status;
      tab.append(el("span", "lane-caption", t(`summary.${status}`)), el("span", "num", count));
      tab.setAttribute("aria-label", `${t(`summary.${status}`)} · ${count}`);
      tab.dataset.tip = t(`summary.${status}`);
      track.append(tab);
      tabs.push(tab);
    }
    track.hidden = false;
    update(lane);
    scrollToLane(cols.find(col => col.dataset.status === lane), false);
    grid.addEventListener("scroll", () => {
      if (!compactBoard.matches || !grid.isConnected) return;
      const step = cols[1].offsetLeft - cols[0].offsetLeft;
      const nearest = step && cols[Math.round(grid.scrollLeft / step)];
      if (nearest && nearest.dataset.status !== lane) update(nearest.dataset.status);
    }, { passive: true });
  }

  function beforeRender(box) {
    const active = document.activeElement;
    const menu = $("move-menu");
    const focus = menu.contains(active) ? anchor : active;
    const selected = focus && (box.contains(focus) || $("board-lanes").contains(focus))
      ? ["sort", "move", "id", "status", "page"].find(key => focus.dataset[key]) : null;
    const saved = {
      selected, value: selected && focus.dataset[selected],
      x: box.querySelector(".table-frame")?.scrollLeft || 0,
    };
    hidePopups();
    state.dragTask = null;
    $("table-tools").hidden = state.viewMode !== "table";
    $("board-lanes").hidden = true;
    $("board-lanes").replaceChildren();
    box.setAttribute("role", state.viewMode === "list" || (state.viewMode === "board" && state.statusFilter)
      ? "list" : "group");
    return saved;
  }

  function afterRender(box, saved) {
    if (saved.x) {
      const frame = box.querySelector(".table-frame");
      if (frame) frame.scrollLeft = saved.x;
    }
    if (!saved.selected) return;
    const root = saved.selected === "status" ? $("board-lanes") : box;
    const match = [...root.querySelectorAll(`button[data-${saved.selected}]`)]
      .find(node => node.dataset[saved.selected] === saved.value);
    match?.focus({ preventScroll: true });
  }

  function dependencies(value = $("inp-depends").value) {
    const exact = new Set(state.tasks.map(row => row.id));
    const lookup = new Map();
    for (const id of exact) {
      const key = id.toLowerCase();
      lookup.set(key, lookup.has(key) ? null : id);
    }
    const ids = value.trim().split(/[，、,\s]+/).filter(Boolean).map(input => {
      const match = input.match(reference);
      if (!match) return input;
      const id = match[1];
      return exact.has(id) ? id : lookup.get(id.toLowerCase()) || input;
    });
    return [...new Set(ids)];
  }

  function renderChips() {
    const list = $("dependency-chips");
    const input = $("inp-depends");
    list.replaceChildren();
    const ids = dependencies(input.value);
    list.hidden = !ids.length;
    const byId = new Map(state.tasks.map(row => [row.id, row]));
    for (const id of ids.slice(0, 24)) {
      const task = byId.get(id);
      const chip = button("dep-chip", null, () => {
        input.value = ids.filter(other => other !== id).join(", ");
        renderChips();
        input.focus();
      });
      chip.classList.toggle("is-unknown", !task);
      const description = task ? task.title : t("ui.unknown");
      chip.dataset.tip = description;
      chip.setAttribute("aria-label", t("ui.removeDep", { id, description }));
      chip.innerHTML = icon(task ? task.status : "warn", 13);
      chip.append(el("span", "num", id));
      const x = el("span", "dep-remove");
      x.innerHTML = icon("close", 12);
      chip.append(x);
      list.append(chip);
    }
    if (ids.length > 24) list.append(el("span", "overflow-num num", `+${ids.length - 24}`));
  }

  let staged = null, reading = false, token = 0;
  function fileFeedback(message = "", error = false) {
    const status = $("file-feedback");
    status.textContent = message;
    status.hidden = !message;
    status.classList.toggle("is-error", error);
  }

  function resetImport() {
    token++;
    staged = null;
    reading = false;
    $("body-drop").classList.remove("is-over");
    $("body-file").value = "";
    $("file-review").hidden = true;
    $("file-excerpt").textContent = "";
    fileFeedback();
  }

  function pendingImport() {
    if (!reading && staged == null) return false;
    fileFeedback(t(reading ? "ui.reading" : "ui.pendingFile"), true);
    $(reading ? "choose-file" : "file-append").focus();
    return true;
  }

  async function stageFile(files) {
    if ($("create-modal").hidden || !canWriteTasks()) return;
    const file = files?.[0], count = files?.length;
    resetImport();
    if (!file || count !== 1 || !/\.(md|markdown|txt)$/i.test(file.name)) {
      return fileFeedback(t("ui.fileType"), true);
    }
    if (file.size > 16 * 1024) return fileFeedback(t("ui.tooLarge"), true);
    const id = token;
    try {
      reading = true;
      fileFeedback(t("ui.reading"));
      const bytes = await file.arrayBuffer();
      if (id !== token) return;
      const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
      if (!text.trim() || /[\x00-\x08\x0b\x0c\x0e-\x1f]/.test(text)) {
        return fileFeedback(t("ui.invalidFile"), true);
      }
      staged = text.replace(/\r\n?/g, "\n");
      $("file-excerpt").textContent = staged;
      $("file-review").hidden = false;
      fileFeedback(t("ui.preview", { file: file.name, size: file.size }));
    } catch {
      if (id === token) fileFeedback(t("ui.invalidFile"), true);
    } finally {
      if (id === token) reading = false;
    }
  }

  function bindImport() {
    const input = $("inp-depends");
    input.addEventListener("input", renderChips);
    input.addEventListener("paste", event => {
      const raw = event.clipboardData?.getData("text/plain");
      if (!raw) return;
      event.preventDefault();
      const combined = input.value.slice(0, input.selectionStart) + raw +
        input.value.slice(input.selectionEnd);
      input.value = dependencies(combined).join(", ");
      renderChips();
    });
    const drop = $("body-drop");
    const file = $("body-file");
    $("choose-file").addEventListener("click", () => file.click());
    file.addEventListener("change", () => {
      if (file.files?.length) stageFile(file.files);
    });
    drop.addEventListener("dragover", event => {
      event.preventDefault();
      drop.classList.add("is-over");
      if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    });
    drop.addEventListener("dragleave", event => {
      if (!drop.contains(event.relatedTarget)) drop.classList.remove("is-over");
    });
    drop.addEventListener("drop", event => {
      event.preventDefault();
      stageFile(event.dataTransfer?.files);
    });
    $("file-discard").addEventListener("click", () => {
      resetImport();
      $("choose-file").focus();
    });
    $("file-append").addEventListener("click", () => {
      if (staged == null) return;
      const field = $("inp-body");
      field.value += (field.value && !field.value.endsWith("\n") ? "\n\n" : "") + staged;
      resetImport();
      fileFeedback(t("ui.appended"));
      field.focus();
      field.setSelectionRange(field.value.length, field.value.length);
    });
  }

  function translate() {
    syncViews();
    const label = t("ui.search");
    const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K";
    const command = $("cmdk-btn");
    command.innerHTML = `${icon("search")}<span>${escapeHTML(label)}</span><kbd>${shortcut}</kbd>`;
    command.dataset.tip = t("cmdk.tooltip");
    command.setAttribute("aria-keyshortcuts", "Meta+k Control+k");
    $("cmdk-results").setAttribute("aria-label", t("ui.results"));
    if (window.matchMedia("(pointer: coarse)").matches) $("cmdk-foot").textContent = t("ui.tap");
    const close = $("cmdk-close");
    close.setAttribute("aria-label", t("close"));
    close.innerHTML = `<kbd class="kbd-hint">Esc</kbd>${icon("close", 18)}`;
    $("task-search").setAttribute("aria-label", t("toolbar.searchPlaceholder"));
    $("view-modes").setAttribute("aria-label", t("ui.view"));
    $("board-lanes").setAttribute("role", "group");
    $("board-lanes").setAttribute("aria-label", t("ui.lanes"));
    $("range-label").innerHTML = icon("date") + escapeHTML(t("ui.created"));
    $("date-from").setAttribute("aria-label", t("ui.from"));
    $("date-to").setAttribute("aria-label", t("ui.to"));
    $("date-error").textContent = t("ui.invalidDates");
    $("last-week").textContent = t("ui.week");
    $("clear-dates").textContent = t("ui.resetDates");
    $("dependency-help").textContent = t("ui.depHelp");
    $("choose-file").innerHTML = icon("file") + escapeHTML(t("ui.choose"));
    $("file-hint").textContent = t("ui.fileHelp");
    $("file-append").textContent = t("ui.append");
    $("file-discard").textContent = t("ui.discard");
  }

  function bind() {
    for (const side of ["from", "to"]) {
      $("date-" + side).addEventListener("input", renderTaskList);
    }
    $("clear-dates").addEventListener("click", () => {
      resetDates();
      renderTaskList();
      $("date-from").focus();
    });
    $("last-week").addEventListener("click", () => {
      const date = new Date();
      $("date-to").value = day(date);
      date.setDate(date.getDate() - 6);
      $("date-from").value = day(date);
      renderTaskList();
    });
    bindImport();
    compactBoard.addEventListener("change", () => {
      if (state.viewMode === "board" && !state.observe) renderTaskList();
    });
    document.addEventListener("pointerover", hint);
    document.addEventListener("focusin", hint);
    document.addEventListener("pointerout", event => {
      const from = event.target.closest?.("[data-tip]");
      if (from && !from.contains(event.relatedTarget)) hideTip();
    });
    document.addEventListener("focusout", hideTip);
    document.addEventListener("pointerdown", event => {
      hideTip();
      if (anchor && !anchor.contains(event.target) && !$("move-menu").contains(event.target)) closeMove();
    });
    document.addEventListener("scroll", event => {
      if (anchor && $("move-menu").contains(event.target)) return;
      if (anchor || tipAnchor) reposition();
    }, { capture: true, passive: true });
    window.addEventListener("resize", reposition);
    window.addEventListener("blur", () => {
      hideTip();
      closeMove(true);
    });
  }

  function resetRepo() {
    hidePopups();
    resetImport();
    resetDates();
    state.dragTask = null;
    lane = null;
    for (const message of messages.values()) message.dismiss();
  }

  return {
    views, syncViews, translate, bind, countChange, canAnimate, hasDates, byDate, renderTable,
    queryTerms, matches, commands, setScope, updateCommands, commandKey, toast, clearFilters,
    mountCard, mountLanes, popupKey, beforeRender, afterRender, resetRepo,
    resetImport, pendingImport, dependencies, renderChips,
  };
})();
