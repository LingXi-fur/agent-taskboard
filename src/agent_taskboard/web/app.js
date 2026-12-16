/* atb console — vanilla JS, no build step, no network beyond localhost. */
"use strict";

const state = {
  lang: null,
  texts: {},
  tasks: [],
  overview: null,
  sessions: null,
  events: [],
  eventsRange: null,
  selected: null,
  detail: null,
  statusFilter: null,
  showCompleted: false,
  lastFocus: null,
  lastFocusId: null,
  themes: ["dark", "light", "auto"],
};

/* ---------------------------------------------------------------- helpers */

function $(id) { return document.getElementById(id); }

function fmt(template, params) {
  return String(template).replace(/\{(\w+)\}/g, (whole, key) =>
    params && params[key] !== undefined ? params[key] : whole);
}

function t(path, params) {
  let node = state.texts;
  for (const part of path.split(".")) {
    if (node == null || typeof node !== "object") return path;
    node = node[part];
  }
  if (typeof node !== "string") return path;
  return params ? fmt(node, params) : node;
}

async function fetchJSON(url) {
  const response = await fetch(url);
  if (!response.ok) {
    let detail = "";
    try { detail = (await response.json()).error || ""; } catch (e) { /* ignore */ }
    throw new Error(`${url} → ${response.status} ${detail}`);
  }
  return response.json();
}

function escapeHTML(text) {
  return String(text == null ? "" : text).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[ch]);
}

function svgIcon(name, size) {
  const px = size || 14;
  const open = `<svg viewBox="0 0 16 16" width="${px}" height="${px}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">`;
  const shapes = {
    todo: `<circle cx="8" cy="8" r="5"/>`,
    doing: `<circle cx="8" cy="8" r="5"/><path d="M8 3a5 5 0 0 1 0 10z" fill="currentColor" stroke="none"/>`,
    review: `<circle cx="8" cy="8" r="5"/><circle cx="8" cy="8" r="2" fill="currentColor" stroke="none"/>`,
    rework: `<path d="M4.2 6.2A4.5 4.5 0 1 1 4.4 10.6"/><path d="M3.5 3.4v3h3"/>`,
    done: `<circle cx="8" cy="8" r="5.5"/><path d="M5.6 8.2 7.3 9.9 10.6 6.4"/>`,
    dropped: `<circle cx="8" cy="8" r="5.5"/><path d="M5.8 5.8l4.4 4.4M10.2 5.8l-4.4 4.4"/>`,
    dark: `<path d="M12.6 10.2A5.2 5.2 0 0 1 5.8 3.4a5.4 5.4 0 1 0 6.8 6.8Z"/>`,
    light: `<circle cx="8" cy="8" r="3"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M12.4 3.6l-1.1 1.1M4.7 11.3l-1.1 1.1"/>`,
    auto: `<circle cx="8" cy="8" r="5.5"/><path d="M8 2.5a5.5 5.5 0 0 0 0 11Z" fill="currentColor" stroke="none"/>`,
    contrast: `<circle cx="8" cy="8" r="5.5"/><path d="M8 2.5a5.5 5.5 0 0 1 0 11Z" fill="currentColor" stroke="none"/>`,
    agent: `<circle cx="8" cy="5.5" r="2.4"/><path d="M3.6 13c.7-2.2 2.3-3.2 4.4-3.2s3.7 1 4.4 3.2"/>`,
    branch: `<circle cx="5" cy="4.2" r="1.6"/><circle cx="5" cy="11.8" r="1.6"/><circle cx="11.2" cy="6.2" r="1.6"/><path d="M5 5.8v4.4M11.2 7.8c0 2.2-1.8 2.6-6.2 2.6"/>`,
    clock: `<circle cx="8" cy="8" r="5.5"/><path d="M8 5v3.2l2.1 1.3"/>`,
    chevron: `<path d="M6.2 3.8 10.4 8l-4.2 4.2"/>`,
    warn: `<path d="M8 2.4 14 13H2L8 2.4Z"/><path d="M8 6.2v3"/><circle cx="8" cy="11.1" r="0.6" fill="currentColor" stroke="none"/>`,
    check: `<path d="M3.5 8.3 6.6 11.2 12.5 5"/>`,
    close: `<path d="M4.2 4.2l7.6 7.6M11.8 4.2l-7.6 7.6"/>`,
    copy: `<rect x="5.5" y="5.5" width="7.5" height="8" rx="1.5"/><path d="M10.5 5.5V4A1.5 1.5 0 0 0 9 2.5H4A1.5 1.5 0 0 0 2.5 4v5.5A1.5 1.5 0 0 0 4 11h1.5"/>`,
    working: `<circle cx="8" cy="8" r="5"/><path d="M8 3a5 5 0 0 1 0 10z" fill="currentColor" stroke="none"/>`,
    waiting: `<circle cx="8" cy="8" r="5"/><circle cx="8" cy="8" r="2" fill="currentColor" stroke="none"/>`,
    idle: `<circle cx="8" cy="8" r="5"/>`,
    unknown: `<circle cx="8" cy="8" r="5"/><path d="M6.8 6.6a1.4 1.4 0 1 1 2.2 1.1c-.6.4-1 .7-1 1.4"/><circle cx="8" cy="11.1" r="0.5" fill="currentColor" stroke="none"/>`,
  };
  return `${open}${shapes[name] || shapes.todo}</svg>`;
}

const STATUS_SHORT_SYMBOL = {
  todo: "○", doing: "◐", review: "◔", rework: "↺", done: "✓", dropped: "✗",
};

function statusBadge(status) {
  const span = document.createElement("span");
  span.className = `badge ${status}`;
  span.innerHTML =
    `<span class="badge-icon" aria-hidden="true">${svgIcon(status, 12)}</span>` +
    `<span class="badge-text">${escapeHTML(t(`summary.${status}`))}</span>`;
  return span;
}

