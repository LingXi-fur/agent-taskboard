/* atb console — vanilla JS, no build step, no network beyond localhost. */
"use strict";

const state = {
  lang: null,
  localeToken: 0,
  texts: {},
  tasks: [],
  conflicts: { conflicts: [], mergeable: [], drift: [] },
  overview: null,
  workspace: null,
  activeRepo: null,
  fetchGen: 0,
  templatesGen: 0,
  readOnly: true,
  demo: false,
  actionToken: "",
  sessions: null,
  sessionsLoading: false,
  sessionsToken: null,
  stats: null,
  templates: [],
  selectedTemplateName: null,
  events: [],
  eventsRange: null,
  selected: null,
  focusedTaskId: null,
  detail: null,
  detailRepo: null,
  detailRequest: 0,
  createIssue: null,
  createIssueAutoTitle: null,
  createIssueBusy: false,
  createIssueToken: null,
  diffCache: {},
  diffOpenFiles: new Set(),
  editOpen: false,
  runLogExpanded: false,
  runLogText: null,
  runners: null,
  runnersRepo: null,
  runnersLoading: null,
  runLogData: null,
  runLogFetchToken: null,
  runPreview: null,
  runToken: null,
  runBusy: null, // "preview" | "run" | "cancel" | null
  runPollTimer: null,
  runPollTaskId: null,
  runPollToken: null,
  cmdkItems: [],
  cmdkIndex: 0,
  statusFilter: null,
  agentFilter: null,
  quickFilter: null, // "stale" | "ready" | null
  searchQuery: "",
  viewMode: "list", // "list" | "board" | "table"
  showCompleted: false,
  lastFocus: null,
  lastFocusId: null,
  stream: null,
  liveState: null,
  lastSync: null,
  syncBatch: null,
  syncRetry: null,
  reconnectTimer: null,
  reconcileTimer: null,
  suspended: false,
  lowResource: Boolean(document.querySelector('meta[name="atb-low-resource"]')),
  panelTimes: new Map(),
  progress: null,
  noteUpdates: false,
  noteRead: null,
  noteRevision: 0,
  repoVersion: 0,
  panels: new Map(),
  timelineVisible: !("IntersectionObserver" in window),
  detailRefresh: null,
  actionBusy: false,
  batchBusy: false,
  batchDone: null,
  dragTask: null,
  dragJustEnded: false,
  dndModal: null,
  dndModalToken: null,
  dndReturnFocus: null,
  dndReturnTaskId: null,
  standupWindow: "24h",
  standupData: null,
  standupLoading: false,
  standupToken: null,
  standupReturnFocus: null,
  radarFetchToken: 0,
  handoffFetchToken: 0,
  radarReturnFocus: null,
  radarWrites: new Map(),
  doctorFetchToken: 0,
  mcpConfigFetchToken: 0,
  doctorReturnFocus: null,
  mcpClient: "claude",
  archiveData: null,
  archiveLoading: false,
  archiveBusy: false,
  archiveToken: null,
  archiveReturnFocus: null,
  prTaskId: null,
  prLang: null,
  prData: null,
  prLoading: false,
  prToken: null,
  prReturnFocus: null,
  themes: ["dark", "light", "auto", "contrast"],
};

const AGENT_PRESETS = ["claude", "codex", "opencode", "gemini", "cursor", "antigravity"];
const STANDUP_WINDOWS = ["12h", "24h", "3d", "7d"];
const MCP_CLIENTS = ["claude", "codex", "cursor", "opencode", "opencode-v1", "antigravity"];
const KANBAN_STATUSES = ["todo", "doing", "review", "rework", "done"];
const ALLOWED_KANBAN_TRANSITIONS = {
  todo: { doing: "start" },
  rework: { doing: "start", review: "review" },
  doing: { review: "review", rework: "rework" },
  review: { rework: "rework", done: "done" },
  done: {},
};
const RECENT_DONE_LIMIT = 6;
const RUN_POLL_INTERVAL_MS = 2500;
const EMPTY_BOARD_CLI_TIP = "atb new --from-issue 42 --agent claude";
let dragEndTimer = null;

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

function activeRepoKey() {
  return state.activeRepo || "";
}

function isStaleFetch(gen, repo, checkGen) {
  if (repo !== activeRepoKey()) return true;
  if (checkGen && gen !== state.fetchGen) return true;
  return false;
}

function diffCacheKey(taskId, filePath, repoOverride) {
  const repo = repoOverride !== undefined ? repoOverride : state.activeRepo;
  return `${repo || "__default__"}:${taskId}:${filePath}`;
}

function apiUrl(base, extraParams, repoOverride) {
  const params = new URLSearchParams(extraParams || {});
  const repo = repoOverride !== undefined ? repoOverride : state.activeRepo;
  if (repo) params.set("repo", repo);
  const qs = params.toString();
  return qs ? `${base}?${qs}` : base;
}

async function fetchJSON(url, signal, cache = "default") {
  const response = await fetch(url, { signal, cache });
  if (!response.ok) {
    let payload;
    try { payload = await response.json(); } catch (e) { /* ignore */ }
    const error = new Error(payload?.error || `${url} → ${response.status}`);
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return response.json();
}

async function postJSON(url, body, signal) {
  const headers = { "Content-Type": "application/json" };
  if (state.actionToken) headers["X-ATB-Token"] = state.actionToken;
  const response = await fetch(url, {
    method: "POST",
    headers, signal,
    body: JSON.stringify(body || {}),
  });
  let payload = {};
  try { payload = await response.json(); } catch (e) { /* ignore */ }
  if (!response.ok) {
    const err = new Error(payload.error || `${url} → ${response.status}`);
    err.payload = payload;
    err.status = response.status;
    throw err;
  }
  return payload;
}

function escapeHTML(text) {
  return String(text == null ? "" : text).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[ch]);
}

function prefersReducedMotion() {
  if (state.lowResource || document.hidden || document.body?.dataset.motion === "off") return true;
  if (document.documentElement.dataset.theme === "contrast") return true;
  return typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

const _motionTimers = new WeakMap();

/* NumberFlow-style per-digit rolling odometer keeping DOM textContent exact even mid-flight. */
function parseNumericParts(str) {
  const match = /^([+\-\u2212]?)(\d+)([^0-9]*)$/.exec(str);
  if (!match) return null;
  const sign = match[1] === "\u2212" ? "-" : match[1];
  return {
    sign: match[1],
    digits: match[2],
    suffix: match[3],
    value: Number(`${sign}${match[2]}`),
  };
}

function setAnimatedNumber(el, nextValue) {
  if (!el) return;
  const nextStr = String(nextValue == null ? "" : nextValue);
  const prevStr = el.dataset.nfValue;
  el.dataset.nfValue = nextStr;

  const prevTimer = _motionTimers.get(el);
  if (prevTimer) {
    clearTimeout(prevTimer);
    _motionTimers.delete(el);
  }

  if (prevStr == null || prevStr === nextStr || prefersReducedMotion()) {
    if (el.textContent !== nextStr) el.textContent = nextStr;
    return;
  }

  const prevParts = parseNumericParts(prevStr);
  const nextParts = parseNumericParts(nextStr);
  if (!prevParts || !nextParts || prevParts.suffix !== nextParts.suffix) {
    if (el.textContent !== nextStr) el.textContent = nextStr;
    return;
  }

  const goingUp = nextParts.value >= prevParts.value;
  const maxLen = Math.max(prevParts.digits.length, nextParts.digits.length);
  const paddedPrev = prevParts.digits.padStart(maxLen, " ");
  const paddedNext = nextParts.digits.padStart(maxLen, " ");
  const wrap = document.createElement("span");
  wrap.className = "nf-wrap";

  if (nextParts.sign) {
    const signSpan = document.createElement("span");
    signSpan.className = "nf-static";
    signSpan.textContent = nextParts.sign;
    wrap.append(signSpan);
  }

  let animatedAny = false;
  for (let i = 0; i < maxLen; i += 1) {
    const chNext = paddedNext[i];
    const chPrev = paddedPrev[i];
    if (chNext === " ") continue;
    if (chPrev === chNext) {
      const span = document.createElement("span");
      span.className = "nf-static";
      span.textContent = chNext;
      wrap.append(span);
      continue;
    }
    animatedAny = true;
    const slot = document.createElement("span");
    slot.className = "nf-slot";
    const digit = document.createElement("span");
    digit.className = "nf-digit " + (goingUp ? "is-roll-up" : "is-roll-down");
    digit.dataset.prev = chPrev >= "0" && chPrev <= "9" ? chPrev : (goingUp ? "0" : " ");
    digit.textContent = chNext;
    slot.append(digit);
    wrap.append(slot);
  }

  if (nextParts.suffix) {
    const suffixSpan = document.createElement("span");
    suffixSpan.className = "nf-static";
    suffixSpan.textContent = nextParts.suffix;
    wrap.append(suffixSpan);
  }

  if (!animatedAny) {
    if (el.textContent !== nextStr) el.textContent = nextStr;
    return;
  }

  el.textContent = "";
  el.append(wrap);
  const timer = setTimeout(() => {
    _motionTimers.delete(el);
    if (el.isConnected && el.dataset.nfValue === nextStr) {
      el.textContent = nextStr;
    }
  }, 450);
  _motionTimers.set(el, timer);
}

/* Motion-style shared-element sliding indicator for .segmented controls. */
function syncSegmentedThumb(container, instant) {
  // Only the board view group has a selection lens managed by BoardUI.
  if (!container || !container.isConnected || container.id === "view-modes") return;
  const active = container.querySelector('.seg-btn[aria-pressed="true"], .seg-btn[aria-selected="true"]');
  if (!active || active.offsetWidth <= 0) {
    container.classList.remove("has-seg-thumb");
    return;
  }
  let thumb = container.querySelector(":scope > .seg-thumb");
  if (!thumb) {
    thumb = document.createElement("span");
    thumb.className = "seg-thumb";
    thumb.setAttribute("aria-hidden", "true");
    container.prepend(thumb);
  }
  const x = active.offsetLeft;
  const w = active.offsetWidth;
  if (instant || prefersReducedMotion() || !container.classList.contains("has-seg-thumb")) {
    thumb.style.transition = "none";
    container.style.setProperty("--seg-x", `${x}px`);
    container.style.setProperty("--seg-w", `${w}px`);
    container.classList.add("has-seg-thumb");
    void thumb.offsetWidth;
    thumb.style.transition = "";
  } else {
    container.style.setProperty("--seg-x", `${x}px`);
    container.style.setProperty("--seg-w", `${w}px`);
    container.classList.add("has-seg-thumb");
  }
}

function syncAllSegmentedThumbs(instant) {
  document.querySelectorAll(".segmented").forEach((el) => {
    if (!el.closest("[hidden]")) syncSegmentedThumb(el, instant);
  });
}

// Split only short, visible text. A newer render owns the cleanup timer.
function animateSplitText(el, text) {
  if (!el) return;
  const prevTimer = _motionTimers.get(el);
  if (prevTimer) {
    clearTimeout(prevTimer);
    _motionTimers.delete(el);
  }
  const str = String(text == null ? "" : text);
  if (prefersReducedMotion() || !str || str.length > 48) {
    el.textContent = str;
    return;
  }
  const chars = Array.from(str);
  const step = Math.min(22, Math.max(10, Math.round(160 / Math.max(1, chars.length))));
  el.textContent = "";
  chars.forEach((ch, idx) => {
    const span = document.createElement("span");
    span.className = "rb-seg";
    span.style.setProperty("--rb-delay", `${idx * step}ms`);
    span.textContent = ch;
    el.append(span);
  });
  const totalMs = chars.length * step + 400;
  const timer = setTimeout(() => {
    _motionTimers.delete(el);
    if (el.isConnected) el.textContent = str;
  }, totalMs);
  _motionTimers.set(el, timer);
}

function showToast(message, kind) {
  BoardUI.toast(message, kind);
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
    digest: `<rect x="3" y="2.2" width="10" height="11.6" rx="1.6"/><path d="M5.5 5.5h5M5.5 8h5M5.5 10.5h3.2"/>`,
    archive: `<rect x="2.2" y="3" width="11.6" height="3" rx="1"/><path d="M3.4 6v6.2A1.3 1.3 0 0 0 4.7 13.5h6.6a1.3 1.3 0 0 0 1.3-1.3V6"/><path d="M6.4 9h3.2"/>`,
    checkAll: `<path d="M2.5 8.5 5 11l5-5.5"/><path d="M7.8 10.2 9.4 11.6 13.8 6.4"/>`,
    sync: `<path d="M13 6.2A5.2 5.2 0 0 0 4.2 4.6L3 5.8"/><path d="M3 3.2v2.6h2.6"/><path d="M3 9.8a5.2 5.2 0 0 0 8.8 1.6L13 10.2"/><path d="M13 12.8v-2.6h-2.6"/>`,
    restore: `<path d="M4.2 6.2A4.8 4.8 0 1 1 4.6 11"/><path d="M3.2 3.2v3.2h3.2"/>`,
    link: `<path d="M6.8 9.2 9.2 6.8"/><path d="M9.6 10.2 8.2 11.6a2.6 2.6 0 0 1-3.7-3.7l1.4-1.4"/><path d="M6.4 5.8 7.8 4.4a2.6 2.6 0 0 1 3.7 3.7l-1.4 1.4"/>`,
    plus: `<path d="M8 3.2v9.6M3.2 8h9.6"/>`,
    play: `<path d="M5 3.6 12.6 8 5 12.4V3.6Z" fill="currentColor" stroke="none"/>`,
    stop: `<rect x="4.2" y="4.2" width="7.6" height="7.6" rx="1.5" fill="currentColor" stroke="none"/>`,
    eye: `<path d="M1.8 8s2.3-4.2 6.2-4.2S14.2 8 14.2 8s-2.3 4.2-6.2 4.2S1.8 8 1.8 8Z"/><circle cx="8" cy="8" r="1.8"/>`,
    issue: `<circle cx="8" cy="8" r="5.5"/><circle cx="8" cy="8" r="1.4" fill="currentColor" stroke="none"/>`,
    board: `<rect x="2.4" y="2.8" width="4.8" height="4.8" rx="1.1"/><rect x="8.8" y="2.8" width="4.8" height="4.8" rx="1.1"/><rect x="2.4" y="9" width="4.8" height="4.2" rx="1.1"/><path d="M9.2 11.1h4.2"/>`,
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

function readActionToken() {
  const meta = document.querySelector('meta[name="atb-token"]');
  state.actionToken = meta ? String(meta.getAttribute("content") || "") : "";
}

// Keep URL overrides and explicit choices usable even in a storage-blocked tab.
const pagePreferences = new Map();
function readPreference(name) {
  if (pagePreferences.has(name)) return pagePreferences.get(name);
  try { return localStorage.getItem(`atb-${name}`); } catch { return null; }
}

function savePreference(name, value) {
  pagePreferences.set(name, value);
  let persisted = false;
  try {
    localStorage.setItem(`atb-${name}`, value);
    persisted = true;
  } catch { /* retain the in-page choice */ }
  const url = new URL(location.href);
  if (url.searchParams.get(name) === value || (persisted && !url.searchParams.has(name))) return;
  url.searchParams.set(name, value);
  try { history.replaceState(history.state, "", url); } catch { /* restricted history */ }
}

function applyUrlOverrides() {
  const params = new URLSearchParams(location.search);
  const theme = params.get("theme");
  if (state.themes.includes(theme)) {
    savePreference("theme", theme);
  }
  const lang = params.get("lang");
  if (["zh", "en"].includes(lang)) {
    savePreference("lang", lang);
  }
  const view = params.get("view");
  if (BoardUI.views.includes(view)) {
    state.viewMode = view;
    savePreference("view", view);
  } else {
    const savedView = readPreference("view");
    if (BoardUI.views.includes(savedView)) state.viewMode = savedView;
  }
  const repo = params.get("repo");
  if (repo) state.activeRepo = repo;
}

function detectLanguage() {
  const saved = readPreference("lang");
  if (saved === "en" || saved === "zh") return saved;
  return (navigator.language || "en").toLowerCase().startsWith("zh") ? "zh" : "en";
}

function getSavedTheme() {
  const saved = readPreference("theme");
  if (state.themes.includes(saved)) return saved;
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

function setTheme(theme) {
  if (!state.themes.includes(theme)) return;
  savePreference("theme", theme);
  document.documentElement.dataset.theme = theme;
  renderThemeLabel();
}

function cycleTheme() {
  const current = document.documentElement.dataset.theme || "dark";
  const idx = state.themes.indexOf(current);
  setTheme(state.themes[(idx + 1) % state.themes.length]);
}

function setViewMode(mode) {
  const previous = state.viewMode;
  state.viewMode = BoardUI.views.includes(mode) ? mode : "list";
  savePreference("view", state.viewMode);
  if (previous === state.viewMode) return;
  BoardUI.syncViews(true);
  renderTaskList();
  BoardUI.revealView();
  const list = $("task-list-sec");
  if (!list.hidden && window.matchMedia("(max-width: 720px)").matches) {
    list.scrollIntoView({ block: "start", behavior: BoardUI.canAnimate() ? "smooth" : "instant" });
  }
}

async function loadTexts(lang = detectLanguage()) {
  const token = ++state.localeToken;
  const texts = await fetchJSON(`/locales/${lang}.json`);
  if (token !== state.localeToken) return false;
  BoardUI.clearCopies();
  state.lang = lang;
  state.texts = texts;
  document.documentElement.lang = state.lang === "zh" ? "zh-CN" : "en";
  document.title = `${t("appTitle")} — ${t("taskList")}`;
  $("summary-heading").textContent = t("overview.heading");
  $("swimlanes-heading").textContent = t("swimlanes");
  $("sessions-heading").textContent = t("sessions");
  $("sessions-sub").textContent = t("sessionsSub");
  $("sessions-loading").textContent = t("sessionsLoading");
  $("task-list-heading").textContent = t("taskList");
  $("task-filter-clear").textContent = t("clearFilter");
  requestAnimationFrame(() => syncAllSegmentedThumbs(true));
  $("task-search").placeholder = t("toolbar.searchPlaceholder");
  $("detail-heading").textContent = t("detail");
  $("detail-close").title = `${t("close")} (Esc)`;
  $("detail-close").setAttribute("aria-label", t("close"));
  $("copy-handoff").innerHTML = `${svgIcon("copy", 15)}<span>${escapeHTML(t("copyHandoff"))}</span>`;
  $("copy-pr").innerHTML = `${svgIcon("branch", 15)}<span>${escapeHTML(t("copyPr"))}</span>`;
  $("copy-pr").title = `${t("copyPr")} (p)`;
  $("lbl-template").textContent = t("create.template");
  $("standup-btn").innerHTML = `${svgIcon("digest", 15)}<span>${escapeHTML(t("standup.button"))}</span>`;
  $("standup-btn").title = t("standup.tooltip");
  $("radar-btn").querySelector("span").textContent = radarText("button");
  $("radar-btn").title = `${radarText("heading")} (r)`;
  $("conflicts-radar-btn").textContent = radarText("conflictsButton");
  $("radar-heading").textContent = radarText("heading");
  $("radar-sub").textContent = radarText("sub");
  $("radar-refresh-btn").textContent = t("standup.refresh");
  $("radar-close").setAttribute("aria-label", t("close"));
  $("radar-close").title = `${t("close")} (Esc)`;
  $("radar-findings-heading").textContent = radarText("findings");
  $("radar-worktrees-heading").textContent = radarText("worktreesHeading");
  $("radar-readonly").textContent = radarText("readOnly");
  renderDoctorLabels();
  $("standup-btn").setAttribute("aria-label", t("standup.tooltip"));
  $("standup-heading").textContent = t("standup.heading");
  $("standup-sub").textContent = t("standup.sub");
  $("standup-close").title = `${t("close")} (Esc)`;
  $("standup-close").setAttribute("aria-label", t("close"));
  $("standup-windows").setAttribute("aria-label", t("standup.windowLabel"));
  $("standup-refresh-btn").textContent = t("standup.refresh");
  $("standup-copy-btn").innerHTML = `${svgIcon("copy", 15)}<span>${escapeHTML(t("standup.copyMarkdown"))}</span>`;
  $("archive-heading").textContent = t("archive.heading");
  $("archive-sub").textContent = t("archive.sub");
  $("archive-close").title = `${t("close")} (Esc)`;
  $("archive-close").setAttribute("aria-label", t("close"));
  $("archive-refresh-btn").textContent = t("archive.refresh");
  $("pr-heading").textContent = t("pr.heading");
  $("pr-lang-group").setAttribute("aria-label", t("pr.langSwitchLabel"));
  $("pr-close").title = `${t("close")} (Esc)`;
  $("pr-close").setAttribute("aria-label", t("close"));
  $("pr-title-label").textContent = t("pr.suggestedTitle");
  $("pr-copy-title").innerHTML = `${svgIcon("copy", 13)}<span>${escapeHTML(t("pr.copyTitle"))}</span>`;
  $("pr-gh-label").textContent = t("pr.ghCommandLabel");
  $("pr-readonly-note").innerHTML = `${svgIcon("eye", 12)}<span>${escapeHTML(t("pr.readOnlyNote"))}</span>`;
  $("pr-copy-gh").innerHTML = `${svgIcon("copy", 15)}<span>${escapeHTML(t("pr.copyGh"))}</span>`;
  $("pr-copy-md").innerHTML = `${svgIcon("copy", 15)}<span>${escapeHTML(t("pr.copyMarkdown"))}</span>`;
  renderBatchButtons();
  if (state.liveState) setLiveState(state.liveState);
  $("new-task-btn").innerHTML = `${svgIcon("plus", 15)}<span>${escapeHTML(t("actions.newTask"))}</span>`;
  $("cmdk-btn").setAttribute("aria-label", t("cmdk.tooltip"));
  $("cmdk-label").textContent = t("cmdk.tooltip");
  $("cmdk-input").placeholder = t("cmdk.placeholder");
  $("cmdk-foot").textContent = t("cmdk.hint");
  BoardUI.translate();
  $("help-heading").textContent = t("help.heading");
  $("help-close").setAttribute("aria-label", t("close"));
  $("dnd-close").title = `${t("close")} (Esc)`;
  $("dnd-close").setAttribute("aria-label", t("close"));
  $("dag-heading").textContent = t("dag.heading");
  $("stats-heading").textContent = t("stats.heading");
  $("stats-sub").textContent = t("stats.sub");
  $("demo-badge").textContent = t("modes.demo");
  $("demo-title").textContent = t("tour.title");
  $("demo-intro").textContent = t("tour.intro");
  $("demo-close").textContent = t("close");
  $("demo-conflict").textContent = t("tour.inspect");
  $("demo-pr").textContent = t("tour.pr");
  $("demo-copy").innerHTML = `${svgIcon("copy", 15)}<span>${escapeHTML(t("tour.copy"))}</span>`;
  $("demo-copy").title = scanCommand();
  $("readonly-badge").textContent = t("modes.readOnly");
  $("rework-note-input").placeholder = t("actions.reworkPlaceholder");
  $("rework-submit").textContent = t("actions.reworkSubmit");
  $("rework-cancel").textContent = t("actions.cancel");
  $("create-heading").textContent = t("create.heading");
  $("create-close").setAttribute("aria-label", t("close"));
  $("lbl-issue-ref").innerHTML = `${svgIcon("issue", 13)}<span>${escapeHTML(t("create.issueLabel"))}</span>`;
  $("inp-issue-ref").placeholder = t("create.issuePlaceholder");
  $("issue-clear-btn").title = t("create.issueClear");
  $("issue-clear-btn").setAttribute("aria-label", t("create.issueClear"));
  renderCreateIssueControls();
  $("lbl-title").textContent = t("create.title");
  $("inp-title").placeholder = t("create.titlePlaceholder");
  $("lbl-agent").textContent = t("create.agent");
  $("inp-agent").placeholder = t("create.agentPlaceholder");
  $("lbl-allow").textContent = t("create.allow");
  $("inp-allow").placeholder = t("create.allowPlaceholder");
  $("lbl-deny").textContent = t("create.deny");
  $("inp-deny").placeholder = t("create.denyPlaceholder");
  $("lbl-depends").textContent = t("create.depends");
  $("inp-depends").placeholder = t("create.dependsPlaceholder");
  $("lbl-body").textContent = t("create.body");
  $("inp-body").placeholder = t("create.bodyPlaceholder");
  $("create-cancel").textContent = t("actions.cancel");
  $("create-submit").textContent = t("create.submit");
  $("lang-toggle").textContent = t("language");
  $("lang-toggle").title = t("languageTooltip");
  renderThemeLabel();
  renderAgentPresets();
  return true;
}

function renderAgentPresets() {
  const box = $("agent-presets");
  if (!box) return;
  box.textContent = "";
  const agy = getConfiguredRunner("antigravity")?.protocol === "agy";
  const names = agy ? ["antigravity", ...AGENT_PRESETS.filter(name => name !== "antigravity")] : AGENT_PRESETS;
  for (const name of names) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "preset-chip";
    chip.textContent = agy && name === "antigravity" ? "Antigravity (agy)" : name;
    chip.addEventListener("click", () => {
      $("inp-agent").value = name;
      $("inp-agent").focus();
    });
    box.append(chip);
  }
}

// An open timeline can be much slower than a Git update. Keep at most one
// request (plus one trailing update) per panel, scoped to the current repo.
function refreshPanel(load, minInterval = 0) {
  if (state.suspended || (state.lowResource && load !== fetchTemplatesAsync)) return;
  if (minInterval && Date.now() - (state.panelTimes.get(load) || 0) < minInterval) return;
  const panels = state.panels;
  const pending = panels.get(load);
  if (pending) {
    pending.again = true;
    return pending.promise;
  }
  const job = { controller: new AbortController() };
  panels.set(load, job);
  job.promise = (async () => {
    try {
      do {
        job.again = false;
        state.panelTimes.set(load, Date.now());
        const gen = state.fetchGen;
        await load(gen, activeRepoKey(), job.controller.signal);
        // A newer board read can invalidate the first sample before it
        // arrives. Don't leave an empty panel throttled for a full minute.
        const missing = (load === fetchSessionsAsync && !state.sessions) ||
          (load === fetchStatsAsync && !state.stats);
        if (missing && panels === state.panels && gen !== state.fetchGen && !job.retried) {
          job.retried = true;
          job.again = true;
        }
      } while (job.again && panels === state.panels);
    } finally {
      panels.delete(load);
    }
  })();
  return job.promise;
}

async function fetchSessionsAsync(gen = state.fetchGen, repo = activeRepoKey(), signal) {
  if (state.suspended || (state.lowResource && !state.observe)) return;
  const token = Symbol("sessions");
  state.sessionsToken = token;
  state.sessionsLoading = true;
  renderSessionsLoading();
  try {
    const data = await fetchJSON(apiUrl("/api/v1/sessions", null, repo), signal);
    if (state.sessionsToken !== token || isStaleFetch(gen, repo, true)) return;
    state.sessions = data;
    // Sessions finish independently. Update just this section, without a
    // second detail GET or replacing a note or sheet being edited.
    const linked = $("detail").querySelector(".detail-sessions");
    if (linked && state.detail && state.detailRepo === repo && !state.observe) {
      const row = state.tasks.find(item => item.id === state.detail.id) || {};
      linked.innerHTML = renderDetailSessions(state.detail, row);
    }
  } catch (error) {
    if (state.sessionsToken === token && !isStaleFetch(gen, repo, true) && state.observe) throw error;
  } finally {
    if (state.sessionsToken === token) {
      state.sessionsToken = null;
      state.sessionsLoading = false;
      renderSessionsLoading();
      if (state.observe) {
        renderObserveLanes();
        const sessions = state.sessions?.sessions || [];
        $("status-line").textContent = fmt(t("statusLineObserve"), {
          tasks: sessions.length,
          time: new Date().toLocaleTimeString(),
        }) + " · " + t("keyboardHint");
      }
      renderSessions();
    }
  }
}

function renderSessionsLoading() {
  const el = $("sessions-loading");
  if (!el) return;
  el.hidden = !state.sessionsLoading;
  if (state.sessionsLoading && !state.sessions) {
    $("sessions-sec").hidden = false;
  }
}

async function fetchEventsAsync(gen = state.fetchGen, repo = activeRepoKey(), signal) {
  if (state.observe || state.suspended) return;
  try {
    let events = await fetchJSON(apiUrl("/api/v1/events", { day: localDate() }, repo), signal);
    if (isStaleFetch(gen, repo, true)) return;
    if (!events.events.length) {
      events = await fetchJSON(apiUrl("/api/v1/events", { days: "7" }, repo), signal);
    }
    if (isStaleFetch(gen, repo, true)) return;
    state.events = events.events || [];
    state.eventsRange = events.range || null;
    renderSwimlanes();
  } catch (error) {
    /* non-fatal: swimlanes degrade softly */
  }
}

async function fetchStatsAsync(gen = state.fetchGen, repo = activeRepoKey(), signal) {
  if (state.observe || state.suspended) return;
  try {
    const stats = await fetchJSON(apiUrl("/api/v1/stats", null, repo), signal);
    if (isStaleFetch(gen, repo, true)) return;
    state.stats = stats;
    renderStats();
  } catch (error) {
    /* non-fatal: analytics panel degrades softly */
  }
}

async function fetchTemplatesAsync(gen = state.fetchGen, repo = activeRepoKey(), signal) {
  if (state.observe || state.suspended) return;
  try {
    const payload = await fetchJSON(apiUrl("/api/v1/templates", null, repo), signal);
    if (signal?.aborted || isStaleFetch(gen, repo, false) || state.observe || gen < state.templatesGen) return;
    state.templatesGen = gen;
    state.templates = (payload && Array.isArray(payload.templates)) ? payload.templates : [];
    if (state.selectedTemplateName && !state.templates.some((tpl) => tpl.name === state.selectedTemplateName)) {
      state.selectedTemplateName = null;
    }
    renderTemplatePresets();
  } catch (error) {
    if (signal?.aborted || isStaleFetch(gen, repo, false) || state.observe || gen < state.templatesGen) return;
    state.templatesGen = gen;
    state.templates = [];
    state.selectedTemplateName = null;
    renderTemplatePresets();
  }
}

async function fetchRunnersAsync(gen = state.fetchGen, repo = activeRepoKey()) {
  if (state.observe || state.suspended) return;
  const panels = state.panels;
  const repoKey = repo || "__default__";
  if (state.runners && state.runnersRepo === repoKey) return;
  if (state.suspended || state.runnersLoading) return;
  const controller = new AbortController();
  state.runnersLoading = controller;
  try {
    const payload = await fetchJSON(apiUrl("/api/v1/runners", null, repo), controller.signal);
    if (controller.signal.aborted || panels !== state.panels || isStaleFetch(gen, repo, false) || state.observe) return;
    state.runners = payload && typeof payload === "object"
      ? {
          configured: Array.isArray(payload.configured) ? payload.configured : [],
          presets: Array.isArray(payload.presets) ? payload.presets : [],
        }
      : { configured: [], presets: [] };
    state.runnersRepo = repoKey;
    renderAgentPresets();
    if (state.detail && !$("detail-sec").hidden) {
      renderAgentRunSection(state.detail);
    }
  } catch (error) {
    /* non-fatal: runner controls degrade softly */
  } finally {
    if (state.runnersLoading === controller) state.runnersLoading = null;
  }
}

function renderTemplatePresets() {
  const field = $("template-presets-field");
  const box = $("template-presets");
  if (!field || !box) return;
  box.textContent = "";
  if (!state.templates || !state.templates.length) {
    field.hidden = true;
    return;
  }
  field.hidden = false;
  for (const tpl of state.templates) {
    const isSelected = state.selectedTemplateName === tpl.name;
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "preset-chip" + (isSelected ? " is-selected" : "");
    chip.setAttribute("aria-pressed", String(isSelected));
    chip.dataset.templateName = tpl.name;
    chip.textContent = tpl.name;
    chip.title = tpl.agent ? `${tpl.name} (${tpl.agent})` : tpl.name;
    chip.addEventListener("click", () => {
      if (state.selectedTemplateName === tpl.name) {
        state.selectedTemplateName = null;
        renderTemplatePresets();
        showToast(fmt(t("create.templateCleared"), { name: tpl.name }), "ok");
        return;
      }
      state.selectedTemplateName = tpl.name;
      if (tpl.agent) $("inp-agent").value = tpl.agent;
      if (Array.isArray(tpl.allow)) $("inp-allow").value = tpl.allow.join("\n");
      if (Array.isArray(tpl.deny)) $("inp-deny").value = tpl.deny.join("\n");
      if (tpl.body) $("inp-body").value = tpl.body;
      renderTemplatePresets();
      showToast(fmt(t("create.templateApplied"), { name: tpl.name }), "ok");
      $("inp-title").focus();
    });
    box.append(chip);
  }
}

function cancelDetailRefresh() {
  state.detailRefresh?.controller.abort();
  state.detailRefresh = null;
}

function cancelNoteRead() {
  state.noteRead?.controller.abort();
  state.noteRead = null;
}

function resetReads() {
  cancelNoteRead();
  state.fetchGen += 1;
  state.sessionsToken = null;
  cancelDetailRefresh();
  clearTimeout(state.syncRetry);
  clearTimeout(state.reconcileTimer);
  state.syncBatch?.controller.abort();
  state.syncBatch = null;
  for (const job of state.panels.values()) job.controller.abort();
  state.panels = new Map();
  state.panelTimes.clear();
  state.runnersLoading?.abort();
  state.runnersLoading = null;
  state.sessionsLoading = false;
  renderSessionsLoading();
}

function activityMode() {
  return state.lowResource ? "paused" : "deferred";
}

function renderResourceToggle() {
  const button = $("resource-toggle");
  button.hidden = state.observe;
  button.setAttribute("aria-checked", String(state.lowResource));
  button.title = $("resource-help").textContent = t("live.saverHelp");
  $("resource-label").textContent = t("live.saver");
  document.body.classList.toggle("low-resource", state.lowResource && !state.observe);
  $("swimlanes-sec").hidden = state.lowResource && !state.observe;
}

function toggleResourceMode() {
  if (state.observe) return;
  state.lowResource = !state.lowResource;
  BoardUI.syncMotion();
  try { sessionStorage.setItem("atb-low-resource", String(state.lowResource)); } catch { /* per page */ }
  resetReads();
  state.events = [];
  state.sessions = state.stats = state.eventsRange = null;
  state.quickFilter = state.quickFilter === "stale" ? null : state.quickFilter;
  if (state.overview) {
    state.overview.budgets = [];
    state.overview.activityState = null;
  }
  renderAll();
  showToast(t(state.lowResource ? "live.saverOn" : "live.saverOff"), "ok");
  fetchAll().catch(showError);
}

// Requests for CSS and the module start together. Keep one successful load
// per feature and let a missing stylesheet be retried without a page reload.
const panels = new Map();
function loadPanel(name) {
  if (panels.has(name)) return panels.get(name);
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = "/" + name + ".css";
  const style = new Promise((resolve, reject) => {
    link.onload = resolve;
    link.onerror = reject;
  });
  document.head.append(link);
  const ready = Promise.all([import("./" + name + ".js"), style])
    .then(([module]) => module).catch(error => {
      link.remove();
      panels.delete(name);
      throw error;
    });
  panels.set(name, ready);
  return ready;
}

const prChecks = (() => {
  const button = $("check-pr");
  const host = $("pr-checks");
  let active;

  function available() {
    return !state.observe && (state.demo || (!state.workspace?.redacted && !state.readOnly && state.actionToken));
  }

  function identity(task) {
    return JSON.stringify([state.repoVersion, state.lang, task?.id, task?.pr_url,
      task?.review_head, task?.branch || "", task?.status]);
  }

  function sync() {
    const task = state.detail;
    const changed = task && identity(task) !== identity(state.tasks.find(row => row.id === task.id));
    const offline = ["reconnecting", "stale"].includes(state.liveState);
    if (active && (offline || changed || !available() || active.key !== identity(task))) return hide();
    button.hidden = !task || !available();
    button.disabled = Boolean(offline || changed);
    button.setAttribute("aria-expanded", String(Boolean(active)));
    const label = t(active ? "prChecks.back" : state.demo ? "prChecks.example" : "prChecks.title");
    if (button.textContent !== label) button.textContent = label;
  }

  function hide() {
    if (!active) return;
    active.request.abort();
    BoardUI.clearCopies(host);
    active = null;
    host.replaceChildren();
    host.hidden = true;
    $("detail").hidden = false;
    $("detail-foot").hidden = false;
    sync();
    if (button.hidden || button.disabled) $("detail-close").focus();
    else button.focus({ preventScroll: true });
  }

  async function show() {
    const task = state.detail;
    if (!task || !available() || button.hidden || button.disabled || active) return;
    const current = active = { key: identity(task), request: new AbortController() };
    const url = apiUrl(`/api/v1/tasks/${encodeURIComponent(task.id)}/pr-checks`);
    $("detail").hidden = true;
    $("detail-foot").hidden = true;
    host.hidden = false;
    host.setAttribute("aria-label", t("prChecks.title"));
    host.textContent = t("prChecks.loading");
    host.scrollTop = 0;
    sync();
    button.focus({ preventScroll: true });
    try {
      const module = await loadPanel("pr-checks");
      if (active !== current) return;
      module.mountChecks(host, {
        lang: state.lang, demo: state.demo, link: task.pr_url, recorded: task.review_head,
        read: value => postJSON(url, { url: value, linked: Boolean(task.pr_url),
          review_head: task.review_head }, current.request.signal),
        signal: current.request.signal, copy: BoardUI.copy, clearCopies: BoardUI.clearCopies,
      });
    } catch {
      if (active === current) host.textContent = t("prChecks.loadError");
    }
  }

  button.addEventListener("click", () => active ? hide() : show());
  return { sync, show, hide, available, isOpen: () => Boolean(active) };
})();

// On-demand, read-only view of the same board. Recheck current state when
// the assets arrive: the user may already have closed it or switched repos.
const inbox = (() => {
  let expanded = new URLSearchParams(location.search).get("inbox") === "1";
  let create, view, snapshot, language, lastPanel, loading = false, failed = false, pending = true;

  function load() {
    loading = true;
    loadPanel("inbox").then(module => {
      create = module.createInbox;
    }).catch(() => {
      failed = true;
    }).finally(() => {
      loading = false;
      render();
    });
  }

  function render() {
    const offline = state.liveState === "reconnecting" || state.liveState === "stale";
    // Keep the previous brief hidden through the whole reconnect.
    if (offline) pending = true;
    const available = !state.observe && Boolean(state.overview);
    const shown = available && expanded;
    if (shown && !create && !loading && !failed) load();
    const hold = failed ? "loadError" : offline ? "outdated" :
      pending ? "checking" : !create ? "loading" : "";
    // A note-only event also updates the live indicator. Avoid writing to
    // the DOM or announcing unchanged text when the inbox did not change.
    const key = state.lang + (available ? (shown ? "open-" + hold : "closed") : "hidden");
    if (lastPanel !== key) {
      lastPanel = key;
      const toggle = $("inbox-toggle");
      toggle.hidden = !available;
      toggle.setAttribute("aria-expanded", String(shown));
      if (available) toggle.textContent = t("inbox.title");
      $("inbox").hidden = !shown;
      if (shown) {
        $("inbox-title").textContent = t("inbox.title");
        $("inbox-help").textContent = t("inbox.intro");
        $("inbox-close").setAttribute("aria-label", t("inbox.close"));
        const status = $("inbox-status");
        status.hidden = !hold && liveEnabled;
        status.textContent = status.hidden ? "" : t(`inbox.${hold || "snapshot"}`);
      }
    }
    if (!shown) return;
    const body = $("inbox-view");
    if (hold) {
      if (!body.hidden) {
        if (body.contains(document.activeElement)) $("inbox-toggle").focus({ preventScroll: true });
        view?.invalidate();
        snapshot = null;
        body.hidden = true;
      }
      return;
    }
    if (body.hidden) body.hidden = false;
    if (!view) view = create(body, {
      t, openTask: openDetail, copy: BoardUI.copy, clearCopies: BoardUI.clearCopies,
      showChecks: prChecks.available() ? (id, el) => openDetail(id, el, true) : null,
    });
    if (state.tasks !== snapshot || language !== state.lang) {
      view.update(state.tasks, state.conflicts, state.lang);
      snapshot = state.tasks;
      language = state.lang;
    }
  }

  function reset() {
    view?.invalidate();
    view = snapshot = null;
    $("inbox-view").replaceChildren();
    $("inbox-view").hidden = true;
  }

  function show(value) {
    expanded = value;
    if (!value && new URLSearchParams(location.search).has("inbox")) {
      const url = new URL(location.href);
      url.searchParams.delete("inbox");
      history.replaceState(history.state, "", url);
    }
    failed = false;
    if (!value) reset();
    render();
    $("inbox-toggle").focus({ preventScroll: true });
    if (value) $("inbox-toggle").scrollIntoView({ block: "nearest", behavior: "instant" });
  }

  function bind() {
    $("inbox-toggle").addEventListener("click", () => show(!expanded));
    $("inbox-toggle").addEventListener("keydown", event => {
      if (expanded && event.key === "Escape") {
        event.stopPropagation();
        show(false);
      }
    });
    $("inbox-close").addEventListener("click", () => show(false));
    $("inbox").addEventListener("keydown", event => {
      if (event.key !== "Escape" || event.target.tagName === "SELECT") return;
      event.preventDefault();
      event.stopPropagation();
      const dismiss = $("inbox-view").querySelector('[data-key="preview"][aria-expanded=true]');
      if (dismiss) dismiss.click();
      else show(false);
    });
  }
  return { bind, show, render, reset, setPending(value) { pending = value; } };
})();

function showProgress() {
  if (!state.overview || state.observe || !state.progress) return;
  const previous = new Map(state.tasks.map(row => [row.id, row]));
  state.tasks = state.progress.map(row => {
    const old = previous.get(row.id);
    // A note can keep the existing Git badges. A status/branch transition
    // must wait for a fresh readiness calculation.
    return old && old.status === row.status && old.branch === row.branch
      ? { ...old, ...row, review_head: row.review_head } : row;
  });
  state.overview.summary = null;
  $("summary-sec").hidden = false;
  $("task-list-sec").hidden = false;
  inbox.setPending(true);
  setLiveState("syncing");
  renderModeBadges();
  renderSummary();
  renderQuickFilters();
  renderTaskList();
}

async function readBoard(batch, signal) {
  const gen = ++state.fetchGen;
  let repo = activeRepoKey();
  const [ws, overview] = await Promise.all([
    fetchJSON(apiUrl("/api/v1/workspace", null, repo), signal),
    fetchJSON(apiUrl("/api/v1/overview", state.lowResource ? { activity: "paused" } : null, repo), signal),
  ]);
  if (state.syncBatch !== batch || isStaleFetch(gen, repo, true)) return;
  const observe = overview.mode === "observe";
  const observeChanged = state.observe !== observe;
  state.workspace = ws;
  const modeChanged = state.readOnly !== Boolean(ws.read_only);
  const demoChanged = state.demo !== Boolean(ws.demo);
  state.readOnly = Boolean(ws.read_only);
  state.demo = Boolean(ws.demo);
  if (ws.enabled && ws.active && !state.activeRepo) {
    state.activeRepo = ws.active;
    repo = activeRepoKey();
    // Bind the initially implicit workspace stream to the resolved repo.
    if (liveEnabled) startStream();
  }
  state.observe = observe;
  if (observe) {
    closeDoctorModal();
    closeRadarModal();
  } else {
    if (demoChanged && !$("doctor-modal").hidden) refreshDoctorPanel();
    if (modeChanged && !$("radar-modal").hidden) fetchRadar();
  }
  if (!state.overview) {
    state.overview = overview;
    showProgress();
  }
  if (observeChanged && !$("cmdk-modal").hidden) {
    BoardUI.updateCommands();
  }
  if (observeChanged && !$("help-modal").hidden) renderHelp();
  const progress = state.progress;
  // A note can arrive while this older full snapshot is still in transit.
  batch.notes = new Map();
  const tasks = observe ? null : await fetchJSON(apiUrl("/api/v1/tasks", { activity: activityMode() }, repo), signal);
  if (state.syncBatch !== batch || isStaleFetch(gen, repo, true)) return;
  // A sheet or note received while Git was checking the old snapshot wins.
  // Keep it visible until a complete read catches up.
  if (progress !== state.progress) {
    batch.again = true;
    return;
  }
  state.diffCache = {};
  state.tasks = tasks?.tasks || [];
  for (const row of state.tasks) {
    if (batch.notes.has(row.id)) row.latest_note = batch.notes.get(row.id);
  }
  state.conflicts = tasks?.conflicts || { conflicts: [], mergeable: [], drift: [] };
  state.overview = observe ? overview : {
    ...overview, summary: tasks.summary, upstream: tasks.upstream || overview.upstream,
    activityState: tasks.activity_state, otherWorktrees: tasks.other_worktrees,
  };
  if (observe) {
    state.events = [];
    state.eventsRange = null;
    state.runners = state.runnersRepo = null;
    state.runnersLoading?.abort();
    state.runnersLoading = null;
    stopRunLogPolling();
    renderAll();
    await fetchSessionsAsync(gen, repo, signal);
  } else {
    state.lastSync = new Date();
    inbox.setPending(false);
    renderAll();
    // A queued board read will sample these panels from the newer snapshot.
    if (batch.again) return;
    refreshOpenDetail();
    if (state.timelineVisible) refreshPanel(fetchEventsAsync);
    // A file save need not reread every session, template or history panel.
    refreshPanel(fetchStatsAsync, 15000);
    // Resource saver needs these only for task creation and the drawer.
    if (!state.lowResource || !$("create-modal").hidden) {
      if (canWriteTasks()) refreshPanel(fetchTemplatesAsync, 60000);
      fetchRunnersAsync(gen, repo);
    }
    refreshPanel(fetchSessionsAsync, 60000);
  }
}

const liveEnabled = new URLSearchParams(location.search).get("live") !== "0";

function fetchAll() {
  if (state.suspended) return Promise.resolve();
  // Never let an older response win, even during reconnection or a burst of
  // saves. A change received in flight is picked up by the trailing read.
  if (state.syncBatch) {
    state.syncBatch.again = true;
    return state.syncBatch.promise;
  }
  clearTimeout(state.syncRetry);
  clearTimeout(state.reconcileTimer);
  const batch = { controller: new AbortController() };
  state.syncBatch = batch;
  batch.promise = (async () => {
    try {
      do {
        batch.again = false;
        if (liveEnabled) setLiveState("syncing");
        const timeout = setTimeout(() => batch.controller.abort(), 30000);
        try {
          await readBoard(batch, batch.controller.signal);
        } finally {
          clearTimeout(timeout);
        }
        if (state.syncBatch !== batch) return;
        if (state.observe) state.lastSync = new Date();
        if (liveEnabled) setLiveState(state.stream?.readyState === EventSource.OPEN ? "live" : "reconnecting");
      } while (batch.again);
    } catch (error) {
      if (state.syncBatch !== batch) return;
      if (!state.observe) inbox.setPending(true);
      if (!liveEnabled) inbox.render();
      if (liveEnabled) {
        setLiveState("stale");
        state.syncRetry = setTimeout(() => fetchAll().catch(showError), 5000);
      }
      throw error;
    } finally {
      if (state.syncBatch === batch) {
        state.syncBatch = null;
        if (liveEnabled && !state.suspended && !state.observe && state.liveState !== "stale") {
          state.reconcileTimer = setTimeout(() => fetchAll().catch(showError), 60000);
        }
      }
    }
  })();
  return batch.promise;
}

function syncTime() {
  return state.lastSync?.toLocaleTimeString(state.lang === "zh" ? "zh-CN" : "en-GB", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  }) || "";
}

function setLiveState(mode) {
  state.liveState = mode;
  if (prChecks.isOpen() || state.detail) prChecks.sync();
  inbox.render();
  const pill = $("live-indicator");
  pill.hidden = !mode || mode === "off";
  if (pill.hidden) return;
  pill.classList.toggle("is-live", mode === "live");
  pill.classList.toggle("is-reconnecting", mode === "reconnecting" || mode === "stale");
  pill.dataset.state = mode;
  const key = mode === "live" ? "connected" : mode;
  const label = t(`live.${key}`);
  const stamp = syncTime();
  const description = [t(`live.${key}Tooltip`)];
  if (stamp) description.push(t("live.lastSync", { time: stamp }));
  description.push(t("live.refresh"));
  $("live-label").textContent = stamp ? `${label} · ${stamp}` : label;
  pill.title = description.join(" · ");
  pill.setAttribute("aria-label", pill.title);
}

function suspendLive() {
  state.suspended = true;
  state.stream?.close();
  state.stream = null;
  clearTimeout(state.reconnectTimer);
  resetReads();
  stopRunLogPolling();
  setLiveState("reconnecting");
}

function resumeLive() {
  if (document.hidden || !state.suspended) return;
  state.suspended = false;
  if (state.detail && state.runLogData?.running) startRunLogPolling(state.detail.id);
  startStream();
  fetchAll().catch(showError);
}

function startStream() {
  if (state.suspended) return;
  clearTimeout(state.reconnectTimer);
  if (state.stream) state.stream.close();
  setLiveState("reconnecting");
  state.noteUpdates = false;
  const repo = activeRepoKey();
  const source = new EventSource(apiUrl("/api/v1/stream", { progress: "1", delta: "notes" }, repo));
  const current = () => state.stream === source && repo === activeRepoKey();
  state.stream = source;
  let firstRefresh = true;
  source.addEventListener("progress", (event) => {
    if (!current()) return;
    const data = JSON.parse(event.data);
    if (!Array.isArray(data.tasks)) return;
    state.noteUpdates = data.note_updates === true;
    state.progress = data.tasks;
    showProgress();
    // The normal detail refresh deliberately leaves an editor alone.
    if (state.detail && hasDetailDraft()) refreshNoteHistory(state.detail.id);
  });
  source.addEventListener("notes", (event) => {
    if (!current() || !state.noteUpdates) return;
    const data = JSON.parse(event.data);
    if (Array.isArray(data.updates)) applyNoteUpdates(data.updates);
  });
  source.addEventListener("refresh", () => {
    if (!current()) return;
    const initial = firstRefresh;
    firstRefresh = false;
    // The initial progress event already invalidates a read in flight.
    if (initial && state.syncBatch && !state.lastSync) return;
    fetchAll().catch(showError);
  });
  source.onerror = () => {
    if (!current()) return;
    setLiveState("reconnecting");
    // EventSource reconnects after a transient disconnect. Some HTTP errors
    // permanently close it, so provide a fresh connection in that case.
    if (source.readyState === EventSource.CLOSED) {
      state.reconnectTimer = setTimeout(() => {
        if (current()) startStream();
      }, 5000);
    }
  };
}

function switchRepo(repoName, options) {
  state.repoVersion++;
  closeCmdk();
  BoardUI.resetRepo();
  inbox.reset();
  inbox.setPending(true);
  state.noteUpdates = false;
  state.actionBusy = false;
  $("create-submit").disabled = false;
  const openTaskId = options && options.openTaskId ? String(options.openTaskId) : null;
  const triggerEl = (options && options.triggerEl) || null;
  resetReads();
  state.lastSync = null;
  state.progress = state.overview = null;
  state.tasks = [];
  renderLatestUpdate();
  state.activeRepo = repoName || null;
  state.statusFilter = null;
  state.agentFilter = null;
  state.quickFilter = null;
  state.searchQuery = "";
  state.focusedTaskId = null;
  clearBatchDone();
  state.conflicts = { conflicts: [], mergeable: [], drift: [] };
  state.diffCache = {};
  state.diffOpenFiles = new Set();
  state.detailRepo = null;
  state.sessions = null;
  state.events = [];
  state.eventsRange = null;
  state.stats = null;
  state.templates = [];
  state.templatesGen = 0;
  state.selectedTemplateName = null;
  state.runners = null;
  state.runnersRepo = null;
  state.runLogData = null;
  state.runLogFetchToken = null;
  state.runPreview = null;
  state.runToken = null;
  state.runBusy = null;
  stopRunLogPolling();
  $("task-search").value = "";
  closeCreateModal();
  closeStandupModal();
  closeRadarModal();
  closeDoctorModal();
  state.standupData = null;
  closeArchiveModal();
  state.archiveData = null;
  closePrModal({ skipFocus: true });
  closeDndModal(true);
  closeDetail();
  // The URL now refers to another repository. Clear the previous cards and
  // controls before any request can stall, even when both have a T001.
  renderAgentPresets();
  $("upstream").textContent = "";
  $("summary").replaceChildren();
  $("task-source-label").textContent = "";
  renderAll();
  $("summary-sec").hidden = true;
  $("task-list-sec").hidden = true;
  $("status-line").textContent = t("live.syncing");
  const version = state.repoVersion;
  const targetRepo = activeRepoKey();
  const promise = fetchAll().then(() => {
    if (openTaskId && state.repoVersion === version && targetRepo === activeRepoKey() && !state.observe) {
      openDetail(openTaskId, triggerEl);
    }
  }).catch(showError);
  if (liveEnabled) startStream();
  return promise;
}

/* --------------------------------------------------------------- render */

function renderModeBadges() {
  const ws = state.workspace;
  const repoBadge = $("repo-badge");
  const wsSelect = $("workspace-select");
  const demoBadge = $("demo-badge");
  const roBadge = $("readonly-badge");
  const standupBtn = $("standup-btn");
  const newBtn = $("new-task-btn");

  const multiRepo = Boolean(ws && ws.enabled && Array.isArray(ws.repos) && ws.repos.length > 0);
  if (multiRepo) {
    repoBadge.hidden = true;
    wsSelect.hidden = false;
    wsSelect.textContent = "";
    for (const item of ws.repos) {
      const opt = document.createElement("option");
      opt.value = item.name;
      opt.textContent = item.available ? item.name : `${item.name} (${t("workspace.unavailable")})`;
      opt.disabled = !item.available;
      opt.selected = item.name === (state.activeRepo || ws.active);
      wsSelect.append(opt);
    }
  } else {
    wsSelect.hidden = true;
    const repoName = (ws && ws.repo_name) || "";
    repoBadge.hidden = state.observe || !repoName;
    repoBadge.textContent = repoName;
  }

  demoBadge.hidden = !state.demo;
  if (!state.demo) $("demo-guide").hidden = true;
  if (state.demo) {
    $("demo-conflict").disabled = !state.tasks.some(row => row.id === "T003");
    $("demo-pr").disabled = !state.tasks.some(row => row.id === "T002");
  }
  roBadge.hidden = state.observe || !state.readOnly;
  $("radar-btn").hidden = $("conflicts-radar-btn").hidden = !radarAvailable();
  $("doctor-btn").hidden = !state.overview || state.observe;
  if (standupBtn) {
    standupBtn.hidden = Boolean(state.observe);
    standupBtn.disabled = Boolean(state.observe);
  }
  newBtn.hidden = state.observe || state.readOnly || !state.actionToken;

  const quickActions = $("task-quick-actions");
  const checkBtn = $("batch-check-btn");
  const syncBtn = $("batch-sync-btn");
  const archiveBtn = $("archive-btn");
  const canWrite = !state.observe && !state.readOnly && Boolean(state.actionToken);
  if (quickActions) quickActions.hidden = Boolean(state.observe);
  if (checkBtn) {
    checkBtn.hidden = !canWrite;
    checkBtn.disabled = !canWrite || Boolean(state.batchBusy);
  }
  if (syncBtn) {
    syncBtn.hidden = Boolean(state.observe);
    syncBtn.disabled = Boolean(state.observe) || Boolean(state.batchBusy);
  }
  if (archiveBtn) {
    archiveBtn.hidden = Boolean(state.observe);
    archiveBtn.disabled = Boolean(state.observe);
  }
  const issueImportField = $("issue-import-field");
  if (issueImportField) {
    issueImportField.hidden = Boolean(state.demo || state.readOnly || state.observe);
  }
}

function workspaceAttentionKindMeta(kind) {
  if (kind === "conflict") return { label: t("workspace.kindConflict"), cls: "is-error" };
  if (kind === "stale") return { label: t("workspace.kindStale"), cls: "is-warn" };
  if (kind === "blocked") return { label: t("workspace.kindBlocked"), cls: "is-error" };
  if (kind === "ready") return { label: t("workspace.kindReady"), cls: "is-ok" };
  if (kind === "drift") return { label: t("conflicts.driftTag"), cls: "is-warn" };
  return { label: String(kind || ""), cls: "" };
}

function renderWorkspaceStrip() {
  const sec = $("workspace-strip");
  const box = $("workspace-repos");
  const attentionBox = $("workspace-attention");
  const ws = state.workspace;
  const attention = (ws && Array.isArray(ws.attention)) ? ws.attention : [];
  if (!ws || !ws.enabled || !ws.repos || (ws.repos.length < 2 && !attention.length)) {
    sec.hidden = true;
    if (attentionBox) {
      attentionBox.hidden = true;
      attentionBox.textContent = "";
    }
    return;
  }
  sec.hidden = false;
  $("workspace-heading").textContent = t("workspace.heading");
  $("workspace-sub").textContent = fmt(t("workspace.sub"), { count: ws.repos.length });
  box.textContent = "";
  const current = state.activeRepo || ws.active;
  for (const repo of ws.repos) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "workspace-repo-btn" + (repo.name === current ? " is-active" : "");
    btn.disabled = !repo.available;
    const meta = repo.available
      ? fmt(t("workspace.activeSummary"), { active: repo.active, total: repo.total })
      : (repo.error || t("workspace.unavailable"));
    const repoChips = [];
    if (repo.available) {
      const conflicts = Number(repo.conflicts || 0);
      const stale = Number(repo.stale || 0);
      const blocked = Number(repo.blocked || 0);
      const ready = Number(repo.ready || 0);
      if (conflicts > 0) {
        const cKey = conflicts === 1 ? "workspace.chipConflict" : "workspace.chipConflicts";
        repoChips.push(`<span class="workspace-repo-chip is-error num">${escapeHTML(fmt(t(cKey), { count: conflicts }))}</span>`);
      }
      if (stale > 0) {
        repoChips.push(`<span class="workspace-repo-chip is-warn num">${escapeHTML(fmt(t("workspace.chipStale"), { count: stale }))}</span>`);
      }
      if (blocked > 0) {
        repoChips.push(`<span class="workspace-repo-chip is-error num">${escapeHTML(fmt(t("workspace.chipBlocked"), { count: blocked }))}</span>`);
      }
      if (ready > 0) {
        repoChips.push(`<span class="workspace-repo-chip is-ok num">${escapeHTML(fmt(t("workspace.chipReady"), { count: ready }))}</span>`);
      }
    }
    const chipsHtml = repoChips.length
      ? `<span class="workspace-repo-chips">${repoChips.join("")}</span>`
      : "";
    btn.innerHTML =
      `<span class="workspace-repo-name">${escapeHTML(repo.name)}</span>` +
      `<span class="workspace-repo-meta num">${escapeHTML(meta)}</span>` +
      chipsHtml;
    btn.addEventListener("click", () => switchRepo(repo.name));
    box.append(btn);
  }

  if (!attentionBox) return;
  attentionBox.textContent = "";
  if (!attention.length) {
    attentionBox.hidden = true;
    return;
  }
  attentionBox.hidden = false;

  const head = document.createElement("div");
  head.className = "workspace-attention-head";
  head.innerHTML =
    `<h3 class="workspace-attention-title-head">${escapeHTML(t("workspace.attentionHeading"))}</h3>` +
    `<span class="workspace-attention-count num">${escapeHTML(String(attention.length))}</span>`;
  attentionBox.append(head);

  const list = document.createElement("div");
  list.className = "workspace-attention-list";
  for (const item of attention) {
    const kindMeta = workspaceAttentionKindMeta(item.kind);
    const taskLabel = item.peer ? `${item.task} ↔ ${item.peer}` : (item.task || "");
    const titleStr = item.title ? String(item.title) : "";
    const detailStr = item.detail ? String(item.detail) : "";
    const showDetail = detailStr && detailStr !== titleStr;
    const tipParts = [item.repo ? `[${item.repo}]` : "", taskLabel, kindMeta.label, titleStr, showDetail ? detailStr : ""].filter(Boolean);

    const rowBtn = document.createElement("button");
    rowBtn.type = "button";
    rowBtn.className = "workspace-attention-item";
    rowBtn.dataset.attentionRepo = item.repo || "";
    rowBtn.dataset.attentionTask = item.task || "";
    rowBtn.dataset.attentionKind = item.kind || "";
    rowBtn.title = tipParts.join(" · ");
    rowBtn.innerHTML =
      `<span class="workspace-attention-main">` +
        `<span class="workspace-attention-repo">${escapeHTML(item.repo || "")}</span>` +
        `<span class="workspace-attention-task num">${escapeHTML(taskLabel)}</span>` +
        `<span class="workspace-attention-kind ${kindMeta.cls}">${escapeHTML(kindMeta.label)}</span>` +
        (titleStr ? `<span class="workspace-attention-title">${escapeHTML(titleStr)}</span>` : "") +
        (showDetail ? `<span class="workspace-attention-detail">${escapeHTML(detailStr)}</span>` : "") +
      `</span>` +
      `<span class="workspace-attention-meta">` +
        (item.agent ? `<span class="workspace-attention-agent">${escapeHTML(item.agent)}</span>` : "") +
        `<span class="task-chevron" aria-hidden="true">${svgIcon("chevron", 14)}</span>` +
      `</span>`;
    rowBtn.addEventListener("click", () => {
      if (!item.repo) return;
      switchRepo(item.repo, { openTaskId: item.task, triggerEl: rowBtn });
    });
    list.append(rowBtn);
  }
  attentionBox.append(list);
}

