/* The inbox is a projection of one complete /tasks response. Never infer
 * session liveness, ownership of edits or a remote check from a task sheet. */
const priority = [
  "conflict", "pending", "missing", "incomplete", "invalid", "cycle", "drift",
  "waiting", "scope", "failed", "rework", "stale", "blocked", "review", "todo", "doing",
];

export function buildInbox(tasks, checks = {}) {
  const rows = new Map(tasks.map(row => [row.id, row]));
  const items = new Map();
  for (const row of tasks) {
    if (!["todo", "doing", "review", "rework"].includes(row.status)) continue;
    items.set(row.id, {
      row, waits: [], unknown: [], next: [], flags: new Set(), pairs: [],
    });
  }
  for (const item of items.values()) {
    for (const id of new Set(item.row.depends || [])) {
      if (rows.get(id)?.status === "done") continue;
      const parent = items.get(id);
      if (!parent) item.unknown.push(id);
      else {
        item.waits.push(id);
        parent.next.push(item.row.id);
      }
    }
  }

  // Remove roots iteratively, including roots with an unknown external
  // dependency. Anything left is in, or downstream of, a dependency loop.
  const degree = new Map(), queue = [];
  for (const [id, item] of items) {
    degree.set(id, item.waits.length);
    if (!item.waits.length) queue.push(item);
  }
  for (const parent of queue) {
    for (const id of parent.next) {
      degree.set(id, degree.get(id) - 1);
      if (degree.get(id) === 0) queue.push(items.get(id));
    }
  }

  // Only confirmed or pending work is actionable. A clean auto-merge of
  // committed tips is not a conflict. Pair counts and task counts differ.
  for (const [field, code] of [["conflicts", "conflict"], ["pending", "pending"]]) {
    for (const { a, b, files } of checks[field] || []) {
      for (const [id, peer] of [[a, b], [b, a]]) {
        const item = items.get(id);
        if (!item) continue;
        if (!items.has(peer)) item.flags.add("incomplete");
        else {
          item.pairs.push({ code, peer, files: files || [] });
          item.flags.add(code);
        }
      }
    }
  }
  for (const error of checks.errors || []) {
    for (const id of error.tasks || []) items.get(id)?.flags.add("incomplete");
  }
  for (const { task, files } of checks.drift || []) {
    const item = items.get(task);
    if (item) {
      item.flags.add("drift");
      item.drift = files;
    }
  }
  for (const item of items.values()) {
    const { row, flags, waits, unknown } = item;
    if (degree.get(row.id)) flags.add("cycle");
    if (unknown.length) flags.add("invalid");
    if (waits.length) flags.add("waiting");
    if (row.missing) flags.add("missing");
    if (row.violations > 0) flags.add("scope");
    if (row.test === "fail") flags.add("failed");
    if (row.stale) flags.add("stale");
    if (row.status === "review" && row.ready !== true) flags.add("blocked");
    if (row.status !== "review" || row.ready === true) flags.add(row.status);
    item.rank = priority.findIndex(code => flags.has(code));
    item.reason = priority[item.rank];
    item.group = item.reason === "waiting" ? "wait" : item.reason === "doing" ? "watch" : "act";
  }
  const result = Array.from(items.values());
  const collator = new Intl.Collator("en", { numeric: true });
  const order = { act: 0, wait: 1, watch: 2 };
  result.sort((a, b) => order[a.group] - order[b.group] ||
    a.rank - b.rank || b.next.length - a.next.length ||
    collator.compare(a.row.id, b.row.id));
  return { result, items };
}

// Return the furthest unfinished task only on a single unambiguous path.
// This walk runs for the selected task, not once per node on every refresh.
export function firstPrerequisite({ items }, id) {
  let node = items.get(id), depth = 0;
  if (!node || node.flags.has("cycle")) return null;
  while (node.waits.length || node.unknown.length) {
    if (node.waits.length !== 1 || node.unknown.length) return null;
    node = items.get(node.waits[0]);
    depth++;
  }
  return depth ? { id: node.row.id, depth } : null;
}