function localDate() {
  const now = new Date();
  const pad = (value) => String(value).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

function localTime(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function localDateTime(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString([], {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

function formatDuration(seconds) {
  if (seconds == null || Number.isNaN(Number(seconds))) return "";
  const total = Math.max(0, Math.round(Number(seconds)));
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const mins = Math.floor((total % 3600) / 60);
  if (days > 0) return hours > 0 ? `${days}d ${hours}h` : `${days}d`;
  if (hours > 0) return mins > 0 ? `${hours}h ${mins}m` : `${hours}h`;
  if (mins > 0) return `${mins}m`;
  return "<1m";
}

function latestActivityIso(row) {
  const stamps = [row.file_activity_at, row.session_activity_at].filter(Boolean);
  if (!stamps.length) return null;
  let best = stamps[0];
  let bestMs = new Date(best).getTime();
  for (const iso of stamps.slice(1)) {
    const ms = new Date(iso).getTime();
    if (!Number.isNaN(ms) && (Number.isNaN(bestMs) || ms > bestMs)) {
      best = iso;
      bestMs = ms;
    }
  }
  return best;
}

function relativeTimeLabel(row) {
  const iso = latestActivityIso(row);
  let seconds = row.idle_seconds;
  if (seconds == null && iso) {
    const ms = new Date(iso).getTime();
    if (!Number.isNaN(ms)) seconds = Math.max(0, Math.round((Date.now() - ms) / 1000));
  }
  if (seconds == null) return { label: t("taskMeta.noActivity"), title: "" };
  let rel;
  if (seconds < 60) {
    rel = t("taskMeta.justNow");
  } else if (seconds < 3600) {
    rel = fmt(t("taskMeta.minutesAgo"), { n: Math.floor(seconds / 60) });
  } else if (seconds < 86400) {
    rel = fmt(t("taskMeta.hoursAgo"), { n: Math.floor(seconds / 3600) });
  } else {
    rel = fmt(t("taskMeta.daysAgo"), { n: Math.floor(seconds / 86400) });
  }
  return {
    label: fmt(t("taskMeta.activityPrefix"), { time: rel }),
    title: iso ? localDateTime(iso) : rel,
  };
}

function localizeStaleReason(reason) {
  if (!reason) return t("stale.reasonGeneric");
  const conflictPrefix = "conflict markers in ";
  if (reason.startsWith(conflictPrefix)) {
    return fmt(t("stale.reasonConflict"), { path: reason.slice(conflictPrefix.length) });
  }
  if (reason === "last session ended with a question") {
    return t("stale.reasonQuestion");
  }
  if (reason === "commits exist but no check --test record") {
    return t("stale.reasonNoCheck");
  }
  return reason;
}

function fmtTokens(value) {
  if (value == null) return "—";
  const total = Number(value);
  if (total >= 1000000) return `${(total / 1000000).toFixed(1)}M`;
  if (total >= 1000) return `${Math.round(total / 1000)}k`;
  return String(total);
}

function displayCwd(cwd) {
  if (!cwd) return "";
  const parts = cwd.split(/[\\/]+/).filter(Boolean);
  const base = parts[parts.length - 1] || cwd;
  if (cwd.length <= 42) return cwd;
  const head = parts.length > 1 ? parts[0] : "";
  return head ? `${head}/…/${base}` : `…/${base}`;
}

function formatInlineText(raw) {
  const escaped = escapeHTML(raw);
  return escaped.replace(/`([^`]+)`/g, '<span class="inline-token">$1</span>');
}

function renderMarkdownSafe(body) {
  const text = String(body || "").trim();
  if (!text) return `<p class="muted">${escapeHTML(t("detailSections.bodyEmpty"))}</p>`;
  const lines = text.split(/\r?\n/);
  const html = [];
  let inList = false;

  const closeList = () => {
    if (inList) {
      html.push("</ul>");
      inList = false;
    }
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      closeList();
      continue;
    }
    const heading = line.match(/^#{1,6}\s+(.+)$/);
    if (heading) {
      closeList();
      html.push(`<h4>${formatInlineText(heading[1])}</h4>`);
      continue;
    }
    const listItem = line.match(/^[-*]\s+(.+)$/);
    if (listItem) {
      if (!inList) {
        html.push("<ul>");
        inList = true;
      }
      html.push(`<li>${formatInlineText(listItem[1])}</li>`);
      continue;
    }
    closeList();
    html.push(`<p>${formatInlineText(line)}</p>`);
  }
  closeList();
  return html.join("");
}

/* ------------------------------------------------------------------ boot */

function applyUrlOverrides() {
  const params = new URLSearchParams(location.search);
  const theme = params.get("theme");
  if (["dark", "light", "auto", "contrast"].includes(theme)) {
    localStorage.setItem("atb-theme", theme);
  }
  const lang = params.get("lang");
  if (["zh", "en"].includes(lang)) {
    localStorage.setItem("atb-lang", lang);
  }
}

function detectLanguage() {
  const saved = localStorage.getItem("atb-lang");
  if (saved === "en" || saved === "zh") return saved;
  return (navigator.language || "en").toLowerCase().startsWith("zh") ? "zh" : "en";
}

function getSavedTheme() {
  const saved = localStorage.getItem("atb-theme");
  if (["dark", "light", "auto", "contrast"].includes(saved)) return saved;
  return "dark";
}

function applyTheme() {
  const theme = getSavedTheme();
  document.documentElement.dataset.theme = theme;
  renderThemeLabel();
}

function renderThemeLabel() {
  const theme = document.documentElement.dataset.theme || "dark";
  const button = $("theme-toggle");
  if (!button) return;
  button.innerHTML = `${svgIcon(theme, 15)}<span>${escapeHTML(t(`theme.${theme}`))}</span>`;
  button.title = t("themeTooltip");
  button.setAttribute("aria-label", `${t("themeTooltip")}: ${t(`theme.${theme}`)}`);
}

function cycleTheme() {
  const current = document.documentElement.dataset.theme || "dark";
  const idx = state.themes.indexOf(current);
  const next = state.themes[(idx + 1) % state.themes.length];
  localStorage.setItem("atb-theme", next);
  document.documentElement.dataset.theme = next;
  renderThemeLabel();
}

async function loadTexts() {
  state.lang = detectLanguage();
  state.texts = await fetchJSON(`/locales/${state.lang}.json`);
  document.documentElement.lang = state.lang === "zh" ? "zh-CN" : "en";
  document.title = `${t("appTitle")} — ${t("taskList")}`;
  $("summary-heading").textContent = t("overview.heading");
  $("swimlanes-heading").textContent = t("swimlanes");
  $("sessions-heading").textContent = t("sessions");
  $("sessions-sub").textContent = t("sessionsSub");
  $("task-list-heading").textContent = t("taskList");
  $("task-filter-clear").textContent = t("clearFilter");
  $("detail-heading").textContent = t("detail");
  $("detail-close").title = `${t("close")} (Esc)`;
  $("detail-close").setAttribute("aria-label", t("close"));
  $("copy-handoff").innerHTML = `${svgIcon("copy", 15)}<span>${escapeHTML(t("copyHandoff"))}</span>`;
  $("lang-toggle").textContent = t("language");
  $("lang-toggle").title = t("languageTooltip");
  renderThemeLabel();
}

async function fetchAll() {
  const overview = await fetchJSON("/api/v1/overview");
  state.overview = overview;
  state.observe = overview.mode === "observe";
  state.sessions = await fetchJSON("/api/v1/sessions");

  if (state.observe) {
    state.tasks = [];
    state.events = [];
    state.eventsRange = null;
  } else {
    const [tasks, today] = await Promise.all([
      fetchJSON("/api/v1/tasks"),
      fetchJSON(`/api/v1/events?day=${localDate()}`),
    ]);
    state.tasks = tasks.tasks || [];
    let events = today;
    if (!events.events.length) {
      events = await fetchJSON("/api/v1/events?days=7");
    }
    state.events = events.events || [];
    state.eventsRange = events.range || null;
  }

  renderAll();
  if (!state.observe && state.detail && !$("detail-sec").hidden) {
    renderDetail(state.detail.id, { preserveFocus: true });
  }
}

function startStream() {
  const source = new EventSource("/api/v1/stream");
  source.addEventListener("refresh", () => { fetchAll().catch(showError); });
  source.onerror = () => { /* EventSource retries on its own */ };
}

/* --------------------------------------------------------------- render */

function renderAll() {
  const observe = Boolean(state.observe);
  document.body.classList.toggle("observe-mode", observe);
  $("observe-notice").hidden = !observe;
  if (observe) $("observe-notice").textContent = t("observeNotice");
  $("summary-sec").hidden = observe;
  $("stale-sec").hidden = true;
  $("upstream").hidden = observe;
  $("task-list-sec").hidden = observe;

  if (observe) {
    $("detail-sec").hidden = true;
    renderObserveLanes();
    renderSessions();
    const sessions = (state.sessions && state.sessions.sessions) || [];
    $("status-line").textContent = fmt(t("statusLineObserve"), {
      tasks: sessions.length,
      time: new Date().toLocaleTimeString(),
    }) + " · " + t("keyboardHint");
    return;
  }

  renderSummary();
  renderStaleBanner();
  renderTaskList();
  renderSwimlanes();
  renderSessions();
  renderBudgets((state.overview && state.overview.budgets) || []);
  $("status-line").textContent = fmt(t("statusLine"), {
    tasks: state.tasks.length,
    time: new Date().toLocaleTimeString(),
  }) + " · " + t("keyboardHint");
}

function renderSummary() {
  const overview = state.overview;
  if (!overview) return;
  const box = $("summary");
  box.textContent = "";

  const counts = { todo: 0, doing: 0, review: 0, rework: 0, done: 0 };
  if (overview.summary) {
    for (const key of Object.keys(counts)) {
      counts[key] = Number(overview.summary[key] || 0);
    }
  } else {
    for (const row of state.tasks) {
      if (row.status in counts) counts[row.status] += 1;
    }
  }

  const staleCount = state.tasks.filter((row) => row.stale).length;
  const readyCount = state.tasks.filter((row) => row.status === "review" && row.ready === true).length;
  const mergedToday = Number(overview.merged_today || 0);

  const cards = [
    {
      key: "todo",
      count: counts.todo,
      sub: t("overview.todoSub"),
      subClass: "",
    },
    {
      key: "doing",
      count: counts.doing,
      sub: staleCount > 0
        ? fmt(t("overview.doingStale"), { count: staleCount })
        : t("overview.doingSub"),
      subClass: staleCount > 0 ? "is-warn" : "",
    },
    {
      key: "review",
      count: counts.review,
      sub: readyCount > 0
        ? fmt(t("overview.reviewReady"), { count: readyCount })
        : t("overview.reviewSub"),
      subClass: readyCount > 0 ? "is-ok" : "",
    },
    {
      key: "rework",
      count: counts.rework,
      sub: t("overview.reworkSub"),
      subClass: "",
    },
    {
      key: "done",
      count: counts.done,
      sub: mergedToday > 0
        ? fmt(t("overview.doneMergedToday"), { count: mergedToday })
        : fmt(t("overview.doneSub"), { count: counts.done }),
      subClass: "",
    },
  ];

  for (const item of cards) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "stat-card" + (item.count === 0 ? " is-zero" : "");
    btn.dataset.status = item.key;
    btn.setAttribute("aria-pressed", String(state.statusFilter === item.key));
    btn.innerHTML =
      `<span class="stat-top">` +
        `<span class="stat-icon" aria-hidden="true">${svgIcon(item.key, 14)}</span>` +
        `<span class="stat-label">${escapeHTML(t(`summary.${item.key}`))}</span>` +
      `</span>` +
      `<span class="stat-num num">${escapeHTML(String(item.count))}</span>` +
      `<span class="stat-sub ${item.subClass}">${escapeHTML(item.sub)}</span>`;
    btn.addEventListener("click", () => {
      state.statusFilter = state.statusFilter === item.key ? null : item.key;
      renderSummary();
      renderTaskList();
    });
    box.append(btn);
  }

  const info = overview.upstream || {};
  let stateText;
  if (info.upstream == null) {
    stateText = t("upstreamNoUpstream");
  } else if (info.behind) {
    stateText = fmt(t("upstreamBehind"), info);
  } else if (info.ahead) {
    stateText = fmt(t("upstreamAhead"), info);
  } else {
    stateText = fmt(t("upstreamToDate"), info);
  }
  $("upstream").textContent = fmt(t("upstream"), {
    target: overview.target, state: stateText,
  });
}

function renderStaleBanner() {
  const section = $("stale-sec");
  const list = $("stale-list");
  list.textContent = "";
  const staleRows = state.tasks.filter((row) => row.stale);
  if (!staleRows.length) {
    section.hidden = true;
    return;
  }
  section.hidden = false;
  const headingKey = staleRows.length === 1 ? "stale.heading" : "stale.headingPlural";
  $("stale-heading").textContent = fmt(t(headingKey), { count: staleRows.length });
  $("stale-sub").textContent = t("stale.sub");

  for (const row of staleRows) {
    const item = document.createElement("button");
    item.type = "button";
    item.className = "stale-item";
    item.dataset.staleId = row.id;
    const idleText = row.idle_seconds != null
      ? fmt(t("stale.idle"), { duration: formatDuration(row.idle_seconds) })
      : t("stale.tag");
    item.innerHTML =
      `<span class="stale-item-main">` +
        `<span class="stale-item-line">` +
          `<span class="stale-item-id num">${escapeHTML(row.id)}</span>` +
          `<span class="stale-item-title">${escapeHTML(row.title)}</span>` +
        `</span>` +
        `<span class="stale-item-reason">${escapeHTML(localizeStaleReason(row.stale_reason))}</span>` +
      `</span>` +
      `<span class="stale-item-meta">` +
        `<span>${escapeHTML(row.agent || t("taskMeta.noAgent"))}</span>` +
        `<span class="stale-idle num">${escapeHTML(idleText)}</span>` +
        `<span class="task-chevron" aria-hidden="true">${svgIcon("chevron", 14)}</span>` +
      `</span>`;
    item.addEventListener("click", () => openDetail(row.id, item));
    list.append(item);
  }
}

function readyBadge(row) {
  if (row.ready === true) {
    const span = document.createElement("span");
    span.className = "ready-badge ready-yes";
    span.innerHTML = `${svgIcon("check", 12)}<span>${escapeHTML(t("readyYes"))}</span>`;
    return span;
  }
  if (row.ready === false) {
    const span = document.createElement("span");
    span.className = "ready-badge ready-no";
    const first = (row.blockers || [])[0];
    const label = first ? `${t("readyNo")} (${first.code})` : t("readyNo");
    span.innerHTML = `${svgIcon("close", 12)}<span>${escapeHTML(label)}</span>`;
    return span;
  }
  return null;
}

const STATUS_RANK = { review: 0, doing: 1, rework: 1, todo: 2, done: 3, dropped: 4 };

function taskCard(row) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "task-item";
  btn.setAttribute("role", "listitem");
  btn.dataset.id = row.id;
  btn.dataset.status = row.status;
  if (state.selected === row.id) btn.classList.add("selected");

  const body = document.createElement("span");
  body.className = "task-item-body";

  const top = document.createElement("span");
  top.className = "task-row-top";

  const idEl = document.createElement("span");
  idEl.className = "task-id num";
  idEl.textContent = row.id;

  const titleEl = document.createElement("span");
  titleEl.className = "task-title";
  titleEl.textContent = row.title;

  const badges = document.createElement("span");
  badges.className = "task-row-badges";
  badges.append(statusBadge(row.status));

  if (row.stale) {
    const staleTag = document.createElement("span");
    staleTag.className = "stale-badge";
    staleTag.innerHTML = `${svgIcon("warn", 12)}<span>${escapeHTML(t("stale.tag"))}</span>`;
    badges.append(staleTag);
  }

  const ready = readyBadge(row);
  if (ready) badges.append(ready);

  top.append(idEl, titleEl, badges);

  const meta = document.createElement("span");
  meta.className = "task-meta";

  const agentPill = document.createElement("span");
  agentPill.className = "meta-pill";
  agentPill.innerHTML = `${svgIcon("agent", 13)}<span>${escapeHTML(row.agent || t("taskMeta.noAgent"))}</span>`;
  meta.append(agentPill);

  const branchName = row.missing ? "" : (row.branch || "");
  const branchPill = document.createElement("span");
  branchPill.className = "meta-pill";
  const delta = row.ahead == null ? "" : ` <span class="meta-delta num">+${row.ahead}/−${row.behind}</span>`;
  branchPill.innerHTML =
    `${svgIcon("branch", 13)}` +
    `<span class="meta-branch" title="${escapeHTML(branchName)}">${escapeHTML(branchName || t("taskMeta.noBranch"))}</span>` +
    delta;
  meta.append(branchPill);

  const activity = relativeTimeLabel(row);
  const actPill = document.createElement("span");
  actPill.className = "meta-pill num";
  if (activity.title) actPill.title = activity.title;
  actPill.innerHTML = `${svgIcon("clock", 13)}<span>${escapeHTML(activity.label)}</span>`;
  meta.append(actPill);

  body.append(top, meta);

  const chevron = document.createElement("span");
  chevron.className = "task-chevron";
  chevron.setAttribute("aria-hidden", "true");
  chevron.innerHTML = svgIcon("chevron", 15);

  btn.append(body, chevron);
  btn.addEventListener("click", () => openDetail(row.id, btn));
  return btn;
}

function renderTaskList() {
  const box = $("task-rows");
  box.textContent = "";

  const activeCount = state.tasks.filter((r) => ["doing", "review", "rework"].includes(r.status)).length;
  $("task-list-sub").textContent = fmt(t("taskListSub"), {
    active: activeCount,
    total: state.tasks.length,
  });

  const filterBar = $("task-filter-bar");
  if (state.statusFilter) {
    filterBar.hidden = false;
    $("task-filter-label").textContent = fmt(t("taskFilterLabel"), {
      status: t(`summary.${state.statusFilter}`),
    });
  } else {
    filterBar.hidden = true;
  }

  if (!state.tasks.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = t("taskEmpty");
    box.append(empty);
    return;
  }

  if (state.statusFilter) {
    const matched = state.tasks
      .filter((row) => row.status === state.statusFilter)
      .sort((a, b) => String(a.id).localeCompare(String(b.id)));
    if (!matched.length) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = fmt(t("taskFilterEmpty"), {
        status: t(`summary.${state.statusFilter}`),
      });
      box.append(empty);
      return;
    }
    for (const row of matched) box.append(taskCard(row));
    return;
  }

  const unfinished = state.tasks
    .filter((row) => !["done", "dropped"].includes(row.status))
    .sort((a, b) =>
      (STATUS_RANK[a.status] ?? 9) - (STATUS_RANK[b.status] ?? 9) ||
      String(a.id).localeCompare(String(b.id)));
  const finished = state.tasks
    .filter((row) => ["done", "dropped"].includes(row.status))
    .sort((a, b) => String(b.id).localeCompare(String(a.id)));

  for (const row of unfinished) box.append(taskCard(row));

  if (finished.length) {
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "group-toggle-btn";
    toggle.setAttribute("aria-expanded", String(state.showCompleted));
    toggle.textContent =
      (state.showCompleted ? "▾ " : "▸ ") +
      fmt(t("completedToggle"), { count: finished.length });
    toggle.addEventListener("click", () => {
      state.showCompleted = !state.showCompleted;
      renderTaskList();
    });
    box.append(toggle);
    if (state.showCompleted) {
      for (const row of finished) box.append(taskCard(row));
    }
  }
}

/* ----------------------------------------------------------- task detail */

function updateSelectionHighlight(id) {
  state.selected = id;
  document.querySelectorAll("#task-rows [data-id]").forEach((el) => {
    el.classList.toggle("selected", el.dataset.id === id);
  });
}

function openDetail(id, triggerEl) {
  state.lastFocus = triggerEl || document.activeElement;
  state.lastFocusId = id;
  updateSelectionHighlight(id);
  renderDetail(id, { preserveFocus: false });
}

async function renderDetail(id, options) {
  const preserveFocus = Boolean(options && options.preserveFocus);
  try {
    state.detail = await fetchJSON(`/api/v1/tasks/${encodeURIComponent(id)}`);
  } catch (error) {
    showError(error);
    return;
  }

  const detail = state.detail;
  const row = state.tasks.find((item) => item.id === detail.id) || {};
  const overlay = $("detail-sec");
  overlay.hidden = false;
  document.body.style.overflow = "hidden";

  $("detail-id-badge").textContent = detail.id;
  const statusSlot = $("detail-status-slot");
  statusSlot.textContent = "";
  statusSlot.append(statusBadge(detail.status));
  $("detail-heading").textContent = detail.title;
  $("copy-result").textContent = "";

  const sections = [];

  // Stale alert inside detail if stale
  if (row.stale) {
    const idleText = row.idle_seconds != null
      ? fmt(t("stale.idle"), { duration: formatDuration(row.idle_seconds) })
      : "";
    sections.push(
      `<div class="detail-stale-box">` +
        `<span aria-hidden="true">${svgIcon("warn", 15)}</span>` +
        `<div><strong>${escapeHTML(t("detailSections.staleNotice"))}</strong> · ` +
        `${escapeHTML(localizeStaleReason(row.stale_reason))}` +
        (idleText ? ` <span class="num">(${escapeHTML(idleText)})</span>` : "") +
        `</div>` +
      `</div>`
    );
  }

  // Meta grid: Agent, Branch, Latest activity
  const activity = relativeTimeLabel(row);
  const branchText = detail.branch || t("taskMeta.noBranch");
  sections.push(
    `<div class="detail-meta-grid">` +
      `<div class="detail-meta-tile">` +
        `<span class="detail-meta-label">${escapeHTML(t("detailSections.agent"))}</span>` +
        `<span class="detail-meta-value">${escapeHTML(detail.agent || t("taskMeta.noAgent"))}</span>` +
      `</div>` +
      `<div class="detail-meta-tile">` +
        `<span class="detail-meta-label">${escapeHTML(t("detailSections.branch"))}</span>` +
        `<span class="detail-meta-value" title="${escapeHTML(branchText)}">${escapeHTML(branchText)}</span>` +
      `</div>` +
      `<div class="detail-meta-tile">` +
        `<span class="detail-meta-label">${escapeHTML(t("detailSections.activity"))}</span>` +
        `<span class="detail-meta-value num" title="${escapeHTML(activity.title)}">${escapeHTML(activity.label)}</span>` +
      `</div>` +
    `</div>`
  );

  // Evidence chips
  const chips = [];
  const scope = detail.scope || { denied: [], outside: [], uncommitted: [] };
  const scopeCount = scope.denied.length + scope.outside.length;
  chips.push([
    "scope", scopeCount ? "bad" : "ok",
    scopeCount ? fmt(t("chips.scopeBad"), { count: scopeCount }) : t("chips.scopeOk"),
  ]);
  const test = detail.test || {};
  if (test.result === "ok") {
    chips.push(["test", "ok", t("chips.testOk")]);
  } else if (test.last_run && test.last_run.exit_code != null) {
    chips.push(["test", "bad", fmt(t("chips.testBad"), { code: test.last_run.exit_code })]);
  } else {
    chips.push(["test", "warn", t("chips.testNone")]);
  }
  const mergeBad = (detail.blockers || []).some((item) => item.code === "merge_conflict");
  chips.push([
    "conflict", mergeBad ? "bad" : "ok",
    mergeBad ? t("chips.conflictBad") : t("chips.conflictOk"),
  ]);
  const uncommitted = scope.uncommitted || [];
  chips.push([
    "dirty", uncommitted.length ? "bad" : "ok",
    uncommitted.length
      ? fmt(t("chips.dirtyBad"), { count: uncommitted.length })
      : t("chips.dirtyOk"),
  ]);
  const totals = (detail.diffstat || {}).totals;
  if (totals) {
    chips.push([
      "diffstat", "",
      fmt(t("chips.diffstatValue"), {
        files: totals.files, ins: totals.insertions, del: totals.deletions,
      }),
    ]);
  }
  const blockers = detail.blockers || [];
  chips.push([
    "blockers", blockers.length ? "bad" : "ok",
    blockers.length
      ? blockers.map((item) => `[${item.code}] ${item.message}`).join("; ")
      : t("chips.none"),
  ]);
  const usage = detail.usage || {};
  if (usage.sessions) {
    const parts = [];
    if (usage.total != null) parts.push(`total ${fmtTokens(usage.total)}`);
    for (const key of ["input", "output", "cache_read", "cache_write"]) {
      if (usage[key] != null) parts.push(`${key} ${fmtTokens(usage[key])}`);
    }
    parts.push(fmt(t("chips.usageSessions"), { count: usage.sessions }));
    if (usage.missing) {
      parts.push(fmt(t("chips.usageMissing"), { count: usage.missing }));
    }
    chips.push(["usage", "", parts.join(" · ")]);
  }
  const warnings = detail.warnings || [];
  if (warnings.length) {
    chips.push(["warnings", "warn", warnings.map((item) => item.message).join("; ")]);
  }
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("evidence"))}</h3>` +
      `<div class="chips">` +
        chips.map(([key, cls, text]) =>
          `<span class="chip ${cls}"><span class="chip-dot" aria-hidden="true"></span><b>${escapeHTML(t(`chips.${key}`))}</b><span class="num">${escapeHTML(text)}</span></span>`
        ).join("") +
      `</div>` +
    `</div>`
  );

  // Scope paths (allow & deny)
  const allowPaths = Array.isArray(detail.allow) ? detail.allow : [];
  const denyPaths = Array.isArray(detail.deny) ? detail.deny : [];
  const allowHTML = allowPaths.length
    ? allowPaths.map((p) => `<span class="path-pill">${escapeHTML(p)}</span>`).join("")
    : `<span class="muted">${escapeHTML(t("detailSections.allowAll"))}</span>`;
  const denyHTML = denyPaths.length
    ? denyPaths.map((p) => `<span class="path-pill is-deny">${escapeHTML(p)}</span>`).join("")
    : `<span class="muted">${escapeHTML(t("detailSections.none"))}</span>`;
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("detailSections.paths"))}</h3>` +
      `<div class="path-group">` +
        `<div class="path-row"><span class="path-kind">${escapeHTML(t("detailSections.allow"))}</span><span class="path-pills">${allowHTML}</span></div>` +
        `<div class="path-row"><span class="path-kind">${escapeHTML(t("detailSections.deny"))}</span><span class="path-pills">${denyHTML}</span></div>` +
      `</div>` +
    `</div>`
  );

  // Linked session activity (respects --redact because redacted sessions have last_message: null)
  const allSessions = (state.sessions && state.sessions.sessions) || [];
  const taskSessions = allSessions.filter((item) => item.task === detail.id);
  const actPoints = [];
  if (row.file_activity_at) {
    actPoints.push(`${t("detailSections.fileActivity")}: ${localDateTime(row.file_activity_at)}`);
  }
  if (row.session_activity_at) {
    actPoints.push(`${t("detailSections.sessionActivity")}: ${localDateTime(row.session_activity_at)}`);
  }
  let sessionsInner = "";
  if (actPoints.length) {
    sessionsInner += `<div class="detail-activity-strip num">${actPoints.map(escapeHTML).join(" · ")}</div>`;
  }
  if (taskSessions.length) {
    sessionsInner += taskSessions.map((sess) => {
      const msg = sess.last_message
        ? `<p class="detail-session-msg">${escapeHTML(sess.last_message)}</p>`
        : "";
      return (
        `<div class="detail-session-card">` +
          `<div class="detail-session-top">` +
            `<span class="session-adapter">${escapeHTML(sess.adapter)}</span>` +
            `<span class="session-state state-${escapeHTML(sess.state)}">${svgIcon(sess.state, 12)}<span>${escapeHTML(t(`states.${sess.state}`))}</span></span>` +
            `<span class="muted">${escapeHTML(sess.model || "—")}</span>` +
            `<span class="muted num">${escapeHTML(localTime(sess.last_active_at))}</span>` +
          `</div>` +
          msg +
        `</div>`
      );
    }).join("");
  } else {
    sessionsInner += `<p class="muted">${escapeHTML(t("detailSections.sessionsEmpty"))}</p>`;
  }
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("detailSections.sessions"))}</h3>` +
      `<div class="detail-sessions">${sessionsInner}</div>` +
    `</div>`
  );

  // Task sheet body
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("detailSections.body"))}</h3>` +
      `<div class="sheet-body">${renderMarkdownSafe(detail.body)}</div>` +
    `</div>`
  );

  // Acceptance checklist
  const acceptance = detail.acceptance || [];
  if (acceptance.length) {
    sections.push(
      `<div class="detail-section">` +
        `<h3 class="detail-section-title">${escapeHTML(t("acceptance"))}</h3>` +
        `<ul class="acceptance">` +
          acceptance.map((item) =>
            `<li><span class="acceptance-box ${item.checked ? "checked" : ""}" aria-hidden="true">${item.checked ? svgIcon("check", 12) : ""}</span><span>${escapeHTML(item.text)}</span></li>`
          ).join("") +
        `</ul>` +
      `</div>`
    );
  }

  // Status history
  const statusHistory = (detail.activity && detail.activity.status_history) || [];
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("history"))}</h3>` +
      (statusHistory.length
        ? `<ul class="history">` +
            statusHistory.map((item) =>
              `<li><span class="history-time num">${escapeHTML(item.time_local || "")}</span><span>${escapeHTML(item.text || "")}</span></li>`
            ).join("") +
          `</ul>`
        : `<p class="muted">${escapeHTML(t("historyEmpty"))}</p>`) +
    `</div>`
  );

  $("detail").innerHTML = sections.join("");

  if (!preserveFocus) {
    $("detail-close").focus();
  }
}