function renderAll() {
  const observe = Boolean(state.observe);
  document.body.classList.toggle("observe-mode", observe);
  $("observe-notice").hidden = !observe;
  if (observe) $("observe-notice").textContent = t("observeNotice");
  $("summary-sec").hidden = observe;
  $("conflicts-sec").hidden = true;
  $("stale-sec").hidden = true;
  $("upstream").hidden = observe;
  $("task-list-sec").hidden = observe;
  $("dag-sec").hidden = true;
  $("stats-sec").hidden = true;

  renderModeBadges();
  renderResourceToggle();
  renderWorkspaceStrip();
  inbox.render();

  if (observe) {
    closeStandupModal();
    state.standupData = null;
    closeArchiveModal();
    state.archiveData = null;
    closePrModal({ skipFocus: true });
    stopRunLogPolling();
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
  renderConflictsBanner();
  renderStaleBanner();
  renderQuickFilters();
  renderTaskList();
  renderDag();
  renderStats();
  renderSwimlanes();
  renderSessions();
  renderBudgets((state.overview && state.overview.budgets) || []);
  $("status-line").textContent = fmt(t("statusLine"), {
    tasks: state.tasks.length,
    time: syncTime(),
  }) + " · " + t("keyboardHint");
}

function renderLatestUpdate() {
  const button = $("latest-update");
  let latest = null;
  let newest = -Infinity;
  if (!state.observe && !state.readOnly) {
    for (const row of state.tasks) {
      const preview = row.latest_note;
      if (!preview?.text) continue;
      const stamp = Date.parse(preview.timestamp);
      if (stamp > newest) {
        latest = row;
        newest = stamp;
      }
    }
  }
  button.hidden = !latest;
  if (!latest) {
    delete button.dataset.taskId;
    button.textContent = button.title = "";
    return;
  }
  const iso = latest.latest_note.timestamp;
  const today = new Date(newest).toDateString() === new Date().toDateString();
  const time = today ? new Date(newest).toLocaleTimeString(
    state.lang === "zh" ? "zh-CN" : "en-GB",
    { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" }
  ) : localDateTime(iso);
  button.dataset.taskId = latest.id;
  button.textContent = t("live.latestNote", { id: latest.id, time });
  button.title = latest.title || latest.id;
}

function renderSummary() {
  renderLatestUpdate();
  const overview = state.overview;
  if (!overview) return;
  const box = $("summary");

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

  const origin = [t("live.total", { count: state.tasks.length })];
  if (overview.otherWorktrees > 0) origin.push(t("live.otherWorktrees", { count: overview.otherWorktrees }));
  $("task-source-label").textContent = origin.join(" · ");
  $("task-source-info").textContent = t("live.help");
  const activity = $("activity-state");
  activity.hidden = !state.lowResource && !["pending", "unavailable"].includes(overview.activityState);
  activity.textContent = state.lowResource ? t("live.saverOn")
    : activity.hidden ? "" : t(`live.${overview.activityState}`);

  const staleCount = state.tasks.filter((row) => row.stale).length;
  const readyCount = state.tasks.filter((row) => row.status === "review" && row.ready === true).length;
  const mergedToday = Number(overview.merged_today || 0);

  const cards = [
    { key: "todo", count: counts.todo, sub: t("overview.todoSub"), subClass: "" },
    {
      key: "doing",
      count: counts.doing,
      sub: staleCount > 0 ? fmt(t("overview.doingStale"), { count: staleCount }) : t("overview.doingSub"),
      subClass: staleCount > 0 ? "is-warn" : "",
    },
    {
      key: "review",
      count: counts.review,
      sub: readyCount > 0 ? fmt(t("overview.reviewReady"), { count: readyCount }) : t("overview.reviewSub"),
      subClass: readyCount > 0 ? "is-ok" : "",
    },
    { key: "rework", count: counts.rework, sub: t("overview.reworkSub"), subClass: "" },
    {
      key: "done",
      count: counts.done,
      sub: mergedToday > 0
        ? fmt(t("overview.doneMergedToday"), { count: mergedToday })
        : fmt(t("overview.doneSub"), { count: state.tasks.length }),
      subClass: "",
    },
  ];

  // Keep focus, live announcements and in-flight digits stable across
  // unrelated updates. Both the final number and its label change together.
  for (const [index, item] of cards.entries()) {
    let btn = box.children[index];
    if (!btn) {
      btn = document.createElement("button");
      btn.type = "button";
      btn.className = "stat-card";
      btn.dataset.status = item.key;
      btn.innerHTML =
        `<span class="stat-top">` +
          `<span class="stat-icon" aria-hidden="true">${svgIcon(item.key, 14)}</span>` +
          '<span class="stat-label"></span></span>' +
        '<span class="stat-num num"></span><span class="stat-sub"></span>' +
        '<span class="stat-track" aria-hidden="true"></span>';
      btn.addEventListener("click", () => {
        state.statusFilter = state.statusFilter === item.key ? null : item.key;
        renderSummary();
        renderTaskList();
      });
      box.append(btn);
    }
    btn.setAttribute("aria-pressed", String(state.statusFilter === item.key));
    const label = t(`summary.${item.key}`);
    const key = JSON.stringify([label, item.count, item.sub, item.subClass, state.tasks.length]);
    if (btn.dataset.summary === key && btn.querySelector(".stat-num").textContent === String(item.count)) continue;
    btn.dataset.summary = key;
    btn.classList.toggle("is-zero", !item.count);
    btn.querySelector(".stat-label").textContent = label;
    const sub = btn.querySelector(".stat-sub");
    sub.textContent = item.sub;
    sub.className = `stat-sub ${item.subClass}`;
    const previous = btn.dataset.count == null ? null : Number(btn.dataset.count);
    btn.dataset.count = String(item.count);
    BoardUI.countChange(btn, previous, item.count);
    const ratio = BoardUI.progress(btn, item.count, state.tasks.length);
    btn.setAttribute("aria-label", [label, item.count, item.sub, ratio].filter(Boolean).join(" · "));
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

function renderConflictsBanner() {
  const sec = $("conflicts-sec");
  const list = $("conflicts-list");
  list.textContent = "";
  const realConflicts = (state.conflicts && state.conflicts.conflicts) || [];
  const drift = (state.conflicts && state.conflicts.drift) || [];
  const pending = state.conflicts.pending || [];
  const errors = state.conflicts.errors || [];
  const total = realConflicts.length + drift.length + pending.length + errors.length;
  sec.classList.toggle("is-advisory", !realConflicts.length);
  if (!total) {
    sec.hidden = true;
    return;
  }
  sec.hidden = false;
  const headingKey = total === 1 ? "conflicts.heading" : "conflicts.headingPlural";
  $("conflicts-heading").textContent = fmt(t(headingKey), { count: total });
  $("conflicts-sub").textContent = t("conflicts.sub");

  for (const entry of [...realConflicts, ...pending]) {
    const uncommitted = pending.includes(entry);
    const row = document.createElement("div");
    row.className = "conflict-item";
    const left = document.createElement("div");
    left.className = "conflict-item-left";

    const btnA = document.createElement("button");
    btnA.type = "button";
    btnA.className = "conflict-task-btn num";
    btnA.textContent = entry.a;
    btnA.addEventListener("click", () => openDetail(entry.a, btnA));

    const sep = document.createElement("span");
    sep.className = "muted";
    sep.textContent = "↔";

    const btnB = document.createElement("button");
    btnB.type = "button";
    btnB.className = "conflict-task-btn num";
    btnB.textContent = entry.b;
    btnB.addEventListener("click", () => openDetail(entry.b, btnB));

    const files = document.createElement("span");
    files.className = "conflict-files";
    files.textContent = (entry.files || []).join(", ");

    left.append(btnA, sep, btnB, files);
    const tag = document.createElement("span");
    tag.className = "conflict-tag";
    if (uncommitted) tag.classList.add("is-drift");
    tag.textContent = uncommitted ? t("conflicts.pendingTag") : t("conflicts.realTag");
    row.append(left, tag);
    list.append(row);
  }

  for (const entry of errors) {
    const row = document.createElement("div");
    row.className = "conflict-item";
    row.textContent = (entry.tasks || []).join(" ↔ ") + " · " + t("conflicts.unknown");
    list.append(row);
  }

  for (const entry of drift) {
    const row = document.createElement("div");
    row.className = "conflict-item";
    const left = document.createElement("div");
    left.className = "conflict-item-left";

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "conflict-task-btn num";
    btn.textContent = entry.task;
    btn.addEventListener("click", () => openDetail(entry.task, btn));

    const files = document.createElement("span");
    files.className = "conflict-files";
    files.textContent = (entry.files || []).join(", ");

    left.append(btn, files);
    const tag = document.createElement("span");
    tag.className = "conflict-tag is-drift";
    tag.textContent = t("conflicts.driftTag");
    row.append(left, tag);
    list.append(row);
  }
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

let quickFilterKey;
function renderQuickFilters() {
  const box = $("quick-filters");
  if (!box) return;
  const agents = [...new Set(state.tasks.map((r) => r.agent).filter(Boolean))].sort();
  // Keep the active filter removable if its last task just moved away.
  if (state.agentFilter && !agents.includes(state.agentFilter)) agents.push(state.agentFilter);
  const stale = state.quickFilter === "stale" || state.tasks.some((r) => r.stale);
  const ready = state.quickFilter === "ready" || state.tasks.some((r) => r.ready === true);
  const key = JSON.stringify([state.lang, agents, state.quickFilter, state.agentFilter, stale, ready]);
  if (quickFilterKey === key) return;
  quickFilterKey = key;
  const restorePicker = document.activeElement?.id === "agent-picker";
  box.textContent = "";

  const makePill = (label, pressed, onClick) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pill-filter";
    btn.setAttribute("aria-pressed", String(pressed));
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  };

  if (stale) {
    box.append(makePill(t("toolbar.onlyStale"), state.quickFilter === "stale", () => {
      state.quickFilter = state.quickFilter === "stale" ? null : "stale";
      renderQuickFilters();
      renderTaskList();
    }));
  }
  if (ready) {
    box.append(makePill(t("toolbar.onlyReady"), state.quickFilter === "ready", () => {
      state.quickFilter = state.quickFilter === "ready" ? null : "ready";
      renderQuickFilters();
      renderTaskList();
    }));
  }
  if (agents.length > 1 || state.agentFilter) {
    const select = document.createElement("select");
    select.id = "agent-picker";
    select.className = "pill-filter agent-picker";
    select.setAttribute("aria-label", t("toolbar.filterAgent"));
    select.append(new Option(t("toolbar.allAgents"), ""));
    for (const agent of agents) select.append(new Option(agent, agent));
    select.value = state.agentFilter || "";
    const choose = (agent) => {
      state.agentFilter = agent || null;
      renderQuickFilters();
      renderTaskList();
    };
    select.addEventListener("change", () => choose(select.value));
    const wrap = document.createElement("span");
    wrap.className = "agent-picker-wrap";
    wrap.append(select);
    box.append(wrap);
    if (restorePicker) select.focus({ preventScroll: true });
    if (agents.length > 8) return;
    const pills = document.createElement("div");
    pills.className = "agent-pills";
    pills.append(makePill(t("toolbar.allAgents"), !state.agentFilter, () => choose(null)));
    for (const agent of agents) {
      pills.append(makePill(agent, state.agentFilter === agent,
        () => choose(state.agentFilter === agent ? null : agent)));
    }
    box.append(pills);
  }
}

function readyBadge(row, compact) {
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
    const fullLabel = first ? `${t("readyNo")} (${first.code})` : t("readyNo");
    const label = compact ? t("readyNo") : fullLabel;
    span.title = fullLabel;
    span.innerHTML = `${svgIcon("close", 12)}<span>${escapeHTML(label)}</span>`;
    return span;
  }
  return null;
}

function depCountBadge(row) {
  const deps = Array.isArray(row.depends) ? row.depends.filter(Boolean) : [];
  if (!deps.length) return null;
  const span = document.createElement("span");
  span.className = "dep-count-pill num";
  const tip = fmt(t("taskMeta.dependsTooltip"), { ids: deps.join(", ") });
  span.title = tip;
  span.setAttribute("aria-label", tip);
  span.innerHTML = `${svgIcon("link", 11)}<span>${escapeHTML(String(deps.length))}</span>`;
  return span;
}

const STATUS_RANK = { review: 0, doing: 1, rework: 1, todo: 2, done: 3, dropped: 4 };

function matchesFilters(row, words) {
  if (state.statusFilter && row.status !== state.statusFilter) return false;
  if (state.agentFilter && row.agent !== state.agentFilter) return false;
  if (state.quickFilter === "stale" && !row.stale) return false;
  if (state.quickFilter === "ready" && row.ready !== true) return false;
  return BoardUI.matches(row, words);
}

function appendLatestNote(element, row) {
  if (row.runner_active || Number.isInteger(row.runner_exit)) {
    const run = document.createElement("span");
    run.className = "meta-pill";
    run.textContent = row.runner_active ? t("runner.running")
      : t("detailSections.agentRunExit", { code: row.runner_exit });
    element.append(run);
  }
  appendNotePreview(element, row.latest_note);
}

function appendNotePreview(element, preview) {
  if (!preview?.text) return;
  const line = document.createElement("span");
  line.className = "latest-note";
  const stamp = new Date(preview.timestamp);
  const when = Number.isFinite(stamp.getTime()) ? stamp.toLocaleTimeString(
    state.lang === "zh" ? "zh-CN" : "en-GB", { hour: "2-digit", minute: "2-digit", hour12: false }
  ) : "";
  line.textContent = when ? `${when} · ${preview.text}` : preview.text;
  line.title = [localDateTime(preview.timestamp), preview.text].join(" · ");
  element.append(line);
}

function applyNoteUpdates(updates) {
  const changed = new Map(updates.map(({ id, latest_note }) => [id, latest_note]));
  for (const row of state.progress || []) {
    if (changed.has(row.id)) row.latest_note = changed.get(row.id);
  }
  for (const row of state.tasks) {
    if (changed.has(row.id)) row.latest_note = changed.get(row.id);
  }
  renderLatestUpdate();
  for (const [id, preview] of changed) state.syncBatch?.notes?.set(id, preview);
  for (const card of $("task-rows").querySelectorAll("[data-id]")) {
    if (!changed.has(card.dataset.id)) continue;
    const preview = changed.get(card.dataset.id);
    const host = card.querySelector(".task-item-body") || card;
    host.querySelector(".latest-note")?.remove();
    appendNotePreview(host, preview);
  }
  if (changed.has(state.selected)) {
    state.noteRevision++;
    if (!state.detail && !$("detail-sec").hidden) {
      // The drawer may still be waiting for its first Git review.
      $("detail").querySelector(".latest-note")?.remove();
      appendNotePreview($("detail"), changed.get(state.selected));
    } else {
      refreshNoteHistory(state.selected);
    }
  }
  if (state.timelineVisible) refreshPanel(fetchEventsAsync);
  if (!state.syncBatch && state.liveState === "live") {
    state.lastSync = new Date();
    setLiveState("live");
  }
}

function taskCard(row) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "task-item";
  btn.setAttribute("role", "listitem");
  btn.dataset.id = row.id;
  btn.dataset.status = row.status;
  if (state.selected === row.id) btn.classList.add("selected");
  if (state.focusedTaskId === row.id) btn.classList.add("is-kbd-focused");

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

  const depPill = depCountBadge(row);
  if (depPill) meta.append(depPill);

  body.append(top, meta);
  appendLatestNote(body, row);

  const chevron = document.createElement("span");
  chevron.className = "task-chevron";
  chevron.setAttribute("aria-hidden", "true");
  chevron.innerHTML = svgIcon("chevron", 15);

  btn.append(body, chevron);
  btn.addEventListener("click", () => openDetail(row.id, btn));
  return btn;
}

function canDragKanban() {
  return !state.readOnly && !state.observe && Boolean(state.actionToken) && !state.actionBusy;
}

function getKanbanTransition(fromStatus, toStatus) {
  if (!fromStatus || !toStatus || fromStatus === toStatus) return null;
  const row = ALLOWED_KANBAN_TRANSITIONS[fromStatus];
  return row ? (row[toStatus] || null) : null;
}

function syncKanbanDraggable() {
  const enabled = canDragKanban();
  document.querySelectorAll("#task-rows .move-trigger").forEach(btn => { btn.disabled = !enabled; });
  document.querySelectorAll("#task-rows .kanban-card").forEach((card) => {
    card.draggable = enabled;
    card.setAttribute("draggable", enabled ? "true" : "false");
    card.classList.toggle("is-draggable", enabled);
  });
}

function clearKanbanDropStates() {
  BoardUI.clearSlot();
  document.querySelectorAll("#task-rows .kanban-col").forEach((el) => {
    el.classList.remove("is-drop-valid", "is-drop-invalid");
  });
  document.querySelectorAll("#task-rows .kanban-card.is-dragging").forEach((el) => {
    el.classList.remove("is-dragging");
  });
}

function invalidTransitionMessage(dragged, targetStatus) {
  const from = dragged.status;
  const to = targetStatus;
  const id = dragged.id;
  const fromLabel = t(`summary.${from}`);
  const toLabel = t(`summary.${to}`);
  if (from === "done") return t("dnd.invalidDone");
  if (from === "todo" && to !== "doing") return fmt(t("dnd.invalidTodo"), { id, to: toLabel });
  if (to === "done" && from !== "review") return fmt(t("dnd.invalidNotReview"), { id });
  if (to === "todo") return t("dnd.invalidToTodo");
  if (from === "review" && to === "doing") return fmt(t("dnd.invalidReviewToDoing"), { id });
  return fmt(t("dnd.invalidGeneric"), { id, from: fromLabel, to: toLabel });
}

// The write may already have succeeded when the follow-up read fails.
// Never invite a second submission just because the refresh went offline.
async function refreshAfterWrite(version, movedId) {
  try {
    const start = BoardUI.moveOrigin(movedId);
    await fetchAll();
    if (version !== state.repoVersion) return false;
    BoardUI.land(movedId, start);
    return true;
  } catch (error) {
    if (version === state.repoVersion) {
      showToast(t("ui.refreshFailed"), "warn");
      showError(error);
    }
    return false;
  }
}

async function runKanbanDirectTransition(taskId, labelFn, requestFn) {
  if (!canDragKanban()) return;
  const version = state.repoVersion;
  const repo = activeRepoKey();
  const trigger = document.activeElement;
  const card = trigger?.dataset.move === taskId && trigger.parentElement.querySelector(".kanban-card");
  // A disabled move control cannot keep keyboard focus while the write runs.
  if (card) card.focus({ preventScroll: true });
  state.actionBusy = true;
  syncKanbanDraggable();
  try {
    const result = await requestFn(repo);
    if (version !== state.repoVersion) return;
    showToast(labelFn(result), "ok");
    await refreshAfterWrite(version, taskId);
  } catch (error) {
    if (version === state.repoVersion) showToast(t("actions.actionFailed", { error: error.message || error }), "error");
  } finally {
    if (version === state.repoVersion) {
      state.actionBusy = false;
      syncKanbanDraggable();
      if (card && document.activeElement === card && trigger.isConnected) trigger.focus({ preventScroll: true });
      if (state.detail) renderDetailActions(state.detail);
      if (state.detail?.id === taskId) refreshOpenDetail();
    }
  }
}

function handleKanbanDrop(dragged, targetStatus) {
  if (!dragged || !targetStatus || dragged.status === targetStatus) return;
  if (!canDragKanban()) return;

  const action = getKanbanTransition(dragged.status, targetStatus);
  if (!action) {
    showToast(invalidTransitionMessage(dragged, targetStatus), "warn");
    return;
  }

  const id = dragged.id;
  if (action === "start") {
    runKanbanDirectTransition(
      id,
      (res) => fmt(t("actions.startedOk"), { branch: (res && res.branch) || "" }),
      (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/start`, null, repo), {}),
    );
    return;
  }
  if (action === "review") {
    runKanbanDirectTransition(
      id,
      () => fmt(t("actions.reviewOk"), { id }),
      (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/review`, null, repo), {}),
    );
    return;
  }
  if (action === "rework") {
    openDndReworkModal(dragged);
    return;
  }
  if (action === "done") {
    openDndDoneModal(dragged);
  }
}

function renderKanbanBoard(box, rows) {
  const grid = document.createElement("div");
  grid.className = "kanban-grid";
  const draggable = canDragKanban();
  const version = state.repoVersion;

  for (const status of KANBAN_STATUSES) {
    const col = document.createElement("div");
    col.className = "kanban-col";
    col.dataset.status = status;

    col.addEventListener("dragover", (event) => {
      if (!canDragKanban()) return;
      const dragged = state.dragTask;
      if (!dragged) return;
      const transition = getKanbanTransition(dragged.status, status);
      const isSame = dragged.status === status;
      if (transition) {
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
      } else if (!isSame) {
        event.preventDefault();
      }
      const last = grid.querySelector(".is-drop-valid, .is-drop-invalid");
      if (last === col) return;
      last?.classList.remove("is-drop-valid", "is-drop-invalid");
      col.classList.toggle("is-drop-valid", Boolean(transition));
      col.classList.toggle("is-drop-invalid", !transition);
      if (!transition) return BoardUI.clearSlot();
      // Preview the real sort position. Completed tasks are newest first
      // and a drop can end up outside the collapsed recent items.
      const before = visible.find(row => compare(dragged, row) < 0);
      const hidden = status === "done" && !state.showCompleted &&
        !before && visible.length === RECENT_DONE_LIMIT;
      BoardUI.previewDrop(col, dragged.id, before?.id, hidden);
    });

    col.addEventListener("dragleave", (event) => {
      if (event.relatedTarget && col.contains(event.relatedTarget)) return;
      BoardUI.clearSlot(col);
      col.classList.remove("is-drop-valid", "is-drop-invalid");
    });

    col.addEventListener("drop", (event) => {
      event.preventDefault();
      clearKanbanDropStates();
      const dragged = state.dragTask;
      state.dragTask = null;
      if (!canDragKanban()) return;
      if (!dragged || version !== state.repoVersion || !grid.isConnected) return;
      const current = state.tasks.find(item => item.id === dragged.id);
      if (current?.status !== dragged.status) return;
      handleKanbanDrop(dragged, status);
    });

    const compare = (a, b) => String(a.id).localeCompare(String(b.id)) * (status === "done" ? -1 : 1);
    const items = rows.filter(row => row.status === status).sort(compare);

    const head = document.createElement("div");
    head.className = "kanban-col-head";
    head.innerHTML =
      `<span class="kanban-col-title">${svgIcon(status, 14)}<span>${escapeHTML(t(`summary.${status}`))}</span></span>` +
      `<span class="kanban-col-count num">${escapeHTML(String(items.length))}</span>`;
    col.append(head);

    const visible = status === "done" && !state.showCompleted ? items.slice(0, RECENT_DONE_LIMIT) : items;
    if (!visible.length) {
      const empty = document.createElement("p");
      empty.className = "kanban-empty";
      empty.textContent = "—";
      col.append(empty);
    } else {
      for (const row of visible) {
        const card = document.createElement("button");
        card.type = "button";
        card.className = "kanban-card" + (row.stale ? " is-stale" : "") + (draggable ? " is-draggable" : "");
        card.dataset.id = row.id;
        card.dataset.status = row.status;
        if (state.selected === row.id) card.classList.add("selected");
        if (state.focusedTaskId === row.id) card.classList.add("is-kbd-focused");
        card.draggable = draggable;
        card.setAttribute("draggable", draggable ? "true" : "false");

        const top = document.createElement("div");
        top.className = "kanban-card-top";
        const idSpan = document.createElement("span");
        idSpan.className = "task-id num";
        idSpan.textContent = row.id;
        top.append(idSpan);
        if (row.stale) {
          const st = document.createElement("span");
          st.className = "stale-badge";
          st.innerHTML = `${svgIcon("warn", 11)}<span>${escapeHTML(t("stale.tag"))}</span>`;
          top.append(st);
        } else {
          const rb = readyBadge(row, true);
          if (rb) top.append(rb);
        }

        const title = document.createElement("div");
        title.className = "kanban-card-title";
        title.textContent = row.title;

        const meta = document.createElement("div");
        meta.className = "kanban-card-meta";
        const delta = row.ahead == null ? "" : ` · +${row.ahead}/−${row.behind}`;
        meta.innerHTML =
          `<span>${escapeHTML(row.agent || t("taskMeta.noAgent"))}</span>` +
          (delta ? `<span class="num">${escapeHTML(delta)}</span>` : "");
        const depPill = depCountBadge(row);
        if (depPill) meta.append(depPill);

        card.append(top, title, meta);
        appendLatestNote(card, row);
        card.addEventListener("dragstart", (event) => {
          if (!canDragKanban()) {
            event.preventDefault();
            return;
          }
          state.dragTask = { id: row.id, status: row.status, title: row.title };
          card.classList.add("is-dragging");
          if (event.dataTransfer) {
            event.dataTransfer.effectAllowed = "move";
            try {
              event.dataTransfer.setData("text/plain", row.id);
            } catch (e) { /* ignore */ }
          }
        });
        card.addEventListener("dragend", () => {
          card.classList.remove("is-dragging");
          clearKanbanDropStates();
          state.dragTask = null;
          state.dragJustEnded = true;
          if (dragEndTimer) clearTimeout(dragEndTimer);
          dragEndTimer = setTimeout(() => {
            state.dragJustEnded = false;
            dragEndTimer = null;
          }, 120);
        });
        card.addEventListener("click", () => {
          if (state.dragJustEnded) return;
          openDetail(row.id, card);
        });
        BoardUI.mountCard(col, card, row);
      }
      if (status === "done" && items.length > RECENT_DONE_LIMIT) {
        const more = document.createElement("button");
        more.type = "button";
        more.className = "group-toggle-btn";
        more.textContent = state.showCompleted
          ? t("hideExtraCompleted")
          : fmt(t("showAllCompleted"), { count: items.length });
        more.addEventListener("click", () => {
          state.showCompleted = !state.showCompleted;
          renderTaskList();
        });
        col.append(more);
      }
    }
    grid.append(col);
  }
  box.append(grid);
  BoardUI.mountLanes(grid);
}

function canWriteTasks() {
  return !state.observe && !state.readOnly && Boolean(state.actionToken);
}

function scrollToElementSmoothly(el) {
  if (!el || typeof el.scrollIntoView !== "function") return;
  el.scrollIntoView({ behavior: BoardUI.canAnimate() ? "smooth" : "instant", block: "start" });
}

function buildEmptyBoardCard() {
  const card = document.createElement("div");
  card.className = "empty-hero-card is-welcome";
  card.dataset.emptyKind = "welcome";

  const emblem = document.createElement("span");
  emblem.className = "empty-hero-emblem is-accent";
  emblem.setAttribute("aria-hidden", "true");
  emblem.innerHTML = svgIcon("board", 24);

  const heading = document.createElement("h3");
  heading.className = "empty-hero-title";
  animateSplitText(heading, t("emptyState.welcomeHeading"));

  const sub = document.createElement("p");
  sub.className = "empty-hero-sub";
  sub.textContent = t("emptyState.welcomeSub");

  card.append(emblem, heading, sub);

  if (canWriteTasks()) {
    const actions = document.createElement("div");
    actions.className = "empty-hero-actions";

    const createBtn = document.createElement("button");
    createBtn.id = "empty-create-btn";
    createBtn.type = "button";
    createBtn.className = "ctrl-btn ctrl-btn-accent";
    createBtn.innerHTML = `${svgIcon("plus", 15)}<span>${escapeHTML(t("emptyState.createFirst"))}</span>`;
    createBtn.addEventListener("click", openCreateModal);

    actions.append(createBtn);
    card.append(actions);
  }

  const tip = document.createElement("div");
  tip.className = "empty-hero-tip";

  const tipLabel = document.createElement("span");
  tipLabel.className = "empty-hero-tip-label";
  tipLabel.textContent = t("emptyState.cliTipLabel");

  const cmd = document.createElement("span");
  cmd.className = "empty-hero-cmd num";
  cmd.textContent = EMPTY_BOARD_CLI_TIP;

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "empty-hero-copy-btn";
  copyBtn.title = t("runner.copyCommand");
  copyBtn.setAttribute("aria-label", t("runner.copyCommand"));
  copyBtn.innerHTML = svgIcon("copy", 13);
  copyBtn.addEventListener("click", () =>
    BoardUI.copy(copyBtn, EMPTY_BOARD_CLI_TIP, t("emptyState.cliTipCopied")));

  tip.append(tipLabel, cmd, copyBtn);
  card.append(tip);
  return card;
}

function buildAllDoneCard(doneCount, totalFinished) {
  const card = document.createElement("div");
  card.className = "empty-hero-card is-done";
  card.dataset.emptyKind = "all-done";

  const emblem = document.createElement("span");
  emblem.className = "empty-hero-emblem is-emerald";
  emblem.setAttribute("aria-hidden", "true");
  emblem.innerHTML = svgIcon("check", 24);

  const headingKey = doneCount === 1 ? "emptyState.allDoneHeading" : "emptyState.allDoneHeadingPlural";
  const heading = document.createElement("h3");
  heading.className = "empty-hero-title num";
  heading.textContent = fmt(t(headingKey), { count: doneCount });

  const sub = document.createElement("p");
  sub.className = "empty-hero-sub";
  sub.textContent = t("emptyState.allDoneSub");

  const actions = document.createElement("div");
  actions.className = "empty-hero-actions";

  if (canWriteTasks()) {
    const newBtn = document.createElement("button");
    newBtn.id = "empty-new-task-btn";
    newBtn.type = "button";
    newBtn.className = "ctrl-btn ctrl-btn-accent";
    newBtn.innerHTML = `${svgIcon("plus", 15)}<span>${escapeHTML(t("actions.newTask"))}</span>`;
    newBtn.addEventListener("click", openCreateModal);
    actions.append(newBtn);
  }

  const showBtn = document.createElement("button");
  showBtn.id = "empty-show-completed-btn";
  showBtn.type = "button";
  showBtn.className = "ctrl-btn";
  showBtn.textContent = state.showCompleted
    ? t("emptyState.hideCompleted")
    : fmt(t("emptyState.showCompleted"), { count: totalFinished });
  showBtn.addEventListener("click", () => {
    const expanding = !state.showCompleted;
    state.showCompleted = expanding;
    renderTaskList();
    if (expanding) {
      scrollToElementSmoothly($("completed-toggle-btn"));
    }
  });
  actions.append(showBtn);

  const archiveBtn = document.createElement("button");
  archiveBtn.id = "empty-archive-btn";
  archiveBtn.type = "button";
  archiveBtn.className = "ctrl-btn";
  archiveBtn.innerHTML = `${svgIcon("archive", 14)}<span>${escapeHTML(t("emptyState.archiveManager"))}</span>`;
  archiveBtn.addEventListener("click", () => openArchiveModal(archiveBtn));
  actions.append(archiveBtn);

  card.append(emblem, heading, sub, actions);
  return card;
}

function getVisibleTaskElements() {
  const listSec = $("task-list-sec");
  if (!listSec || listSec.hidden) return [];
  return [...document.querySelectorAll("#task-rows [data-id]")].filter((el) => {
    if (el.hidden || el.closest("[hidden]")) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    return el.offsetParent !== null || el.getClientRects().length > 0;
  });
}

function applyKbdFocusHighlight(scroll) {
  document.querySelectorAll("#task-rows .is-kbd-focused").forEach((el) => {
    if (!state.focusedTaskId || el.dataset.id !== state.focusedTaskId) {
      el.classList.remove("is-kbd-focused");
    }
  });
  if (!state.focusedTaskId) return null;
  const rows = getVisibleTaskElements();
  const target = rows.find((el) => el.dataset.id === state.focusedTaskId) || null;
  if (!target) {
    if (!state.tasks.some((item) => item.id === state.focusedTaskId)) {
      state.focusedTaskId = null;
    }
    return null;
  }
  target.classList.add("is-kbd-focused");
  if (scroll && typeof target.scrollIntoView === "function") {
    target.scrollIntoView({
      block: "nearest", inline: "nearest",
      behavior: BoardUI.canAnimate() ? "smooth" : "instant",
    });
  }
  return target;
}

function renderTaskList() {
  const box = $("task-rows");
  const saved = BoardUI.beforeRender(box);
  box.textContent = "";
  renderTaskListContent(box);
  applyKbdFocusHighlight(false);
  BoardUI.afterRender(box, saved);
}

function renderTaskListContent(box) {

  const activeCount = state.tasks.filter((r) => ["doing", "review", "rework"].includes(r.status)).length;
  $("task-list-sub").textContent = fmt(t("taskListSub"), {
    active: activeCount,
    total: state.tasks.length,
  });

  const words = BoardUI.queryTerms(state.searchQuery);
  const filtered = BoardUI.byDate(state.tasks.filter(row => matchesFilters(row, words)));
  const filterBar = $("task-filter-bar");
  const hasExplicitFilter = Boolean(
    state.statusFilter || state.agentFilter || state.quickFilter || state.searchQuery.trim() || BoardUI.hasDates()
  );
  if (hasExplicitFilter) {
    filterBar.hidden = false;
    const showingText = fmt(t("taskFilterShowing"), {
      shown: filtered.length,
      total: state.tasks.length,
    });
    if (state.statusFilter) {
      $("task-filter-label").textContent =
        `${fmt(t("taskFilterLabel"), { status: t(`summary.${state.statusFilter}`) })} · ${showingText}`;
    } else {
      $("task-filter-label").textContent = showingText;
    }
  } else {
    filterBar.hidden = true;
  }

  if (!state.tasks.length) {
    if (hasExplicitFilter) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = t("taskFilterEmpty");
      box.append(empty);
    } else {
      box.append(buildEmptyBoardCard());
    }
    return;
  }

  if (state.viewMode === "table") {
    BoardUI.renderTable(box, filtered);
    return;
  }

  if (!filtered.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = t("taskFilterEmpty");
    box.append(empty);
    return;
  }

  const openCount = state.tasks.filter((row) =>
    ["todo", "doing", "review", "rework"].includes(row.status)
  ).length;
  const allFinished = state.tasks
    .filter((row) => ["done", "dropped"].includes(row.status))
    .sort((a, b) => String(b.id).localeCompare(String(a.id)));
  const doneCount = state.tasks.filter((row) => row.status === "done").length;

  if (!hasExplicitFilter && openCount === 0 && allFinished.length > 0) {
    box.append(buildAllDoneCard(doneCount > 0 ? doneCount : allFinished.length, allFinished.length));
    const toggle = document.createElement("button");
    toggle.id = "completed-toggle-btn";
    toggle.type = "button";
    toggle.className = "group-toggle-btn";
    toggle.setAttribute("aria-expanded", String(state.showCompleted));
    toggle.textContent =
      (state.showCompleted ? "▾ " : "▸ ") +
      fmt(t("completedToggle"), { count: allFinished.length });
    toggle.addEventListener("click", () => {
      state.showCompleted = !state.showCompleted;
      renderTaskList();
    });
    box.append(toggle);
    if (state.showCompleted) {
      for (const row of allFinished) box.append(taskCard(row));
    }
    return;
  }

  if (state.viewMode === "board" && !state.statusFilter) {
    renderKanbanBoard(box, filtered);
    return;
  }

  if (hasExplicitFilter) {
    const matched = [...filtered].sort((a, b) =>
      (STATUS_RANK[a.status] ?? 9) - (STATUS_RANK[b.status] ?? 9) ||
      String(b.id).localeCompare(String(a.id)));
    for (const row of matched) box.append(taskCard(row));
    return;
  }

  const unfinished = filtered
    .filter((row) => !["done", "dropped"].includes(row.status))
    .sort((a, b) =>
      (STATUS_RANK[a.status] ?? 9) - (STATUS_RANK[b.status] ?? 9) ||
      String(a.id).localeCompare(String(b.id)));
  const finished = filtered
    .filter((row) => ["done", "dropped"].includes(row.status))
    .sort((a, b) => String(b.id).localeCompare(String(a.id)));

  for (const row of unfinished) box.append(taskCard(row));

  if (finished.length) {
    const toggle = document.createElement("button");
    toggle.id = "completed-toggle-btn";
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

function renderDetailHeader(row) {
  prChecks.sync();
  $("detail-id-badge").textContent = row.id;
  $("detail-status-slot").replaceChildren();
  if (row.status) $("detail-status-slot").append(statusBadge(row.status));
  $("detail-heading").textContent = row.title || row.id;
  const link = $("detail-pr-link");
  const url = safeGitHubUrl(row.pr_url);
  const pr = url.match(/^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/([1-9]\d*)\/?$/);
  link.hidden = !pr;
  if (pr) {
    link.href = url;
    link.textContent = `PR #${pr[1]} ↗`;
  } else {
    link.removeAttribute("href");
    link.textContent = "";
  }
}

function pendingDetail(id) {
  BoardUI.clearCopies($("detail-sec"));
  // Show the selected sheet immediately. Wait for the review before exposing
  // any action or verdict. A late response cannot reopen a dismissed drawer.
  const row = state.tasks.find(item => item.id === id) || { id };
  state.detail = null;
  cancelNoteRead();
  cancelDetailRefresh();
  $("detail-sec").hidden = false;
  syncBodyScrollLock();
  renderDetailHeader(row);
  $("detail-actions").replaceChildren();
  $("copy-handoff").hidden = true;
  $("copy-pr").hidden = true;
  setActionStatus("", false);
  const msg = document.createElement("p");
  msg.className = "muted";
  msg.setAttribute("role", "status");
  msg.textContent = t("live.loadingDetail");
  $("detail").replaceChildren(msg);
  appendLatestNote($("detail"), row);
  $("detail-close").focus();
}

function openDetail(id, triggerEl, checks = false) {
  closeDoctorModal();
  closeRadarModal();
  closeStandupModal();
  closeArchiveModal();
  closePrModal({ skipFocus: true });
  if (!state.detail || state.detail.id !== id) {
    $("rework-note-input").value = "";
    stopRunLogPolling();
    state.diffCache = {};
    state.diffOpenFiles = new Set();
    state.editOpen = false;
    state.runLogExpanded = false;
    state.runLogText = null;
    state.runLogData = null;
    state.runLogFetchToken = null;
    state.runPreview = null;
    state.runToken = null;
    state.runBusy = null;
  }
  state.lastFocus = triggerEl || document.activeElement;
  state.lastFocusId = id;
  updateSelectionHighlight(id);
  $("rework-box").hidden = true;
  if (state.detail?.id !== id) pendingDetail(id);
  renderDetail(id, { preserveFocus: false, checks });
}

function safeGitHubUrl(rawUrl) {
  if (typeof rawUrl !== "string") return "";
  const trimmed = rawUrl.trim();
  if (!trimmed.startsWith("https://github.com/")) return "";
  if (/[\s<>"'`]/.test(trimmed)) return "";
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:" || parsed.hostname !== "github.com") return "";
    return parsed.href;
  } catch (e) {
    return "";
  }
}

function formatIssueLabel(rawIssue, rawUrl) {
  const text = rawIssue != null ? String(rawIssue).trim() : "";
  if (text) return /^\d+$/.test(text) ? `#${text}` : text;
  const url = typeof rawUrl === "string" ? rawUrl.trim() : "";
  if (!url) return "";
  const match = url.match(/\/issues\/(\d+)(?:[/?#]|$)/);
  if (match) return `#${match[1]}`;
  return url;
}

function getConfiguredRunner(agent) {
  if (!agent || !state.runners || !Array.isArray(state.runners.configured)) return null;
  return state.runners.configured.find(
    (item) => item && item.agent === agent && Boolean(item.has_command)
  ) || null;
}

function extractRunLogOutput(payload) {
  if (!payload || typeof payload !== "object") return "";
  if (typeof payload.output === "string") return payload.output;
  if (typeof payload.log_tail === "string") return payload.log_tail;
  return "";
}

function extractRunExitCode(payload, detail) {
  if (payload && payload.exit_code != null) return payload.exit_code;
  if (payload && payload.last_run && payload.last_run.exit_code != null) return payload.last_run.exit_code;
  if (detail && detail.last_agent_run && detail.last_agent_run.exit_code != null) return detail.last_agent_run.exit_code;
  return null;
}

function stopRunLogPolling() {
  if (state.runPollTimer) {
    clearTimeout(state.runPollTimer);
    state.runPollTimer = null;
  }
  state.runPollTaskId = null;
  state.runPollToken = null;
}

function startRunLogPolling(taskId, repoOverride) {
  if (!taskId || state.observe || state.suspended) return;
  if (state.runPollTaskId === taskId && state.runPollTimer) return;
  stopRunLogPolling();
  const repo = repoOverride !== undefined
    ? repoOverride
    : (state.detailRepo != null ? state.detailRepo : activeRepoKey());
  const token = Symbol("run-poll");
  state.runPollTaskId = taskId;
  state.runPollToken = token;
  let consecutiveErrors = 0;

  const scheduleNext = () => {
    if (state.runPollToken !== token || repo !== activeRepoKey()) return;
    state.runPollTimer = setTimeout(pollOnce, RUN_POLL_INTERVAL_MS);
  };

  // A callback from a previous drawer must never stop a newer poll.
  const stillPolling = () => {
    if (state.runPollToken !== token) return false;
    if (repo !== activeRepoKey() || state.suspended || state.observe ||
        $("detail-sec").hidden || state.detail?.id !== taskId) {
      stopRunLogPolling();
      return false;
    }
    return true;
  };

  const pollOnce = async () => {
    if (!stillPolling()) return;
    state.runPollTimer = null;
    try {
      const payload = await fetchJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(taskId)}/run-log`, null, repo));
      if (!stillPolling()) return;
      consecutiveErrors = 0;
      const wasRunning = Boolean(
        state.runLogData && state.runLogData.taskId === taskId && state.runLogData.running
      );
      state.runLogData = { ...payload, taskId };
      state.runLogText = extractRunLogOutput(payload);

      if (payload && payload.running) {
        renderAgentRunSection(state.detail);
        scheduleNext();
        return;
      }

      stopRunLogPolling();
      renderAgentRunSection(state.detail);
      if (wasRunning) {
        const wasCancelled = Boolean(
          (payload && payload.cancelled)
          || (payload && payload.status === "cancelled")
          || (payload && payload.last_run && payload.last_run.cancelled)
        );
        const exitCode = extractRunExitCode(payload, state.detail);
        if (wasCancelled) {
          showToast(fmt(t("runner.cancelledOk"), { id: taskId }), "warn");
        } else if (exitCode === 0) {
          showToast(fmt(t("runner.finishedOk"), { id: taskId }), "ok");
        } else if (exitCode != null) {
          showToast(fmt(t("runner.finishedFail"), { id: taskId, code: exitCode }), "warn");
        } else {
          showToast(fmt(t("runner.finishedGeneric"), { id: taskId }), "ok");
        }
        fetchAll().catch(() => {});
      }
    } catch (error) {
      if (!stillPolling()) return;
      consecutiveErrors += 1;
      if (consecutiveErrors < 5) {
        scheduleNext();
      } else {
        stopRunLogPolling();
      }
    }
  };

  scheduleNext();
}

async function fetchRunLogForDetail(taskId, options) {
  if (!taskId || state.observe) return null;
  const expandOnDone = Boolean(options && options.expandOnDone);
  const repo = options && options.repo !== undefined
    ? options.repo
    : (state.detailRepo != null ? state.detailRepo : activeRepoKey());
  const token = Symbol("run-log-fetch");
  state.runLogFetchToken = token;
  try {
    const payload = await fetchJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(taskId)}/run-log`, null, repo));
    if (
      state.runLogFetchToken !== token
      || repo !== activeRepoKey()
      || $("detail-sec").hidden
      || !state.detail
      || state.detail.id !== taskId
    ) {
      return null;
    }
    state.runLogData = { ...payload, taskId };
    const hasLog = Boolean(
      payload && (payload.exists || payload.has_run || payload.last_run || payload.running || payload.output || payload.log_tail)
    );
    state.runLogText = hasLog ? extractRunLogOutput(payload) : null;
    if (expandOnDone) state.runLogExpanded = true;
    renderAgentRunSection(state.detail);
    if (payload && payload.running) {
      startRunLogPolling(taskId, repo);
    } else if (state.runPollTaskId === taskId) {
      stopRunLogPolling();
    }
    return payload;
  } catch (error) {
    if (
      expandOnDone
      && state.runLogFetchToken === token
      && repo === activeRepoKey()
      && state.detail
      && state.detail.id === taskId
    ) {
      state.runLogExpanded = true;
      state.runLogText = String(error.message || error);
      renderAgentRunSection(state.detail);
    }
    return null;
  }
}

// Runner writes outlive suspension of panel reads, but belong to one drawer.
function beginRunnerAction(action, detail, repo) {
  const token = Symbol(action);
  state.runToken = token;
  state.runBusy = action;
  renderAgentRunSection(detail);
  return () => state.runToken === token && repo === activeRepoKey();
}

function finishRunnerAction() {
  state.runToken = null;
  state.runBusy = null;
  if (state.detail && !$("detail-sec").hidden) renderAgentRunSection(state.detail);
}

async function previewTaskRunner(detail) {
  if (!detail || !canWriteTasks() || state.runBusy) return;
  const taskId = detail.id;
  const repo = state.detailRepo != null ? state.detailRepo : activeRepoKey();
  const currentRun = beginRunnerAction("preview", detail, repo);
  try {
    const res = await postJSON(
      apiUrl(`/api/v1/tasks/${encodeURIComponent(taskId)}/run`, null, repo),
      { dry_run: true, lang: state.lang || "en" },
    );
    if (!currentRun() || !state.detail || state.detail.id !== taskId || $("detail-sec").hidden) return;
    state.runPreview = {
      taskId,
      command: String((res && res.command) || ""),
      prompt: String(res?.prompt_preview || ""),
      worktree: String((res && res.worktree) || ""),
      agent: String((res && res.agent) || detail.agent || ""),
    };
  } catch (error) {
    if (!currentRun()) return;
    const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
    setActionStatus(msg, true);
    showToast(msg, "error");
  } finally {
    if (currentRun()) finishRunnerAction();
  }
}

async function startTaskRunner(detail) {
  if (!detail || !canWriteTasks() || state.runBusy) return;
  const taskId = detail.id;
  const repo = state.detailRepo != null ? state.detailRepo : activeRepoKey();
  const shouldStart = detail.status === "todo" || detail.status === "rework";
  // Invalidate any pre-launch /run-log fetch so a delayed response cannot overwrite the new run.
  state.runLogFetchToken = Symbol("run-log-launch");
  const currentRun = beginRunnerAction("run", detail, repo);
  try {
    const res = await postJSON(
      apiUrl(`/api/v1/tasks/${encodeURIComponent(taskId)}/run`, null, repo),
      { dry_run: false, start: shouldStart, lang: state.lang || "en" },
    );
    if (!currentRun() || !state.detail || state.detail.id !== taskId || $("detail-sec").hidden) return;
    const agentName = (res && res.agent) || detail.agent || "";
    const msg = fmt(t("runner.startedOk"), { id: taskId, agent: agentName });
    setActionStatus(msg, false);
    showToast(msg, "ok");

    if (res && res.running === false) {
      await fetchRunLogForDetail(taskId, { repo });
      if (currentRun()) fetchAll().catch(() => {});
      return;
    }

    state.runLogFetchToken = Symbol("run-log-running");
    state.runLogData = {
      taskId,
      exists: true,
      running: true,
      status: "running",
      exit_code: null,
      output: "",
    };
    state.runLogText = "";
    state.runLogExpanded = true;
    renderAgentRunSection(state.detail);
    startRunLogPolling(taskId, repo);
    if (shouldStart) {
      fetchAll().catch(() => {});
    }
  } catch (error) {
    if (!currentRun()) return;
    if (error && error.status === 409) {
      const msg = error.message || fmt(t("runner.alreadyRunning"), { id: taskId });
      setActionStatus(msg, false);
      showToast(msg, "warn");
      fetchRunLogForDetail(taskId, { repo });
    } else {
      const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
      setActionStatus(msg, true);
      showToast(msg, "error");
    }
  } finally {
    if (currentRun()) finishRunnerAction();
  }
}

async function cancelTaskRunner(detail) {
  if (!detail || !canWriteTasks() || state.runBusy) return;
  const taskId = detail.id;
  const repo = state.detailRepo != null ? state.detailRepo : activeRepoKey();
  state.runLogFetchToken = Symbol("run-log-cancel");
  const currentRun = beginRunnerAction("cancel", detail, repo);
  try {
    const res = await postJSON(
      apiUrl(`/api/v1/tasks/${encodeURIComponent(taskId)}/run/cancel`, null, repo),
      {},
    );
    if (!currentRun()) return;
    const cancelled = !(res && (res.cancelled === false || res.canceled === false));
    const msg = cancelled
      ? fmt(t("runner.cancelledOk"), { id: taskId })
      : fmt(t("runner.cancelNotRunning"), { id: taskId });
    setActionStatus(msg, false);
    showToast(msg, cancelled ? "warn" : "ok");
    if (state.runPollTaskId === taskId) {
      stopRunLogPolling();
    }
    if (state.runLogData && state.runLogData.taskId === taskId) {
      state.runLogData = {
        ...state.runLogData,
        running: Boolean(res && res.running === true),
        cancelled,
        status: (res && res.status) || (cancelled ? "cancelled" : state.runLogData.status),
      };
    }
    if (state.detail && state.detail.id === taskId && !$("detail-sec").hidden) {
      renderAgentRunSection(state.detail);
      await fetchRunLogForDetail(taskId, { repo });
    }
    if (currentRun()) {
      fetchAll().catch(() => {});
    }
  } catch (error) {
    if (!currentRun()) return;
    if (error && (error.status === 409 || error.status === 404)) {
      const msg = error.message || fmt(t("runner.cancelNotRunning"), { id: taskId });
      setActionStatus(msg, false);
      showToast(msg, "warn");
      if (state.detail && state.detail.id === taskId && !$("detail-sec").hidden) {
        await fetchRunLogForDetail(taskId, { repo });
      }
    } else {
      const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
      setActionStatus(msg, true);
      showToast(msg, "error");
    }
  } finally {
    if (currentRun()) finishRunnerAction();
  }
}

function renderAgentRunSection(detail) {
  const container = $("detail-agent-run");
  if (!container || !detail) return;

  const isRunnableStatus = ["todo", "doing", "review", "rework"].includes(detail.status);
  const runnerSpec = getConfiguredRunner(detail.agent);
  const canUseRunner = Boolean(isRunnableStatus && runnerSpec && canWriteTasks());
  const runLog = state.runLogData && state.runLogData.taskId === detail.id ? state.runLogData : null;
  const isRunning = Boolean(runLog && runLog.running);
  const canCancelRun = Boolean(isRunning && canWriteTasks());
  const preview = state.runPreview && state.runPreview.taskId === detail.id ? state.runPreview : null;
  const hasRunRecord = Boolean(
    detail.last_agent_run
    || (runLog && (runLog.exists || runLog.has_run || runLog.last_run || runLog.output || runLog.log_tail))
  );

  if (!canUseRunner && !isRunning && !hasRunRecord && !preview) {
    container.hidden = true;
    container.textContent = "";
    return;
  }

  container.hidden = false;

  const headingLabel = (canUseRunner || isRunning)
    ? t("detailSections.agentRunSection")
    : t("detailSections.agentRun");

  const metaParts = [];
  if (isRunning) {
    metaParts.push(
      `<span class="runner-live-pill is-running" role="status" aria-live="polite">` +
        `<span class="runner-live-dot" aria-hidden="true"></span>` +
        `<span>${escapeHTML(t("runner.running"))}</span>` +
      `</span>`
    );
  } else if (hasRunRecord) {
    const exitCode = extractRunExitCode(runLog, detail);
    const lastRun = (runLog && runLog.last_run) || detail.last_agent_run || null;
    if (exitCode != null) {
      const okCls = exitCode === 0 ? "ok" : "bad";
      metaParts.push(
        `<span class="chip ${okCls}"><span class="chip-dot" aria-hidden="true"></span><span class="num">${escapeHTML(fmt(t("detailSections.agentRunExit"), { code: exitCode }))}</span></span>`
      );
    } else if (runLog && runLog.status) {
      metaParts.push(
        `<span class="chip"><span class="chip-dot" aria-hidden="true"></span><span>${escapeHTML(String(runLog.status))}</span></span>`
      );
    }
    if (lastRun && lastRun.duration != null) {
      metaParts.push(`<span class="num">${escapeHTML(`${lastRun.duration}s`)}</span>`);
    }
    if (lastRun && lastRun.timestamp) {
      metaParts.push(`<span class="num">${escapeHTML(localDateTime(lastRun.timestamp))}</span>`);
    }
  } else if (runnerSpec) {
    const hintText = runnerSpec.timeout != null
      ? fmt(t("runner.readyHintTimeout"), { agent: runnerSpec.agent, timeout: formatDuration(runnerSpec.timeout) })
      : fmt(t("runner.readyHint"), { agent: runnerSpec.agent });
    metaParts.push(`<span class="runner-ready-hint num">${escapeHTML(hintText)}</span>`);
  }

  const controlParts = [];
  if (canUseRunner) {
    const previewBusy = state.runBusy === "preview";
    const runStarting = state.runBusy === "run";
    const disablePreview = Boolean(state.runBusy);
    const disableRun = Boolean(state.runBusy || isRunning);
    controlParts.push(
      `<button id="runner-preview-btn" class="ctrl-btn ctrl-btn-compact" type="button"${disablePreview ? " disabled" : ""}>` +
        `${svgIcon("eye", 13)}<span>${escapeHTML(previewBusy ? t("actions.working") : t("runner.preview"))}</span>` +
      `</button>`
    );
    controlParts.push(
      `<button id="runner-start-btn" class="ctrl-btn ctrl-btn-compact ctrl-btn-accent" type="button"${disableRun ? " disabled" : ""}>` +
        `${svgIcon("play", 13)}<span>${escapeHTML(runStarting ? t("actions.working") : t("runner.runAgent"))}</span>` +
      `</button>`
    );
  }
  if (canCancelRun) {
    const cancelBusy = state.runBusy === "cancel";
    const disableCancel = Boolean(state.runBusy);
    controlParts.push(
      `<button id="runner-cancel-btn" class="ctrl-btn ctrl-btn-compact ctrl-btn-cancel-run" type="button"${disableCancel ? " disabled" : ""}>` +
        `${svgIcon("stop", 13)}<span>${escapeHTML(cancelBusy ? t("runner.cancelling") : t("runner.cancelRun"))}</span>` +
      `</button>`
    );
  }
  if (hasRunRecord || isRunning || (state.runLogText != null && state.runLogText.length > 0)) {
    controlParts.push(
      `<button id="run-log-toggle" class="text-action" type="button">${escapeHTML(state.runLogExpanded ? t("detailSections.agentRunHide") : t("detailSections.agentRunExpand"))}</button>`
    );
  }

  let previewHtml = "";
  if (preview) {
    const worktreeLine = preview.worktree
      ? `<div class="run-preview-meta num">${escapeHTML(fmt(t("runner.previewWorktree"), { path: preview.worktree }))}</div>`
      : "";
    const prompt = preview.prompt
      ? `<details class="run-prompt"${$("detail-agent-run").querySelector(".run-prompt[open]") ? " open" : ""}>` +
        `<summary>${escapeHTML(t("runner.inspectPrompt"))}</summary>` +
        `<pre class="run-preview-cmd">${escapeHTML(preview.prompt)}</pre></details>`
      : "";
    previewHtml =
      `<div class="run-preview-box">` +
        `<div class="run-preview-head">` +
          `<span class="run-preview-title">${escapeHTML(t("runner.previewTitle"))}</span>` +
          `<span class="run-preview-actions">` +
            `<button id="runner-preview-copy" class="text-action run-preview-btn" type="button">${svgIcon("copy", 12)}${escapeHTML(t(preview.prompt ? "runner.copyPrompt" : "runner.copyCommand"))}</button>` +
            `<button id="runner-preview-close" class="icon-btn run-preview-close" type="button" aria-label="${escapeHTML(t("close"))}">${svgIcon("close", 12)}</button>` +
          `</span>` +
        `</div>` +
        `<pre class="run-preview-cmd num">${escapeHTML(preview.command)}</pre>` +
        worktreeLine + prompt +
      `</div>`;
  }

  let runLogPre = "";
  if (state.runLogExpanded) {
    const logContent = state.runLogText && state.runLogText.length > 0
      ? state.runLogText
      : (isRunning ? t("runner.waitingOutput") : t("runner.emptyOutput"));
    runLogPre = `<pre id="detail-run-log-pre" class="run-log-pre">${escapeHTML(logContent)}</pre>`;
  }

  container.innerHTML =
    `<h3 class="detail-section-title">${escapeHTML(headingLabel)}</h3>` +
    `<div class="run-log-card">` +
      `<div class="run-log-head">` +
        `<span class="run-log-meta">${metaParts.join("")}</span>` +
        `<span class="run-log-controls">${controlParts.join("")}</span>` +
      `</div>` +
      (canUseRunner && runnerSpec.protocol === "agy"
        ? `<p class="run-preview-meta">${escapeHTML(t("runner.agyNotice"))}</p>` : "") +
      previewHtml +
      runLogPre +
    `</div>`;

  const previewBtn = $("runner-preview-btn");
  if (previewBtn) {
    previewBtn.addEventListener("click", () => previewTaskRunner(detail));
  }
  const startBtn = $("runner-start-btn");
  if (startBtn) {
    startBtn.addEventListener("click", () => startTaskRunner(detail));
  }
  const cancelBtn = $("runner-cancel-btn");
  if (cancelBtn) {
    cancelBtn.addEventListener("click", () => cancelTaskRunner(detail));
  }
  const copyCmdBtn = $("runner-preview-copy");
  if (copyCmdBtn && preview) {
    copyCmdBtn.addEventListener("click", () =>
      BoardUI.copy(copyCmdBtn, preview.prompt || preview.command, t(preview.prompt ? "copied" : "runner.copiedCommand")));
  }
  const closePreviewBtn = $("runner-preview-close");
  if (closePreviewBtn) {
    closePreviewBtn.addEventListener("click", () => {
      state.runPreview = null;
      renderAgentRunSection(detail);
    });
  }
  const runLogToggle = $("run-log-toggle");
  if (runLogToggle) {
    runLogToggle.addEventListener("click", async () => {
      if (state.runLogExpanded) {
        state.runLogExpanded = false;
        renderAgentRunSection(detail);
        return;
      }
      state.runLogExpanded = true;
      if (state.runLogText == null || isRunning) {
        renderAgentRunSection(detail);
        await fetchRunLogForDetail(detail.id, { expandOnDone: true });
      } else {
        renderAgentRunSection(detail);
      }
    });
  }
  const preEl = $("detail-run-log-pre");
  if (preEl && isRunning) {
    preEl.scrollTop = preEl.scrollHeight;
  }
}

function setActionStatus(message, isError) {
  const el = $("copy-result");
  el.textContent = message || "";
  el.classList.toggle("error", Boolean(isError));
}

async function runTaskAction(labelFn, requestFn, applyResult) {
  if (state.actionBusy) return;
  const taskId = state.detail?.id;
  const version = state.repoVersion;
  const repo = state.detailRepo ?? activeRepoKey();
  const sameRepo = () => version === state.repoVersion && repo === activeRepoKey();
  const stillOpen = () => sameRepo() && state.detail?.id === taskId && state.selected === taskId;
  state.actionBusy = true;
  syncKanbanDraggable();
  setActionStatus(t("actions.working"), false);
  renderDetailActions(state.detail);
  try {
    const result = await requestFn(repo);
    // A confirmed write stays successful even when the next Git read fails.
    if (!sameRepo()) return;
    const msg = labelFn(result);
    if (stillOpen()) setActionStatus(msg, false);
    showToast(msg, "ok");
    if (applyResult) {
      if (stillOpen()) applyResult(result);
      // Note acknowledgements do not require a second full-board read.
      if (!state.noteUpdates || state.stream?.readyState !== EventSource.OPEN) fetchAll().catch(showError);
      return;
    }
    await fetchAll().catch(showError);
    if (taskId && stillOpen() && !state.editOpen && !state.suspended) {
      await renderDetail(taskId, { preserveFocus: true });
    }
  } catch (error) {
    if (!sameRepo()) return;
    const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
    if (stillOpen()) setActionStatus(msg, true);
    showToast(msg, "error");
  } finally {
    if (version === state.repoVersion) {
      state.actionBusy = false;
      syncKanbanDraggable();
      if (state.detail) renderDetailActions(state.detail);
    }
  }
}

function cancelSheetEdit() {
  // Dismissing an unsaved sheet is local. A slow or failed Git refresh
  // must not leave the form open or replace a draft in the note composer.
  state.editOpen = false;
  $("detail-edit-form")?.remove();
  const toggle = $("detail-edit-toggle");
  toggle?.setAttribute("aria-expanded", "false");
  toggle?.focus();
}

function renderDetailActions(detail) {
  const box = $("detail-actions");
  if (!box) return;
  box.textContent = "";
  if (!detail || state.readOnly || !state.actionToken) return;

  const id = detail.id;
  const status = detail.status;
  const row = state.tasks.find((item) => item.id === id) || {};
  const makeBtn = (label, cls, onClick, disabled) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `ctrl-btn ${cls || ""}`.trim();
    btn.textContent = label;
    btn.disabled = Boolean(state.actionBusy || disabled);
    btn.addEventListener("click", onClick);
    return btn;
  };

  if (status === "todo" || status === "rework") {
    box.append(makeBtn(
      status === "todo" ? t("actions.start") : t("actions.resume"),
      "ctrl-btn-accent",
      () => runTaskAction(
        (res) => fmt(t("actions.startedOk"), { branch: res.branch || "" }),
        (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/start`, null, repo), {}),
      ),
    ));
  }

  if (["doing", "review", "rework"].includes(status) && detail.branch) {
    box.append(makeBtn(
      t("actions.checkTest"),
      "",
      () => runTaskAction(
        (res) => res.ok
          ? fmt(t("actions.checkOk"), { files: res.changed_files || 0 })
          : fmt(t("actions.checkFail"), { code: (res.test && res.test.exit_code != null) ? res.test.exit_code : 1 }),
        (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/check`, null, repo), { run_tests: true }),
      ),
    ));

    if (row.behind && row.behind > 0) {
      box.append(makeBtn(
        fmt(t("actions.syncTarget"), { behind: row.behind }),
        "",
        () => runTaskAction(
          (res) => res.up_to_date
            ? t("actions.syncUpToDate")
            : fmt(t("actions.syncOk"), { behind: res.behind || 0, branch: res.branch || "" }),
          (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/sync`, null, repo), { mode: "rebase", dry_run: false }),
        ),
      ));
      box.append(makeBtn(
        t("actions.syncDryRun"),
        "",
        async () => {
          if (state.actionBusy) return;
          const repo = state.detailRepo != null ? state.detailRepo : activeRepoKey();
          state.actionBusy = true;
          syncKanbanDraggable();
          setActionStatus(t("actions.working"), false);
          renderDetailActions(state.detail);
          try {
            const res = await postJSON(
              apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/sync`, null, repo),
              { mode: "rebase", dry_run: true },
            );
            if (repo !== activeRepoKey()) return;
            const msg = res.up_to_date
              ? t("actions.syncUpToDate")
              : (res.clean
                ? fmt(t("actions.syncClean"), { behind: res.behind || 0 })
                : fmt(t("actions.syncConflict"), { files: (res.conflicts || []).join(", ") }));
            setActionStatus(msg, !res.clean);
            showToast(msg, res.clean ? "ok" : "error");
          } catch (error) {
            if (repo !== activeRepoKey()) return;
            const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
            setActionStatus(msg, true);
            showToast(msg, "error");
          } finally {
            state.actionBusy = false;
            syncKanbanDraggable();
            if (state.detail) renderDetailActions(state.detail);
          }
        },
      ));
    }
  }

  if (status === "doing") {
    box.append(makeBtn(
      t("actions.markReview"),
      "",
      () => runTaskAction(
        () => fmt(t("actions.reviewOk"), { id }),
        (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/review`, null, repo), {}),
      ),
    ));
  }

  if (status === "review") {
    const blocked = detail.ready === false;
    box.append(makeBtn(
      t("actions.mergeDone"),
      "ctrl-btn-success",
      () => runTaskAction(
        () => fmt(t("actions.doneOk"), { id }),
        (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/done`, null, repo), { merge: true, clean: false }),
      ),
      blocked,
    ));
    box.append(makeBtn(
      t("actions.mergeDoneClean"),
      "",
      () => runTaskAction(
        () => fmt(t("actions.doneOk"), { id }),
        (repo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/done`, null, repo), { merge: true, clean: true }),
      ),
      blocked,
    ));
  }

  if (status === "doing" || status === "review") {
    box.append(makeBtn(
      t("actions.rework"),
      "ctrl-btn-warn",
      () => {
        $("rework-box").hidden = false;
        $("rework-note-input").focus();
      },
    ));
  }

  if (status !== "done" && status !== "dropped") {
    const edit = makeBtn(t("actions.editSheet"), "", () => {
      if (state.editOpen) return cancelSheetEdit();
      state.editOpen = true;
      renderDetail(id, { preserveFocus: true });
    });
    edit.id = "detail-edit-toggle";
    edit.setAttribute("aria-expanded", String(state.editOpen));
    box.append(edit);
  }
}

async function copyTextToClipboard(text) {
  const value = String(text == null ? "" : text);
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return;
    } catch (err) {
      if (!document.queryCommandSupported || !document.queryCommandSupported("copy")) {
        throw err;
      }
    }
  }
  const ta = document.createElement("textarea");
  ta.value = value;
  ta.setAttribute("readonly", "");
  ta.className = "clipboard-fallback";
  const focus = document.activeElement;
  document.body.append(ta);
  try {
    ta.select();
    if (!document.execCommand("copy")) throw new Error("clipboard unavailable");
  } finally {
    ta.remove();
    if (focus?.isConnected) focus.focus({ preventScroll: true });
  }
}

function diffScopeMeta(scopeVal) {
  if (scopeVal === "denied") {
    return { cls: "scope-denied", icon: "close", label: t("detailSections.diffScopeDenied") };
  }
  if (scopeVal === "outside") {
    return { cls: "scope-outside", icon: "warn", label: t("detailSections.diffScopeOutside") };
  }
  if (scopeVal === "ok") {
    return { cls: "scope-ok", icon: "check", label: t("detailSections.diffScopeOk") };
  }
  return null;
}

function worstDiffScope(payload) {
  if (!payload) return null;
  const rank = { ok: 0, outside: 1, denied: 2 };
  let worst = null;
  const all = [
    ...(Array.isArray(payload.files) ? payload.files : []),
    ...(Array.isArray(payload.uncommitted_files) ? payload.uncommitted_files : []),
  ];
  for (const file of all) {
    const sc = file && file.scope;
    if (sc in rank && (worst == null || rank[sc] > rank[worst])) {
      worst = sc;
    }
  }
  return worst;
}

function applyDiffScopeDecoration(viewerEl, payload) {
  const item = viewerEl && viewerEl.closest(".diff-file-item");
  if (!item) return;
  const worst = worstDiffScope(payload);
  if (!worst) return;
  item.classList.toggle("scope-outside", worst === "outside");
  item.classList.toggle("scope-denied", worst === "denied");
}

function renderDiffPayloadHTML(payload) {
  const parts = [];
  const renderFileEntries = (entries, heading) => {
    if (!entries || !entries.length) return;
    if (heading) {
      parts.push(`<div class="diff-viewer-note"><strong>${escapeHTML(heading)}</strong></div>`);
    }
    for (const file of entries) {
      const scopeMeta = diffScopeMeta(file.scope);
      const renameNote = (file.status === "R" && file.old_path && file.path && file.old_path !== file.path)
        ? `<span class="diff-rename-note">${escapeHTML(`${file.old_path} → ${file.path}`)}</span>`
        : "";
      if (scopeMeta || renameNote) {
        const badgeHtml = scopeMeta
          ? `<span class="diff-scope-badge ${scopeMeta.cls}" data-diff-scope="${escapeHTML(file.scope)}">${svgIcon(scopeMeta.icon, 11)}<span>${escapeHTML(scopeMeta.label)}</span></span>`
          : "";
        parts.push(`<div class="diff-scope-bar">${badgeHtml}${renameNote}</div>`);
      }
      if (file.binary) {
        parts.push(`<div class="diff-viewer-note">${escapeHTML(t("detailSections.diffBinary"))}</div>`);
        continue;
      }
      if (!file.hunks || !file.hunks.length) {
        parts.push(`<div class="diff-viewer-note">${escapeHTML(t("detailSections.diffEmpty"))}</div>`);
        continue;
      }
      for (const hunk of file.hunks) {
        parts.push(`<div class="diff-hunk-head">${escapeHTML(hunk.header || "")}</div>`);
        parts.push(`<div class="diff-lines">`);
        for (const line of hunk.lines || []) {
          const kind = line.kind || "ctx";
          const sign = kind === "add" ? "+" : (kind === "del" ? "−" : " ");
          const oldNo = line.old_no != null ? String(line.old_no) : "";
          const newNo = line.new_no != null ? String(line.new_no) : "";
          parts.push(
            `<div class="diff-line kind-${escapeHTML(kind)}">` +
              `<span class="diff-ln">${escapeHTML(oldNo)}</span>` +
              `<span class="diff-ln">${escapeHTML(newNo)}</span>` +
              `<span class="diff-sign">${sign}</span>` +
              `<span class="diff-code">${escapeHTML(line.text || "")}</span>` +
            `</div>`
          );
        }
        parts.push(`</div>`);
      }
      if (file.truncated) {
        parts.push(`<div class="diff-viewer-note">${escapeHTML(t("detailSections.diffTruncated"))}</div>`);
      }
    }
  };
  renderFileEntries(payload && payload.files, "");
  renderFileEntries(payload && payload.uncommitted_files, t("detailSections.diffUncommitted"));
  if (!parts.length) {
    return `<div class="diff-viewer-note">${escapeHTML(t("detailSections.diffEmpty"))}</div>`;
  }
  return parts.join("");
}

function collectEvidenceNextSteps(detail) {
  if (!detail || typeof detail !== "object") return [];
  const seen = new Set();
  const steps = [];
  const addStep = (rawCmd, code) => {
    const cmd = typeof rawCmd === "string" ? rawCmd.trim() : "";
    if (!cmd || seen.has(cmd)) return;
    seen.add(cmd);
    steps.push({ command: cmd, code: code ? String(code) : "" });
  };
  const blockers = Array.isArray(detail.blockers) ? detail.blockers : [];
  for (const item of blockers) {
    if (item && typeof item === "object") {
      addStep(item.next_step, item.code);
    }
  }
  if (detail.test_evidence && typeof detail.test_evidence === "object") {
    addStep(detail.test_evidence.next_step, detail.test_evidence.status || "test");
  }
  if (detail.test && typeof detail.test === "object") {
    addStep(detail.test.next_step, "test");
  }
  return steps;
}

function renderEvidenceNextStepsHTML(nextSteps, containerId) {
  if (!Array.isArray(nextSteps) || !nextSteps.length) return "";
  const idAttr = containerId ? ` id="${escapeHTML(containerId)}"` : "";
  return (
    `<div${idAttr} class="evidence-next-steps">` +
      `<span class="next-step-label">${escapeHTML(t("detailSections.nextStepLabel"))}</span>` +
      `<div class="next-step-list">` +
        nextSteps.map((step) => {
          const tip = fmt(t("detailSections.nextStepCopyTooltip"), { command: step.command });
          return (
            `<button type="button" class="next-step-pill num" data-copy-next-step="${escapeHTML(step.command)}" title="${escapeHTML(tip)}" aria-label="${escapeHTML(tip)}">` +
              `<span class="next-step-cmd">${escapeHTML(step.command)}</span>` +
              `<span class="next-step-copy-icon" aria-hidden="true">${svgIcon("copy", 12)}</span>` +
            `</button>`
          );
        }).join("") +
      `</div>` +
    `</div>`
  );
}

function wireNextStepCopyButtons(root, onStatus) {
  if (!root) return;
  root.querySelectorAll("[data-copy-next-step]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const command = btn.dataset.copyNextStep || "";
      if (!command) return;
      try {
        await copyTextToClipboard(command);
        const msg = fmt(t("detailSections.nextStepCopied"), { command });
        if (typeof onStatus === "function") onStatus(msg, false);
        showToast(msg, "ok");
      } catch (error) {
        const msg = fmt(t("copyFailed"), { error: error.message || error });
        if (typeof onStatus === "function") onStatus(msg, true);
        showToast(msg, "error");
      }
    });
  });
}

async function loadFileDiff(taskId, filePath, viewerEl, repoOverride) {
  const repo = repoOverride !== undefined
    ? repoOverride
    : (state.detailRepo != null ? state.detailRepo : activeRepoKey());
  const gen = state.fetchGen;
  const detailReq = state.detailRequest;
  const cache = state.diffCache;
  const key = diffCacheKey(taskId, filePath, repo);
  if (state.diffCache[key]) {
    applyDiffScopeDecoration(viewerEl, state.diffCache[key]);
    viewerEl.innerHTML = renderDiffPayloadHTML(state.diffCache[key]);
    return;
  }
  viewerEl.innerHTML = `<div class="diff-viewer-note">${escapeHTML(t("detailSections.diffLoading"))}</div>`;
  try {
    const payload = await fetchJSON(
      apiUrl(`/api/v1/tasks/${encodeURIComponent(taskId)}/diff`, { file: filePath }, repo)
    );
    if (
      repo !== activeRepoKey()
      || detailReq !== state.detailRequest
      || !viewerEl.isConnected
    ) {
      return;
    }
    if (cache === state.diffCache && gen === state.fetchGen) {
      cache[key] = payload;
    }
    applyDiffScopeDecoration(viewerEl, payload);
    viewerEl.innerHTML = renderDiffPayloadHTML(payload);
  } catch (error) {
    if (
      repo !== activeRepoKey()
      || detailReq !== state.detailRequest
      || !viewerEl.isConnected
    ) {
      return;
    }
    viewerEl.innerHTML = `<div class="diff-viewer-note error">${escapeHTML(error.message || String(error))}</div>`;
  }
}

function renderDetailSessions(detail, row) {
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
    sessionsInner += `<p class="muted">${escapeHTML(t(state.lowResource ? "live.saverDetail" : "detailSections.sessionsEmpty"))}</p>`;
  }
  return sessionsInner;
}

function renderNoteHistory(detail) {
  const taskNotes = Array.isArray(detail.notes) ? detail.notes : [];
  return taskNotes.length
    ? `<ul class="history">` + taskNotes.map((n) =>
        `<li><span class="history-time num">${escapeHTML(localDateTime(n.timestamp))}</span><span><strong>${escapeHTML(n.by || "—")}</strong>: ${escapeHTML(n.text || "")}</span></li>`
      ).join("") + `</ul>`
    : `<p class="muted">${escapeHTML(t("detailSections.notesEmpty"))}</p>`;
}

async function refreshNoteHistory(id) {
  if (state.suspended || !state.noteUpdates || state.detail?.id !== id || $("detail-sec").hidden) return;
  if (state.noteRead?.id === id) {
    state.noteRead.again = true;
    return;
  }
  cancelNoteRead();
  const job = { id, controller: new AbortController() };
  state.noteRead = job;
  try {
    do {
      job.again = false;
      const payload = await fetchJSON(
        apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/notes`), job.controller.signal,
      );
      if (state.noteRead !== job || state.detail?.id !== id || payload.id !== id) return;
      if (job.again) continue;
      state.detail.notes = payload.notes;
      const history = $("detail-note-history");
      if (history) history.innerHTML = renderNoteHistory(state.detail);
    } while (job.again);
  } catch (error) {
    if (state.noteRead !== job || state.detail?.id !== id) return;
    // Leave the old history and the editor intact. Retry only this small read.
    const history = $("detail-note-history");
    if (history && !history.querySelector("button")) {
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "ctrl-btn";
      retry.textContent = t("live.retryNotes");
      retry.addEventListener("click", () => refreshNoteHistory(id));
      history.append(retry);
    }
  } finally {
    if (state.noteRead === job) state.noteRead = null;
  }
}