// Keep board filters, keyboard focus and writes outside this component. No
// network requests or timers are needed to traverse the dependency graph.
export function createInbox(host, { t, openTask, copy, clearCopies, showChecks }) {
  const label = (key, params) => t(`inbox.${key}`, params);
  const groups = ["all", "act", "wait", "watch"];
  const pageSize = 5;
  let model, signature, selected, agent = "", group = "all", page = 0;
  let preview = false;
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  };
  function control(key, text, click, kind = "inbox-control") {
    const btn = el("button", kind, text);
    btn.type = "button";
    btn.dataset.key = key;
    btn.addEventListener("click", click);
    return btn;
  }
  function focus(key) {
    const target = Array.from(host.querySelectorAll("[data-key]"))
      .find(node => node.dataset.key === key && !node.disabled);
    (target || host.querySelector(".inbox-tabs [aria-pressed=true]"))?.focus({ preventScroll: true });
  }
  function owner(row) {
    return row.agent || t("taskMeta.noAgent");
  }
  function reference(id) {
    return id + " · " + owner(model.items.get(id).row);
  }
  function pick(id, jump = false) {
    if (jump) {
      agent = "";
      group = "all";
    }
    selected = id;
    preview = false;
    render(jump ? "open" : "row-" + id);
    if (jump || matchMedia("(max-width: 720px)").matches) {
      host.querySelector(".inbox-info").scrollIntoView({ block: "nearest", behavior: "instant" });
    }
  }
  function filter(nextGroup, nextAgent, key) {
    selected = null;
    group = nextGroup;
    agent = nextAgent;
    page = 0;
    preview = false;
    render(key);
  }

  function describe(item) {
    const { row, reason, waits, unknown, next, flags, pairs } = item;
    const seen = new Set();
    const first = reason === "waiting" ? firstPrerequisite(model, row.id) : null;
    const contacts = reason === "waiting" ? (first ? [first.id] : waits) :
      [row.id, ...pairs.map(pair => pair.peer)];
    const contact = [...new Set(contacts.map(id => owner(model.items.get(id).row)))];
    const summary = values => {
      const extra = values.length - 3;
      return values.slice(0, 3).join(", ") + (extra > 0 ? " · " + label("more", { count: extra }) : "");
    };
    const facts = [];
    for (const code of ["conflict", "pending"]) {
      const matches = pairs.filter(pair => pair.code === code);
      if (!matches.length) continue;
      for (const pair of matches) seen.add(pair.peer);
      // Keep a filename paired with the right task, even when another
      // pair on the same board has a different Git verdict.
      const first = matches[0];
      const files = first.files.length ? " · " + summary(first.files) : "";
      const more = matches.length > 1 ? " · " + label("otherPairs", { count: matches.length - 1 }) : "";
      facts.push(label(code) + " · " + reference(first.peer) + files + more);
    }
    if (item.drift?.length) facts.push(label("drift") + " · " + summary(item.drift));
    if (unknown.length) facts.push(label("bad") + " · " + summary(unknown));
    if (waits.length) facts.push(label("waits") + " · " + summary(waits.map(reference)));
    if (first && first.depth > 1) {
      facts.push(label("upstream", { count: first.depth }) + " · " + reference(first.id));
    }
    if (next.length) facts.push(label("downstream") + " · " + summary(next.map(reference)));
    for (const code of ["cycle", "incomplete", "missing", "scope", "stale"]) {
      if (flags.has(code) && code !== reason) facts.push(label(code));
    }
    if (row.status === "review" && typeof row.ready === "boolean") {
      facts.push(label(row.ready ? "gatePass" : "gateFail"));
    }
    facts.push(label(row.test === "fail" ? "lastFail" : row.test === "ok" ? "lastPass" : "noTest"));
    const step = first ? label("look", { id: first.id }) : label("step_" + reason);
    const who = label("contact") + " · " + summary(contact);
    const brief = [
      [row.id, row.title, t(`summary.${row.status}`), owner(row)].join(" · "),
      who, label("context") + " · " + label(reason), ...facts,
      label("next") + " · " + step, label("source"),
    ].join("\n");
    const links = new Set([...(first ? [first.id] : []), ...seen, ...waits, ...next]);
    links.delete(row.id);
    return { facts, who, step, brief, first, links: [...links] };
  }

  function details(item) {
    const { row, reason } = item;
    const info = el("section", "inbox-info");
    info.setAttribute("aria-label", reference(row.id));
    info.dataset.task = row.id;
    const { facts, who, step, brief, first, links } = describe(item);
    info.append(el("div", "inbox-meta", reference(row.id) + " · " + t(`summary.${row.status}`)),
      el("h3", "", row.title || row.id));
    const callout = el("div", "inbox-next");
    callout.dataset.reason = reason;
    callout.append(el("strong", "", label(reason)), el("p", "", step), el("span", "", who));
    info.append(callout);
    const evidence = el("ul", "inbox-evidence");
    for (const fact of facts) evidence.append(el("li", "", fact));
    info.append(evidence);
    if (links.length) {
      const related = el("div", "inbox-relations");
      related.append(el("span", "", label("peers")));
      for (const id of links.slice(0, 5)) {
        const title = first?.id === id ? label("jump", { id }) : id;
        const btn = control("link-" + id, title + " →", () => pick(id, true));
        btn.setAttribute("aria-label", title + " · " + owner(model.items.get(id).row));
        related.append(btn);
      }
      if (links.length > 5) related.append(el("span", "", label("more", { count: links.length - 5 })));
      info.append(related);
    }
    const actions = el("div", "inbox-actions");
    const open = control("open", label("open"), () => openTask(row.id, open), "ctrl-btn");
    const toggle = control("preview", label(preview ? "dismiss" : "preview"), () => {
      preview = !preview;
      render("preview");
      if (preview) host.querySelector(".inbox-brief").scrollIntoView({ block: "nearest", behavior: "instant" });
    }, "ctrl-btn ctrl-btn-accent");
    toggle.setAttribute("aria-expanded", String(preview));
    actions.append(open, toggle);
    if (showChecks && (row.pr_url || row.status === "review")) {
      const checks = control("checks", t("prChecks.title"), () => showChecks(row.id, checks), "ctrl-btn");
      actions.append(checks);
    }
    info.append(actions);
    if (preview) {
      const section = el("div", "inbox-brief");
      section.id = "inbox-brief";
      toggle.setAttribute("aria-controls", section.id);
      const output = el("p", "inbox-message", label("notice"));
      output.setAttribute("role", "status");
      const btn = control("copy", label("copy"), () => {
        copy(btn, brief, label("copied"), (text, error) => {
          output.textContent = text || label("copying");
          output.classList.toggle("error", Boolean(error));
        });
      }, "ctrl-btn");
      section.append(el("pre", "", brief), btn, output);
      info.append(section);
    }
    return info;
  }

  function render(key) {
    const old = document.activeElement;
    if (!key && host.contains(old)) key = old.dataset.key;
    clearCopies(host);
    const { result } = model;
    const owners = [...new Set(result.map(({ row }) => row.agent).filter(Boolean))].sort();
    if (!owners.includes(agent)) agent = "";
    const byOwner = result.filter(item => !agent || item.row.agent === agent);
    const matched = byOwner.filter(item => group === "all" || item.group === group);
    const position = matched.findIndex(item => item.row.id === selected);
    if (position >= 0) page = Math.floor(position / pageSize);
    else page = Math.min(page, Math.max(0, Math.ceil(matched.length / pageSize) - 1));
    const slice = matched.slice(page * pageSize, (page + 1) * pageSize);
    if (position < 0) {
      // Never move the keyboard to the same action on a different task.
      if (selected && key && old?.closest(".inbox-info")) key = group;
      selected = slice[0]?.row.id;
      preview = false;
    }

    const top = el("div", "inbox-toolbar");
    const tabs = el("div", "inbox-tabs");
    tabs.setAttribute("role", "group");
    tabs.setAttribute("aria-label", label("filter"));
    for (const name of groups) {
      const count = name === "all" ? byOwner.length : byOwner.filter(item => item.group === name).length;
      const tab = control(name, label(name) + " " + count, () => filter(name, agent, name));
      tab.setAttribute("aria-pressed", String(group === name));
      tabs.append(tab);
    }
    const select = el("select", "inbox-owner");
    select.dataset.key = "agent";
    select.setAttribute("aria-label", label("agent"));
    select.add(new Option(label("everyone"), ""));
    for (const name of owners) select.add(new Option(name, name));
    select.value = agent;
    select.addEventListener("change", () => filter(group, select.value, "agent"));
    const picker = el("label", "agent-picker-wrap inbox-picker");
    picker.append(select);
    top.append(tabs, picker);

    const body = el("div", "inbox-content");
    const list = el("div", "inbox-list");
    list.setAttribute("role", "group");
    list.setAttribute("aria-label", label(group));
    for (const { row, reason } of slice) {
      const choice = control("row-" + row.id, null, () => pick(row.id), "inbox-item");
      choice.dataset.task = row.id;
      choice.dataset.reason = reason;
      choice.setAttribute("aria-pressed", String(row.id === selected));
      choice.append(el("span", "inbox-meta", reference(row.id)), el("span", "inbox-flag", label(reason)),
        el("span", "inbox-subject", row.title || row.id));
      list.append(choice);
    }
    const pages = Math.ceil(matched.length / pageSize);
    if (pages > 1) {
      const nav = el("div", "inbox-page");
      for (const [dir, code] of [[-1, "previous"], [1, "nextPage"]]) {
        if (dir === 1) nav.append(el("span", "", label("page", { page: page + 1, total: pages })));
        const btn = control(code, label(code), () => {
          selected = null;
          page += dir;
          render("previous" === code && !page ? "nextPage" :
            code === "nextPage" && page === pages - 1 ? "previous" : code);
        });
        btn.disabled = page + dir < 0 || page + dir >= pages;
        nav.append(btn);
      }
      list.append(nav);
    }
    if (selected) body.append(list, details(model.items.get(selected)));
    else {
      const empty = el("div", "inbox-empty", label(result.length ? "empty" : "clean"));
      if (result.length) empty.append(control("reset", label("reset"), () => filter("all", "", "all")));
      else empty.append(el("p", "", label("emptyHelp")));
      body.append(empty);
    }
    host.replaceChildren(top, body, el("p", "inbox-source", label("source")));
    if (key) focus(key);
  }

  function update(rows, checks, lang) {
    const next = buildInbox(rows, checks);
    // Only signatures of visible evidence are needed here. A new /tasks
    // response may differ only in age counters or a private note.
    const key = JSON.stringify([lang, next.result.map(({ row, reason, waits, unknown, pairs, next, drift, flags }) =>
      [row.id, row.agent, row.title, row.status, row.ready, row.test, row.pr_url, reason, waits, unknown,
        pairs.map(({ code, peer, files }) => [code, peer, files.length, files.slice(0, 3)]),
        next, drift?.length, drift?.slice(0, 3), [...flags]])]);
    if (signature === key) return;
    signature = key;
    model = next;
    preview = false;
    render();
  }

  function invalidate() {
    clearCopies(host);
    if (preview) {
      preview = false;
      signature = null;
      host.querySelector(".inbox-brief")?.remove();
    }
  }

  return { update, invalidate };
}