async function copyHandoff() {
  const id = state.detail && state.detail.id;
  if (!id) return;
  const result = $("copy-result");
  try {
    const payload = await fetchJSON(`/api/v1/tasks/${encodeURIComponent(id)}/prompt`);
    await navigator.clipboard.writeText(payload.text);
    result.textContent = t("copied");
  } catch (error) {
    result.textContent = fmt(t("copyFailed"), { error });
  }
}

function closeDetail() {
  const overlay = $("detail-sec");
  if (overlay.hidden) return;
  overlay.hidden = true;
  document.body.style.overflow = "";
  $("detail").textContent = "";
  state.detail = null;

  // Restore focus to the exact trigger element (or re-rendered task card by id)
  let target = state.lastFocus;
  if (!target || !document.contains(target)) {
    if (state.lastFocusId) {
      target = document.querySelector(`#task-rows [data-id="${CSS.escape(state.lastFocusId)}"]`);
    }
  }
  state.lastFocus = null;
  if (target && typeof target.focus === "function") {
    target.focus();
  }
}

/* --------------------------------------------------------------- budgets */

function budgetScope(entry, scope) {
  const isDay = scope === "day";
  const limit = isDay ? entry.tokens_per_day : entry.tokens_per_week;
  if (limit == null) return "";
  const used = isDay ? entry.used_today : entry.used_week;
  const ratio = isDay ? entry.day_ratio : entry.week_ratio;
  const status = isDay ? entry.day_status : entry.week_status;
  const label = t(`budget.${scope}`);
  if (used == null) {
    return `<span class="budget-scope"><span>${escapeHTML(label)}</span> ` +
      `<span class="num">${escapeHTML(fmt(t("budget.noData"), { limit: fmtTokens(limit) }))}</span> ` +
      `<span class="budget-status status-${status}">${escapeHTML(t("budget.noDataStatus"))}</span></span>`;
  }
  const percent = ratio == null ? "?" : Math.round(ratio * 100);
  const width = Math.min(100, Math.max(0, ratio == null ? 0 : ratio * 100));
  return `<span class="budget-scope"><span>${escapeHTML(label)}</span> ` +
    `<span class="budget-bar"><span class="budget-fill status-${status}" style="width:${width}%"></span></span>` +
    `<span class="num">${escapeHTML(fmt(t("budget.of"), {
      used: fmtTokens(used), limit: fmtTokens(limit), percent,
    }))}</span>` +
    `<span class="budget-status status-${status}">${escapeHTML(t(`budget.${status}`))}</span></span>`;
}