function hasDetailDraft() {
  const note = $("detail-note-input");
  return state.editOpen || !$("rework-box").hidden || Boolean(note && (note.value || note === document.activeElement));
}

function refreshOpenDetail() {
  // Tasks and sessions finish independently. Never replace an editor, including
  // when the user starts typing between requesting and receiving a refresh.
  if (state.suspended || state.observe || !state.detail || $("detail-sec").hidden || state.actionBusy) return;
  if (state.selected !== state.detail.id || hasDetailDraft()) return;
  if (state.detailRefresh) {
    state.detailRefresh.again = true;
    return state.detailRefresh.promise;
  }
  const job = { controller: new AbortController() };
  state.detailRefresh = job;
  job.promise = renderDetail(state.detail.id, {
    preserveFocus: true, background: true, signal: job.controller.signal,
  }).finally(() => {
    if (state.detailRefresh !== job) return;
    state.detailRefresh = null;
    if (job.again) refreshOpenDetail();
  });
  return job.promise;
}

async function renderDetail(id, options) {
  const sameTask = state.detail?.id === id;
  const repo = activeRepoKey();
  const request = ++state.detailRequest;
  const noteRevision = state.noteRevision;
  const preserveFocus = Boolean(options && options.preserveFocus);
  try {
    const data = await fetchJSON(
      apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}`, { activity: activityMode() }, repo), options?.signal,
    );
    if (request !== state.detailRequest || repo !== activeRepoKey() || options?.signal?.aborted) return;
    if (options?.background && (state.actionBusy || hasDetailDraft())) return;
    state.diffCache = {};
    state.detail = data;
    state.detailRepo = repo;
  } catch (error) {
    if (request === state.detailRequest && repo === activeRepoKey() && !options?.signal?.aborted) {
      showError(error);
      if (!state.detail && !$("detail-sec").hidden) {
        const retry = document.createElement("button");
        retry.className = "ctrl-btn";
        retry.textContent = t("live.retryDetail");
        retry.addEventListener("click", () => openDetail(id, state.lastFocus));
        $("detail").replaceChildren(retry);
      }
    }
    return;
  }

  const detail = state.detail;
  const row = state.tasks.find((item) => item.id === detail.id) || {};
  const overlay = $("detail-sec");
  overlay.hidden = false;
  syncBodyScrollLock();

  renderDetailHeader(detail);
  if (options?.checks) prChecks.show();
  $("copy-handoff").hidden = false;
  const copyPrBtn = $("copy-pr");
  if (copyPrBtn) copyPrBtn.hidden = !detail.branch || detail.history_only;
  if (!preserveFocus) setActionStatus("", false);
  renderDetailActions(detail);

  const sections = [];

  if (state.editOpen && !state.readOnly && state.actionToken && !["done", "dropped"].includes(detail.status)) {
    sections.push(
      `<form id="detail-edit-form" class="edit-sheet-form">` +
        `<label class="form-field">` +
          `<span class="form-label">${escapeHTML(t("create.title"))}</span>` +
          `<input id="edit-title" class="form-input" type="text" value="${escapeHTML(detail.title || "")}" required>` +
        `</label>` +
        `<label class="form-field">` +
          `<span class="form-label">${escapeHTML(t("create.agent"))}</span>` +
          `<input id="edit-agent" class="form-input" type="text" value="${escapeHTML(detail.agent || "")}" required>` +
        `</label>` +
        `<div class="form-two-col">` +
          `<label class="form-field">` +
            `<span class="form-label">${escapeHTML(t("create.allow"))}</span>` +
            `<textarea id="edit-allow" class="form-textarea" rows="3">${escapeHTML((detail.allow || []).join("\n"))}</textarea>` +
          `</label>` +
          `<label class="form-field">` +
            `<span class="form-label">${escapeHTML(t("create.deny"))}</span>` +
            `<textarea id="edit-deny" class="form-textarea" rows="3">${escapeHTML((detail.deny || []).join("\n"))}</textarea>` +
          `</label>` +
        `</div>` +
        `<label class="form-field">` +
          `<span class="form-label">${escapeHTML(t("create.depends"))}</span>` +
          `<input id="edit-depends" class="form-input" type="text" value="${escapeHTML((detail.depends || []).join(", "))}">` +
        `</label>` +
        `<label class="form-field">` +
          `<span class="form-label">${escapeHTML(t("create.body"))}</span>` +
          `<textarea id="edit-body" class="form-textarea" rows="5">${escapeHTML(detail.body || "")}</textarea>` +
        `</label>` +
        `<div class="inline-form-row">` +
          `<button class="ctrl-btn ctrl-btn-accent" type="submit">${escapeHTML(t("actions.saveSheet"))}</button>` +
          `<button id="edit-cancel" class="ctrl-btn" type="button">${escapeHTML(t("actions.cancel"))}</button>` +
        `</div>` +
      `</form>`
    );
  }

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

  const activity = relativeTimeLabel(row);
  const hasBranch = Boolean(detail.branch);
  const branchText = detail.branch || t("taskMeta.noBranch");
  const copyBranchTip = hasBranch
    ? fmt(t("detailSections.copyBranchTooltip"), { branch: detail.branch })
    : branchText;
  const branchTileHtml = hasBranch
    ? `<button id="detail-copy-branch" type="button" class="detail-meta-tile detail-meta-copy" data-copy-branch="${escapeHTML(detail.branch)}" title="${escapeHTML(copyBranchTip)}" aria-label="${escapeHTML(copyBranchTip)}">` +
        `<span class="detail-meta-label-row">` +
          `<span class="detail-meta-label">${escapeHTML(t("detailSections.branch"))}</span>` +
          `<span class="detail-meta-copy-icon" aria-hidden="true">${svgIcon("copy", 12)}</span>` +
        `</span>` +
        `<span class="detail-meta-value">${escapeHTML(detail.branch)}</span>` +
      `</button>`
    : `<div class="detail-meta-tile">` +
        `<span class="detail-meta-label">${escapeHTML(t("detailSections.branch"))}</span>` +
        `<span class="detail-meta-value" title="${escapeHTML(branchText)}">${escapeHTML(branchText)}</span>` +
      `</div>`;

  const rawIssue = detail.issue != null ? String(detail.issue).trim() : "";
  const rawIssueUrl = typeof detail.issue_url === "string" ? detail.issue_url.trim() : "";
  const hasIssue = Boolean(rawIssue || rawIssueUrl);
  let issueTileHtml = "";
  if (hasIssue) {
    const safeIssueUrl = safeGitHubUrl(rawIssueUrl);
    const issueLabel = formatIssueLabel(rawIssue, rawIssueUrl);
    if (safeIssueUrl) {
      const issueTip = fmt(t("detailSections.issueLinkTooltip"), { issue: issueLabel });
      issueTileHtml =
        `<a class="detail-meta-tile detail-meta-link" href="${escapeHTML(safeIssueUrl)}" target="_blank" rel="noopener noreferrer" title="${escapeHTML(issueTip)}" aria-label="${escapeHTML(issueTip)}">` +
          `<span class="detail-meta-label-row">` +
            `<span class="detail-meta-label">${escapeHTML(t("detailSections.issue"))}</span>` +
            `<span class="detail-meta-link-icon" aria-hidden="true">${svgIcon("issue", 12)}</span>` +
          `</span>` +
          `<span class="detail-meta-value detail-meta-issue-value num">${escapeHTML(issueLabel)} ↗</span>` +
        `</a>`;
    } else {
      issueTileHtml =
        `<div class="detail-meta-tile">` +
          `<span class="detail-meta-label">${escapeHTML(t("detailSections.issue"))}</span>` +
          `<span class="detail-meta-value num" title="${escapeHTML(issueLabel)}">${escapeHTML(issueLabel)}</span>` +
        `</div>`;
    }
  }

  sections.push(
    `<div class="detail-meta-grid${hasIssue ? " has-issue" : ""}">` +
      `<div class="detail-meta-tile">` +
        `<span class="detail-meta-label">${escapeHTML(t("detailSections.agent"))}</span>` +
        `<span class="detail-meta-value">${escapeHTML(detail.agent || t("taskMeta.noAgent"))}</span>` +
      `</div>` +
      branchTileHtml +
      `<div class="detail-meta-tile">` +
        `<span class="detail-meta-label">${escapeHTML(t("detailSections.activity"))}</span>` +
        `<span class="detail-meta-value num" title="${escapeHTML(activity.title)}">${escapeHTML(activity.label)}</span>` +
      `</div>` +
      issueTileHtml +
    `</div>`
  );

  // Evidence chips
  const chips = [];
  const scope = detail.scope || { denied: [], outside: [], uncommitted: [] };
  if (detail.history_only) {
    sections.push(`<p class="muted">${escapeHTML(t("live.noBranch"))}</p>`);
  }
  const scopeCount = scope.denied.length + scope.outside.length;
  chips.push([
    "scope", scopeCount ? "bad" : "ok",
    scopeCount ? fmt(t("chips.scopeBad"), { count: scopeCount }) : t("chips.scopeOk"),
  ]);
  const test = detail.test || {};
  const testStale = test.result === "stale" || test.stale === true || Boolean(detail.test_evidence && detail.test_evidence.stale);
  if (testStale) {
    chips.push(["test", "warn", t("chips.testStale")]);
  } else if (test.result === "ok") {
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
  if (detail.history_only) {
    const historical = chips.filter(([name]) => name === "test" || name === "usage");
    chips.splice(0, chips.length, ...historical);
  }
  const warnings = detail.warnings || [];
  if (warnings.length) {
    chips.push(["warnings", "warn", warnings.map((item) => item.message).join("; ")]);
  }
  const nextSteps = collectEvidenceNextSteps(detail);
  const nextStepsHtml = renderEvidenceNextStepsHTML(nextSteps, "detail-next-steps");
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("evidence"))}</h3>` +
      `<div class="chips">` +
        chips.map(([key, cls, text]) =>
          `<span class="chip ${cls}"><span class="chip-dot" aria-hidden="true"></span><b>${escapeHTML(t(`chips.${key}`))}</b><span class="num">${escapeHTML(text)}</span></span>`
        ).join("") +
      `</div>` +
      nextStepsHtml +
    `</div>`
  );

  // Changed files (diffstat.files) with interactive inline git diff viewer
  const diffFiles = [...(detail.diffstat?.files || [])];
  const committedPaths = new Set(diffFiles.map((file) => file.path));
  const dirtyPaths = new Set(uncommitted);
  for (const path of dirtyPaths) {
    if (!committedPaths.has(path)) diffFiles.push({ path });
  }
  if (diffFiles.length) {
    const deniedSet = new Set(Array.isArray(scope.denied) ? scope.denied : []);
    const outsideSet = new Set(Array.isArray(scope.outside) ? scope.outside : []);
    const allOpen = diffFiles.every((f) => state.diffOpenFiles.has(f.path));
    const toggleBtnHtml = diffFiles.length <= 8
      ? `<button id="diff-toggle-all" class="text-action" type="button">${escapeHTML(allOpen ? t("detailSections.diffCollapseAll") : t("detailSections.diffExpandAll"))}</button>`
      : `<span class="muted">${escapeHTML(t("detailSections.diffHint"))}</span>`;
    sections.push(
      `<div class="detail-section">` +
        `<div class="section-head-inline">` +
          `<h3 class="detail-section-title">${escapeHTML(t("detailSections.diffFiles"))}</h3>` +
          toggleBtnHtml +
        `</div>` +
        `<ul class="diff-file-list">` +
          diffFiles.map((f, idx) => {
            const dirty = dirtyPaths.has(f.path) ? `<span>${escapeHTML(t("live.uncommitted"))}</span>` : "";
            const ins = f.insertions != null ? `<span class="diff-ins num">+${f.insertions}</span>` : "";
            const del = f.deletions != null ? `<span class="diff-del num">−${f.deletions}</span>` : "";
            const isOpen = state.diffOpenFiles.has(f.path);
            const cachedScope = worstDiffScope(state.diffCache[diffCacheKey(detail.id, f.path, repo)]);
            const fileScope = cachedScope
              || (deniedSet.has(f.path) ? "denied" : (outsideSet.has(f.path) ? "outside" : "ok"));
            const scopeCls = fileScope === "denied"
              ? " scope-denied"
              : (fileScope === "outside" ? " scope-outside" : "");
            return (
              `<li class="diff-file-item${isOpen ? " is-open" : ""}${scopeCls}" data-diff-idx="${idx}" data-diff-path="${escapeHTML(f.path)}">` +
                `<button type="button" class="diff-file-btn" aria-expanded="${isOpen ? "true" : "false"}">` +
                  `<span class="diff-file-left">` +
                    `<span class="diff-chevron" aria-hidden="true">${svgIcon("chevron", 13)}</span>` +
                    `<span class="diff-file-path" title="${escapeHTML(f.path)}">${escapeHTML(f.path)}</span>` +
                  `</span>` +
                  `<span class="diff-file-stats">${dirty}${ins}${del}</span>` +
                `</button>` +
                `<div class="diff-viewer" ${isOpen ? "" : "hidden"}></div>` +
              `</li>`
            );
          }).join("") +
        `</ul>` +
      `</div>`
    );
  }

  // Dependencies & downstream blocks
  const depList = Array.isArray(detail.depends) ? detail.depends : [];
  const blockList = Array.isArray(detail.blocks) ? detail.blocks : [];
  if (depList.length || blockList.length) {
    const taskById = new Map(state.tasks.map((item) => [item.id, item]));
    const chipHtml = (tid) => {
      const target = taskById.get(tid);
      const st = target ? target.status : "todo";
      const title = target ? `${tid}: ${target.title}` : tid;
      return (
        `<button type="button" class="dep-chip num" data-jump-task="${escapeHTML(tid)}" title="${escapeHTML(title)}">` +
          `<span class="dep-dot status-${escapeHTML(st)}" aria-hidden="true"></span>` +
          `<span>${escapeHTML(tid)}</span>` +
        `</button>`
      );
    };
    const rowsHtml = [];
    if (depList.length) {
      rowsHtml.push(
        `<div class="path-row"><span class="path-kind">${escapeHTML(t("detailSections.dependsOn"))}</span><span class="dep-chip-list">${depList.map(chipHtml).join("")}</span></div>`
      );
    }
    if (blockList.length) {
      rowsHtml.push(
        `<div class="path-row"><span class="path-kind">${escapeHTML(t("detailSections.blocks"))}</span><span class="dep-chip-list">${blockList.map(chipHtml).join("")}</span></div>`
      );
    }
    sections.push(
      `<div class="detail-section">` +
        `<h3 class="detail-section-title">${escapeHTML(t("detailSections.dependencies"))}</h3>` +
        `<div class="path-group">${rowsHtml.join("")}</div>` +
      `</div>`
    );
  }

  // Agent run controls, live status & log output (populated by renderAgentRunSection)
  sections.push(`<div id="detail-agent-run" class="detail-section" hidden></div>`);

  // Conflicts & drift inside detail drawer
  const dConflicts = detail.conflicts || [];
  const dPending = detail.pending || [];
  const dMergeable = detail.mergeable || [];
  const dDrift = detail.drift || [];
  if (dConflicts.length || dPending.length || dMergeable.length || dDrift.length) {
    const itemsHtml = [];
    for (const c of dConflicts) {
      const other = c.a === detail.id ? c.b : c.a;
      itemsHtml.push(
        `<div class="conflict-item"><span class="conflict-files">↔ ${escapeHTML(other)}: ${escapeHTML((c.files || []).join(", "))}</span><span class="conflict-tag">${escapeHTML(t("conflicts.realTag"))}</span></div>`
      );
    }
    for (const m of [...dPending, ...dMergeable]) {
      const other = m.a === detail.id ? m.b : m.a;
      itemsHtml.push(
        `<div class="conflict-item"><span class="conflict-files">↔ ${escapeHTML(other)}: ${escapeHTML((m.files || []).join(", "))}</span><span class="conflict-tag is-drift">${escapeHTML(dPending.includes(m) ? t("conflicts.pendingTag") : t("conflicts.mergeableTag"))}</span></div>`
      );
    }
    for (const d of dDrift) {
      itemsHtml.push(
        `<div class="conflict-item"><span class="conflict-files">${escapeHTML((d.files || []).join(", "))}</span><span class="conflict-tag is-drift">${escapeHTML(t("conflicts.driftTag"))}</span></div>`
      );
    }
    sections.push(
      `<div class="detail-section">` +
        `<h3 class="detail-section-title">${escapeHTML(t("conflicts.detailHeading"))}</h3>` +
        `<div class="stale-list">${itemsHtml.join("")}</div>` +
      `</div>`
    );
  }

  // Scope paths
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

  // Progress notes + inline note composer
  const noteFormHtml = (!state.readOnly && state.actionToken)
    ? `<form id="detail-note-form" class="note-composer">` +
        `<input id="detail-note-input" class="form-input" type="text" placeholder="${escapeHTML(t("detailSections.notePlaceholder"))}">` +
        `<button class="ctrl-btn" type="submit">${escapeHTML(t("actions.addNote"))}</button>` +
      `</form>`
    : "";
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("detailSections.notes"))}</h3>` +
      `<div id="detail-note-history">${renderNoteHistory(detail)}</div>` +
      noteFormHtml +
    `</div>`
  );

  // Linked session activity
  sections.push(
    `<div class="detail-section">` +
      `<h3 class="detail-section-title">${escapeHTML(t("detailSections.sessions"))}</h3>` +
      `<div class="detail-sessions">${renderDetailSessions(detail, row)}</div>` +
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

  const previousNote = sameTask ? $("detail-note-input") : null;
  const noteFocused = previousNote && previousNote === document.activeElement;
  $("detail").innerHTML = sections.join("");
  const currentNote = $("detail-note-input");
  if (previousNote && currentNote) {
    currentNote.value = previousNote.value;
    if (noteFocused) {
      currentNote.focus({ preventScroll: true });
      currentNote.setSelectionRange(previousNote.selectionStart, previousNote.selectionEnd);
    }
  }

  // Wire click-to-copy branch tile
  const copyBranchBtn = $("detail-copy-branch");
  if (copyBranchBtn) {
    copyBranchBtn.addEventListener("click", () => {
      const branch = copyBranchBtn.dataset.copyBranch;
      if (branch) BoardUI.copy(copyBranchBtn, branch, t("copiedBranch", { branch }), setActionStatus);
    });
  }

  // Wire click-to-copy evidence next-step pills
  wireNextStepCopyButtons($("detail"), setActionStatus);

  // Wire inline edit form
  const editForm = $("detail-edit-form");
  if (editForm) {
    editForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const fields = Array.from(editForm.querySelectorAll("input, textarea"));
      const submitted = fields.map(field => field.value);
      const title = ($("edit-title").value || "").trim();
      const agent = ($("edit-agent").value || "").trim();
      const allow = ($("edit-allow").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      const deny = ($("edit-deny").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      const depends = ($("edit-depends").value || "").split(/[,\s]+/).map((s) => s.trim()).filter(Boolean);
      const body = $("edit-body").value || "";
      runTaskAction(
        () => fmt(t("actions.editOk"), { id: detail.id }),
        async (actionRepo) => {
          const result = await postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(detail.id)}/edit`, null, actionRepo), {
            title, agent, allow, deny, depends, body,
          });
          if (actionRepo === activeRepoKey() && editForm.isConnected &&
              fields.every((field, i) => field.value === submitted[i])) {
            cancelSheetEdit();
          }
          return result;
        },
      );
    });
    $("edit-cancel").addEventListener("click", cancelSheetEdit);
  }

  // Wire inline file diff toggles
  $("detail").querySelectorAll(".diff-file-item").forEach((item) => {
    const filePath = item.dataset.diffPath;
    const btn = item.querySelector(".diff-file-btn");
    const viewer = item.querySelector(".diff-viewer");
    if (!btn || !viewer || !filePath) return;
    if (state.diffOpenFiles.has(filePath)) {
      loadFileDiff(detail.id, filePath, viewer, repo);
    }
    btn.addEventListener("click", () => {
      const opening = !item.classList.contains("is-open");
      item.classList.toggle("is-open", opening);
      btn.setAttribute("aria-expanded", String(opening));
      viewer.hidden = !opening;
      if (opening) {
        state.diffOpenFiles.add(filePath);
        loadFileDiff(detail.id, filePath, viewer, repo);
      } else {
        state.diffOpenFiles.delete(filePath);
      }
      const toggleAll = $("diff-toggle-all");
      if (toggleAll) {
        const allItems = [...$("detail").querySelectorAll(".diff-file-item")];
        const nowAllOpen = allItems.every((el) => el.classList.contains("is-open"));
        toggleAll.textContent = nowAllOpen ? t("detailSections.diffCollapseAll") : t("detailSections.diffExpandAll");
      }
    });
  });

  const toggleAllBtn = $("diff-toggle-all");
  if (toggleAllBtn) {
    toggleAllBtn.addEventListener("click", () => {
      const allItems = [...$("detail").querySelectorAll(".diff-file-item")];
      const shouldOpen = !allItems.every((el) => el.classList.contains("is-open"));
      for (const item of allItems) {
        const filePath = item.dataset.diffPath;
        const btn = item.querySelector(".diff-file-btn");
        const viewer = item.querySelector(".diff-viewer");
        item.classList.toggle("is-open", shouldOpen);
        if (btn) btn.setAttribute("aria-expanded", String(shouldOpen));
        if (viewer) viewer.hidden = !shouldOpen;
        if (shouldOpen) {
          state.diffOpenFiles.add(filePath);
          if (viewer) loadFileDiff(detail.id, filePath, viewer, repo);
        } else {
          state.diffOpenFiles.delete(filePath);
        }
      }
      toggleAllBtn.textContent = shouldOpen ? t("detailSections.diffCollapseAll") : t("detailSections.diffExpandAll");
    });
  }

  // Wire dependency jump chips
  $("detail").querySelectorAll("[data-jump-task]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.dataset.jumpTask;
      if (targetId) openDetail(targetId, btn);
    });
  });

  // Wire agent run controls, live status & log output
  renderAgentRunSection(detail);
  if (!state.runners && !state.observe) {
    fetchRunnersAsync(state.fetchGen, repo);
  }
  const shouldFetchRunLog = (
    !state.runBusy
    && (!state.runLogData || state.runLogData.taskId !== detail.id)
    && (["todo", "doing", "review", "rework"].includes(detail.status) || Boolean(detail.last_agent_run))
  );
  if (shouldFetchRunLog) {
    fetchRunLogForDetail(detail.id, { repo });
  }

  const noteForm = $("detail-note-form");
  if (noteForm) {
    noteForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const input = $("detail-note-input");
      const text = (input.value || "").trim();
      if (!text) return;
      const draft = input.value;
      runTaskAction(
        () => t("actions.noteOk"),
        (actionRepo) => postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(detail.id)}/note`, null, actionRepo), { text }),
        ({ note }) => {
          // Use the stored entry immediately. Keep any new draft typed in flight.
          if (!input.isConnected) return;
          if (input.value === draft) input.value = "";
          if (state.noteRead?.id === detail.id) state.noteRead.again = true;
          const list = detail.notes || [];
          // The stream and the POST response can arrive in either order.
          if (!list.some(n => n.timestamp === note.timestamp && n.by === note.by && n.text === note.text)) {
            detail.notes = [...list, note].sort((a, b) => a.timestamp.localeCompare(b.timestamp)).slice(-3);
          }
          $("detail-note-history").innerHTML = renderNoteHistory(detail);
        },
      );
    });
  }

  if (noteRevision !== state.noteRevision) refreshNoteHistory(id);
  if (!preserveFocus && !prChecks.isOpen()) {
    $("detail-close").focus();
  }
}

function copyHandoff() {
  const id = state.detail?.id;
  if (!id) return;
  const repo = state.detailRepo != null ? state.detailRepo : activeRepoKey();
  return BoardUI.copy($("copy-handoff"), async () => {
    const payload = await fetchJSON(
      apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/prompt`, { lang: state.lang || "en" }, repo)
    );
    return payload.text;
  }, t("copied"), setActionStatus);
}

