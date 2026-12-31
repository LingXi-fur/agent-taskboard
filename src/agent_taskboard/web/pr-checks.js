/* Loaded only from the task drawer. All remote strings are plain text.
 * This module owns no network policy, timer, background sync or storage. */
const results = {
  passed: ["通过", "Passed"],
  failed: ["失败", "Failed"],
  action: ["需操作", "Action needed"],
  running: ["未结束", "In progress"],
  unassigned: ["未分配运行机", "No runner assigned"],
  skipped: ["跳过", "Skipped"],
  neutral: ["中性", "Neutral"],
  cancelled: ["取消", "Cancelled"],
  unknown: ["待核对", "Unknown"],
};
const messages = {
  busy: ["已有查询在进行。请稍后手动再查。", "Another read is in progress. Try again later."],
  url: ["请粘贴完整的 github.com 拉取请求链接，不含查询参数。", "Paste a full github.com pull request URL without query parameters."],
  changed: ["查询期间任务或 PR 已变化。请重新打开任务核对。", "The task or PR changed during the read. Reopen the task to check again."],
  invalid: ["返回的数据与目标不符，请稍后重试。", "Incomplete or mismatched response. Try again."],
  timeout: ["读取超时，未自动重试。", "The read timed out. There was no automatic retry."],
  missing: ["没有找到 GitHub CLI（gh）。仍可在 GitHub 查看。", "GitHub CLI (gh) is missing. You can still check on GitHub."],
  login: ["请在本机检查 gh 的登录状态。", "Check your GitHub CLI authentication on this computer."],
  unavailable: ["读取失败，请核对 PR 链接、访问权限和网络。", "Could not read checks. Verify the PR, permissions and connection."],
};

function node(tag, name, text) {
  const el = document.createElement(tag);
  if (name) el.className = name;
  if (text != null) el.textContent = text;
  return el;
}

const address = /^https:\/\/github\.com\/([a-z0-9_.-]+\/[a-z0-9_.-]+)\/pull\/([1-9]\d{0,15})\/?$/i;