function renderBudgets(entries) {
  const section = $("budget-sec");
  const panel = $("budget-panel");
  panel.textContent = "";
  if (!entries || !entries.length) {
    section.hidden = true;
    return;
  }
  section.hidden = false;
  $("budget-heading").textContent = t("budget.heading");
  for (const entry of entries) {
    const row = document.createElement("div");
    row.className = "budget-row";
    const name = document.createElement("span");
    name.className = "budget-agent";
    name.textContent = entry.agent;
    const scopes = document.createElement("span");
    scopes.className = "budget-scopes";
    scopes.innerHTML = budgetScope(entry, "day") + budgetScope(entry, "week");
    row.append(name, scopes);
    panel.append(row);
  }
}

/* -------------------------------------------------------------- swimlanes */

function rangeStart(range) {
  if (range && range.from) {
    const [year, month, day] = range.from.split("-").map(Number);
    return new Date(year, month - 1, day);
  }
  const now = new Date();
  return new Date(now.getFullYear(), now.getMonth(), now.getDate());
}

function rangeEnd(range, start) {
  if (range && range.to) {
    const [year, month, day] = range.to.split("-").map(Number);
    return new Date(year, month - 1, day + 1);
  }
  return new Date(start.getTime() + 86400000);
}

function renderObserveLanes() {
  const box = $("swimlanes");
  box.textContent = "";
  $("swimlanes-heading").textContent = t("observeLanes");
  const sessions = (state.sessions && state.sessions.sessions) || [];
  if (!sessions.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = t("lanesEmpty");
    box.append(empty);
    return;
  }
  const now = new Date();
  const start = new Date(now.getTime() - 24 * 3600 * 1000);
  const span = 24 * 3600 * 1000;
  const byAdapter = new Map();
  for (const session of sessions) {
    const started = session.started_at ? new Date(session.started_at) : null;
    const last = session.last_active_at ? new Date(session.last_active_at) : null;
    if (!started && !last) continue;
    if (!byAdapter.has(session.adapter)) byAdapter.set(session.adapter, []);
    byAdapter.get(session.adapter).push({ ...session, started, last });
  }
  for (const [adapter, items] of [...byAdapter.entries()].sort()) {
    const lane = document.createElement("div");
    lane.className = "lane";
    const head = document.createElement("div");
    head.className = "lane-head";
    head.innerHTML =
      `<span class="lane-agent">${escapeHTML(adapter)}</span>` +
      `<span class="muted num">${fmt(t("laneEvents"), { count: items.length })}</span>`;
    lane.append(head);
    for (const item of items) {
      const row = document.createElement("div");
      row.className = "lane-row";
      const label = document.createElement("span");
      label.className = "lane-task num";
      label.textContent = String(item.id).slice(-6);
      const track = document.createElement("div");
      track.className = "lane-track";
      const from = item.started && item.started > start ? item.started : start;
      const to = item.last || now;
      const left = Math.max(0, (from - start) / span * 100);
      const width = Math.min(100 - left, (to - from) / span * 100);
      if (width > 0) {
        const segment = document.createElement("div");
        segment.className = "seg";
        segment.dataset.kind = "doing";
        const detail = `${adapter} · ${t(`states.${item.state}`)} · ${item.model || "—"} · ${localTime(item.started_at)}–${localTime(item.last_active_at)} · ${item.cwd || ""}`;
        segment.textContent = t(`states.${item.state}`);
        segment.title = detail;
        segment.setAttribute("aria-label", detail);
        segment.style.left = `${left}%`;
        segment.style.width = `${Math.max(width, 0.8)}%`;
        track.append(segment);
      }
      row.append(label, track);
      lane.append(row);
    }
    box.append(lane);
  }
  const scale = document.createElement("div");
  scale.className = "lane-scale num";
  scale.textContent = fmt(t("laneScale"), {
    start: start.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
    end: now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
  });
  box.append(scale);
}