function setPrStatus(message, isError) {
  const statusEl = $("pr-status");
  if (!statusEl) return;
  statusEl.textContent = message || "";
  statusEl.classList.toggle("error", Boolean(isError));
}

function syncPrLangButtons() {
  const enBtn = $("pr-lang-en");
  const zhBtn = $("pr-lang-zh");
  const isZh = state.prLang === "zh";
  if (enBtn) enBtn.setAttribute("aria-pressed", String(!isZh));
  if (zhBtn) zhBtn.setAttribute("aria-pressed", String(isZh));
  syncSegmentedThumb($("pr-lang-group"), false);
}

function renderPrModalPayload(payload) {
  const taskIdEl = $("pr-task-id");
  if (taskIdEl) taskIdEl.textContent = (payload && payload.id) || state.prTaskId || "";

  const subEl = $("pr-sub");
  if (subEl) {
    if (payload && payload.branch && payload.target) {
      subEl.textContent = fmt(t("dnd.branchFlow"), {
        branch: payload.branch,
        target: payload.target,
      });
    } else {
      subEl.textContent = t("pr.subDefault");
    }
  }

  const metaStrip = $("pr-meta-strip");
  if (metaStrip) {
    if (!payload) {
      metaStrip.textContent = "";
    } else {
      const pills = [];
      if (payload.ready) {
        pills.push(
          `<span class="pr-pill pr-pill-ready">${svgIcon("check", 12)}<span>${escapeHTML(t("pr.ready"))}</span></span>`
        );
      } else {
        pills.push(
          `<span class="pr-pill pr-pill-warn">${svgIcon("warn", 12)}<span>${escapeHTML(t("pr.needsAttention"))}</span></span>`
        );
      }
      if (payload.closes) {
        pills.push(
          `<span class="pr-pill pr-pill-closes num">${svgIcon("issue", 12)}<span>${escapeHTML(t("pr.closesBadge", { ref: payload.closes }))}</span></span>`
        );
      }
      const commitsCount = Array.isArray(payload.commits) ? payload.commits.length : 0;
      const totals = (payload.diffstat && payload.diffstat.totals) || {};
      const filesCount = Number(totals.files || 0);
      const ins = Number(totals.insertions || 0);
      const del = Number(totals.deletions || 0);
      const commitsLabel = commitsCount === 1
        ? t("pr.commitsOne", { count: commitsCount })
        : t("pr.commitsMany", { count: commitsCount });
      const filesLabel = filesCount === 1
        ? t("pr.filesOne", { count: filesCount })
        : t("pr.filesMany", { count: filesCount });
      pills.push(
        `<span class="pr-pill pr-pill-stats num">` +
          `<span>${escapeHTML(commitsLabel)}</span>` +
          `<span aria-hidden="true">·</span>` +
          `<span>${escapeHTML(filesLabel)}</span>` +
          `<span aria-hidden="true">·</span>` +
          `<span class="pr-stat-ins">+${escapeHTML(String(ins))}</span>` +
          `<span class="pr-stat-del">−${escapeHTML(String(del))}</span>` +
        `</span>`
      );
      metaStrip.innerHTML = pills.join("");
    }
  }

  const blockersEl = $("pr-blockers");
  const blockers = payload && Array.isArray(payload.blockers) ? payload.blockers : [];
  if (blockersEl) {
    if (blockers.length) {
      blockersEl.hidden = false;
      blockersEl.innerHTML =
        `<div class="pr-blockers-head">${svgIcon("warn", 13)}<span>${escapeHTML(t("pr.blockersHeading", { count: blockers.length }))}</span></div>` +
        `<ul class="pr-blockers-list">` +
          blockers.map((item) => {
            const code = item && typeof item === "object" && item.code ? String(item.code) : "";
            const msg = item && typeof item === "object" ? String(item.message || "") : String(item || "");
            const codeHtml = code ? `<span class="pr-blocker-code num">${escapeHTML(code)}</span>` : "";
            return `<li class="pr-blocker-item">${codeHtml}<span>${escapeHTML(msg)}</span></li>`;
          }).join("") +
        `</ul>`;
    } else {
      blockersEl.hidden = true;
      blockersEl.textContent = "";
    }
  }

  const titleRow = $("pr-title-row");
  const titleValue = $("pr-title-value");
  const copyTitleBtn = $("pr-copy-title");
  const prTitle = payload && typeof payload.pr_title === "string" ? payload.pr_title.trim() : "";
  if (titleRow && titleValue) {
    if (prTitle) {
      titleValue.textContent = prTitle;
      titleRow.hidden = false;
      if (copyTitleBtn) copyTitleBtn.disabled = false;
    } else {
      titleValue.textContent = "";
      titleRow.hidden = true;
      if (copyTitleBtn) copyTitleBtn.disabled = true;
    }
  }

  const md = payload && typeof payload.markdown === "string" ? payload.markdown : "";
  const mdPre = $("pr-md-pre");
  if (mdPre) {
    mdPre.classList.remove("is-loading");
    mdPre.textContent = md || t("pr.empty");
  }

  const ghBox = $("pr-gh-box");
  const ghCmdEl = $("pr-gh-cmd");
  const ghCmd = payload && typeof payload.gh_command === "string" ? payload.gh_command.trim() : "";
  if (ghBox && ghCmdEl) {
    if (ghCmd) {
      ghCmdEl.textContent = ghCmd;
      ghBox.hidden = false;
    } else {
      ghCmdEl.textContent = "";
      ghBox.hidden = true;
    }
  }

  const copyMdBtn = $("pr-copy-md");
  if (copyMdBtn) copyMdBtn.disabled = !md;
  const copyGhBtn = $("pr-copy-gh");
  if (copyGhBtn) copyGhBtn.disabled = !ghCmd;
}