function runLink(url, text) {
  const a = node("a", "checks-link", text + " ↗");
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function sample() {
  return {
    state: "open", linked: false, head: "7c9ae31f".repeat(5), total: 2, runs: [
      { name: "CI", event: "pull_request", attempt: 2, outcome: "passed", history: [
        { attempt: 1, outcome: "unassigned", runner_job: "macOS · Python 3.13", unassigned: 1 },
        { attempt: 2, outcome: "passed" },
      ] },
      { name: "Web", event: "push", attempt: 1, outcome: "failed",
        job: "Chromium", step: "Check keyboard navigation", history: [] },
    ],
  };
}

export function mountChecks(host, { lang, demo, link, recorded, read, signal, copy, clearCopies }) {
  const tr = (zh, en) => lang === "zh" ? zh : en;
  const pair = values => tr(...values);
  const text = value => node("p", "checks-meta", value);
  const line = () => node("div", "checks-line");
  const label = value => pair(results[value] || results.unknown);
  const attempt = n => tr(`第 ${n} 次`, `Attempt ${n}`);
  const short = sha => sha.slice(0, 8);
  const cancelledWithFailure = run => run.outcome === "cancelled" && Boolean(run.job);
  const runLabel = run => cancelledWithFailure(run)
    ? tr("取消 · 有失败记录", "Cancelled · failure recorded") : label(run.outcome);

  function evidence(source, card) {
    if (source.job) {
      const failure = node("div", "checks-evidence");
      failure.append(node("strong", "", source.job));
      if (source.step) failure.append(node("span", "", source.step));
      card.append(failure);
    }
    if (source.unassigned) {
      const line = tr(`${source.unassigned} 项未分配运行机，执行 0 步`, `${source.unassigned} unassigned · 0 steps`);
      card.append(text([source.runner_job, line].filter(Boolean).join(" · ")));
    }
  }

  function compareCommit(head) {
    const box = node("details", "checks-brief");
    box.append(node("summary", "", tr("核对通知中的提交号", "Compare a notification's commit")));
    const field = node("label", "checks-field", tr("只输入提交号，在本页比对", "Commit ID only. Compared on this page."));
    const sha = node("input", "form-input");
    sha.autocomplete = "off";
    sha.spellcheck = false;
    sha.placeholder = demo ? "7c9ae31" : tr("7–40 位十六进制字符", "7–40 hex digits");
    const note = node("span", "checks-meta");
    note.setAttribute("role", "status");
    sha.addEventListener("input", () => {
      const value = sha.value.trim().toLowerCase();
      note.textContent = !value ? "" : !/^[0-9a-f]{7,40}$/.test(value)
        ? tr("请输入 7–40 位提交号。", "Use 7–40 hex digits.")
        : !head.startsWith(value) ? tr("与本次查询的 PR 提交不同，不能套用下方结果。", "Different commit. These results do not apply.")
        : value === head ? tr("完整提交号一致。", "Full commit ID matches.")
        : tr("前缀相符，完整提交号可进一步确认。", "Prefix matches. Use the full ID to confirm.");
    });
    field.append(sha);
    box.append(field, note);
    return box;
  }

  function brief(data, base, summary, warning) {
    const box = node("details", "checks-brief");
    box.append(node("summary", "", tr("预览交接摘要", "Preview handoff")));
    const lines = [data.url, data.head, data.checked_at, summary];
    if (warning) lines.push(warning);
    if (data.partial) lines.push(tr("只显示部分运行", "Partial list") + ` (${data.runs.length}/${data.total})`);
    for (const run of data.runs) {
      const name = JSON.stringify(run.name);
      lines.push(`• ${name} · ${attempt(run.attempt)} · ${runLabel(run)}`);
      if (run.job) lines.push("  " + [run.job, run.step].filter(Boolean).map(v => JSON.stringify(v)).join(" / "));
      if (run.unassigned) lines.push("  " + label("unassigned") + " ×" + run.unassigned);
      const prior = run.history.filter(h => h.attempt < run.attempt);
      if (prior.length) lines.push("  " + prior.map(h => `#${h.attempt} ${label(h.outcome)}`).join(" · "));
      if (run.limited) lines.push(tr("  部分作业或历史未核对", "  Limited job or attempt details"));
      lines.push("  " + base + run.id);
    }
    lines.push(tr("仅限上述提交的 GitHub Actions 快照。", "GitHub Actions snapshot for the commit above only."));
    const output = node("pre", "", lines.join("\n"));
    const action = node("button", "ctrl-btn", tr("复制摘要", "Copy summary"));
    const status = node("span", "checks-meta");
    status.setAttribute("role", "status");
    action.type = "button";
    action.addEventListener("click", () => copy(action, output.textContent, tr("已复制", "Copied"),
      (message, failed) => {
        status.textContent = failed ? tr("无法复制，请手动选择上面的文字。", "Select the text above to copy manually.") : message;
      }));
    const row = line();
    row.append(action, status);
    box.append(output, row);
    return box;
  }

  function renderRun(run, base) {
    const card = node("article", "checks-run");
    card.dataset.outcome = run.outcome;
    const header = line();
    const status = node("span", "checks-badge", runLabel(run));
    status.dataset.outcome = run.outcome;
    if (run.outcome === "unassigned") status.prepend(label("failed") + " · ");
    header.append(node("h4", "", run.name), status);
    const meta = line();
    meta.append(text([run.event, attempt(run.attempt)].filter(Boolean).join(" · ")));
    if (!demo && Number.isSafeInteger(run.id)) {
      meta.append(runLink(base + run.id, tr("查看运行", "View run")));
    }
    card.append(header, meta);
    evidence(run, card);
    const history = run.history || [];
    if (history.length && run.attempt > 1) {
      const group = node("details", "checks-history");
      const recovered = run.outcome === "passed" && history.some(h => ["failed", "unassigned"].includes(h.outcome));
      group.append(node("summary", "", recovered
        ? tr("重试后通过 · 查看经过", "Passed after retry · History")
        : tr("按尝试查看", "Attempt history")));
      const timeline = node("ol");
      for (const item of history) {
        const step = node("li");
        const slot = line();
        slot.append(node("span", "", attempt(item.attempt)), node("strong", "", runLabel(item)));
        step.append(slot);
        if (item.attempt !== run.attempt) evidence(item, step);
        timeline.append(step);
      }
      group.append(timeline);
      group.open = recovered || run.outcome === "failed";
      card.append(group);
    }
    if (run.limited) card.append(text(tr("部分作业或尝试未核对，请查看原始运行。",
      "Some job or attempt details were not checked. See the run.")));
    return card;
  }

  const control = node("div", "checks-source");
  const intro = line();
  const input = node("input", "form-input");
  const button = node("button", "ctrl-btn checks-read");
  const feedback = node("p", "checks-feedback");
  const report = node("div", "checks-report");
  let busy = false;
  feedback.setAttribute("role", "status");
  feedback.setAttribute("aria-live", "polite");
  intro.append(node("h3", "", "GitHub Actions"));
  control.append(intro);
  if (demo) {
    intro.append(node("strong", "checks-example", tr("本地示例", "Local sample")));
    control.append(text(tr("两次尝试属于同一条 CI。另一个工作流仍有失败。所有记录均为示例，未访问 GitHub。",
      "Both attempts belong to CI. A separate workflow still fails. This is sample data with no GitHub request.")));
  } else {
    if (link) {
      const [, repo, number] = link.match(address);
      intro.append(runLink(link, repo + " #" + number));
    } else {
      const field = node("label", "checks-field", tr("临时查询 PR，不写入任务", "Look up a PR without linking it"));
      input.type = "url";
      input.placeholder = "https://github.com/owner/repo/pull/42";
      input.spellcheck = false;
      input.maxLength = 260;
      input.autocomplete = "off";
      input.addEventListener("input", () => {
        clearCopies?.(report);
        report.replaceChildren();
        feedback.classList.remove("error");
        feedback.textContent = "";
      });
      input.addEventListener("keydown", e => {
        if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); inspect(); }
      });
      field.append(input);
      control.append(field);
    }
    control.append(text(tr("使用本机 gh 读取 PR 与同提交的运行记录。仅手动查询，不会重跑或订阅。",
      "Uses local gh to read the PR and runs for its head commit. No polling, reruns or subscriptions.")));
    const actions = line();
    button.type = "button";
    button.textContent = tr("从 GitHub 读取", "Read from GitHub");
    button.addEventListener("click", inspect);
    actions.append(button);
    if (link && recorded) actions.append(text(tr("登记提交 ", "Recorded ") + short(recorded)));
    control.append(actions);
  }
  host.replaceChildren(control, feedback, report);

  function display(data) {
    const scope = line();
    const states = { open: ["开放", "Open"], closed: ["已关闭", "Closed"], merged: ["已合并", "Merged"] };
    const current = pair(states[data.state]) + " · " + short(data.head);
    scope.append(node("strong", "checks-version", current));
    if (data.checked_at) {
      const when = new Date(data.checked_at).toLocaleString(lang === "zh" ? "zh-CN" : "en-US", { hour12: false });
      scope.append(text(tr("查询于 ", "Read ") + when));
    }
    const body = document.createDocumentFragment();
    body.append(scope);
    if (!demo && !data.linked) body.append(runLink(data.url, data.url.replace("https://github.com/", "")));
    const mismatch = [];
    if (data.review_head && data.review_head !== data.head) mismatch.push(tr("登记提交 ", "Recorded ") + short(data.review_head));
    if (data.local_head && data.local_head !== data.head) mismatch.push(tr("本地分支 ", "Local branch ") + short(data.local_head));
    const warning = mismatch.length ? mismatch.join(" · ") +
      tr(" 与 PR 不同。以下结果只对应远端提交。", " ≠ PR head. Results below apply only to the remote commit.") : "";
    if (warning) body.append(node("p", "checks-warning", warning));
    if (data.linked && !data.local_head) {
      body.append(text(tr("未能核对本地分支。", "Local branch could not be checked.")));
    }
    const count = data.runs.length;
    const retries = data.runs.reduce((sum, r) => sum + r.attempt - 1, 0);
    const problems = data.runs.filter(r =>
      cancelledWithFailure(r) || ["failed", "action", "unassigned", "unknown"].includes(r.outcome)).length;
    let summary = tr(`${count} 次运行 · ${retries} 次重试`, `${count} ${count === 1 ? "run" : "runs"} · ${retries} ${retries === 1 ? "retry" : "retries"}`);
    if (problems) summary += tr(` · ${problems} 项需核对`, ` · ${problems} ${problems === 1 ? "needs" : "need"} review`);
    if (!count) summary = tr("这个提交暂无可见的 Actions 记录。", "No Actions runs are visible for this commit.");
    if (data.partial) body.append(text(tr(`只返回了 ${data.total} 次运行中的 ${count} 次。`,
      `Showing ${count} of ${data.total} runs.`)));
    body.append(text(tr("同一运行的重试合并展示。仅核对提交，不代表审批、合并条件或本地未提交改动。",
      "Retries are grouped by run. This snapshot excludes approvals, merge requirements and uncommitted work.")));
    const base = demo ? "" : data.url.replace(/\/pull\/\d+$/, "/actions/runs/");
    body.append(compareCommit(data.head));
    if (!demo && copy) body.append(brief(data, base, summary, warning));
    for (const run of data.runs) body.append(renderRun(run, base));
    feedback.textContent = summary;
    report.replaceChildren(body);
  }

  async function inspect() {
    if (demo || busy || signal.aborted) return;
    const url = link || input.value.trim();
    clearCopies?.(report);
    report.replaceChildren();
    feedback.classList.remove("error");
    if (!address.test(url) || /\/\.{1,2}\//.test(url) || !url.startsWith("https://github.com/")) {
      feedback.textContent = pair(messages.url);
      feedback.classList.add("error");
      input.focus();
      return;
    }
    busy = true;
    input.readOnly = true;
    button.setAttribute("aria-disabled", "true");
    button.setAttribute("aria-busy", "true");
    button.textContent = tr("正在读取…", "Reading…");
    feedback.textContent = tr("正在核对 PR 的当前提交…", "Checking the current PR head…");
    try {
      const data = await read(url);
      if (signal.aborted) return;
      if (data.url !== url.replace(/\/$/, "") || !/^[a-f0-9]{40}$/.test(data.head) ||
          data.linked !== Boolean(link) || !Array.isArray(data.runs)) throw new Error();
      display(data);
    } catch (error) {
      if (signal.aborted) return;
      const code = error.payload?.error;
      feedback.textContent = pair(Object.hasOwn(messages, code) ? messages[code] : messages.unavailable);
      feedback.classList.add("error");
    } finally {
      busy = false;
      input.readOnly = false;
      button.removeAttribute("aria-busy");
      button.removeAttribute("aria-disabled");
      button.textContent = tr("从 GitHub 读取", "Read from GitHub");
    }
  }

  if (demo) display(sample());
}