function renderSwimlanes() {
  const box = $("swimlanes");
  box.textContent = "";
  const events = state.events || [];
  const heading = $("swimlanes-heading");
  const range = state.eventsRange;
  const days = range && range.days ? range.days : 1;

  if (!events.length) {
    heading.textContent = t("swimlanes");
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = t("lanesEmpty");
    box.append(empty);
    return;
  }

  const start = rangeStart(range);
  const end = rangeEnd(range, start);
  const span = Math.max(1, end.getTime() - start.getTime());
  const startLabel = start.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  const endLabel = new Date(end.getTime() - 86400000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  heading.textContent = days > 1
    ? t("swimlanes7", { from: startLabel, to: endLabel, days })
    : t("swimlanes");

  const byAgent = new Map();
  for (const event of events) {
    const ts = event.timestamp ? new Date(event.timestamp) : null;
    if (!ts || Number.isNaN(ts.getTime())) continue;
    if (!byAgent.has(event.agent)) byAgent.set(event.agent, []);
    byAgent.get(event.agent).push({ ...event, ts });
  }

  for (const [agent, agentEvents] of [...byAgent.entries()].sort()) {
    const lane = document.createElement("div");
    lane.className = "lane";
    const head = document.createElement("div");
    head.className = "lane-head";
    head.innerHTML =
      `<span class="lane-agent">${escapeHTML(agent)}</span>` +
      `<span class="muted num">${fmt(t("laneEvents"), { count: agentEvents.length })}</span>`;
    lane.append(head);

    const byTask = new Map();
    for (const event of agentEvents) {
      if (!byTask.has(event.task)) byTask.set(event.task, []);
      byTask.get(event.task).push(event);
    }
    for (const [taskId, taskEvents] of byTask) {
      taskEvents.sort((a, b) => a.ts - b.ts);
      const row = document.createElement("div");
      row.className = "lane-row";
      const label = document.createElement("span");
      label.className = "lane-task num";
      label.textContent = taskId;
      label.title = taskEvents[0].title || "";
      const track = document.createElement("div");
      track.className = "lane-track";
      for (let index = 0; index < taskEvents.length; index += 1) {
        const event = taskEvents[index];
        const next = taskEvents[index + 1];
        const from = event.ts;
        const to = next ? next.ts : new Date();
        if (to <= from) continue;
        const left = Math.max(0, (from - start) / span * 100);
        const width = Math.min(100 - left, (to - from) / span * 100);
        if (width <= 0) continue;
        const segment = document.createElement("div");
        segment.className = "seg";
        segment.dataset.kind = event.kind === "status" ? (event.to || "doing") : event.kind;
        const statusIcon = event.kind === "status"
          ? (STATUS_SHORT_SYMBOL[event.to] || "")
          : "";
        const labelText = event.kind === "status"
          ? `${statusIcon} ${t(`summary.${event.to}`)}`
          : t(`eventsShort.${event.kind}`,
              { code: event.exit_code == null ? "?" : event.exit_code });
        if (event.kind === "note") {
          segment.textContent = "·";
          segment.dataset.icon = "·";
          const detail = `${taskId} ${t("eventsShort.note")} · ${event.by || "—"} · ${localTime(event.timestamp)} · ${event.note || event.text || ""}`;
          segment.title = detail;
          segment.setAttribute("aria-label", detail);
        } else {
          segment.textContent = `${labelText} ${localTime(event.timestamp)}`;
          segment.dataset.icon = statusIcon || "·";
          segment.title = `${taskId} ${event.title || ""} ${event.text || ""}`;
          segment.setAttribute(
            "aria-label",
            `${taskId} ${labelText} ${localTime(event.timestamp)} ${event.title || ""}`
          );
        }
        segment.style.left = `${left}%`;
        segment.style.width = `${Math.max(width, 0.8)}%`;
        track.append(segment);
      }
      row.append(label, track);
      lane.append(row);
    }
    box.append(lane);
  }

  const scale = document.createElement("div");
  scale.className = "lane-scale num";
  if (days > 1) {
    scale.textContent = fmt(t("laneRange"), { from: startLabel, to: endLabel, days });
    box.append(scale);
  } else {
    const stamps = events
      .map((event) => (event.timestamp ? new Date(event.timestamp) : null))
      .filter((date) => date && !Number.isNaN(date.getTime()))
      .sort((a, b) => a - b);
    if (stamps.length) {
      scale.textContent = fmt(t("laneScale"), {
        start: stamps[0].toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
        end: stamps[stamps.length - 1].toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
      });
      box.append(scale);
    }
  }

  box.querySelectorAll(".seg").forEach((segment) => {
    if (segment.offsetWidth < 68) {
      segment.classList.add("narrow");
      segment.textContent = segment.dataset.icon || "";
    }
  });
}

/* --------------------------------------------------------------- sessions */

function sessionGroups() {
  const payload = state.sessions;
  const rows = (payload && payload.sessions) || [];
  const repoRoot = (state.overview && state.overview.repo_root) || "";
  const groups = new Map();
  for (const row of rows) {
    const cwd = row.cwd || "";
    const key = cwd || "?";
    if (!groups.has(key)) {
      groups.set(key, {
        cwd,
        name: cwd ? cwd.split(/[\\/]+/).filter(Boolean).pop() : "",
        current: cwd === repoRoot || (repoRoot && cwd.startsWith(repoRoot + "/")),
        lastActive: 0,
        rows: [],
      });
    }
    const group = groups.get(key);
    group.rows.push(row);
    const stamp = row.last_active_at ? new Date(row.last_active_at).getTime() : 0;
    group.lastActive = Math.max(group.lastActive, stamp || 0);
  }
  return [...groups.values()].sort(
    (a, b) => Number(b.current) - Number(a.current) || b.lastActive - a.lastActive
  );
}

function renderSessions() {
  const section = $("sessions-sec");
  const box = $("sessions");
  box.textContent = "";
  const payload = state.sessions;
  const rows = (payload && payload.sessions) || [];
  if (!rows.length) {
    section.hidden = true;
    return;
  }
  section.hidden = false;
  const quietFree = t("taskMeta.freeSession");
  const knownTasks = new Set(state.tasks.map((item) => item.id));

  for (const group of sessionGroups()) {
    const block = document.createElement("div");
    block.className = "session-group";
    const header = document.createElement("div");
    header.className = "session-group-head";

    const titleWrap = document.createElement("span");
    titleWrap.className = "session-group-title";
    const title = document.createElement("span");
    title.className = "session-group-name";
    title.textContent = group.name || t("unknownProject");
    titleWrap.append(title);
    if (group.current) {
      const badge = document.createElement("span");
      badge.className = "repo-badge";
      badge.textContent = t("currentProject");
      titleWrap.append(badge);
    }

    const path = document.createElement("span");
    path.className = "session-path";
    path.textContent = displayCwd(group.cwd);
    path.title = group.cwd || "";
    header.append(titleWrap, path);
    block.append(header);

    for (const row of group.rows) {
      const line = document.createElement("div");
      line.className = "session-row";

      const adapterEl = document.createElement("span");
      adapterEl.className = "session-adapter";
      adapterEl.textContent = row.adapter;

      const stateEl = document.createElement("span");
      stateEl.className = `session-state state-${row.state}`;
      stateEl.innerHTML = `${svgIcon(row.state, 12)}<span>${escapeHTML(t(`states.${row.state}`))}</span>`;

      let taskEl;
      if (row.task && knownTasks.has(row.task) && !state.observe) {
        taskEl = document.createElement("button");
        taskEl.type = "button";
        taskEl.className = "session-task-btn num";
        taskEl.textContent = row.task;
        taskEl.addEventListener("click", () => openDetail(row.task, taskEl));
      } else if (row.task) {
        taskEl = document.createElement("span");
        taskEl.className = "session-task num";
        taskEl.textContent = row.task;
      } else {
        taskEl = document.createElement("span");
        taskEl.className = "session-task empty";
        taskEl.title = quietFree;
        taskEl.textContent = "—";
      }

      const modelEl = document.createElement("span");
      modelEl.className = "session-model";
      modelEl.title = row.model || "";
      modelEl.textContent = row.model || "—";

      const timeEl = document.createElement("span");
      timeEl.className = "session-time num";
      timeEl.textContent = localTime(row.last_active_at);

      line.append(adapterEl, stateEl, taskEl, modelEl, timeEl);
      block.append(line);
    }
    box.append(block);
  }
}

/* --------------------------------------------------------------- keyboard */

function trapDetailFocus(event) {
  const panel = document.querySelector("#detail-sec .detail-panel");
  if (!panel) return;
  const focusables = [...panel.querySelectorAll(
    'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
  )].filter((el) => el.offsetParent !== null);
  if (!focusables.length) return;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

function onKeyDown(event) {
  if (event.target && ["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName)) return;

  const detailOpen = !$("detail-sec").hidden;
  if (detailOpen) {
    if (event.key === "Escape") {
      event.preventDefault();
      closeDetail();
      return;
    }
    if (event.key === "Tab") {
      trapDetailFocus(event);
      return;
    }
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "c" || event.key === "C") {
      event.preventDefault();
      copyHandoff();
      return;
    }
    if (event.key === "t" || event.key === "T") {
      event.preventDefault();
      cycleTheme();
      return;
    }
    return;
  }

  if (event.metaKey || event.ctrlKey || event.altKey) return;

  if (event.key === "t" || event.key === "T") {
    cycleTheme();
    return;
  }

  const rows = [...document.querySelectorAll("#task-rows [data-id]")];
  if (!rows.length) return;
  const index = rows.findIndex((el) => el.dataset.id === state.selected);

  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const next = index < 0 ? 0
      : Math.min(rows.length - 1, Math.max(0, index + (event.key === "ArrowDown" ? 1 : -1)));
    updateSelectionHighlight(rows[next].dataset.id);
    rows[next].focus();
  } else if (event.key === "Enter" && index >= 0 && document.activeElement === document.body) {
    event.preventDefault();
    openDetail(rows[index].dataset.id, rows[index]);
  }
}

function showError(error) {
  $("status-line").innerHTML =
    `<span class="error">${escapeHTML(String(error && error.message || error))}</span>`;
}

/* ------------------------------------------------------------------- main */

async function main() {
  applyUrlOverrides();
  applyTheme();
  await loadTexts();
  $("theme-toggle").addEventListener("click", cycleTheme);
  $("lang-toggle").addEventListener("click", () => {
    localStorage.setItem("atb-lang", state.lang === "zh" ? "en" : "zh");
    loadTexts().then(() => {
      renderAll();
      if (!state.observe && state.detail && !$("detail-sec").hidden) {
        renderDetail(state.detail.id, { preserveFocus: true });
      }
    }).catch(showError);
  });
  $("task-filter-clear").addEventListener("click", () => {
    state.statusFilter = null;
    renderSummary();
    renderTaskList();
  });
  $("detail-close").addEventListener("click", closeDetail);
  $("detail-backdrop").addEventListener("click", closeDetail);
  $("copy-handoff").addEventListener("click", copyHandoff);
  document.addEventListener("keydown", onKeyDown);
  await fetchAll();
  // ?live=0 turns off the SSE stream (screenshots, static previews)
  const live = new URLSearchParams(location.search).get("live") !== "0";
  if (live) startStream();
}

main().catch(showError);