async function fetchPrPreview(taskId, lang) {
  BoardUI.clearCopies($("pr-modal"));
  if (state.observe || !taskId) {
    closePrModal({ skipFocus: true });
    return;
  }
  const chosenLang = lang === "zh" ? "zh" : "en";
  state.prTaskId = taskId;
  state.prLang = chosenLang;
  syncPrLangButtons();

  const token = Symbol("pr");
  state.prToken = token;
  state.prLoading = true;

  const errEl = $("pr-error");
  const mdPre = $("pr-md-pre");
  const copyMdBtn = $("pr-copy-md");
  const copyGhBtn = $("pr-copy-gh");
  const copyTitleBtn = $("pr-copy-title");
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = "";
  }
  setPrStatus("", false);
  if (copyMdBtn) copyMdBtn.disabled = true;
  if (copyGhBtn) copyGhBtn.disabled = true;
  if (copyTitleBtn) copyTitleBtn.disabled = true;
  if (mdPre) {
    mdPre.classList.add("is-loading");
    mdPre.textContent = t("pr.loading");
  }
  if (!state.prData) {
    const taskIdEl = $("pr-task-id");
    if (taskIdEl) taskIdEl.textContent = taskId;
    const subEl = $("pr-sub");
    if (subEl) {
      const targetBranch = (state.overview && state.overview.target) || "main";
      if (state.detail && state.detail.id === taskId && state.detail.branch) {
        subEl.textContent = fmt(t("dnd.branchFlow"), {
          branch: state.detail.branch,
          target: targetBranch,
        });
      } else {
        subEl.textContent = t("pr.subDefault");
      }
    }
    const metaStrip = $("pr-meta-strip");
    if (metaStrip) metaStrip.textContent = "";
    const blockersEl = $("pr-blockers");
    if (blockersEl) {
      blockersEl.hidden = true;
      blockersEl.textContent = "";
    }
    const titleRow = $("pr-title-row");
    if (titleRow) titleRow.hidden = true;
    const ghBox = $("pr-gh-box");
    if (ghBox) ghBox.hidden = true;
  }

  const repo = activeRepoKey();
  try {
    const payload = await fetchJSON(
      apiUrl(`/api/v1/tasks/${encodeURIComponent(taskId)}/pr`, { lang: chosenLang }, repo)
    );
    if (state.prToken !== token || repo !== activeRepoKey() || $("pr-modal").hidden) return;
    state.prData = payload;
    state.prLoading = false;
    renderPrModalPayload(payload);
  } catch (error) {
    if (state.prToken !== token || repo !== activeRepoKey() || $("pr-modal").hidden) return;
    state.prData = null;
    state.prLoading = false;
    const metaStrip = $("pr-meta-strip");
    if (metaStrip) metaStrip.textContent = "";
    const blockersEl = $("pr-blockers");
    if (blockersEl) {
      blockersEl.hidden = true;
      blockersEl.textContent = "";
    }
    const titleRow = $("pr-title-row");
    if (titleRow) titleRow.hidden = true;
    const ghBox = $("pr-gh-box");
    if (ghBox) ghBox.hidden = true;
    if (errEl) {
      errEl.textContent = t("pr.loadFailed", { error: error.message || error });
      errEl.hidden = false;
    }
    if (mdPre) {
      mdPre.classList.remove("is-loading");
      mdPre.textContent = "";
    }
    if (copyMdBtn) copyMdBtn.disabled = true;
    if (copyGhBtn) copyGhBtn.disabled = true;
    if (copyTitleBtn) copyTitleBtn.disabled = true;
  }
}

function openPrModal(taskId, triggerEl) {
  if (state.observe) return;
  const id = taskId || (state.detail && state.detail.id);
  if (!id) return;
  const modal = $("pr-modal");
  if (!modal) return;
  closeHelp();
  state.prReturnFocus = triggerEl || $("copy-pr") || document.activeElement;
  state.prData = null;
  state.prTaskId = id;
  state.prLang = state.lang === "zh" ? "zh" : "en";
  const taskIdEl = $("pr-task-id");
  if (taskIdEl) taskIdEl.textContent = id;
  syncPrLangButtons();
  modal.hidden = false;
  syncBodyScrollLock();
  requestAnimationFrame(() => syncSegmentedThumb($("pr-lang-group"), true));
  $("pr-close").focus();
  fetchPrPreview(id, state.prLang);
}

function closePrModal(options) {
  BoardUI.clearCopies($("pr-modal"));
  const skipFocus = Boolean(options && options.skipFocus);
  const modal = $("pr-modal");
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  state.prToken = null;
  state.prLoading = false;
  state.prTaskId = null;
  state.prData = null;
  syncBodyScrollLock();
  const prev = state.prReturnFocus;
  state.prReturnFocus = null;
  if (!skipFocus && prev === $("demo-pr") && !$("demo-guide").hidden) {
    prev.focus();
  } else if (!skipFocus && !$("detail-sec").hidden) {
    const copyPrBtn = $("copy-pr");
    if (prev && document.contains(prev) && typeof prev.focus === "function" && prev !== document.body && !prev.hidden) {
      prev.focus();
    } else if (copyPrBtn && !copyPrBtn.hidden) {
      copyPrBtn.focus();
    } else {
      const detailClose = $("detail-close");
      if (detailClose) detailClose.focus();
    }
  }
}

function copyPrTitle() {
  const value = state.prData?.pr_title?.trim();
  if (value) return BoardUI.copy($("pr-copy-title"), value, t("pr.copiedTitle"), setPrStatus);
}

function copyPrMarkdown() {
  const value = state.prData?.markdown;
  if (value) return BoardUI.copy($("pr-copy-md"), value, t("copiedPr"), setPrStatus);
}

function copyPrGhCommand() {
  const value = state.prData?.gh_command?.trim();
  if (value) return BoardUI.copy($("pr-copy-gh"), value, t("pr.copiedGh"), setPrStatus);
}

function syncBodyScrollLock() {
  const anyOpen = ["detail-sec", "create-modal", "cmdk-modal", "help-modal", "dnd-modal", "standup-modal", "radar-modal", "doctor-modal", "archive-modal", "pr-modal"]
    .some((id) => {
      const el = $(id);
      return el && !el.hidden;
    });
  document.body.classList.toggle("modal-open", anyOpen);
}

