# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-30D158.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/pyproject.toml)
[![MCP Ready](https://img.shields.io/badge/MCP-stdio%20server-0A84FF.svg)](#native-mcp-server-atb-mcp)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)

> [中文文档](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.zh-CN.md) · [Multi-Agent Cookbook](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.md) · [Workflow Guide](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md) · [JSON API & Contracts](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md) · [Examples & CI](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md) · [Console Design](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/design/console.md)

**Coordinate multiple AI coding agents (Claude Code, Codex, Cursor, Windsurf, Cline/Roo Code, OpenCode, Gemini CLI, Antigravity, …) in parallel without losing control.**

Write plain-text task sheets (from scratch, reusable `[templates.<name>]` presets, or directly from GitHub Issues via `atb new --from-issue 42`) with `allow`/`deny` file scopes, onboard a repo in one command (`atb init --agent-rules --hooks`), hand each task its own `git worktree`, enforce scopes in real time with opt-in worktree-aware `atb hooks`, monitor progress live in your terminal (`atb top`) or across repositories (`atb workspace`), generate copy-ready daily standup digests (`atb standup`), inspect terminal diffs (`atb diff`) and cross-task `git merge-tree` conflicts before merging, generate evidence-backed GitHub PR descriptions (`atb pr`, auto-appending `Closes #42` for issue-linked sheets), safely archive finished sheets (`atb archive`), manage guarded Kanban drag-and-drop, inline git diffs, dependency DAGs, Archive Manager, one-click batch Check/Sync preview, Daily Standup digests, cross-repo attention queues, and live SSE updates in an offline Apple Liquid Glass Web Console, optionally launch agents headlessly with `atb run`, or connect your agents natively via `atb mcp` — with **zero third-party Python dependencies**.

![agent-taskboard dark mode Kanban console with conflict and stale alerts](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-dark-board.png)

## Try It in 10 Seconds

Requires **Python 3.11+** and **Git 2.38+**. Zero third-party Python packages.

```bash
pipx install git+https://github.com/LingXi-fur/agent-taskboard

# Launch an interactive showcase board in a throwaway temp repo (auto-cleaned on Ctrl-C)
atb serve --demo --open
```

Prefer cloning from source?

```bash
git clone https://github.com/LingXi-fur/agent-taskboard.git
cd agent-taskboard
pip install -e .
atb serve --demo --open
```

Offline / no-install mode:

```bash
PYTHONPATH=src python3 -m agent_taskboard serve --demo --open
```

## Why `atb`?

Most multi-agent tools try to **replace** your terminal or IDE and launch agents themselves. `atb` starts from the opposite side: **keep running agents wherever you already run them, and add engineering guardrails around handoff, verification, and merging.**

- **Agents drift outside their scope** → `atb check` (and batch `atb check --all`) validates committed & uncommitted diffs against `allow` / `deny` globs (`deny` always wins), `atb diff` highlights `[ok]` / `[OUTSIDE]` / `[DENIED]` badges right in your terminal, and opt-in `atb hooks install` blocks out-of-scope commits and direct pushes inside task worktrees in real time (zero friction on your main worktree).
- **Parallel agents collide on the same file** → `atb conflicts` runs read-only `git merge-tree --write-tree` (without touching any worktree) to separate real merge conflicts from clean auto-merges and baseline drift, and `atb sync --all --dry-run` previews rebases across every active branch.
- **You don't know if tests actually ran before merging** → `atb check --test` runs your repo's test command inside the task worktree (optionally in an isolated `HOME`) and logs results; `atb done --merge` refuses to merge blocked tasks unless explicitly overridden, and `atb pr` packages the evidence into a GitHub PR description.
- **Rework feedback gets buried in chat logs** → `atb rework` writes feedback into the task sheet, `atb prompt` hoists the rework block to the very top of the next handoff, and `atb pr` strips internal rework chatter automatically.
- **Agents quietly stall** → `atb top` (live terminal TUI), `atb status --stale`, and continuous `atb watch --loop --stall 30 --notify --notify-on all --lang en` combine file/commit activity with local agent session logs to flag stuck `doing` tasks with concrete evidence.

### How `atb` Compares

| Capability | `atb` (agent-taskboard) | Manual `git worktree` | IDE-locked agent managers | Cloud-only orchestrators |
|---|---|---|---|---|
| **Zero Dependencies** | **0** (Python 3.11+ stdlib + `git`) | **0** (`git` CLI only) | Heavy desktop IDE runtime | Hosted cloud stack & remote runners |
| **Local-First / No-Push** | Strictly local `.taskboard/`, never auto-pushes | Local, manual discipline | Local, tied to IDE workspace | Requires pushing branches / cloud repo access |
| **Cross-Agent (8 Adapters)** | Read-only observers for 8 CLI/IDE tools + plugins | Manual window switching | Single IDE / vendor ecosystem | Platform-specific cloud agents only |
| **Real `merge-tree` Conflict Radar** | Pairwise read-only `git merge-tree` + batch `sync --all` preview | Discovered only at merge time | Rarely available pre-merge | Checked via PR after pushing |
| **Scope Guard Hooks** | `allow`/`deny` diff checks + opt-in worktree `pre-commit` / `pre-push` hooks | Manual diff inspection | Prompt-only instructions | Cloud sandbox rules, no local git hooks |
| **Native MCP** | Built-in zero-dependency stdio `atb mcp` (21 tools, 5 resources) | None | Varies / external setup | Remote APIs / webhooks |
| **Liquid Glass Web Console** | Offline Apple Liquid Glass UI (Kanban, inline diff, DAG, Archive Manager, Live SSE, `⌘K`) + `atb top` TUI | None | Embedded in one IDE only | Cloud web dashboard (account required) |

## Architecture & How It Works

![agent-taskboard 4-stage multi-agent git-worktree control plane](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/architecture.svg)

**End-to-End GitHub Issue → Evidence PR Loop** (strictly read-only on GitHub — never pushes or mutates issues):

```bash
# 1. Import title, issue link, and - [ ] acceptance checkboxes read-only via gh
atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**"

# 2. Isolate work, verify scope + tests + parallel merge-tree conflicts
atb start T001 && atb prompt T001 --lang en --copy
atb check T001 --test && atb conflicts

# 3. Generate a public-safe, evidence-backed PR description — automatically appends "Closes #42"
atb pr T001 --copy
```

## Live Local Console (`atb serve`)

Start the interactive console in any initialized repository (or in `--observe` mode anywhere to monitor local agent sessions without `.taskboard/`):

```bash
atb serve --open                                        # interactive console on 127.0.0.1:8766
atb serve --demo --open                                 # instant showcase (conflicts, Issue #42→PR, runner preview, Archive Manager)
atb serve --workspace ~/.config/atb/workspace.toml      # switch across multiple local repos
atb serve --observe --open                              # sessions-only view (no git repo required)
atb serve --read-only                                   # disable write endpoints (GET-only)
```

- **Kanban + Guarded Drag-and-Drop, List Views, Graceful Empty States & Dependency DAG**: Switch between a 5-column Kanban board (`Todo / Doing / Review / Rework / Done`) and a dense list view (press `v` to toggle List ↔ Kanban instantly) with instant search (`/`), agent pills, `Stale` / `Ready` quick filters, an active filter summary bar (`Showing X of Y` + one-click Reset), and dependency count pills on cards. When a repo has zero active tasks (all tasks completed or a brand-new empty board), a centered Apple Liquid Glass hero card replaces clutter with one-click `+ New task`, `Show completed (N)`, and `Archive manager` actions (or `+ Create first task` + a copyable `atb new --from-issue` CLI tip). Drag task cards across valid workflow transitions (`todo → doing` start, `doing/rework → review`, `→ rework` modal requiring feedback note, `review → done` modal with live readiness check & local-only `--no-ff` merge confirmation; invalid jumps are blocked with explanatory toasts). Whenever tasks declare `depends`, a pure-SVG **Dependency Graph (DAG)** card renders topological columns with clickable status-colored nodes.
- **Liquid Glass Power Controls, GitHub Issue Quick-Import, Safe Runner Launch, Archive Manager & Batch Actions (CSRF-Protected)**: A floating Liquid Glass topbar displays a **Live SSE Connection Indicator Pill** (glowing emerald dot when live connected, amber while reconnecting). Inside the `+ New task` modal (`n`), use the **GitHub Issue quick-import bar** (`#42`, `owner/repo#42`, or URL via read-only `POST /api/v1/issues/preview` / `gh issue view`, hidden in `--demo`/`--read-only`) to prefill title, context/acceptance checkboxes, and linked `issue`/`issue_url` so `atb pr` auto-appends `Closes #N`. Open the **Archive Manager Crystal Glass Modal** (toolbar `Archive` button, `a`, or `⌘K`) to preview eligible/skipped completed sheets, archive in one click, or restore archived sheets back to `.taskboard/tasks/`; run one-click **Check all** (`POST /api/v1/batch/check`) and read-only **Sync preview** (`GET /api/v1/batch/sync-preview`) across all active tasks; preview (`dry_run: true`) or launch strictly pre-configured `[runners.<agent>]` from the detail drawer (`POST /api/v1/tasks/{id}/run` — never accepting custom command overrides over HTTP, with a live pulsing `Running…` badge polling `/run-log` every 2.5s); plus edit task sheets in-drawer (title, agent, `allow`/`deny`, `depends`, body), start worktrees, sync behind-target branches (auto-aborts cleanly on conflict), run `check --test`, add milestone notes, move to review, request rework, and merge locally (`--no-ff`, never pushes). Non-loopback `--host` bindings automatically force `--read-only`.
- **Rich Task Inspector, Inline Git Diff Viewer & Liquid Glass PR Preview Modal**: Evidence chips, click-to-copy branch name tile, clickable **`Issue` frosted glass tile** (for GitHub-linked sheets, strictly sanitized to `https://github.com/<owner>/<repo>/issues/<n>` opening in a new tab with `rel="noopener noreferrer"`), clickable changed files that open an **inline structured unified diff viewer** with per-file scope badges (`In scope` / `Outside scope` / `Denied path`, `+` / `−` with line numbers for committed + uncommitted changes, plus binary & truncation guards), cross-task conflicts, `allow`/`deny` scope pills, clickable upstream `depends` / downstream `blocks` chips, safe in-drawer **Agent run** preview/launch controls & expandable **Last agent run log**, linked agent sessions, rendered Markdown sheet, acceptance checklist, timeline, and a read-only frosted Liquid Glass **PR Description Preview modal** (click `PR description` or press `p` inside the drawer, powered by `GET /api/v1/tasks/{id}/pr?lang=en|zh`) with live `Ready` / `Needs attention` badge, optional `Closes #N` pill, live EN/中文 toggle, blocker summary, copyable suggested PR title, full scrollable Markdown preview, copyable `gh pr create` command bar, and one-click `Copy Markdown` + `Copy gh command` buttons (strictly read-only — never pushes or creates PRs).
- **Multi-Repo Command Center & Live Agent Analytics**: When started with `--workspace FILE`, displays per-repo alert chips (`conflicts`, `stale`, `blocked`, `ready`) and a clickable **Cross-repo attention** queue that switches repositories and opens the target task drawer directly; plus an async non-blocking analytics card showing per-agent Done, Active, Rework rate, Median/P90 cycle time, and Test failure rate alongside token budgets.
- **Linear/Raycast Keyboard-First Navigation, Spotlight Palette, Daily Standup Modal & Themes**: Navigate tasks across List & Kanban views with `j`/`k` + `Enter`, open Archive Manager (`a`), open the frosted Liquid Glass PR Description Preview modal (`p`) or copy handoff prompt (`c`) directly inside the detail drawer, open the live `12h`/`24h`/`3d`/`7d` Daily Standup Digest modal (`s`), toggle List ↔ Kanban (`v`), create a new task (`n`), focus search (`/`), jump anywhere via `⌘K` / `Ctrl+K`, open the live-refreshed keyboard shortcuts help (`?`), cycle Apple Liquid Glass Dark / Soft-Light / System Auto / High-Contrast themes (`t`), and close any drawer or dialog with `Esc` — with responsive narrow-screen layout (`<= 720px`), floating toasts, instant English / 中文 toggle, and zero CDN calls.
- **Upgraded `--demo` Showcase**: `atb serve --demo --open` spins up an isolated temp repo featuring every workflow state, a stale alert, a scope violation, a real `git merge-tree` conflict, safe `[runners.*]` command preview (`dry_run: true`, live execution blocked), GitHub Issue `#42` → `Closes #42` PR bridge on `T002`, and both an archivable finished task (`T007`) and dependency-protected `T001` in the Archive Manager.

![Interactive task detail drawer with evidence chips, changed files, notes, and merge actions](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-detail-drawer.png)

![Glare-free soft-light mode list view with conflict and stale banners](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-light-list.png)

## 30-Second Quickstart (Your Own Repo)

```bash
cd your-repo

# 1. Initialize .taskboard/ (auto-detects default branch & test command for Python/Node/Rust/Go),
#    write an idempotent workflow block into AGENTS.md (or pass CLAUDE.md),
#    and install opt-in worktree-aware pre-commit scope guard + pre-push hooks in one command
atb init --agent-rules --hooks

# 2. Create scoped task sheets for parallel agents (or import directly from a GitHub Issue)
atb new --from-issue 42 --agent claude --allow "src/api/**" --allow "tests/**" --deny "src/auth/**"
atb new "Refactor profile DTO" --agent codex --allow "src/models/**" --allow "tests/**"

# 3. Start isolated worktrees & copy self-contained handoff prompts
atb start T001 && atb prompt T001 --lang en --copy
atb start T002 && atb prompt T002 --lang en --copy

# 4. Monitor & manage from the live console or terminal
atb serve --open
# or live interactive terminal dashboard (pure stdlib, strictly read-only):
atb top
# or generate a copy-ready daily multi-agent standup digest for GitHub / Slack:
atb standup --format markdown --copy
# or watch & batch-verify in terminal:
atb watch --loop --stall 30 --activity --notify --notify-on all --lang en
atb check --all --test && atb diff T001 --stat && atb conflicts && atb review T001

# 5. Merge locally with evidence gate, generate a PR description (auto-adds "Closes #42"), or archive finished sheets
atb pr T001 --copy
atb done T001 --merge --clean
atb archive --older-than 30 --keep-recent 10   # dry-run preview; pass --apply to archive
```

Run a full end-to-end executable demo in a temporary git repository (touches nothing in your checkout), follow 6 copy-pasteable real-world workflows in the [Multi-Agent Cookbook](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.md) ([中文菜谱](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md)), or browse the [adopter examples & CI templates](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md):

```bash
bash examples/walkthrough.sh
```

## Daily Standup Digest, Git Hooks, Terminal Diff, PRs & PR Lint CI

- **Daily multi-agent standup digest (`atb standup`)**: Strictly read-only summary of shipped tasks (`--since`, default `24h`), merge-ready reviews, blocked reviews, in-progress/rework tasks (with stale alerts & latest notes), dispatchable `todo` queue, and cross-task conflicts — available in CLI (`text` / `markdown` / `--copy` / `--json`), the Web Console (`s` / `⌘K`), `GET /api/v1/standup`, and MCP (`atb_standup` + `atb://standup`):
  ```bash
  atb standup --format markdown --copy
  atb standup --since 3d --lang zh --json
  ```
- **Worktree-aware Git hooks (`atb hooks` / `atb init --hooks`)**: Opt-in POSIX `/bin/sh` shims that block out-of-scope staged files at `git commit` (`pre-commit`) and direct `git push` from active task worktrees (`pre-push`), while remaining an instant no-op on the main worktree (`ATB_SKIP_HOOKS=1` / `ATB_ALLOW_TASK_PUSH=1` escape hatches):
  ```bash
  atb hooks install                      # install pre-commit scope guard + pre-push protection
  atb hooks install --pre-commit-only --append
  atb hooks status
  ```
- **Terminal unified diff with scope badges (`atb diff`)**: Inspect committed + uncommitted changes with `[ok]` / `[OUTSIDE]` / `[DENIED]` scope badges:
  ```bash
  atb diff T001 --stat
  atb diff T001 src/api/limiter.py --committed --max-lines 200
  ```
- **GitHub Issue Bridge & Read-Only PR Generator (`atb new --from-issue` → `atb pr`)**: Import title, issue link, labels, and `- [ ]` acceptance checkboxes read-only from any GitHub Issue (`42`, `#42`, `owner/repo#42`, or URL via `gh issue view`, with optional `--issue-repo OWNER/REPO`). When you later run `atb pr <ID>`, `atb` builds a Markdown PR body from commits, diffstat, scope check, last test run, `git merge-tree` check, acceptance checklist, and optional progress notes — strips internal `## Rework` / `## 返工` sections, adds a GitHub `[!WARNING]` callout when blockers exist, **automatically emits `Closes #42`** (and `"closes"` in `--json`), and prints a copyable `gh pr create` command (never pushes):
  ```bash
  atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**"
  atb pr T001 --lang en --copy           # auto-appends "Closes #42"
  atb pr T001 --out pr.md --no-notes
  ```
- **Drop-in GitHub Actions PR lint workflow ([`examples/github-actions/taskboard-lint.yml`](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/github-actions/taskboard-lint.yml))**: Copy into `.github/workflows/taskboard-lint.yml` to run strictly read-only `atb lint --json` and `atb doctor --json` on pull requests touching `.taskboard/**` and publish a Markdown report to `$GITHUB_STEP_SUMMARY`.

## Opt-In Headless Agent Runner (`atb run`)

`atb` stays manual by default (`atb prompt --copy`). When you want `atb` to invoke an agent CLI headlessly inside the task's isolated worktree — capturing logs under `.taskboard/agent-runs/` (gitignored, also viewable in the Web Console drawer) and optionally running scope & test checks right after exit — configure `[runners.<agent>]` in `.taskboard/config.toml` or pass `--cmd`:

```bash
# Print ready-to-paste [runners.<agent>] presets (Claude Code, Codex, OpenCode, Gemini CLI, Aider)
atb run --list-presets

# Start worktree if needed, write the handoff prompt file, and preview the resolved command
atb run T001 --start --dry-run

# Run the configured agent inside T001's worktree, then automatically run 'atb check --test'
atb run T001 --start --check --lang en --timeout 1800
```

Example `.taskboard/config.toml` entry (supported shell-quoted placeholders: `{prompt_file}`, `{worktree}`, `{branch}`, `{id}`, `{title}`):

```toml
[runners.claude]
command = 'claude -p "$(cat {prompt_file})"'
timeout = 1800
```

Pass `--cmd TEMPLATE` for one-off CLI overrides and `--json` for structured machine output (command, exit code, duration, log path, output tail, and optional `check` result). Configured `[runners.<agent>]` entries are validated read-only by `atb doctor` (syntax, placeholders, quoting, and `PATH` availability) and can also be safely previewed (`dry_run: true`) and launched directly inside the Web Console task drawer (`POST /api/v1/tasks/{id}/run`, which strictly refuses any custom command override over HTTP and polls live `Running…` status until completion).

## Native MCP Server (`atb mcp`)

`atb mcp` exposes a zero-dependency stdio **Model Context Protocol** server (**21 tools** and **5 resources**) so your AI coding agents can inspect status, pull daily standup digests, review inline diffs, generate PR descriptions, import GitHub Issues, manage archives, check scope violations and conflicts, read performance stats, sync branches safely, add progress notes, and manage tasks natively.

**Print ready-to-paste client configs for your editor or CLI:**

```bash
atb mcp --print-config claude     # also supports: cursor, codex, antigravity, opencode, all
```

**Claude Code:**

```bash
claude mcp add agent-taskboard -- atb mcp --repo /path/to/your-repo
```

**Cursor / Antigravity / Codex / OpenCode (`mcp.json`):**

```json
{
  "mcpServers": {
    "agent-taskboard": {
      "command": "atb",
      "args": ["mcp", "--repo", "/path/to/your-repo"]
    }
  }
}
```

- **13 read-only tools** (always available, including with `--read-only`): `atb_status`, `atb_next`, `atb_show`, `atb_prompt`, `atb_conflicts`, `atb_lint`, `atb_doctor`, `atb_log`, `atb_diff`, `atb_stats`, `atb_pr`, `atb_standup`, `atb_archive_list` (`{before?, older_than_days?, keep_recent?}`).
- **8 write tools** (disabled under `--read-only`): `atb_new` (supports optional `template`, `from_issue`, and `issue_repo` — `title` is optional when `from_issue` is provided), `atb_start`, `atb_check`, `atb_note`, `atb_review`, `atb_rework`, `atb_sync` (defaults to `dry_run: true`), `atb_archive_apply` (`{ids?, before?, older_than_days?, keep_recent?, restore_id?}`).
- **5 resources**: `atb://status`, `atb://conflicts`, `atb://stats`, `atb://standup`, `atb://tasks/<ID>`.

## Built-in Local Session Observers

`atb sessions`, `atb serve`, `atb stats`, and `atb export` observe local sessions read-only (never writing to or locking tool databases) across **8 built-in coding tools**:

| Adapter | Store Observed (Read-Only) | Env Override |
|---|---|---|
| `antigravity` | `~/.gemini/antigravity/conversations/*.db` | `ATB_ANTIGRAVITY_DIR` |
| `claude-code` | `~/.claude/projects/**/*.jsonl` | `ATB_CLAUDE_HOME` |
| `cline` | `User/globalStorage/{saoudrizwan.claude-dev,rooveterinaryinc.roo-cline}/tasks/` (Cline & Roo Code) | `ATB_CLINE_HOME` |
| `codex` | `~/.codex/sessions/**/*.jsonl[.zst]` | `ATB_CODEX_HOME` |
| `cursor` | `Cursor/User/workspaceStorage/*/state.vscdb` | `ATB_CURSOR_HOME` |
| `gemini-cli` | `~/.gemini/tmp/**/chats/session-*.json` | `ATB_GEMINI_HOME` |
| `opencode` | `~/.local/share/opencode/opencode.db` | `ATB_OPENCODE_HOME` |
| `windsurf` | `~/.codeium/windsurf/cascade/` & `Windsurf/User/workspaceStorage/*/state.vscdb` | `ATB_WINDSURF_HOME` |

Third-party adapters plug in via the `agent_taskboard.adapters` Python entry-point group. All session parsing is accelerated by an automatic per-file parse cache (`ATB_NO_CACHE=1` to disable).

## Multi-Repo Workspace Command Center (`atb workspace` & `--workspace`)

Auto-discover initialized repositories into `~/.config/atb/workspace.toml`, inspect cross-repo health and priority-sorted attention items (`conflict → stale → blocked → ready`) from your terminal, or open them together in the Web Console:

```bash
# Auto-discover initialized repos under ~/code (skipping .git, node_modules, .venv, linked worktrees)
atb workspace init ~/code
atb workspace status                    # cross-repo summary table + attention queue
atb serve --workspace ~/.config/atb/workspace.toml --open
```

Generated `workspace.toml` format:

```toml
[[repos]]
name = "agent-taskboard"
path = "~/code/agent-taskboard"

[[repos]]
name = "api-service"
path = "~/code/api-service"
```

## Task Sheet Format

Tasks live as plain text in `.taskboard/tasks/<ID>.md` (TOML front matter + Markdown body):

```markdown
+++
id = "T003"
title = "Add user profile endpoint"
agent = "opencode"
status = "todo"
base = ""
branch = ""
allow = ["src/api/*.py", "tests/**"]
deny = ["src/api/auth.py", "pyproject.toml"]
depends = ["T001"]
test = ""
created = 2026-11-14T08:00:00Z
+++

## Context
...

## Tasks
...

## Acceptance
- [ ] Unit tests pass
```

**Scope glob rules (`allow` / `deny`):**
- `*` matches within one path segment; `**` matches across directories; trailing `/` matches all files under a directory.
- `deny` always overrides `allow`; empty `allow` permits all paths except `deny`.
- Renames are checked against both old and new paths.

## Commands

| Command | Description |
|---|---|
| `atb init [--target B] [--test CMD] [--agent-rules [FILE]] [--hooks] [--json]` | Initialize `.taskboard/` with auto-detected branch & test command; optionally write idempotent `AGENTS.md`/`CLAUDE.md` rules and install worktree-aware git hooks (`--hooks`) |
| `atb new ["title"] (--agent X \| --like ID \| --template NAME \| --list-templates) [--from-issue REF] [--issue-repo OWNER/REPO] [--allow G] [--deny G] [--depends ID] [--body @FILE\|-] [--copy-to DIR] [--dry-run] [--no-lint] [--json]` | Create a task sheet (or import title/context/checkboxes read-only from a GitHub Issue via `--from-issue` / `--issue-repo`, or list `[templates.<name>]` presets); runs `atb lint` automatically unless `--no-lint` |
| `atb edit ID [--body @FILE\|-] [--title T] [--agent A] [--add-allow G] [--remove-allow G] [--add-deny G] [--remove-deny G]` | Edit a sheet cleanly without hand-editing TOML |
| `atb list [--status S] [--json]` / `atb show ID [--json]` | List or inspect task sheets |
| `atb lint [ID ...] [--json]` | Preflight-check task sheets for wrong IDs, scope gaps, allow/deny overlaps, missing acceptance items or dependencies |
| `atb start ID [--base REV] [--force] [--strict \| --no-lint] [--json]` | Validate dependencies & lint, create isolated git worktree, record `base` & `branch` |
| `atb prompt ID [--lang zh\|en] [--copy] [--json]` | Render self-contained handoff prompt (rework hoisted to top); `--copy` copies to clipboard |
| `atb dispatch [--lang zh\|en] [--copy] [--strict \| --no-lint] [--json]` | Print per-window forwarding checklist for active tasks |
| `atb check (ID \| --all) [--test] [--strict] [--isolate-home] [--json]` | Scope-check committed & uncommitted diffs for one or `--all` active tasks; optionally run tests in an isolated `HOME` |
| `atb diff ID [FILE] [--stat] [--committed \| --uncommitted] [--no-color] [--max-lines N] [--json]` | Terminal unified diff or `--stat` table with `[ok]` / `[OUTSIDE]` / `[DENIED]` scope badges |
| `atb pr ID [--lang en\|zh] [--copy] [--out FILE] [--no-notes] [--json]` | Read-only evidence-backed GitHub PR Markdown description (strips rework notes, auto-emits `Closes #N` for issue-linked sheets, warns on blockers, prints `gh pr create` hint; never pushes) |
| `atb hooks (install \| uninstall \| status \| run [pre-commit\|pre-push]) [--pre-commit-only] [--no-push-guard] [--append \| --force] [--json]` | Opt-in worktree-aware git `pre-commit` scope guard & `pre-push` protection (no-op on main worktree) |
| `atb status [--stale] [--json]` | Show board with ahead/behind, dirty count, violations, idle/stale flags, test result, and `READY` gate |
| `atb top [--interval S] [--lang en\|zh] [--once] [--stale-only] [--no-color]` | Pure-stdlib live interactive terminal dashboard (read-only; `↑/↓`/`j/k` select, `d`/`Enter` task detail inspector with scopes/depends/issue/test/blockers/notes, `u` live 24h daily standup overlay, `s` stale-only, `r` refresh, `l` zh/en, `?` help, `q` quit; `--once` / non-TTY snapshot) |
| `atb next [--agent NAME] [--json]` | Fast read-only triage: awaiting review, in progress, dispatchable |
| `atb standup [--since SPEC] [--agent NAME] [--lang en\|zh] [--format text\|markdown] [--copy] [--json]` | Strictly read-only daily multi-agent standup digest (shipped, ready, blocked, in-progress/stale, up-next, conflicts) as terminal text, copy-ready Markdown, or JSON |
| `atb conflicts [--json]` | Pairwise `git merge-tree` conflict detection and target baseline drift |
| `atb sync (ID \| --all) [--rebase \| --merge] [--dry-run] [--json]` | Bring one or `--all` active task branches up to date with the target safely (auto-aborts on conflict) |
| `atb review ID [--out FILE] [--lang zh\|en] [--json]` / `atb review --peer ...` | Generate single-task review sheet/JSON (`ready`/`blockers`) or bundled cross-review sheet |
| `atb rework ID --note "..."` | Set status to `rework` and append feedback hoisted on next `atb prompt` |
| `atb done ID [--merge] [--clean] [--reviewed FILE \| --force] [--push \| --no-push]` | Verify readiness gate, merge locally with `--no-ff`, optionally clean worktree/branch |
| `atb run [ID] [--cmd TEMPLATE] [--start] [--check] [--lang zh\|en] [--timeout SECONDS] [--dry-run] [--list-presets] [--json]` | Opt-in headless agent runner inside the task worktree (logs to `.taskboard/agent-runs/`, optional auto `check --test`) |
| `atb serve [--port 8766] [--host 127.0.0.1] [--poll S] [--open] [--demo] [--workspace FILE] [--read-only] [--observe] [--redact]` | Local Liquid Glass Web Console (Live SSE pill, guarded Kanban drag-and-drop, `+ New task` GitHub Issue quick-import, Linear/Raycast keyboard navigation `j`/`k`/`Enter`/`a`/`p`/`⌘K`/`/`/`v`/`n`/`s`/`c`/`t`/`?`/`Esc`, read-only frosted Liquid Glass PR Description Preview modal `p`, graceful zero-active/all-done hero card, Archive Manager modal, one-click Check all & Sync preview, safe in-drawer configured runner preview/launch & live `Running…` status, clickable sanitized GitHub Issue tile, inline git diff, DAG, Daily Standup modal `s`, analytics, upgraded `--demo` showcase, CSRF-protected actions) & JSON API v1 |
| `atb mcp [--repo PATH] [--read-only] [--print-config [CLIENT]]` | Zero-dependency stdio MCP server (21 tools, 5 resources) + ready-to-paste client config printer |
| `atb board --html out.html [--stall MIN] [--lang zh\|en]` | Export standalone offline static HTML board |
| `atb watch [--interval S] [--timeout S] [--stall MIN] [--activity] [--loop] [--notify] [--notify-on LIST] [--lang zh\|en] [--json]` | Wait for (or continuously stream with `--loop` / NDJSON) status/commit/ready/test_fail/stall/activity changes with localized desktop notifications |
| `atb note ID [TEXT\|@FILE] [--by NAME] [--json]` / `atb log ID [--verbose] [--json]` | Append/list milestone notes and view chronological task history |
| `atb report ID [--output FILE] [--json]` | Generate a fill-in Markdown completion report skeleton |
| `atb sessions [--since SPEC] [--adapter NAME] [--redact] [--json]` | Observe local sessions across 8 built-in adapters mapped to tasks |
| `atb stats [--since DATE] [--agent NAME] [--json]` | Per-agent throughput, rework rate, cycle median/P90, test failure rate, and token budgets |
| `atb export --json [--since DATE] [--max-days N] [--no-cache]` | Versioned read-only JSON export of tasks, segmented sessions, and token usage |
| `atb ci [--repo OWNER/NAME] [--branch NAME] [--limit N] [--json]` | Read-only GitHub Actions summary separating real failures from runner-capacity cancellations |
| `atb gc [ID...] [--apply] [--foreign ...] [--json]` / `atb doctor [--json]` | Clean merged leftovers safely / run one-shot environment, template, `[runners.*]`, hook, `agent-runs` `.gitignore`, `archive` & adapter health checks |
| `atb archive [ID ...] [--before DATE] [--older-than DAYS] [--keep-recent N] [--apply] [--list] [--restore ID] [--lang en\|zh] [--json]` | Dry-run by default: safely archive eligible `done`/`dropped` sheets into `.taskboard/archive/`, list, or restore |
| `atb workspace (init [DIR ...] [--out FILE] [--max-depth N] [--force] \| status [--file FILE]) [--lang en\|zh] [--json]` | Auto-discover repos into `workspace.toml` (`init`) and show cross-repo status & attention queue (`status`) |
| `atb completion zsh\|bash\|fish` | Dynamic shell completions with live task-ID lookup |

## Named Task Templates & Token Budgets (Optional)

Define reusable task presets under `[templates.<name>]` in `.taskboard/config.toml` and pass `--template NAME` to `atb new` (or list them with `atb new --list-templates`, `GET /api/v1/templates`, and MCP `atb_new`):

```toml
[templates.bugfix]
agent = "claude"
allow = ["src/**", "tests/**"]
deny = ["pyproject.toml"]
test = "pytest -q"
```

Cap daily or weekly token usage per agent in `.taskboard/config.toml` (tokens only — no pricing tables or money estimates):

```toml
[budgets.opencode]
tokens_per_day = 50000000
tokens_per_week = 200000000

[budgets.claude-code]
tokens_per_day = 30000000
```

Budget status (`ok` / `near` at 80% / `over` at 100% / `no_data`) appears in `atb stats`, the Web Console, and `/api/v1/overview`.

## Design Principles

- **Local-only & zero runtime dependencies**: Standard-library Python 3.11+ and `git` CLI. Plain-text state under `.taskboard/`. No telemetry, no CDN, no cloud accounts.
- **Safe by default**: Never pushes unless explicitly told (`atb done --merge --push`), never uses `git push --force` or `git reset --hard`, and enforces CSRF + Host + Origin checks on local console actions.
- **Agent-agnostic**: Never calls model APIs or mutates your coding agents' internal stores.
- **Dogfooded & release-ready**: `atb` itself is built and tracked using `.taskboard/` with cross-platform CI on Linux, macOS, and Windows across Python 3.11–3.14, PyPI OIDC Trusted Publishing + GitHub Release automation ([`release.yml`](https://github.com/LingXi-fur/agent-taskboard/blob/main/.github/workflows/release.yml)), and a zero-dependency Homebrew formula generator ([`scripts/gen_homebrew_formula.py`](https://github.com/LingXi-fur/agent-taskboard/blob/main/scripts/gen_homebrew_formula.py)).

## Contributing

Contributions and new agent adapters are very welcome! See [CONTRIBUTING.md](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.md) ([中文](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.zh-CN.md)).