function closeDetail() {
  prChecks.hide();
  BoardUI.clearCopies($("detail-sec"));
  cancelNoteRead();
  cancelDetailRefresh();
  state.detailRequest++;
  closePrModal({ skipFocus: true });
  stopRunLogPolling();
  state.runLogData = null;
  state.runLogFetchToken = null;
  state.runPreview = null;
  state.runToken = null;
  state.runBusy = null;
  state.runLogExpanded = false;
  state.runLogText = null;
  const overlay = $("detail-sec");
  if (overlay.hidden) return;
  overlay.hidden = true;
  $("rework-box").hidden = true;
  syncBodyScrollLock();
  $("detail").textContent = "";
  state.detail = null;
  state.detailRepo = null;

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

/* ----------------------------------------------------------- create modal */

function renderCreateIssueControls() {
  const btn = $("import-issue-btn");
  const input = $("inp-issue-ref");
  const pill = $("issue-linked-pill");
  const pillText = $("issue-linked-text");
  if (btn) {
    btn.disabled = Boolean(state.createIssueBusy);
    btn.textContent = state.createIssueBusy ? t("create.issueImporting") : t("create.issueImport");
  }
  if (input) {
    input.disabled = Boolean(state.createIssueBusy);
  }
  if (pill && pillText) {
    const linked = state.createIssue;
    if (linked && (linked.issue || linked.issue_url)) {
      const label = formatIssueLabel(linked.issue, linked.issue_url);
      pillText.textContent = fmt(t("create.issueLinked"), { issue: label });
      pill.title = linked.issue_url || label;
      pill.hidden = false;
    } else {
      pillText.textContent = "";
      pill.title = "";
      pill.hidden = true;
    }
  }
}

function resetCreateIssueState() {
  state.createIssue = null;
  state.createIssueAutoTitle = null;
  state.createIssueBusy = false;
  state.createIssueToken = null;
  const input = $("inp-issue-ref");
  if (input) input.value = "";
  renderCreateIssueControls();
}

function clearCreateIssueLink() {
  state.createIssue = null;
  state.createIssueAutoTitle = null;
  const input = $("inp-issue-ref");
  if (input) {
    input.value = "";
    input.focus();
  }
  renderCreateIssueControls();
}

async function importIssuePreview() {
  if (state.demo || state.readOnly || state.observe || !state.actionToken || state.createIssueBusy) {
    return;
  }
  const input = $("inp-issue-ref");
  const errEl = $("create-error");
  if (!input || !errEl) return;

  const ref = (input.value || "").trim();
  errEl.hidden = true;
  errEl.textContent = "";
  if (!ref) {
    errEl.textContent = t("create.issueRefRequired");
    errEl.hidden = false;
    input.focus();
    return;
  }

  const repo = activeRepoKey();
  const token = Symbol("issue-import");
  state.createIssueToken = token;
  state.createIssueBusy = true;
  renderCreateIssueControls();

  try {
    const payload = await postJSON(
      apiUrl("/api/v1/issues/preview", null, repo),
      { ref, lang: state.lang || "en" },
    );
    if (state.createIssueToken !== token || repo !== activeRepoKey() || $("create-modal").hidden) return;

    const suggestedTitle = String(
      (payload && (payload.suggested_title || payload.title)) || ""
    ).trim();
    const titleInput = $("inp-title");
    if (titleInput && suggestedTitle) {
      const currentTitle = (titleInput.value || "").trim();
      const wasAutoFilled = state.createIssueAutoTitle != null
        && currentTitle === state.createIssueAutoTitle;
      if (!currentTitle || wasAutoFilled) {
        titleInput.value = suggestedTitle;
        state.createIssueAutoTitle = suggestedTitle;
      }
    }

    const bodyInput = $("inp-body");
    if (bodyInput) {
      bodyInput.value = payload && typeof payload.body === "string" ? payload.body : "";
    }

    const issueVal = payload && payload.issue ? String(payload.issue).trim() : null;
    const issueUrlVal = payload && payload.issue_url ? String(payload.issue_url).trim() : null;
    state.createIssue = {
      issue: issueVal || null,
      issue_url: issueUrlVal || null,
    };

    const displayLabel = formatIssueLabel(state.createIssue.issue, state.createIssue.issue_url) || ref;
    renderCreateIssueControls();
    showToast(fmt(t("create.issueImportedOk"), { issue: displayLabel }), "ok");

    const agentInput = $("inp-agent");
    if (agentInput && !agentInput.value.trim()) {
      agentInput.focus();
    } else if (titleInput) {
      titleInput.focus();
    }
  } catch (error) {
    if (state.createIssueToken !== token || repo !== activeRepoKey() || $("create-modal").hidden) return;
    errEl.textContent = (error && error.message) ? error.message : String(error);
    errEl.hidden = false;
  } finally {
    if (state.createIssueToken === token) {
      state.createIssueBusy = false;
      renderCreateIssueControls();
    }
  }
}

function openCreateModal() {
  if (!canWriteTasks() || $("create-submit").disabled) return;
  closeDoctorModal();
  closeRadarModal();
  closeStandupModal();
  closeArchiveModal();
  closePrModal({ skipFocus: true });
  $("create-form").reset();
  BoardUI.resetImport();
  BoardUI.renderChips();
  resetCreateIssueState();
  state.selectedTemplateName = null;
  renderTemplatePresets();
  const issueField = $("issue-import-field");
  if (issueField) {
    issueField.hidden = Boolean(state.demo || state.readOnly || state.observe);
  }
  $("create-error").hidden = true;
  $("create-modal").hidden = false;
  if (state.lowResource) {
    refreshPanel(fetchTemplatesAsync, 60000);
    fetchRunnersAsync();
  }
  syncBodyScrollLock();
  $("inp-title").focus();
}

function closeCreateModal() {
  const modal = $("create-modal");
  if (modal.hidden) return;
  modal.hidden = true;
  BoardUI.resetImport();
  resetCreateIssueState();
  state.selectedTemplateName = null;
  renderTemplatePresets();
  syncBodyScrollLock();
  $("new-task-btn").focus();
}

async function submitCreateForm(event) {
  event.preventDefault();
  if (!canWriteTasks() || $("create-submit").disabled || BoardUI.pendingImport()) return;
  const version = state.repoVersion;
  const errEl = $("create-error");
  errEl.hidden = true;
  const repo = activeRepoKey();
  const title = $("inp-title").value.trim();
  const agent = $("inp-agent").value.trim();
  const allow = $("inp-allow").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  const deny = $("inp-deny").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  const depends = BoardUI.dependencies();
  const body = $("inp-body").value;

  const payload = { title, agent, allow, deny, depends, body };
  if (state.selectedTemplateName) {
    payload.template = state.selectedTemplateName;
  }
  if (state.createIssue) {
    if (state.createIssue.issue) payload.issue = state.createIssue.issue;
    if (state.createIssue.issue_url) payload.issue_url = state.createIssue.issue_url;
  }

  const submitBtn = $("create-submit");
  submitBtn.disabled = true;
  try {
    const res = await postJSON(apiUrl("/api/v1/tasks", null, repo), payload);
    if (version !== state.repoVersion) return;
    const original = !$("create-modal").hidden;
    if (original) closeCreateModal();
    const id = res.task?.id;
    if (id) showToast(t("create.createdOk", { id }), "ok");
    if (await refreshAfterWrite(version) && id && original &&
      $("create-modal").hidden && $("detail-sec").hidden) {
      openDetail(id, $("new-task-btn"));
      setActionStatus(t("create.createdOk", { id }), false);
    }
  } catch (error) {
    if (version !== state.repoVersion) return;
    errEl.textContent = error.message || String(error);
    errEl.hidden = false;
  } finally {
    if (version === state.repoVersion) submitBtn.disabled = false;
  }
}

/* -------------------------------------------------------- dependency DAG */

function truncateLabel(text, maxLen) {
  const str = String(text || "");
  if (str.length <= maxLen) return str;
  return str.slice(0, Math.max(1, maxLen - 1)) + "…";
}

function renderDag() {
  const sec = $("dag-sec");
  const canvas = $("dag-canvas");
  if (!sec || !canvas) return;
  canvas.textContent = "";

  const byId = new Map(state.tasks.map((row) => [row.id, row]));
  const edges = [];
  const linked = new Set();
  for (const row of state.tasks) {
    const deps = Array.isArray(row.depends) ? row.depends : [];
    for (const dep of deps) {
      if (byId.has(dep)) {
        edges.push([dep, row.id]);
        linked.add(dep);
        linked.add(row.id);
      }
    }
  }
  if (!edges.length) {
    sec.hidden = true;
    return;
  }
  sec.hidden = false;
  $("dag-heading").textContent = t("dag.heading");
  $("dag-sub").textContent = fmt(t("dag.sub"), { nodes: linked.size, edges: edges.length });

  const parentsOf = new Map();
  for (const id of linked) parentsOf.set(id, []);
  for (const [fromId, toId] of edges) parentsOf.get(toId).push(fromId);

  const depthCache = new Map();
  const depthOf = (id, stack) => {
    if (depthCache.has(id)) return depthCache.get(id);
    if (stack.has(id)) return 0;
    stack.add(id);
    const parents = parentsOf.get(id) || [];
    let best = 0;
    for (const p of parents) {
      best = Math.max(best, depthOf(p, stack) + 1);
    }
    stack.delete(id);
    depthCache.set(id, best);
    return best;
  };

  const columns = new Map();
  for (const id of [...linked].sort()) {
    const col = depthOf(id, new Set());
    if (!columns.has(col)) columns.set(col, []);
    columns.get(col).push(id);
  }

  const nodeW = 236;
  const nodeH = 72;
  const gapX = 64;
  const gapY = 20;
  const padX = 16;
  const padY = 16;
  const maxCol = Math.max(...columns.keys());
  const maxRows = Math.max(...[...columns.values()].map((list) => list.length));
  const width = padX * 2 + (maxCol + 1) * nodeW + maxCol * gapX;
  const height = padY * 2 + maxRows * nodeH + Math.max(0, maxRows - 1) * gapY;

  const coords = new Map();
  for (const [col, ids] of columns.entries()) {
    const colHeight = ids.length * nodeH + Math.max(0, ids.length - 1) * gapY;
    const offsetY = padY + Math.round((height - padY * 2 - colHeight) / 2);
    ids.forEach((id, idx) => {
      coords.set(id, {
        x: padX + col * (nodeW + gapX),
        y: offsetY + idx * (nodeH + gapY),
      });
    });
  }

  const edgePaths = edges.map(([fromId, toId]) => {
    const a = coords.get(fromId);
    const b = coords.get(toId);
    if (!a || !b) return "";
    const x1 = a.x + nodeW;
    const y1 = a.y + nodeH / 2;
    const x2 = b.x - 4;
    const y2 = b.y + nodeH / 2;
    const mid = Math.round((x1 + x2) / 2);
    const isDone = Boolean(byId.get(fromId) && byId.get(fromId).status === "done");
    const doneCls = isDone ? " is-done" : "";
    const markerId = isDone ? "dag-arrow-done" : "dag-arrow";
    return `<path class="dag-edge${doneCls}" d="M ${x1} ${y1} C ${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}" marker-end="url(#${markerId})" />`;
  }).join("");

  const nodeGroups = [...coords.entries()].map(([id, pos]) => {
    const row = byId.get(id);
    const st = row ? row.status : "todo";
    const symbol = STATUS_SHORT_SYMBOL[st] || "○";
    const statusLabel = `${symbol} ${t(`summary.${st}`)}`;
    const title = truncateLabel(row ? row.title : id, 30);
    const agent = truncateLabel(row ? (row.agent || t("taskMeta.noAgent")) : "", 26);
    return (
      `<g class="dag-node status-${escapeHTML(st)}" data-dag-id="${escapeHTML(id)}" role="button" tabindex="0" aria-label="${escapeHTML(id + " " + (row ? row.title : ""))}">` +
        `<rect class="dag-node-rect" x="${pos.x}" y="${pos.y}" width="${nodeW}" height="${nodeH}" rx="12" ry="12" />` +
        `<text class="dag-node-id" x="${pos.x + 12}" y="${pos.y + 21}">${escapeHTML(id)}</text>` +
        `<text class="dag-node-status" x="${pos.x + nodeW - 12}" y="${pos.y + 21}" text-anchor="end">${escapeHTML(statusLabel)}</text>` +
        `<text class="dag-node-title" x="${pos.x + 12}" y="${pos.y + 43}">${escapeHTML(title)}</text>` +
        `<text class="dag-node-agent" x="${pos.x + 12}" y="${pos.y + 60}">${escapeHTML(agent)}</text>` +
      `</g>`
    );
  }).join("");

  canvas.innerHTML =
    `<svg class="dag-svg" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="img" aria-label="${escapeHTML(t("dag.heading"))}">` +
      `<defs>` +
        `<marker id="dag-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">` +
          `<path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="currentColor" opacity="0.55" />` +
        `</marker>` +
        `<marker id="dag-arrow-done" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">` +
          `<path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--status-success)" opacity="0.8" />` +
        `</marker>` +
      `</defs>` +
      edgePaths +
      nodeGroups +
    `</svg>`;

  canvas.querySelectorAll(".dag-node").forEach((node) => {
    const tid = node.dataset.dagId;
    const activate = () => openDetail(tid, node);
    node.addEventListener("click", activate);
    node.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        activate();
      }
    });
  });
}

/* ------------------------------------------------------- agent analytics */

function fmtPercent(rate) {
  if (rate == null || Number.isNaN(Number(rate))) return "—";
  return `${Math.round(Number(rate) * 100)}%`;
}

function renderStats() {
  const sec = $("stats-sec");
  const panel = $("stats-panel");
  if (!sec || !panel) return;
  panel.textContent = "";
  const payload = state.stats;
  const agents = (payload && Array.isArray(payload.agents)) ? payload.agents : [];
  if (!agents.length || state.observe) {
    sec.hidden = true;
    return;
  }
  sec.hidden = false;
  $("stats-heading").textContent = t("stats.heading");
  $("stats-sub").textContent = t("stats.sub");

  const maxTasks = Math.max(1, ...agents.map((a) => Number(a.tasks || 0)));
  const rowsHtml = agents.map((entry) => {
    const pct = Math.round((Number(entry.tasks || 0) / maxTasks) * 100);
    const reworkCls = (entry.rework_rate != null && entry.rework_rate > 0.25) ? "stats-warn" : "";
    const testCls = (entry.test_failure_rate != null && entry.test_failure_rate > 0)
      ? "stats-warn"
      : (entry.test_failure_rate === 0 ? "stats-ok" : "");
    return (
      `<tr>` +
        `<td><span class="stats-agent-cell"><span>${escapeHTML(entry.agent)}</span><svg class="stats-bar" aria-hidden="true"><rect class="stats-bar-fill" width="${pct}%" height="100%" rx="2.5"/></svg></span></td>` +
        `<td class="is-num">${escapeHTML(String(entry.done || 0))}</td>` +
        `<td class="is-num">${escapeHTML(String(entry.active || 0))}</td>` +
        `<td class="is-num ${reworkCls}">${escapeHTML(fmtPercent(entry.rework_rate))}</td>` +
        `<td class="is-num">${escapeHTML(entry.cycle_median_seconds != null ? formatDuration(entry.cycle_median_seconds) : "—")}</td>` +
        `<td class="is-num">${escapeHTML(entry.cycle_p90_seconds != null ? formatDuration(entry.cycle_p90_seconds) : "—")}</td>` +
        `<td class="is-num ${testCls}">${escapeHTML(fmtPercent(entry.test_failure_rate))}</td>` +
      `</tr>`
    );
  }).join("");

  const missing = Number(payload.missing_history_total || 0);
  const foot = missing > 0
    ? `<p class="stats-foot">${escapeHTML(fmt(t("stats.missingFootnote"), { count: missing }))}</p>`
    : "";

  panel.innerHTML =
    `<div class="stats-table-wrap">` +
      `<table class="stats-table">` +
        `<thead><tr>` +
          `<th>${escapeHTML(t("stats.agent"))}</th>` +
          `<th class="is-num">${escapeHTML(t("stats.done"))}</th>` +
          `<th class="is-num">${escapeHTML(t("stats.active"))}</th>` +
          `<th class="is-num">${escapeHTML(t("stats.reworkRate"))}</th>` +
          `<th class="is-num">${escapeHTML(t("stats.cycleMedian"))}</th>` +
          `<th class="is-num">${escapeHTML(t("stats.cycleP90"))}</th>` +
          `<th class="is-num">${escapeHTML(t("stats.testFail"))}</th>` +
        `</tr></thead>` +
        `<tbody>${rowsHtml}</tbody>` +
      `</table>` +
    `</div>` +
    foot;
}

/* ------------------------------------------------------- command palette */

function buildCmdkItems(query) {
  const actions = [];
  if (!state.observe && !state.readOnly && state.actionToken) {
    actions.push({
      title: t("cmdk.actNewTask"), icon: "plus", keywords: "new create task 新建任务",
      meta: "n",
      run: () => openCreateModal(),
    });
  }
  if (!state.observe) {
    actions.push(
      { title: t("inbox.title"), icon: "board", keywords: "inbox triage dependencies 协作台 依赖 交接", run: () => inbox.show(true) },
      { title: t("cmdk.actStandup"), icon: "digest", keywords: "standup report 站会 日报", meta: "s", run: () => openStandupModal() },
      { title: t("cmdk.actArchive"), icon: "archive", keywords: "archive 归档", meta: "a", run: () => openArchiveModal($("cmdk-btn")) },
      ...(radarAvailable() ? [{ title: radarText("command"), icon: "board", keywords: "radar handoff 雷达 交接", meta: "r", run: () => openRadarModal($("cmdk-btn")) }] : []),
      ...(state.overview ? [{ title: t("doctor.command"), icon: "check", keywords: "doctor mcp diagnostics 诊断", meta: "d", run: () => openDoctorModal($("cmdk-btn")) }] : []),
    );
    if (!state.readOnly && state.actionToken) {
      actions.push({
        title: t("cmdk.actBatchCheck"), icon: "checkAll", keywords: "batch check 批量检查",
        meta: t("batch.checkAll"),
        run: () => runBatchCheck(),
      });
    }
    actions.push(
      { title: t("cmdk.actBatchSync"), icon: "sync", keywords: "sync 同步", meta: t("batch.syncPreview"), run: () => runBatchSyncPreview() },
      { title: t("cmdk.actViewBoard"), icon: "board", keywords: "kanban board 看板", meta: "v", run: () => setViewMode("board") },
      { title: t("cmdk.actViewList"), icon: "list", keywords: "list 列表", meta: "v", run: () => setViewMode("list") },
      { title: t("ui.actViewTable"), icon: "table", keywords: "table date 表格 日期", meta: "v", run: () => setViewMode("table") },
    );
  }
  if (String(query || "").replace(/^\s*>?\s*/, "")) {
    const aliases = {
      dark: "dark 暗色 深色", light: "soft light 浅色 柔和浅色",
      auto: "auto system 跟随系统", contrast: "high contrast 高对比度",
    };
    for (const theme of state.themes) {
      actions.push({
        title: t("cmdk.selectTheme", { name: t(`theme.${theme}`) }),
        icon: theme, keywords: `theme 主题 ${aliases[theme]}`,
        run: () => setTheme(theme),
      });
    }
  } else {
    actions.push({ title: t("cmdk.actTheme"), icon: "auto", meta: "t", run: cycleTheme });
  }
  actions.push(
    {
      title: t("cmdk.actLang"), keywords: "language 中文 english 语言",
      meta: t("language"),
      run: () => $("lang-toggle").click(),
    },
    {
      title: t("cmdk.actRefresh"), icon: "sync", keywords: "refresh reload 刷新",
      meta: "↻",
      run: () => fetchAll().catch(showError),
    },
    { title: t("cmdk.actHelp"), icon: "unknown", keywords: "help keys 帮助 快捷键", meta: "?", run: () => openHelp() },
  );

  return BoardUI.commands(query, actions);
}

function openCmdk() {
  const modal = $("cmdk-modal");
  if (!modal) return;
  state.cmdkReturnFocus = document.activeElement;
  modal.hidden = false;
  syncBodyScrollLock();
  const input = $("cmdk-input");
  input.value = "";
  input.setAttribute("aria-expanded", "true");
  BoardUI.setScope("all");
}

function closeCmdk() {
  const modal = $("cmdk-modal");
  if (!modal || modal.hidden) return;
  const input = $("cmdk-input");
  input.setAttribute("aria-expanded", "false");
  input.removeAttribute("aria-activedescendant");
  input.blur();
  modal.hidden = true;
  syncBodyScrollLock();
  const prev = state.cmdkReturnFocus;
  state.cmdkReturnFocus = null;
  if (prev && document.contains(prev) && typeof prev.focus === "function" && prev !== document.body) {
    prev.focus();
  }
}

function renderHelp() {
  const body = $("help-body");
  if (!body) return;
  const rows = [
    ["⌘K / Ctrl+K", t("help.cmdk")],
    ["/", t("help.search")],
    ["j / k", t("help.arrows")],
    ["Enter", t("help.open")],
    ["v", t("help.toggleView")],
    ["Alt + ↓", t("ui.moveKey")],
    ["@ · # · >", t("ui.searchKey")],
    ["n", t("help.newTask")],
    ["s", t("help.standup")],
    ...(radarAvailable() ? [["r", radarText("command")]] : []),
    ...(state.overview && !state.observe ? [["d", t("doctor.command")]] : []),
    ["a", t("help.archive")],
    ["c", t("help.copy")],
    ["p", t("help.copyPr")],
    ["t", t("help.theme")],
    ["?", t("help.help")],
    ["Esc", t("help.close")],
  ];
  body.innerHTML =
    `<div class="help-list">` +
      rows.map(([keys, desc]) =>
        `<div class="help-row"><span>${escapeHTML(desc)}</span><kbd class="kbd-hint">${escapeHTML(keys)}</kbd></div>`
      ).join("") +
    `</div>`;
}

function openHelp() {
  const modal = $("help-modal");
  if (!modal) return;
  closeDoctorModal();
  closeRadarModal();
  state.helpReturnFocus = document.activeElement;
  renderHelp();
  modal.hidden = false;
  syncBodyScrollLock();
  $("help-close").focus();
}

function closeHelp() {
  const modal = $("help-modal");
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  syncBodyScrollLock();
  const prev = state.helpReturnFocus;
  state.helpReturnFocus = null;
  if (prev && document.contains(prev) && typeof prev.focus === "function" && prev !== document.body) {
    prev.focus();
  }
}

/* ------------------------------------------------------- worktree radar */

function radarText(key, params) {
  return t(`radar.${key}`, params);
}

function radarAvailable() {
  return Boolean(state.overview) && !state.observe;
}

function radarNode(tag, className, text) {
  const el = document.createElement(tag);
  el.className = className;
  if (text != null) el.textContent = text;
  return el;
}

function radarButton(label, run, className = "ctrl-btn ctrl-btn-compact") {
  const button = radarNode("button", className, label);
  button.type = "button";
  button.addEventListener("click", run);
  return button;
}

function openRadarModal(trigger) {
  const modal = $("radar-modal");
  if (!radarAvailable() || !modal.hidden || state.dndModal?.submitting) return;
  closeDoctorModal();
  closeHelp();
  closeStandupModal();
  closeArchiveModal();
  closeCreateModal();
  closeDndModal();
  closeDetail();
  state.radarReturnFocus = trigger || document.activeElement;
  modal.hidden = false;
  syncBodyScrollLock();
  $("radar-close").focus();
  fetchRadar();
}

function closeRadarModal() {
  const modal = $("radar-modal");
  if (modal.hidden) return;
  modal.hidden = true;
  state.radarFetchToken++;
  state.handoffFetchToken++;
  $("radar-findings").replaceChildren();
  $("radar-worktrees").replaceChildren();
  syncBodyScrollLock();
  const prev = state.radarReturnFocus;
  state.radarReturnFocus = null;
  if (prev?.isConnected && prev !== document.body && !prev.closest("[hidden]")) prev.focus();
  else if (!state.observe) $("radar-btn").focus();
}

function renderRadarKpis(counts) {
  const tiles = [
    ["worktrees", "is-accent"], ["adoptable", "is-ok"],
    ["conflicts", "is-error"], ["pending", "is-warn"],
  ];
  $("radar-kpis").replaceChildren(...tiles.map(([key, tone]) => {
    const value = counts?.[key];
    const tile = radarNode("div", "standup-kpi " + (value ? tone : "is-zero"));
    tile.append(radarNode("span", "standup-kpi-value num", value ?? "—"),
      radarNode("span", "standup-kpi-label", radarText(key)));
    return tile;
  }));
}

async function fetchRadar() {
  const modal = $("radar-modal");
  if (!radarAvailable() || modal.hidden) return;
  const repo = activeRepoKey();
  const token = ++state.radarFetchToken;
  state.handoffFetchToken++;
  const current = () => token === state.radarFetchToken && !modal.hidden &&
    repo === activeRepoKey() && !state.observe;
  const error = $("radar-error");
  const status = $("radar-status");
  const findings = $("radar-findings");
  const trees = $("radar-worktrees");
  const refresh = $("radar-refresh-btn");
  if (findings.contains(document.activeElement) || trees.contains(document.activeElement)) refresh.focus();
  modal.querySelector(".modal-body").scrollTop = 0;
  findings.replaceChildren();
  trees.replaceChildren();
  renderRadarKpis();
  error.hidden = true;
  status.textContent = radarText("scanning");
  $("radar-readonly").hidden = canWriteTasks();
  refresh.setAttribute("aria-busy", "true");
  try {
    // A refresh or reopen during confirmation must scan the resulting checkout.
    const write = state.radarWrites.get(repo);
    if (write) {
      await write.catch(() => {});
      if (!current()) return;
    }
    const data = await fetchJSON(apiUrl("/api/v1/scan", { lines: 1 }, repo), undefined, "no-store");
    if (!current()) return;
    const { counts, worktrees, reviews, errors = [], unreviewed = 0 } = data;
    const byId = new Map(worktrees.map(tree => [tree.id, tree]));
    renderRadarKpis(counts);
    const time = localDateTime(data.generated_at);
    status.textContent = [
      data.target?.ref && radarText("target", { ref: data.target.ref }),
      time && t("standup.generatedAt", { time }),
    ].filter(Boolean).join(" · ");
    const incomplete = errors.length || counts.errors || unreviewed || counts.unmerged ||
      worktrees.some(tree => tree.error || tree.unmerged?.length || tree.adopt_reason === "scan_incomplete");
    if (incomplete) {
      error.hidden = false;
      error.textContent = [radarText("incomplete", {
        errors: counts.errors || errors.length, unreviewed, unmerged: counts.unmerged || 0,
      }), ...errors.map(item => (
        item?.error || item?.message || (
          item?.code
            ? `${item.code}${item.tasks?.length ? ` (${item.tasks.join(", ")})` : ""}`
            : String(item)
        )
      ))].join("\n");
    }
    for (const item of reviews) findings.append(radarFinding(item, byId, current));
    if (!reviews.length) {
      const empty = incomplete || counts.conflicts || counts.pending || counts.mergeable || !worktrees.length
        ? "noReviews" : "clear";
      findings.append(radarNode("p", "radar-note", radarText(empty)));
    }
    for (const tree of worktrees) trees.append(radarWorktree(tree, current));
  } catch (err) {
    if (!current()) return;
    status.textContent = "";
    error.hidden = false;
    error.textContent = radarText("scanFailed", { error: err.message });
  } finally {
    if (current()) refresh.removeAttribute("aria-busy");
  }
}

function radarTask(id, status) {
  return radarButton(status ? `${id} · ${status}` : id,
    () => openDetail(id, $("radar-btn")), "radar-pill radar-task num");
}

// Keep one panel of each kind open. Removing the old panel also retires its requests.
function radarDisclosure(card, panelId, label, populate) {
  const button = radarButton(label, () => {
    const previous = $(panelId);
    const closing = previous?.parentElement === card;
    if (previous) {
      const trigger = previous.parentElement.querySelector(`[aria-controls="${panelId}"]`);
      trigger.setAttribute("aria-expanded", "false");
      trigger.removeAttribute("aria-controls");
      previous.remove();
    }
    if (closing) return;
    const panel = radarNode("div", "radar-panel");
    panel.id = panelId;
    button.setAttribute("aria-controls", panelId);
    button.setAttribute("aria-expanded", "true");
    card.append(panel);
    populate(panel);
    panel.scrollIntoView?.({ block: "nearest" });
  }, "ctrl-btn ctrl-btn-compact radar-action");
  button.setAttribute("aria-expanded", "false");
  return button;
}

function radarFinding(item, byId, current) {
  const card = radarNode("article", "radar-row");
  const head = radarNode("div", "radar-line");
  const kind = item.kind === "conflicts" ? "conflict" : item.kind;
  const position = ["overlap", "adjacent", "identical", "separate"].includes(item.position)
    ? item.position : "unknown";
  const location = state.lang === "zh" ? item.location_zh : item.location_en;
  head.append(radarNode("span", "radar-pill radar-severity " +
    (kind === "conflict" ? "is-error" : kind === "mergeable" ? "is-ok" : "is-warn"), radarText(`severity.${kind}`)),
    radarNode("span", "radar-pill", radarText(`position.${position}`)),
    radarNode("code", "radar-path", item.file));
  if (location) head.append(radarNode("span", "radar-pill radar-location num", location));

  const pair = radarNode("div", "radar-line");
  const treeLabel = id => {
    const tree = byId.get(id);
    return tree ? `${id} (${tree.branch || tree.name})` : id;
  };
  for (const id of [item.a, item.b]) {
    if (pair.childElementCount) pair.append(radarNode("span", "muted", "↔"));
    const side = radarNode("div", "radar-line");
    side.append(radarNode("span", "radar-pill", treeLabel(id)));
    const task = item.tasks?.[id]?.id || byId.get(id)?.task_id;
    if (task) side.append(radarTask(task));
    pair.append(side);
  }
  if (item.id) {
    pair.append(radarDisclosure(card, "radar-handoff-panel", radarText("draft"),
      panel => openRadarHandoff(panel, item, treeLabel, current)));
  } else {
    const reason = item.index_blocked ? "indexBlocked" : item.local_edits ? "localEdits" : "unverified";
    pair.append(radarNode("span", "radar-pill muted radar-action", radarText(reason)));
  }
  card.append(head, pair);
  return card;
}

function radarChoices(label, options, selected, onChange, segmented = false) {
  const group = radarNode("div", segmented ? "segmented" : "radar-line");
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", label);
  for (const [value, text] of options) {
    const button = radarButton(text, () => {
      if (selected === value) return;
      selected = value;
      for (const child of group.querySelectorAll(":scope > button")) {
        child.setAttribute("aria-pressed", String(child === button));
      }
      if (segmented) syncSegmentedThumb(group, false);
      onChange(value);
    }, segmented ? "seg-btn pr-lang-btn" : "radar-pill radar-choice");
    button.setAttribute("aria-pressed", String(selected === value));
    group.append(button);
  }
  if (segmented) requestAnimationFrame(() => syncSegmentedThumb(group, true));
  return group;
}

function openRadarHandoff(panel, item, treeLabel, current) {
  let owner = "";
  let lang = state.lang;
  const owners = [["", radarText("joint")]];
  for (const id of item.owners || []) {
    const label = treeLabel(id);
    owners.push([id, item.suggested_owner === id ? radarText("suggested", { label }) : label]);
  }
  const header = radarNode("div", "radar-line");
  header.append(radarNode("strong", "", radarText("studio")),
    radarChoices(radarText("language"), [["en", radarText("en")], ["zh", radarText("zh")]], lang, value => {
      lang = value;
      loadDraft();
    }, true));
  const status = radarNode("span", "radar-feedback");
  status.setAttribute("role", "status");
  const draft = radarNode("pre", "radar-handoff-pre");
  draft.tabIndex = 0;
  const footer = radarNode("div", "radar-line");
  const copy = radarButton(radarText("copy"), async () => {
    const token = state.handoffFetchToken;
    try {
      await copyTextToClipboard(draft.textContent);
      if (active(token)) status.textContent = radarText("copied");
    } catch (err) {
      if (active(token)) status.textContent = t("copyFailed", { error: err.message });
    }
  }, "ctrl-btn ctrl-btn-compact ctrl-btn-accent");
  const rescan = radarButton(radarText("rescan"), fetchRadar);
  footer.append(status, rescan, copy);
  panel.append(header, radarChoices(radarText("owner"), owners, owner, value => {
    owner = value;
    loadDraft();
  }), draft, footer);

  function active(token) {
    return current() && panel.isConnected && token === state.handoffFetchToken;
  }

  async function loadDraft() {
    const token = ++state.handoffFetchToken;
    const params = { finding: item.id, file: item.file, lang };
    if (owner) params.owner = owner;
    draft.hidden = copy.hidden = rescan.hidden = true;
    draft.textContent = "";
    status.classList.remove("form-error");
    status.textContent = radarText("drafting");
    try {
      const data = await fetchJSON(apiUrl("/api/v1/handoff", params), undefined, "no-store");
      if (!active(token)) return;
      draft.lang = lang;
      draft.textContent = data.draft;
      draft.hidden = copy.hidden = false;
      status.textContent = radarText("unsent");
    } catch (err) {
      if (!active(token)) return;
      status.classList.add("form-error");
      status.textContent = err.status === 409 && err.payload?.stale
        ? radarText("stale") : err.message;
      rescan.hidden = false;
    }
  }
  loadDraft();
}

function radarWorktree(tree, current) {
  const card = radarNode("article", "radar-row");
  const head = radarNode("div", "radar-line");
  head.append(radarNode("strong", "num", tree.id),
    radarNode("span", "radar-pill radar-location", tree.branch || radarText("reason.detached")),
    radarNode("span", "radar-pill", tree.name));
  if (tree.task_id) {
    const task = radarTask(tree.task_id, tree.task_status);
    task.classList.add("radar-action");
    head.append(task);
  } else if (tree.adoptable === true && canWriteTasks()) {
    head.append(radarDisclosure(card, "radar-adopt-panel", radarText("adopt"),
      panel => openRadarAdopt(panel, tree, current)));
  } else {
    const reason = tree.adoptable ? t("modes.readOnly") :
      tree.error || radarText(`reason.${tree.adopt_reason}`);
    head.append(radarNode("span", "radar-pill muted radar-action", reason));
  }
  const stats = radarNode("div", "radar-line radar-meta num");
  stats.append(radarNode("span", "", `+${tree.ahead ?? "—"} / -${tree.behind ?? "—"}`),
    radarNode("span", "", radarText("files", {
      committed: tree.committed?.length ?? "—", dirty: tree.uncommitted?.length ?? "—",
    })));
  if (tree.unmerged?.length) stats.append(radarNode("span", "form-error",
    radarText("unmerged", { count: tree.unmerged.length })));
  if (tree.error && tree.task_id) stats.append(radarNode("span", "form-error", tree.error));
  card.append(head, stats);
  return card;
}

function openRadarAdopt(panel, tree, current) {
  const repo = activeRepoKey();
  const fields = radarNode("div", "form-two-col");
  function field(text) {
    const label = radarNode("label", "form-field");
    const input = radarNode("input", "form-input");
    input.autocomplete = "off";
    input.addEventListener("input", invalidate);
    label.append(radarNode("span", "form-label", text), input);
    fields.append(label);
    return input;
  }
  const title = field(radarText("title"));
  title.placeholder = radarText("derived", { branch: tree.branch });
  const agent = field(t("create.agent"));
  agent.required = true;
  agent.value = AGENT_PRESETS.find(name => tree.branch.startsWith(name + "/")) || "";
  const presets = radarNode("div", "preset-row");
  for (const name of AGENT_PRESETS) {
    presets.append(radarButton(name, () => {
      agent.value = name;
      invalidate();
    }, "preset-chip"));
  }

  const preview = radarNode("div", "radar-note radar-scope");
  preview.tabIndex = 0;
  const status = radarNode("span", "radar-feedback");
  status.setAttribute("role", "status");
  const actions = radarNode("div", "radar-line");
  const check = radarButton(radarText("preview"), () => submit(true));
  const rescan = radarButton(radarText("rescan"), fetchRadar);
  rescan.hidden = true;
  const confirm = radarButton(radarText("confirm"), () => submit(false),
    "ctrl-btn ctrl-btn-compact ctrl-btn-accent");
  actions.append(status, rescan, check, confirm);
  panel.append(fields, presets, preview, actions);
  let reviewed = null;
  let busy = false;

  function invalidate() {
    reviewed = null;
    preview.hidden = confirm.hidden = rescan.hidden = true;
    status.textContent = "";
    check.disabled = !agent.value.trim();
    for (const chip of presets.children) {
      const selected = chip.textContent === agent.value.trim();
      chip.setAttribute("aria-pressed", String(selected));
      chip.classList.toggle("is-selected", selected);
    }
  }

  function showScope(data) {
    preview.replaceChildren(radarNode("strong", "", data.title),
      radarNode("span", "num", radarText("dirty", { count: data.uncommitted_files.length })),
      radarNode("span", "form-label", radarText("allow")));
    for (const path of data.allow) preview.append(radarNode("code", "", path));
    if (!data.allow.length) preview.append(radarNode("span", "muted", radarText("noPaths")));
    for (const warning of data.warnings) {
      preview.append(radarNode("span", "radar-warning", warning));
    }
    preview.hidden = confirm.hidden = false;
  }

  async function submit(dryRun) {
    if (busy || !current() || !panel.isConnected || !canWriteTasks() || !agent.value.trim()) return;
    if (!dryRun && (!reviewed || reviewed.title !== title.value.trim() ||
      reviewed.agent !== agent.value.trim())) {
      invalidate();
      return;
    }
    const request = {
      worktree_id: tree.id, expected_branch: tree.branch,
      agent: agent.value.trim(), title: title.value.trim(), dry_run: dryRun,
    };
    if (!dryRun) {
      request.allow = [...reviewed.allow];
      if (reviewed.head) request.expected_head = reviewed.head;
    }
    const controls = [title, agent, check, confirm, rescan, ...presets.children];
    if (!dryRun) controls.push(...$("radar-worktrees").querySelectorAll(".radar-action.ctrl-btn"));
    busy = true;
    for (const el of controls) el.disabled = true;
    rescan.hidden = true;
    status.classList.remove("form-error");
    status.textContent = radarText(dryRun ? "previewing" : "adopting");
    try {
      const result = postJSON(apiUrl("/api/v1/adopt", null, repo), request);
      if (!dryRun) state.radarWrites.set(repo, result);
      const data = await result;
      if (!dryRun && data.adopted && repo === activeRepoKey()) fetchAll().catch(showError);
      if (!current() || !panel.isConnected) return;
      if (dryRun && data.dry_run && !data.adopted) {
        showScope(data);
        reviewed = {
          title: request.title,
          agent: request.agent,
          allow: Array.isArray(data.allow) ? [...data.allow] : [],
          head: typeof data.head === "string" ? data.head : "",
        };
        status.textContent = radarText("review");
      } else if (!dryRun && data.adopted && data.id) {
        showToast(radarText("adopted", { id: data.id }), "ok");
        if (document.activeElement === document.body) $("radar-refresh-btn").focus();
        fetchRadar();
      } else {
        throw new Error(radarText("invalidResponse"));
      }
    } catch (err) {
      if (!current() || !panel.isConnected) return;
      invalidate();
      status.classList.add("form-error");
      const isStale = (err.status === 409 || err.status === 404) && err.payload?.stale;
      status.textContent = isStale ? radarText("adoptStale") : err.message;
      rescan.hidden = !isStale;
    } finally {
      if (!dryRun) state.radarWrites.delete(repo);
      busy = false;
      for (const el of controls) el.disabled = false;
      if (current() && panel.isConnected && document.activeElement === document.body) {
        (reviewed ? preview : check).focus();
      }
    }
  }
  invalidate();
}

/* ------------------------------------------ repository health & MCP setup */

function renderDoctorLabels() {
  $("doctor-btn").querySelector("span").textContent = t("doctor.button");
  $("doctor-btn").title = `${t("doctor.heading")} (d)`;
  $("doctor-heading").textContent = t("doctor.heading");
  $("doctor-sub").textContent = t("doctor.sub");
  $("doctor-refresh-btn").textContent = t("standup.refresh");
  $("doctor-close").setAttribute("aria-label", t("close"));
  $("doctor-close").title = `${t("close")} (Esc)`;
  $("doctor-tab-health").textContent = t("doctor.healthTab");
  $("doctor-tab-mcp").textContent = t("doctor.mcpTab");
  $("doctor-checks-heading").textContent = t("doctor.checks");
  $("doctor-adapters-heading").textContent = t("doctor.adapters");
  $("mcp-client-heading").textContent = t("doctor.client");
  $("mcp-mode-controls").setAttribute("aria-label", t("doctor.modes"));
  $("mcp-readonly-label").textContent = t("doctor.readOnly");
  $("mcp-scanonly-label").textContent = t("doctor.scanOnly");
  $("mcp-demo-note").textContent = t("doctor.demo");
  $("mcp-snippet-pre").setAttribute("aria-label", t("doctor.snippet"));
  $("mcp-copy-btn").textContent = t("doctor.copyConfig");
  $("mcp-client-pills").replaceChildren(...MCP_CLIENTS.map(client => {
    const button = radarButton(t(`doctor.clients.${client}`), () => {
      if (state.mcpClient === client) return;
      state.mcpClient = client;
      refreshDoctorPanel();
    }, "radar-pill radar-choice");
    button.dataset.client = client;
    return button;
  }));
}

function openDoctorModal(trigger) {
  const modal = $("doctor-modal");
  if (!state.overview || state.observe || !modal.hidden || state.dndModal?.submitting) return;
  closeHelp();
  closeRadarModal();
  closeStandupModal();
  closeArchiveModal();
  closeCreateModal();
  closeDndModal();
  closeDetail();
  state.doctorReturnFocus = trigger || document.activeElement;
  modal.hidden = false;
  syncBodyScrollLock();
  selectDoctorTab("health");
  requestAnimationFrame(() => syncSegmentedThumb($("doctor-tabs"), true));
}

function closeDoctorModal() {
  const modal = $("doctor-modal");
  if (modal.hidden) return;
  modal.hidden = true;
  clearDoctorResults();
  syncBodyScrollLock();
  const prev = state.doctorReturnFocus;
  state.doctorReturnFocus = null;
  if (prev?.isConnected && prev !== document.body && !prev.closest("[hidden]")) prev.focus();
  else if (!state.observe) $("doctor-btn").focus();
}

function selectDoctorTab(tab) {
  for (const name of ["health", "mcp"]) {
    const selected = name === tab;
    const button = $(`doctor-tab-${name}`);
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    $(`doctor-panel-${name}`).hidden = !selected;
  }
  $(`doctor-tab-${tab}`).focus();
  syncSegmentedThumb($("doctor-tabs"), false);
  $(`doctor-panel-${tab}`).scrollTop = 0;
  refreshDoctorPanel();
}

function onDoctorTabKey(event) {
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  let tab;
  if (event.key === "Home") tab = "health";
  else if (event.key === "End") tab = "mcp";
  else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    tab = $("doctor-panel-health").hidden ? "health" : "mcp";
  } else return;
  event.preventDefault();
  if ($(`doctor-panel-${tab}`).hidden) selectDoctorTab(tab);
}

function clearDoctorResults() {
  // Retire both requests before switching panels, even on a rapid A → B → A.
  state.doctorFetchToken++;
  state.mcpConfigFetchToken++;
  BoardUI.clearCopies($("doctor-modal"));
  $("doctor-refresh-btn").removeAttribute("aria-busy");
  $("doctor-kpis").replaceChildren();
  $("doctor-checks").replaceChildren();
  $("doctor-adapters").replaceChildren();
  $("doctor-status").textContent = "";
  $("doctor-error").hidden = $("mcp-error").hidden = true;
  $("mcp-copy-btn").disabled = true;
  $("mcp-snippet-pre").textContent = "";
  $("mcp-counts").textContent = "";
  $("mcp-copy-status").textContent = "";
  $("mcp-copy-status").classList.remove("form-error");
}

async function refreshDoctorPanel() {
  if (state.observe || $("doctor-modal").hidden) return;
  const repo = activeRepoKey();
  const mcp = !$("doctor-panel-mcp").hidden;
  const error = $(mcp ? "mcp-error" : "doctor-error");
  const status = $(mcp ? "mcp-copy-status" : "doctor-status");
  const refresh = $("doctor-refresh-btn");
  if ($("doctor-panel-health").contains(document.activeElement) || document.activeElement === $("mcp-copy-btn")) {
    refresh.focus();
  }
  clearDoctorResults();
  const token = mcp ? state.mcpConfigFetchToken : state.doctorFetchToken;
  const current = () => token === (mcp ? state.mcpConfigFetchToken : state.doctorFetchToken) &&
    repo === activeRepoKey() && !state.observe && !$("doctor-modal").hidden;
  refresh.setAttribute("aria-busy", "true");
  status.textContent = mcp ? t("doctor.generating") : t("doctor.checking");
  try {
    if (mcp) {
      for (const button of $("mcp-client-pills").children) {
        button.setAttribute("aria-pressed", String(button.dataset.client === state.mcpClient));
      }
      setMcpDemo(state.demo);
      const params = {
        client: state.mcpClient,
        read_only: $("mcp-opt-readonly").checked ? "1" : "0",
        scan_only: $("mcp-opt-scanonly").checked ? "1" : "0",
      };
      const data = await fetchJSON(apiUrl("/api/v1/mcp-config", params, repo), undefined, "no-store");
      if (!current()) return;
      if (data?.client !== params.client || typeof data.snippet !== "string" || !data.snippet.trim() ||
          !Number.isInteger(data.tool_count) || !Number.isInteger(data.prompt_count) ||
          typeof data.read_only !== "boolean" || typeof data.scan_only !== "boolean" ||
          (!data.demo && (
            data.read_only !== (params.read_only === "1") ||
            data.scan_only !== (params.scan_only === "1")
          ))) {
        throw new Error(t("doctor.invalidResponse"));
      }
      setMcpDemo(data.demo);
      $("mcp-counts").textContent = t(data.prompt_count === 1 ? "doctor.counts" : "doctor.countsPlural", {
        tools: data.tool_count, prompts: data.prompt_count,
      });
      $("mcp-snippet-pre").textContent = data.snippet;
      $("mcp-copy-btn").disabled = false;
      const time = localDateTime(data.generated_at);
      status.textContent = time ? t("standup.generatedAt", { time }) : "";
    } else {
      renderDoctorKpis();
      $("doctor-panel-health").scrollTop = 0;
      const data = await fetchJSON(apiUrl("/api/v1/doctor", null, repo), undefined, "no-store");
      if (!current()) return;
      if (!["OK", "WARN", "FAIL"].includes(data?.status) ||
          !["ok", "info", "warn", "fail", "total"].every(key => Number.isInteger(data.counts?.[key])) ||
          !Array.isArray(data.checks) || !Array.isArray(data.adapters)) {
        throw new Error(t("doctor.invalidResponse"));
      }
      renderDoctorKpis(data);
      renderDoctorRows("doctor-checks", data.checks, current);
      renderDoctorRows("doctor-adapters", data.adapters, current);
      const time = localDateTime(data.generated_at);
      status.textContent = time ? t("standup.generatedAt", { time }) : "";
    }
  } catch (err) {
    if (!current()) return;
    status.textContent = "";
    error.textContent = t("doctor.loadFailed", { error: err.message });
    error.hidden = false;
  } finally {
    if (current()) refresh.removeAttribute("aria-busy");
  }
}

function doctorTone(status) {
  if (status === "OK") return "is-ok";
  if (status === "WARN") return "is-warn";
  if (status === "FAIL") return "is-error";
  return "is-zero";
}

function renderDoctorKpis(data) {
  const tiles = [
    [t("doctor.overall"), data?.status, data?.status],
    [t("doctor.passed"), data?.counts.ok, "OK"],
    [t("doctor.warnings"), data?.counts.warn, "WARN"],
    [t("doctor.failures"), data?.counts.fail, "FAIL"],
  ];
  $("doctor-kpis").replaceChildren(...tiles.map(([label, value, status]) => {
    const tile = radarNode("div", "standup-kpi " + doctorTone(value ? status : null));
    tile.append(radarNode("span", "standup-kpi-value num", value ?? "—"),
      radarNode("span", "standup-kpi-label", label));
    return tile;
  }));
}

function renderDoctorRows(id, items, current) {
  const adapter = id === "doctor-adapters";
  const rows = items.map(item => {
    const row = radarNode("article", "radar-row");
    const head = radarNode("div", "radar-line");
    const status = radarNode("span", "radar-pill radar-severity " + doctorTone(item.status), item.status);
    if (adapter) {
      head.append(radarNode("strong", "", item.name), status);
      row.append(head, radarNode("span", "doctor-message", item.message));
    } else {
      head.append(status, radarNode("span", "radar-pill", item.name),
        radarNode("span", "doctor-message", item.message));
      row.append(head);
    }
    if (item.hint) {
      const actions = radarNode("div", "radar-line doctor-hint");
      const feedback = radarNode("span", "radar-feedback");
      feedback.setAttribute("role", "status");
      const copy = radarButton(t("doctor.copy"), async () => {
        if (!current()) return;
        try {
          await copyTextToClipboard(item.hint);
          if (current()) feedback.textContent = t("doctor.copied");
        } catch (err) {
          if (current()) feedback.textContent = t("copyFailed", { error: err.message });
        }
      });
      copy.setAttribute("aria-label", t("doctor.copyHint", { name: item.name }));
      actions.append(radarNode("code", "radar-pill", item.hint), copy, feedback);
      row.append(actions);
    }
    return row;
  });
  if (!rows.length) rows.push(radarNode("p", "card-sub", t("doctor.empty")));
  $(id).replaceChildren(...rows);
}

function setMcpDemo(demo) {
  $("mcp-demo-note").hidden = !demo;
  $("mcp-opt-readonly").disabled = $("mcp-opt-scanonly").disabled = Boolean(demo);
}

async function copyMcpConfig() {
  const snippet = $("mcp-snippet-pre").textContent;
  if (!snippet || $("mcp-copy-btn").disabled || state.observe) return;
  const token = state.mcpConfigFetchToken;
  const status = $("mcp-copy-status");
  status.classList.remove("form-error");
  return BoardUI.copy($("mcp-copy-btn"), snippet, t("doctor.configCopied"), (message, error) => {
    if (token !== state.mcpConfigFetchToken) return;
    status.classList.toggle("form-error", error);
    status.textContent = message;
  });
}

/* -------------------------------------------------- daily standup digest */

function standupWindowLabel(win) {
  if (win === "12h") return t("standup.window12h");
  if (win === "3d") return t("standup.window3d");
  if (win === "7d") return t("standup.window7d");
  return t("standup.window24h");
}

function renderStandupWindows() {
  const box = $("standup-windows");
  if (!box) return;
  box.textContent = "";
  for (const win of STANDUP_WINDOWS) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pill-filter num";
    btn.dataset.since = win;
    btn.setAttribute("aria-pressed", String(state.standupWindow === win));
    btn.textContent = standupWindowLabel(win);
    btn.addEventListener("click", () => {
      if (state.standupWindow === win && state.standupData && !state.standupLoading) return;
      fetchStandup(win);
    });
    box.append(btn);
  }
}

function renderStandupKpis(summary) {
  const box = $("standup-kpis");
  if (!box) return;
  const hasData = Boolean(summary && typeof summary === "object");
  const items = [
    { key: "shipped", label: t("standup.kpiShipped"), raw: hasData ? Number(summary.shipped || 0) : null, tone: "is-ok" },
    { key: "ready", label: t("standup.kpiReady"), raw: hasData ? Number(summary.ready || 0) : null, tone: "is-ok" },
    { key: "blocked", label: t("standup.kpiBlocked"), raw: hasData ? Number(summary.blocked || 0) : null, tone: "is-error" },
    { key: "in_progress", label: t("standup.kpiInProgress"), raw: hasData ? Number(summary.in_progress || 0) : null, tone: "is-accent" },
    { key: "stale", label: t("standup.kpiStale"), raw: hasData ? Number(summary.stale || 0) : null, tone: "is-warn" },
    { key: "conflicts", label: t("standup.kpiConflicts"), raw: hasData ? Number(summary.conflicts || 0) : null, tone: "is-error" },
  ];
  const existing = new Map();
  box.querySelectorAll(":scope > .standup-kpi[data-kpi]").forEach((node) => {
    existing.set(node.dataset.kpi, node);
  });
  const canReuse = existing.size === items.length && items.every((item) => existing.has(item.key));
  if (!canReuse) box.textContent = "";
  for (const item of items) {
    const cls = item.raw == null || item.raw === 0 ? "is-zero" : item.tone;
    const text = item.raw == null ? "—" : String(item.raw);
    let card = canReuse ? existing.get(item.key) : null;
    if (!card) {
      card = document.createElement("div");
      card.dataset.kpi = item.key;
      card.innerHTML =
        `<span class="standup-kpi-value num"></span>` +
        `<span class="standup-kpi-label"></span>`;
      box.append(card);
    }
    card.className = `standup-kpi ${cls}`;
    setAnimatedNumber(card.querySelector(".standup-kpi-value"), text);
    const lbl = card.querySelector(".standup-kpi-label");
    if (lbl) lbl.textContent = item.label;
  }
}

function renderStandupPayload(payload) {
  const summary = payload && payload.summary ? payload.summary : null;
  renderStandupKpis(summary);

  const genEl = $("standup-generated");
  const genAt = payload && payload.window && payload.window.generated_at;
  if (genEl) {
    const timeText = genAt ? (localTime(genAt) || localDateTime(genAt)) : "";
    genEl.textContent = timeText ? fmt(t("standup.generatedAt"), { time: timeText }) : "";
  }

  const md = payload && typeof payload.markdown === "string"
    ? payload.markdown
    : ((payload && typeof payload.text === "string") ? payload.text : "");
  const preview = $("standup-preview");
  if (preview) {
    preview.classList.remove("is-loading");
    preview.textContent = md || t("standup.empty");
  }
  const copyBtn = $("standup-copy-btn");
  if (copyBtn) copyBtn.disabled = !md;
  const refreshBtn = $("standup-refresh-btn");
  if (refreshBtn) refreshBtn.disabled = false;
}

async function fetchStandup(since) {
  BoardUI.clearCopies($("standup-modal"));
  if (state.observe) {
    closeStandupModal();
    return;
  }
  const chosen = STANDUP_WINDOWS.includes(since) ? since : "24h";
  state.standupWindow = chosen;
  renderStandupWindows();

  const token = Symbol("standup");
  state.standupToken = token;
  state.standupLoading = true;

  const errEl = $("standup-error");
  const statusEl = $("standup-status");
  const preview = $("standup-preview");
  const copyBtn = $("standup-copy-btn");
  const refreshBtn = $("standup-refresh-btn");
  const genEl = $("standup-generated");

  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = "";
  }
  if (statusEl) {
    statusEl.textContent = "";
    statusEl.classList.remove("error");
  }
  if (genEl) genEl.textContent = "";
  if (copyBtn) copyBtn.disabled = true;
  if (refreshBtn) refreshBtn.disabled = true;
  if (preview) {
    preview.classList.add("is-loading");
    preview.textContent = t("standup.loading");
  }
  renderStandupKpis(state.standupData ? state.standupData.summary : null);

  const repo = activeRepoKey();
  try {
    const payload = await fetchJSON(
      apiUrl("/api/v1/standup", { since: chosen, lang: state.lang || "en" }, repo)
    );
    if (state.standupToken !== token || repo !== activeRepoKey() || $("standup-modal").hidden) return;
    state.standupData = payload;
    state.standupLoading = false;
    renderStandupPayload(payload);
  } catch (error) {
    if (state.standupToken !== token || repo !== activeRepoKey() || $("standup-modal").hidden) return;
    state.standupData = null;
    state.standupLoading = false;
    renderStandupKpis(null);
    if (errEl) {
      errEl.textContent = fmt(t("standup.loadFailed"), { error: error.message || error });
      errEl.hidden = false;
    }
    if (preview) {
      preview.classList.remove("is-loading");
      preview.textContent = "";
    }
    if (copyBtn) copyBtn.disabled = true;
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

function openStandupModal(triggerEl) {
  if (state.observe) return;
  closeDoctorModal();
  closeRadarModal();
  const modal = $("standup-modal");
  if (!modal) return;
  closeHelp();
  closeArchiveModal();
  closePrModal({ skipFocus: true });
  state.standupReturnFocus = triggerEl || document.activeElement;
  modal.hidden = false;
  syncBodyScrollLock();
  renderStandupWindows();
  $("standup-close").focus();
  fetchStandup(state.standupWindow);
}

function closeStandupModal() {
  BoardUI.clearCopies($("standup-modal"));
  const modal = $("standup-modal");
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  state.standupToken = null;
  state.standupLoading = false;
  syncBodyScrollLock();
  const prev = state.standupReturnFocus;
  state.standupReturnFocus = null;
  if (prev && document.contains(prev) && typeof prev.focus === "function" && prev !== document.body && !prev.hidden) {
    prev.focus();
  } else {
    const fallback = $("standup-btn");
    if (fallback && !fallback.hidden) fallback.focus();
  }
}

function copyStandupMarkdown() {
  const payload = state.standupData;
  const md = payload?.markdown ?? payload?.text;
  if (!md) return;
  return BoardUI.copy($("standup-copy-btn"), md, t("standup.copied"), (message, error) => {
    const status = $("standup-status");
    status.textContent = message;
    status.classList.toggle("error", error);
  });
}

/* ------------------------------------------- batch actions & archive modal */

function renderBatchButtons() {
  const checkBtn = $("batch-check-btn");
  if (checkBtn) {
    const busy = state.batchBusy === "check";
    const done = state.batchDone === "check";
    const label = busy ? t("actions.working") : t("batch.checkAll");
    const icon = busy
      ? `<span class="btn-spinner" aria-hidden="true"></span>`
      : (done ? `<span class="btn-check-pop" aria-hidden="true">${svgIcon("check", 13)}</span>` : svgIcon("checkAll", 13));
    checkBtn.innerHTML = `${icon}<span>${escapeHTML(label)}</span>`;
    checkBtn.classList.toggle("is-copied", done);
    checkBtn.title = t("batch.checkAllTooltip");
    checkBtn.setAttribute("aria-label", t("batch.checkAllTooltip"));
    checkBtn.disabled = state.observe || state.readOnly || !state.actionToken || Boolean(state.batchBusy);
  }
  const syncBtn = $("batch-sync-btn");
  if (syncBtn) {
    const busy = state.batchBusy === "sync";
    const done = state.batchDone === "sync";
    const label = busy ? t("actions.working") : t("batch.syncPreview");
    const icon = busy
      ? `<span class="btn-spinner" aria-hidden="true"></span>`
      : (done ? `<span class="btn-check-pop" aria-hidden="true">${svgIcon("check", 13)}</span>` : svgIcon("sync", 13));
    syncBtn.innerHTML = `${icon}<span>${escapeHTML(label)}</span>`;
    syncBtn.classList.toggle("is-copied", done);
    syncBtn.title = t("batch.syncPreviewTooltip");
    syncBtn.setAttribute("aria-label", t("batch.syncPreviewTooltip"));
    syncBtn.disabled = Boolean(state.observe) || Boolean(state.batchBusy);
  }
  const archiveBtn = $("archive-btn");
  if (archiveBtn) {
    archiveBtn.innerHTML = `${svgIcon("archive", 13)}<span>${escapeHTML(t("archive.button"))}</span>`;
    archiveBtn.title = t("archive.tooltip");
    archiveBtn.setAttribute("aria-label", t("archive.tooltip"));
    archiveBtn.disabled = Boolean(state.observe);
  }
}

let _batchDoneTimer = null;
function clearBatchDone() {
  if (_batchDoneTimer) {
    clearTimeout(_batchDoneTimer);
    _batchDoneTimer = null;
  }
  state.batchDone = null;
}

function markBatchDone(kind) {
  clearBatchDone();
  state.batchDone = kind;
  _batchDoneTimer = setTimeout(() => {
    _batchDoneTimer = null;
    if (state.batchDone === kind) {
      state.batchDone = null;
      renderBatchButtons();
    }
  }, 1500);
}

async function runBatchCheck() {
  if (state.observe || state.readOnly || !state.actionToken || state.batchBusy) return;
  const repo = activeRepoKey();
  clearBatchDone();
  state.batchBusy = "check";
  renderBatchButtons();
  try {
    const res = await postJSON(apiUrl("/api/v1/batch/check", null, repo), {});
    if (repo !== activeRepoKey()) return;
    await fetchAll();
    if (repo !== activeRepoKey()) return;
    const total = Number((res && res.total) || 0);
    const ok = Number((res && res.ok) || 0);
    const failed = Number((res && res.failed) || 0);
    const msg = fmt(t("batch.checkSummary"), { total, ok, failed });
    showToast(msg, failed > 0 ? "warn" : "ok");
    if (failed === 0 && ok === total) markBatchDone("check");
  } catch (error) {
    if (repo !== activeRepoKey()) return;
    showToast(fmt(t("actions.actionFailed"), { error: error.message || error }), "error");
  } finally {
    state.batchBusy = false;
    renderBatchButtons();
    renderModeBadges();
  }
}

async function runBatchSyncPreview() {
  if (state.observe || state.batchBusy) return;
  const repo = activeRepoKey();
  clearBatchDone();
  state.batchBusy = "sync";
  renderBatchButtons();
  try {
    const res = await fetchJSON(apiUrl("/api/v1/batch/sync-preview", null, repo));
    if (repo !== activeRepoKey()) return;
    const target = (res && res.target) || (state.overview && state.overview.target) || "main";
    const total = Number((res && res.total) || 0);
    const clean = Number((res && res.clean) || 0);
    const upToDate = Number((res && res.up_to_date) || 0);
    const conflicts = Number((res && res.conflicts) || 0);
    const msg = fmt(t("batch.syncPreviewSummary"), { target, clean, upToDate, conflicts });
    showToast(msg, conflicts > 0 ? "warn" : "ok");
    if (conflicts === 0 && clean + upToDate === total) markBatchDone("sync");
  } catch (error) {
    if (repo !== activeRepoKey()) return;
    showToast(fmt(t("actions.actionFailed"), { error: error.message || error }), "error");
  } finally {
    state.batchBusy = false;
    renderBatchButtons();
    renderModeBadges();
  }
}

function canMutateArchive() {
  return !state.observe && !state.readOnly && Boolean(state.actionToken);
}

function setArchiveStatus(message, isError) {
  const el = $("archive-status");
  if (!el) return;
  el.textContent = message || "";
  el.classList.toggle("error", Boolean(isError));
}

function archiveStatusValue(raw) {
  return ["todo", "doing", "review", "rework", "done", "dropped"].includes(raw) ? raw : "done";
}

function buildArchiveRow(item, options) {
  const row = document.createElement("div");
  row.className = "archive-row";

  const main = document.createElement("div");
  main.className = "archive-row-main";

  const top = document.createElement("div");
  top.className = "archive-row-top";

  const idEl = document.createElement("span");
  idEl.className = "archive-row-id num";
  idEl.textContent = String((item && item.id) || "");

  const stBadge = statusBadge(archiveStatusValue(item && item.status));

  const titleEl = document.createElement("span");
  titleEl.className = "archive-row-title";
  titleEl.textContent = String((item && item.title) || (item && item.id) || "");
  titleEl.title = titleEl.textContent;

  top.append(idEl, stBadge, titleEl);

  const metaParts = [];
  if (item && item.agent) metaParts.push(String(item.agent));
  if (item && item.created) metaParts.push(String(item.created));

  main.append(top);
  if (metaParts.length) {
    const meta = document.createElement("div");
    meta.className = "archive-row-meta num";
    meta.textContent = metaParts.join(" · ");
    main.append(meta);
  }
  row.append(main);

  if (options && options.restorable && canMutateArchive()) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "archive-restore-btn";
    btn.dataset.restoreId = String((item && item.id) || "");
    const restoringThis = state.archiveBusy === `restore:${item.id}`;
    btn.disabled = Boolean(state.archiveBusy || state.archiveLoading);
    btn.innerHTML = `${svgIcon("restore", 12)}<span>${escapeHTML(restoringThis ? t("actions.working") : t("archive.restoreButton"))}</span>`;
    btn.addEventListener("click", () => restoreArchivedTask(item.id));
    row.append(btn);
  }

  return row;
}

function renderArchivePayload(payload) {
  const box = $("archive-content");
  const applyBtn = $("archive-apply-btn");
  const refreshBtn = $("archive-refresh-btn");
  if (!box) return;
  box.textContent = "";

  const candidates = (payload && Array.isArray(payload.candidates)) ? payload.candidates : [];
  const candidateIds = candidates
    .map((item) => (item && item.id ? String(item.id).trim() : ""))
    .filter(Boolean);
  const skipped = (payload && Array.isArray(payload.skipped)) ? payload.skipped : [];
  const archived = (payload && Array.isArray(payload.archived)) ? payload.archived : [];
  const candidateCount = (payload && payload.candidate_count != null)
    ? Number(payload.candidate_count)
    : candidates.length;
  const archivedCount = (payload && payload.count != null)
    ? Number(payload.count)
    : archived.length;

  // Section 1: Eligible to archive (dry-run preview)
  const eligibleSec = document.createElement("div");
  eligibleSec.className = "archive-section";
  const eligibleHead = document.createElement("div");
  eligibleHead.className = "archive-section-head";
  eligibleHead.innerHTML =
    `<h3 class="archive-section-title">${escapeHTML(t("archive.eligibleHeading"))}</h3>` +
    `<span class="archive-section-count num">${escapeHTML(String(candidateCount))}</span>`;
  eligibleSec.append(eligibleHead);

  if (candidates.length) {
    const list = document.createElement("div");
    list.className = "archive-list";
    for (const item of candidates) {
      list.append(buildArchiveRow(item, { restorable: false }));
    }
    eligibleSec.append(list);
  } else {
    const empty = document.createElement("p");
    empty.className = "archive-empty";
    empty.textContent = t("archive.eligibleEmpty");
    eligibleSec.append(empty);
  }

  if (skipped.length) {
    const skippedItems = skipped.map((item) => {
      const id = item && item.id ? String(item.id) : "?";
      const reason = item && item.reason ? String(item.reason) : "";
      return reason ? `${id} (${reason})` : id;
    }).join(", ");
    const note = document.createElement("p");
    note.className = "archive-skipped-note";
    note.textContent = fmt(t("archive.skippedNote"), {
      count: skipped.length,
      items: skippedItems,
    });
    eligibleSec.append(note);
  }
  box.append(eligibleSec);

  // Section 2: Archived sheets
  const archivedSec = document.createElement("div");
  archivedSec.className = "archive-section";
  const archivedHead = document.createElement("div");
  archivedHead.className = "archive-section-head";
  archivedHead.innerHTML =
    `<h3 class="archive-section-title">${escapeHTML(t("archive.archivedHeading"))}</h3>` +
    `<span class="archive-section-count num">${escapeHTML(String(archivedCount))}</span>`;
  archivedSec.append(archivedHead);

  if (archived.length) {
    const list = document.createElement("div");
    list.className = "archive-list";
    for (const item of archived) {
      list.append(buildArchiveRow(item, { restorable: true }));
    }
    archivedSec.append(list);
  } else {
    const empty = document.createElement("p");
    empty.className = "archive-empty";
    empty.textContent = t("archive.archivedEmpty");
    archivedSec.append(empty);
  }
  box.append(archivedSec);

  const writable = canMutateArchive();
  if (applyBtn) {
    applyBtn.hidden = !writable;
    applyBtn.disabled = !writable || candidateIds.length === 0 || Boolean(state.archiveBusy) || Boolean(state.archiveLoading);
    applyBtn.textContent = state.archiveBusy === "apply"
      ? t("actions.working")
      : fmt(t("archive.applyButton"), { count: candidateIds.length });
  }
  if (refreshBtn) {
    refreshBtn.disabled = Boolean(state.archiveLoading || state.archiveBusy);
  }
}

async function fetchArchive(options) {
  if (state.observe) {
    closeArchiveModal();
    return;
  }
  const quiet = Boolean(options && options.quiet);
  const repo = activeRepoKey();
  const token = Symbol("archive");
  state.archiveToken = token;
  state.archiveLoading = true;

  const errEl = $("archive-error");
  const content = $("archive-content");
  const applyBtn = $("archive-apply-btn");
  const refreshBtn = $("archive-refresh-btn");

  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = "";
  }
  if (!quiet) setArchiveStatus("", false);
  if (refreshBtn) refreshBtn.disabled = true;
  if (applyBtn) applyBtn.disabled = true;
  if (!quiet && content && !state.archiveData) {
    content.innerHTML = `<p class="archive-empty">${escapeHTML(t("archive.loading"))}</p>`;
  }

  try {
    const payload = await fetchJSON(apiUrl("/api/v1/archive", null, repo));
    if (state.archiveToken !== token || repo !== activeRepoKey() || $("archive-modal").hidden) return;
    state.archiveData = payload;
    state.archiveLoading = false;
    renderArchivePayload(payload);
  } catch (error) {
    if (state.archiveToken !== token || repo !== activeRepoKey() || $("archive-modal").hidden) return;
    state.archiveLoading = false;
    if (errEl) {
      errEl.textContent = fmt(t("archive.loadFailed"), { error: error.message || error });
      errEl.hidden = false;
    }
    if (content && !state.archiveData) {
      content.textContent = "";
    }
    if (refreshBtn) refreshBtn.disabled = false;
    if (applyBtn) {
      applyBtn.hidden = !canMutateArchive();
      applyBtn.disabled = true;
    }
  }
}

async function applyArchiveEligible() {
  if (!canMutateArchive() || state.archiveBusy || state.archiveLoading) return;
  const candidates = (state.archiveData && Array.isArray(state.archiveData.candidates))
    ? state.archiveData.candidates
    : [];
  const candidateIds = candidates
    .map((item) => (item && item.id ? String(item.id).trim() : ""))
    .filter(Boolean);
  if (!candidateIds.length) return;

  const repo = activeRepoKey();
  state.archiveBusy = "apply";
  if (state.archiveData) renderArchivePayload(state.archiveData);
  setArchiveStatus(t("actions.working"), false);

  try {
    const res = await postJSON(apiUrl("/api/v1/archive", null, repo), { ids: candidateIds });
    if (repo !== activeRepoKey()) return;
    const moved = Array.isArray(res && res.moved) ? res.moved.length : 0;
    const errors = Array.isArray(res && res.errors) ? res.errors.length : 0;
    let msg;
    let tone = "ok";
    if (errors > 0) {
      msg = fmt(t("archive.applyPartial"), { count: moved, errors });
      tone = "warn";
    } else if (moved > 0) {
      msg = fmt(t("archive.applyOk"), { count: moved });
    } else {
      msg = t("archive.applyNone");
    }
    setArchiveStatus(msg, errors > 0);
    showToast(msg, tone);
    state.archiveBusy = false;
    await Promise.all([fetchArchive({ quiet: true }), fetchAll()]);
  } catch (error) {
    if (repo !== activeRepoKey()) return;
    const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
    setArchiveStatus(msg, true);
    showToast(msg, "error");
    state.archiveBusy = false;
    if (state.archiveData) renderArchivePayload(state.archiveData);
  } finally {
    if (state.archiveBusy === "apply") {
      state.archiveBusy = false;
      if (repo === activeRepoKey() && state.archiveData) renderArchivePayload(state.archiveData);
    }
  }
}

async function restoreArchivedTask(taskId) {
  if (!canMutateArchive() || state.archiveBusy || state.archiveLoading || !taskId) return;
  const repo = activeRepoKey();
  const busyTag = `restore:${taskId}`;
  state.archiveBusy = busyTag;
  if (state.archiveData) renderArchivePayload(state.archiveData);
  setArchiveStatus(t("actions.working"), false);

  try {
    await postJSON(apiUrl("/api/v1/archive/restore", null, repo), { id: taskId });
    if (repo !== activeRepoKey()) return;
    const msg = fmt(t("archive.restoredOk"), { id: taskId });
    setArchiveStatus(msg, false);
    showToast(msg, "ok");
    state.archiveBusy = false;
    await Promise.all([fetchArchive({ quiet: true }), fetchAll()]);
  } catch (error) {
    if (repo !== activeRepoKey()) return;
    const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
    setArchiveStatus(msg, true);
    showToast(msg, "error");
    state.archiveBusy = false;
    if (state.archiveData) renderArchivePayload(state.archiveData);
  } finally {
    if (state.archiveBusy === busyTag) {
      state.archiveBusy = false;
      if (repo === activeRepoKey() && state.archiveData) renderArchivePayload(state.archiveData);
    }
  }
}

function openArchiveModal(triggerEl) {
  if (state.observe) return;
  closeDoctorModal();
  closeRadarModal();
  const modal = $("archive-modal");
  if (!modal) return;
  closeHelp();
  closeStandupModal();
  closePrModal({ skipFocus: true });
  state.archiveReturnFocus = triggerEl || document.activeElement;
  modal.hidden = false;
  syncBodyScrollLock();
  $("archive-close").focus();
  fetchArchive();
}

function closeArchiveModal() {
  const modal = $("archive-modal");
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  state.archiveToken = null;
  state.archiveLoading = false;
  syncBodyScrollLock();
  const prev = state.archiveReturnFocus;
  state.archiveReturnFocus = null;
  if (prev && document.contains(prev) && typeof prev.focus === "function" && prev !== document.body && !prev.hidden) {
    prev.focus();
  } else {
    const fallback = $("archive-btn");
    if (fallback && !fallback.hidden) fallback.focus();
  }
}

/* ----------------------------------------------------- kanban dnd modals */

function setDndModalHeader(taskId, fromStatus, toStatus, heading) {
  const meta = $("dnd-meta");
  meta.textContent = "";
  const idBadge = document.createElement("span");
  idBadge.className = "detail-id num";
  idBadge.textContent = taskId;
  const arrow = document.createElement("span");
  arrow.className = "dnd-transition-arrow";
  arrow.setAttribute("aria-hidden", "true");
  arrow.textContent = "→";
  meta.append(idBadge, statusBadge(fromStatus), arrow, statusBadge(toStatus));
  $("dnd-heading").textContent = heading;
}

function closeDndModal(force) {
  const modal = $("dnd-modal");
  if (!modal || modal.hidden) return;
  if (!force && state.dndModal && state.dndModal.submitting) return;
  modal.hidden = true;
  $("dnd-body").textContent = "";
  $("dnd-meta").textContent = "";
  state.dndModal = null;
  state.dndModalToken = null;
  syncBodyScrollLock();

  let target = state.dndReturnFocus;
  if (!target || target.disabled || !document.contains(target) || target === document.body) {
    if (state.dndReturnTaskId) {
      target = document.querySelector(`#task-rows [data-id="${CSS.escape(state.dndReturnTaskId)}"]`);
    }
  }
  state.dndReturnFocus = null;
  state.dndReturnTaskId = null;
  if (target && typeof target.focus === "function" && target !== document.body) {
    target.focus();
  }
}

function currentTransition(task, target, token) {
  const current = state.tasks.find(item => item.id === task.id);
  if (!canDragKanban() || token !== state.dndModalToken) return false;
  if (current?.status === task.status && getKanbanTransition(current.status, target)) return true;
  $("dnd-error").textContent = t("ui.changed");
  $("dnd-error").hidden = false;
  return false;
}

function openDndReworkModal(task) {
  const modal = $("dnd-modal");
  const body = $("dnd-body");
  if (!modal || !body) return;
  const repo = activeRepoKey();
  state.dndReturnFocus = document.activeElement;
  state.dndReturnTaskId = task.id;
  state.dndModal = { kind: "rework", taskId: task.id, submitting: false };
  const version = state.repoVersion;
  const token = Symbol("dnd-rework");
  state.dndModalToken = token;

  setDndModalHeader(task.id, task.status, "rework", t("dnd.reworkTitle"));
  body.innerHTML =
    `<p class="dnd-task-summary">${escapeHTML(task.title || task.id)}</p>` +
    `<form id="dnd-rework-form" class="dnd-form">` +
      `<label class="form-field">` +
        `<span class="form-label">${escapeHTML(t("dnd.reworkLabel"))}</span>` +
        `<textarea id="dnd-rework-note" class="form-textarea" rows="4" required placeholder="${escapeHTML(t("actions.reworkPlaceholder"))}"></textarea>` +
      `</label>` +
      `<p id="dnd-error" class="form-error" hidden></p>` +
      `<div class="modal-foot">` +
        `<button id="dnd-cancel" class="ctrl-btn" type="button">${escapeHTML(t("actions.cancel"))}</button>` +
        `<button id="dnd-rework-submit" class="ctrl-btn ctrl-btn-warn" type="submit">${escapeHTML(t("actions.reworkSubmit"))}</button>` +
      `</div>` +
    `</form>`;

  modal.hidden = false;
  syncBodyScrollLock();

  const noteInput = $("dnd-rework-note");
  const cancelBtn = $("dnd-cancel");
  const submitBtn = $("dnd-rework-submit");
  const errEl = $("dnd-error");
  const form = $("dnd-rework-form");

  cancelBtn.addEventListener("click", () => closeDndModal());
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errEl.hidden = true;
    const note = (noteInput.value || "").trim();
    if (!note) {
      errEl.textContent = t("dnd.reworkRequired");
      errEl.hidden = false;
      noteInput.focus();
      return;
    }
    if (!currentTransition(task, "rework", token)) return;
    state.actionBusy = true;
    if (state.dndModal) state.dndModal.submitting = true;
    syncKanbanDraggable();
    submitBtn.disabled = true;
    cancelBtn.disabled = true;
    submitBtn.textContent = t("actions.working");
    try {
      await postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(task.id)}/rework`, null, repo), { note });
      if (version !== state.repoVersion) return;
      closeDndModal(true);
      showToast(t("actions.reworkOk", { id: task.id }), "ok");
      await refreshAfterWrite(version, task.id);
    } catch (error) {
      if (version !== state.repoVersion) return;
      const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
      errEl.textContent = msg;
      errEl.hidden = false;
      showToast(msg, "error");
      submitBtn.disabled = false;
      cancelBtn.disabled = false;
      submitBtn.textContent = t("actions.reworkSubmit");
      if (state.dndModal) state.dndModal.submitting = false;
    } finally {
      if (version === state.repoVersion) {
        state.actionBusy = false;
        syncKanbanDraggable();
        if (state.detail) renderDetailActions(state.detail);
        if (state.detail?.id === task.id) refreshOpenDetail();
      }
    }
  });

  noteInput.focus();
}

async function openDndDoneModal(task) {
  const modal = $("dnd-modal");
  const body = $("dnd-body");
  if (!modal || !body) return;
  const version = state.repoVersion;
  const repo = activeRepoKey();
  const token = Symbol("dnd-done");
  state.dndReturnFocus = document.activeElement;
  state.dndReturnTaskId = task.id;
  state.dndModal = { kind: "done", taskId: task.id, submitting: false };
  state.dndModalToken = token;

  setDndModalHeader(task.id, "review", "done", t("dnd.doneTitle"));
  body.innerHTML =
    `<p class="dnd-task-summary">${escapeHTML(task.title || task.id)}</p>` +
    `<p class="muted">${escapeHTML(t("dnd.loadingDetail"))}</p>` +
    `<div class="modal-foot">` +
      `<button id="dnd-cancel" class="ctrl-btn" type="button">${escapeHTML(t("actions.cancel"))}</button>` +
    `</div>`;

  modal.hidden = false;
  syncBodyScrollLock();
  const initialCancel = $("dnd-cancel");
  if (initialCancel) {
    initialCancel.addEventListener("click", () => closeDndModal());
    initialCancel.focus();
  }

  let detail;
  try {
    detail = await fetchJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(task.id)}`, null, repo));
  } catch (error) {
    if (state.dndModalToken !== token || repo !== activeRepoKey() || modal.hidden) return;
    body.innerHTML =
      `<p class="dnd-task-summary">${escapeHTML(task.title || task.id)}</p>` +
      `<p class="form-error">${escapeHTML(fmt(t("actions.actionFailed"), { error: error.message || error }))}</p>` +
      `<div class="modal-foot">` +
        `<button id="dnd-cancel" class="ctrl-btn" type="button">${escapeHTML(t("actions.cancel"))}</button>` +
      `</div>`;
    const cancelBtn = $("dnd-cancel");
    if (cancelBtn) {
      cancelBtn.addEventListener("click", () => closeDndModal());
      cancelBtn.focus();
    }
    return;
  }

  if (state.dndModalToken !== token || repo !== activeRepoKey() || modal.hidden) return;

  const targetBranch = (state.overview && state.overview.target) || "main";
  const branchText = detail.branch || t("taskMeta.noBranch");
  const blockers = Array.isArray(detail.blockers) ? detail.blockers : [];
  const warnings = Array.isArray(detail.warnings) ? detail.warnings : [];
  const notInReview = detail.status !== "review";
  const blocked = detail.ready === false || notInReview;

  const readyPillHtml = !blocked
    ? `<span class="ready-badge ready-yes">${svgIcon("check", 12)}<span>${escapeHTML(t("readyYes"))}</span></span>`
    : `<span class="ready-badge ready-no">${svgIcon("close", 12)}<span>${escapeHTML(t("readyNo"))}</span></span>`;
  const summaryCopy = notInReview
    ? fmt(t("dnd.notInReview"), { status: t(`summary.${detail.status}`) })
    : (detail.ready === false ? t("dnd.blockedSummary") : t("dnd.readySummary"));

  const blockersHtml = blockers.length
    ? `<p class="dnd-list-title">${escapeHTML(t("chips.blockers"))}</p>` +
      `<ul class="dnd-blockers">` +
        blockers.map((item) =>
          `<li><span class="dnd-blocker-code">[${escapeHTML(item.code || "blocked")}]</span><span>${escapeHTML(item.message || "")}</span></li>`
        ).join("") +
      `</ul>`
    : "";

  const nextStepsHtml = renderEvidenceNextStepsHTML(collectEvidenceNextSteps(detail), "");

  const warningsHtml = warnings.length
    ? `<p class="dnd-list-title">${escapeHTML(t("chips.warnings"))}</p>` +
      `<ul class="dnd-warnings">` +
        warnings.map((item) => `<li>${escapeHTML(item.message || "")}</li>`).join("") +
      `</ul>`
    : "";

  body.innerHTML =
    `<p class="dnd-task-summary">${escapeHTML(detail.title || task.title || task.id)}</p>` +
    `<div class="dnd-branch-line">${svgIcon("branch", 13)}<span>${escapeHTML(fmt(t("dnd.branchFlow"), { branch: branchText, target: targetBranch }))}</span></div>` +
    `<div class="dnd-readiness-box ${blocked ? "is-blocked" : "is-ready"}">` +
      `<div class="dnd-readiness-head">${readyPillHtml}<span class="dnd-readiness-copy">${escapeHTML(summaryCopy)}</span></div>` +
      blockersHtml +
      nextStepsHtml +
      warningsHtml +
    `</div>` +
    `<div class="dnd-local-note">${svgIcon("branch", 14)}<span>${escapeHTML(fmt(t("dnd.localMergeReminder"), { target: targetBranch }))}</span></div>` +
    `<p id="dnd-error" class="form-error" hidden></p>` +
    `<div class="modal-foot dnd-done-foot">` +
      `<button id="dnd-cancel" class="ctrl-btn" type="button">${escapeHTML(t("actions.cancel"))}</button>` +
      `<button id="dnd-merge-clean" class="ctrl-btn" type="button"${blocked ? " disabled" : ""}>${escapeHTML(t("actions.mergeDoneClean"))}</button>` +
      `<button id="dnd-merge-done" class="ctrl-btn ctrl-btn-success" type="button"${blocked ? " disabled" : ""}>${escapeHTML(t("actions.mergeDone"))}</button>` +
    `</div>`;

  wireNextStepCopyButtons(body);

  const cancelBtn = $("dnd-cancel");
  const mergeDoneBtn = $("dnd-merge-done");
  const mergeCleanBtn = $("dnd-merge-clean");
  const errEl = $("dnd-error");

  const runMerge = async (clean) => {
    if (blocked || !currentTransition(task, "done", token)) return;
    errEl.hidden = true;
    state.actionBusy = true;
    if (state.dndModal) state.dndModal.submitting = true;
    syncKanbanDraggable();
    mergeDoneBtn.disabled = true;
    mergeCleanBtn.disabled = true;
    cancelBtn.disabled = true;
    const activeBtn = clean ? mergeCleanBtn : mergeDoneBtn;
    const prevLabel = activeBtn.textContent;
    activeBtn.textContent = t("actions.working");
    try {
      await postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(task.id)}/done`, null, repo), {
        merge: true,
        clean: Boolean(clean),
      });
      if (version !== state.repoVersion) return;
      closeDndModal(true);
      showToast(t("actions.doneOk", { id: task.id }), "ok");
      await refreshAfterWrite(version, task.id);
    } catch (error) {
      if (version !== state.repoVersion) return;
      const msg = fmt(t("actions.actionFailed"), { error: error.message || error });
      errEl.textContent = msg;
      errEl.hidden = false;
      showToast(msg, "error");
      activeBtn.textContent = prevLabel;
      mergeDoneBtn.disabled = blocked;
      mergeCleanBtn.disabled = blocked;
      cancelBtn.disabled = false;
      if (state.dndModal) state.dndModal.submitting = false;
    } finally {
      if (version === state.repoVersion) {
        state.actionBusy = false;
        syncKanbanDraggable();
        if (state.detail) renderDetailActions(state.detail);
        if (state.detail?.id === task.id) refreshOpenDetail();
      }
    }
  };

  cancelBtn.addEventListener("click", () => closeDndModal());
  mergeDoneBtn.addEventListener("click", () => runMerge(false));
  mergeCleanBtn.addEventListener("click", () => runMerge(true));

  // Holding Enter while opening the menu must never trigger a merge.
  cancelBtn.focus();
}

/* --------------------------------------------------------------- budgets */

function budgetScope(entry, scope) {
  const isDay = scope === "day";
  const limit = isDay ? entry.tokens_per_day : entry.tokens_per_week;
  if (limit == null) return "";
  const used = isDay ? entry.used_today : entry.used_week;
  const ratio = isDay ? entry.day_ratio : entry.week_ratio;
  const status = escapeHTML(isDay ? entry.day_status : entry.week_status);
  const label = t(`budget.${scope}`);
  if (used == null) {
    return `<span class="budget-scope"><span>${escapeHTML(label)}</span> ` +
      `<span class="num">${escapeHTML(fmt(t("budget.noData"), { limit: fmtTokens(limit) }))}</span> ` +
      `<span class="budget-status status-${status}">${escapeHTML(t("budget.noDataStatus"))}</span></span>`;
  }
  const percent = ratio == null ? "?" : Math.round(ratio * 100);
  const width = Math.min(100, Math.max(0, ratio == null ? 0 : ratio * 100));
  return `<span class="budget-scope"><span>${escapeHTML(label)}</span> ` +
    `<svg class="budget-bar" aria-hidden="true"><rect class="budget-fill status-${status}" width="${width}%" height="100%" rx="3"/></svg>` +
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
    empty.textContent = state.sessionsLoading ? t("sessionsLoading") : t("lanesEmpty");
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
      `<span class="muted num">${escapeHTML(fmt(t("laneEvents"), { count: items.length }))}</span>`;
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
      `<span class="muted num">${escapeHTML(fmt(t("laneEvents"), { count: agentEvents.length }))}</span>`;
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
    section.hidden = !state.sessionsLoading && !state.observe;
    if (state.observe && !state.sessionsLoading) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = t("sessionsEmpty");
      box.append(empty);
    }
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

function trapFocusInContainer(container, event) {
  if (!container) return;
  const focusables = [...container.querySelectorAll(
    'button:not([disabled]), [href], summary, input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
  )].filter((el) => el.tabIndex >= 0 && el.offsetParent !== null);
  if (!focusables.length) return;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  if (!focusables.includes(document.activeElement)) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  } else if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

function trapDetailFocus(event) {
  trapFocusInContainer(document.querySelector("#detail-sec .detail-panel"), event);
}

function onKeyDown(event) {
  if (event.isComposing || event.keyCode === 229 || BoardUI.popupKey(event)) return;
  if ((event.metaKey || event.ctrlKey) && (event.key === "k" || event.key === "K")) {
    event.preventDefault();
    if (!$("cmdk-modal").hidden) closeCmdk();
    else if (!document.querySelector(".modal-overlay:not([hidden])") && $("detail-sec").hidden) openCmdk();
    return;
  }

  if (!$("cmdk-modal").hidden) {
    BoardUI.commandKey(event);
    return;
  }

  if (!$("help-modal").hidden) {
    if (event.key === "Escape" || event.key === "?") {
      event.preventDefault();
      closeHelp();
    }
    return;
  }

  if (!$("pr-modal").hidden) {
    if (event.key === "Escape") {
      event.preventDefault();
      closePrModal();
      return;
    }
    if (event.key === "Tab") {
      trapFocusInContainer($("pr-modal").querySelector(".modal-card"), event);
      return;
    }
    return;
  }

  if (!$("doctor-modal").hidden) {
    if (event.key === "Escape") {
      event.preventDefault();
      closeDoctorModal();
    } else if (event.key === "Tab") {
      trapFocusInContainer($("doctor-modal").querySelector(".modal-card"), event);
    }
    return;
  }

  if (!$("radar-modal").hidden) {
    if (event.key === "Escape") {
      event.preventDefault();
      closeRadarModal();
    } else if (event.key === "Tab") {
      trapFocusInContainer($("radar-modal").querySelector(".modal-card"), event);
    }
    return;
  }

  if (!$("standup-modal").hidden) {
    if (event.key === "Escape") {
      event.preventDefault();
      closeStandupModal();
      return;
    }
    if (event.key === "Tab") {
      trapFocusInContainer($("standup-modal").querySelector(".modal-card"), event);
      return;
    }
    return;
  }

  if (!$("archive-modal").hidden) {
    if (event.key === "Escape") {
      event.preventDefault();
      closeArchiveModal();
      return;
    }
    if (event.key === "Tab") {
      trapFocusInContainer($("archive-modal").querySelector(".modal-card"), event);
      return;
    }
    return;
  }

  if (!$("dnd-modal").hidden) {
    if (event.key === "Escape") {
      event.preventDefault();
      closeDndModal();
      return;
    }
    if (event.key === "Tab") {
      trapFocusInContainer($("dnd-modal").querySelector(".modal-card"), event);
      return;
    }
    return;
  }

  const createOpen = !$("create-modal").hidden;
  if (createOpen) {
    if (event.key === "Tab") trapFocusInContainer($("create-modal").querySelector(".modal-card"), event);
    if (event.key === "Escape") {
      event.preventDefault();
      closeCreateModal();
    }
    return;
  }

  if (prChecks.isOpen()) {
    if (event.key === "Escape") {
      event.preventDefault();
      prChecks.hide();
    } else if (event.key === "Tab") trapDetailFocus(event);
    return;
  }

  if (event.target && (["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName) || event.target.isContentEditable)) {
    if (event.key === "Escape") event.target.blur();
    return;
  }

  if (event.key === "?" && !event.metaKey && !event.ctrlKey && !event.altKey) {
    event.preventDefault();
    openHelp();
    return;
  }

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
    if (event.key === "p" || event.key === "P") {
      const copyPrBtn = $("copy-pr");
      if (copyPrBtn && !copyPrBtn.hidden && state.detail && state.detail.id) {
        event.preventDefault();
        openPrModal(state.detail.id, copyPrBtn);
      }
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

  if (event.key === "/") {
    const search = $("task-search");
    if (search && !$("task-list-sec").hidden) {
      event.preventDefault();
      search.focus();
    }
    return;
  }

  if (event.key === "n" || event.key === "N") {
    if (!state.readOnly && !state.observe && state.actionToken) {
      event.preventDefault();
      openCreateModal();
    }
    return;
  }

  if ((event.key === "r" || event.key === "R") && radarAvailable()) {
    event.preventDefault();
    openRadarModal();
    return;
  }

  if ((event.key === "d" || event.key === "D") && state.overview && !state.observe) {
    event.preventDefault();
    openDoctorModal();
    return;
  }

  if (event.key === "s" || event.key === "S") {
    if (!state.observe) {
      event.preventDefault();
      openStandupModal();
    }
    return;
  }

  if (event.key === "a" || event.key === "A") {
    if (!state.observe) {
      event.preventDefault();
      openArchiveModal();
    }
    return;
  }

  if (event.key === "v" || event.key === "V") {
    if (!state.observe) {
      event.preventDefault();
      const next = BoardUI.views[(BoardUI.views.indexOf(state.viewMode) + 1) % BoardUI.views.length];
      setViewMode(next);
      showToast(t("ui.viewChanged", { view: t(`view.${next}`) }), "ok");
    }
    return;
  }

  if (event.key === "t" || event.key === "T") {
    cycleTheme();
    return;
  }

  const rows = getVisibleTaskElements();
  if (!rows.length) return;

  if (event.key === "j" || event.key === "J" || event.key === "k" || event.key === "K") {
    event.preventDefault();
    const step = (event.key === "j" || event.key === "J") ? 1 : -1;
    const curIdx = rows.findIndex((el) => el.dataset.id === state.focusedTaskId);
    const nextIdx = curIdx < 0
      ? (step > 0 ? 0 : rows.length - 1)
      : Math.min(rows.length - 1, Math.max(0, curIdx + step));
    if (
      document.activeElement
      && document.activeElement !== document.body
      && typeof document.activeElement.blur === "function"
    ) {
      document.activeElement.blur();
    }
    state.focusedTaskId = rows[nextIdx].dataset.id;
    applyKbdFocusHighlight(true);
    return;
  }

  if (event.key === "Enter" && state.focusedTaskId) {
    const active = document.activeElement;
    const activeButtonInRows = Boolean(
      active
      && active !== document.body
      && active.closest
      && active.closest("#task-rows")
      && active.closest("button, a, [href]")
    );
    const activeOtherInteractive = Boolean(
      active
      && active !== document.body
      && active.closest
      && !active.closest("#task-rows")
      && active.closest("button, a, [href], [role='button']")
    );
    if (!activeButtonInRows && !activeOtherInteractive) {
      const targetEl = rows.find((el) => el.dataset.id === state.focusedTaskId);
      if (targetEl) {
        event.preventDefault();
        openDetail(state.focusedTaskId, targetEl);
      }
    }
    return;
  }

  const curId = state.focusedTaskId || state.selected;
  const index = rows.findIndex((el) => el.dataset.id === curId);

  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const next = index < 0 ? 0
      : Math.min(rows.length - 1, Math.max(0, index + (event.key === "ArrowDown" ? 1 : -1)));
    state.focusedTaskId = rows[next].dataset.id;
    updateSelectionHighlight(rows[next].dataset.id);
    applyKbdFocusHighlight(true);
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

function initLiquidGlint() {
  if (typeof window.matchMedia === "function") {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    if (window.matchMedia("(pointer: coarse)").matches) return;
  }
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  let activeCard = null;
  let rafId = 0;
  let pointerX = 0;
  let pointerY = 0;

  const clearGlint = () => {
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    if (activeCard) {
      activeCard.classList.remove("is-glint");
      activeCard.style.removeProperty("--tilt-x");
      activeCard.style.removeProperty("--tilt-y");
      activeCard = null;
    }
  };

  const paintGlint = () => {
    rafId = 0;
    if (!activeCard || !activeCard.isConnected) {
      activeCard = null;
      return;
    }
    const rect = activeCard.getBoundingClientRect();
    const relX = pointerX - rect.left;
    const relY = pointerY - rect.top;
    activeCard.style.setProperty("--gx", `${Math.round(relX)}px`);
    activeCard.style.setProperty("--gy", `${Math.round(relY)}px`);
    if (rect.width > 0 && rect.height > 0) {
      const nx = (relX / rect.width - 0.5) * 2;
      const ny = (relY / rect.height - 0.5) * 2;
      activeCard.style.setProperty("--tilt-x", `${(-ny * 1.35).toFixed(2)}deg`);
      activeCard.style.setProperty("--tilt-y", `${(nx * 1.35).toFixed(2)}deg`);
    }
    activeCard.classList.add("is-glint");
  };

  document.addEventListener("pointermove", (event) => {
    if (state.lowResource || state.suspended || document.body.dataset.motion === "off" ||
        document.documentElement.dataset.theme === "contrast" || reduced.matches) { clearGlint(); return; }
    if (event.pointerType === "touch") return;
    const target = event.target;
    const card = target && target.closest ? target.closest(".stat-card, .kanban-card, .standup-kpi, .workspace-repo-btn, .empty-hero-card") : null;
    if (card !== activeCard) {
      if (activeCard) {
        activeCard.classList.remove("is-glint");
        activeCard.style.removeProperty("--tilt-x");
        activeCard.style.removeProperty("--tilt-y");
      }
      activeCard = card;
    }
    if (!activeCard) return;
    pointerX = event.clientX;
    pointerY = event.clientY;
    if (!rafId) rafId = requestAnimationFrame(paintGlint);
  }, { passive: true });

  reduced.addEventListener("change", clearGlint);
  $("motion-mode").addEventListener("change", clearGlint);
  document.addEventListener("pointerleave", clearGlint);
  window.addEventListener("blur", clearGlint);
}

/* ------------------------------------------------------------------- main */

function scanCommand() {
  return state.lang === "zh" ? "atb scan --lang zh" : "atb scan";
}

function toggleDemoGuide(show) {
  if (!state.demo) return;
  $("demo-guide").hidden = !show;
  $("demo-badge").setAttribute("aria-expanded", String(show));
  if (show) {
    window.scrollTo(0, 0);
    $("demo-conflict").focus({ preventScroll: true });
  } else {
    $("demo-badge").focus();
  }
}

async function main() {
  readActionToken();
  applyUrlOverrides();
  applyTheme();
  BoardUI.initMotion();
  await loadTexts();
  BoardUI.bind();
  inbox.bind();
  initLiquidGlint();
  window.addEventListener("resize", () => syncAllSegmentedThumbs(true), { passive: true });
  animateSplitText(document.querySelector(".brand-title"), "atb");
  try {
    const saved = sessionStorage.getItem("atb-low-resource");
    if (saved === "true" || saved === "false") state.lowResource = saved === "true";
  } catch { /* use the server default */ }
  renderResourceToggle();
  $("resource-toggle").addEventListener("click", toggleResourceMode);
  $("demo-badge").addEventListener("click", () => toggleDemoGuide($("demo-guide").hidden));
  $("demo-close").addEventListener("click", () => toggleDemoGuide(false));
  $("demo-conflict").addEventListener("click", () => openDetail("T003", $("demo-conflict")));
  $("demo-pr").addEventListener("click", () => openPrModal("T002", $("demo-pr")));
  $("demo-copy").addEventListener("click", () =>
    BoardUI.copy($("demo-copy"), scanCommand(), t("tour.copied")));
  $("theme-toggle").addEventListener("click", cycleTheme);
  $("lang-toggle").addEventListener("click", () => {
    $("lang-toggle").disabled = true;
    loadTexts(state.lang === "zh" ? "en" : "zh").then(loaded => {
      if (!loaded) return;
      savePreference("lang", state.lang);
      renderAll();
      refreshOpenDetail();
      if (!$("radar-modal").hidden) fetchRadar();
      if (!$("doctor-modal").hidden) refreshDoctorPanel();
      if (!state.observe && !$("standup-modal").hidden) {
        fetchStandup(state.standupWindow);
      } else {
        state.standupData = null;
      }
      if (!state.observe && !$("archive-modal").hidden) {
        if (state.archiveData) renderArchivePayload(state.archiveData);
        else fetchArchive();
      }
      if (!state.observe && !$("pr-modal").hidden && state.prTaskId) {
        fetchPrPreview(state.prTaskId, state.lang === "zh" ? "zh" : "en");
      } else {
        state.prData = null;
      }
      if (!$("help-modal").hidden) {
        renderHelp();
      }
    }).catch(showError).finally(() => { $("lang-toggle").disabled = false; });
  });
  for (const view of BoardUI.views) {
    $(`view-${view}-btn`).addEventListener("click", () => setViewMode(view));
  }
  $("batch-check-btn").addEventListener("click", runBatchCheck);
  $("batch-sync-btn").addEventListener("click", runBatchSyncPreview);
  $("archive-btn").addEventListener("click", () => openArchiveModal($("archive-btn")));
  $("archive-close").addEventListener("click", closeArchiveModal);
  $("archive-backdrop").addEventListener("click", closeArchiveModal);
  $("archive-refresh-btn").addEventListener("click", () => fetchArchive());
  $("archive-apply-btn").addEventListener("click", applyArchiveEligible);
  function updateSearch(event) {
    if (event.isComposing || event.target.value === state.searchQuery) return;
    state.searchQuery = event.target.value;
    renderTaskList();
  }
  $("task-search").addEventListener("input", updateSearch);
  $("task-search").addEventListener("compositionend", updateSearch);
  $("task-filter-clear").addEventListener("click", BoardUI.clearFilters);
  $("latest-update").addEventListener("click", ({ currentTarget }) => {
    const id = currentTarget.dataset.taskId;
    if (id) openDetail(id, currentTarget);
  });
  $("workspace-select").addEventListener("change", (event) => {
    switchRepo(event.target.value);
  });
  $("standup-btn").addEventListener("click", () => openStandupModal($("standup-btn")));
  $("radar-btn").addEventListener("click", () => openRadarModal($("radar-btn")));
  $("conflicts-radar-btn").addEventListener("click", () => openRadarModal($("conflicts-radar-btn")));
  $("radar-close").addEventListener("click", closeRadarModal);
  $("radar-backdrop").addEventListener("click", closeRadarModal);
  $("radar-refresh-btn").addEventListener("click", fetchRadar);
  $("doctor-btn").addEventListener("click", () => openDoctorModal($("doctor-btn")));
  $("doctor-close").addEventListener("click", closeDoctorModal);
  $("doctor-backdrop").addEventListener("click", closeDoctorModal);
  $("doctor-refresh-btn").addEventListener("click", refreshDoctorPanel);
  $("doctor-tab-health").addEventListener("click", () => selectDoctorTab("health"));
  $("doctor-tab-mcp").addEventListener("click", () => selectDoctorTab("mcp"));
  $("doctor-tabs").addEventListener("keydown", onDoctorTabKey);
  $("mcp-opt-readonly").addEventListener("change", refreshDoctorPanel);
  $("mcp-opt-scanonly").addEventListener("change", refreshDoctorPanel);
  $("mcp-copy-btn").addEventListener("click", copyMcpConfig);
  $("standup-close").addEventListener("click", closeStandupModal);
  $("standup-backdrop").addEventListener("click", closeStandupModal);
  $("standup-refresh-btn").addEventListener("click", () => fetchStandup(state.standupWindow));
  $("standup-copy-btn").addEventListener("click", copyStandupMarkdown);
  $("new-task-btn").addEventListener("click", openCreateModal);
  $("cmdk-btn").addEventListener("click", openCmdk);
  $("cmdk-backdrop").addEventListener("click", closeCmdk);
  $("cmdk-close").addEventListener("click", closeCmdk);
  $("cmdk-input").addEventListener("input", event => {
    if (!event.isComposing) BoardUI.updateCommands();
  });
  $("cmdk-input").addEventListener("compositionend", BoardUI.updateCommands);
  $("help-close").addEventListener("click", closeHelp);
  $("help-backdrop").addEventListener("click", closeHelp);
  $("dnd-close").addEventListener("click", () => closeDndModal());
  $("dnd-backdrop").addEventListener("click", () => closeDndModal());
  $("create-close").addEventListener("click", closeCreateModal);
  $("create-backdrop").addEventListener("click", closeCreateModal);
  $("create-cancel").addEventListener("click", closeCreateModal);
  $("import-issue-btn").addEventListener("click", importIssuePreview);
  $("issue-clear-btn").addEventListener("click", clearCreateIssueLink);
  $("inp-issue-ref").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      importIssuePreview();
    }
  });
  $("create-form").addEventListener("submit", submitCreateForm);
  $("detail-close").addEventListener("click", closeDetail);
  $("detail-backdrop").addEventListener("click", closeDetail);
  $("copy-handoff").addEventListener("click", copyHandoff);
  $("copy-pr").addEventListener("click", () => {
    const id = state.detail && state.detail.id;
    if (id) openPrModal(id, $("copy-pr"));
  });
  $("pr-close").addEventListener("click", () => closePrModal());
  $("pr-backdrop").addEventListener("click", () => closePrModal());
  $("pr-lang-en").addEventListener("click", () => {
    if (!state.prTaskId) return;
    if (state.prLang === "en" && state.prData && !state.prLoading) return;
    fetchPrPreview(state.prTaskId, "en");
  });
  $("pr-lang-zh").addEventListener("click", () => {
    if (!state.prTaskId) return;
    if (state.prLang === "zh" && state.prData && !state.prLoading) return;
    fetchPrPreview(state.prTaskId, "zh");
  });
  $("pr-copy-title").addEventListener("click", copyPrTitle);
  $("pr-copy-md").addEventListener("click", copyPrMarkdown);
  $("pr-copy-gh").addEventListener("click", copyPrGhCommand);
  $("rework-cancel").addEventListener("click", () => {
    $("rework-box").hidden = true;
    $("rework-note-input").value = "";
  });
  $("rework-submit").addEventListener("click", () => {
    const id = state.detail && state.detail.id;
    const note = ($("rework-note-input").value || "").trim();
    if (!id || !note) return;
    runTaskAction(
      () => fmt(t("actions.reworkOk"), { id }),
      async (repo) => {
        const result = await postJSON(apiUrl(`/api/v1/tasks/${encodeURIComponent(id)}/rework`, null, repo), { note });
        if (repo === activeRepoKey() && state.detail?.id === id && $("rework-note-input").value.trim() === note) {
          $("rework-box").hidden = true;
          $("rework-note-input").value = "";
        }
        return result;
      },
    );
  });
  document.addEventListener("keydown", onKeyDown);
  if (liveEnabled) {
    $("live-indicator").addEventListener("click", () => {
      if (state.stream?.readyState !== EventSource.OPEN) startStream();
      fetchAll().catch(showError);
    });
    // Background tabs release the connection and all periodic readers. Keep
    // editor state in this document. Never abort a write or the agent itself.
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) suspendLive();
      else resumeLive();
    });
    window.addEventListener("pagehide", suspendLive);
    window.addEventListener("pageshow", resumeLive);
    window.addEventListener("online", startStream);
    window.addEventListener("offline", () => {
      state.stream?.close();
      state.stream = null;
      setLiveState("reconnecting");
    });
    if (document.hidden) suspendLive();
    else startStream();
  }
  if ("IntersectionObserver" in window) {
    // A timeline can require walking the history of every finished task.
    // Keep it independent of the first screen and repeated worktree saves.
    new IntersectionObserver(([entry]) => {
      state.timelineVisible = entry.isIntersecting;
      if (state.timelineVisible && state.overview && !state.observe) refreshPanel(fetchEventsAsync);
    }, { rootMargin: "240px" }).observe($("swimlanes-sec"));
  }
  await fetchAll();
}

main().catch(showError);
