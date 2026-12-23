# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-30D158.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/pyproject.toml)
[![MCP Ready](https://img.shields.io/badge/MCP-stdio%20server-0A84FF.svg)](#native-mcp-server-atb-mcp)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)

> [中文文档](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.zh-CN.md) · [Workflow Guide](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md) · [JSON API & Contracts](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md) · [Console Design](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/design/console.md)

**Coordinate multiple AI coding agents (Claude Code, Codex, Cursor, OpenCode, Gemini CLI, Antigravity, …) in parallel without losing control.**

Write plain-text task sheets with `allow`/`deny` file scopes, hand each task its own `git worktree`, catch out-of-scope edits and cross-task `git merge-tree` conflicts before merging, inspect inline git diffs, dependency DAGs, and live agent analytics in an offline Apple-style local Web Console, optionally launch agents headlessly with `atb run`, or connect your agents natively via `atb mcp` — with **zero third-party Python dependencies**.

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

- **Agents drift outside their scope** → `atb check` validates committed & uncommitted diffs against `allow` / `deny` globs (`deny` always wins) and exits non-zero on violations.
- **Parallel agents collide on the same file** → `atb conflicts` runs read-only `git merge-tree --write-tree` (without touching any worktree) to separate real merge conflicts from clean auto-merges and baseline drift.
- **You don't know if tests actually ran before merging** → `atb check --test` runs your repo's test command inside the task worktree (optionally in an isolated `HOME`) and logs results; `atb done --merge` refuses to merge blocked tasks unless explicitly overridden.
- **Rework feedback gets buried in chat logs** → `atb rework` writes feedback into the task sheet, and `atb prompt` hoists the rework block to the very top of the next handoff.
- **Agents quietly stall** → `atb status --stale` and `atb watch --stall 30 --notify` combine file/commit activity with local agent session logs to flag stuck `doing` tasks with concrete evidence.

### How `atb` Compares

| Capability | `atb` (agent-taskboard) | Terminal multiplexers / Kanban launchers | Ad-hoc multiple terminals |
|---|---|---|---|
| **Agent lock-in** | None — works with any CLI/IDE agent (plus opt-in `atb run` presets) | Often tied to specific CLIs or wrappers | None |
| **Observes existing sessions** | Built-in read-only adapters for 6 tools + plugins | Only tracks sessions it launched | Manual |
| **File scope contract (`allow`/`deny`)** | Enforced on committed + uncommitted diffs | Rarely | Manual diff review |
| **Pre-merge conflict detection** | Read-only `git merge-tree` across all active tasks | Usually discovered at merge time | Discovered at merge time |
| **Merge readiness gate** | Blocks merge on scope/dirty/test/conflict failures | Manual | Manual |
| **Local Web Console + Kanban** | Built-in stdlib server: Kanban, inline git diff, DAG, analytics, `⌘K` | Electron / Node / Docker stack | None |
| **Native MCP Server** | Built-in zero-dependency `atb mcp` (17 tools, 4 resources) | Separate setup | None |
| **Runtime dependencies** | **0** (Python 3.11+ stdlib + `git`) | Heavy | 0 |

## How It Works

```mermaid
flowchart LR
    A["atb init --agent-rules<br/>Auto-detect branch & tests"] --> B["atb new<br/>Task sheet + allow/deny"]
    B --> C["atb start & prompt<br/>Isolated git worktree"]
    C --> D["AI Agents work in parallel<br/>Claude · Codex · Cursor · OpenCode · Gemini · Antigravity"]
    D --> E["atb check --test & conflicts<br/>Scope · Tests · git merge-tree"]
    E -->|Issues found| F["atb rework<br/>Notes hoisted to top of prompt"]
    F --> D
    E -->|Ready ✓| G["atb review & done --merge<br/>Evidence-gated --no-ff merge"]
```

## Live Local Console (`atb serve`)

Start the interactive console in any initialized repository (or in `--observe` mode anywhere to monitor local agent sessions without `.taskboard/`):

```bash
atb serve --open                                        # interactive console on 127.0.0.1:8766
atb serve --demo --open                                 # instant showcase with sample tasks & conflicts
atb serve --workspace ~/.config/atb/workspace.toml      # switch across multiple local repos
atb serve --observe --open                              # sessions-only view (no git repo required)
atb serve --read-only                                   # disable write endpoints (GET-only)
```

- **Kanban + List Views & Dependency DAG**: Switch between a 5-column Kanban board (`Todo / Doing / Review / Rework / Done`) and a dense list view with instant search (`/`), agent pills, and `Stale` / `Ready` quick filters. Whenever tasks declare `depends`, a pure-SVG **Dependency Graph (DAG)** card renders topological columns with clickable status-colored nodes.
- **Interactive Actions (CSRF-Protected)**: Create and edit task sheets in-drawer (title, agent, `allow`/`deny`, `depends`, body), start worktrees, preview (`dry_run`) or sync behind-target branches (auto-aborts cleanly on conflict), run `check --test`, add milestone notes, move to review, request rework, and merge locally (`--no-ff`, never pushes). Non-loopback `--host` bindings automatically force `--read-only`.
- **Rich Task Inspector & Inline Git Diff Viewer**: Evidence chips, clickable changed files that open an **inline structured unified diff viewer** (`+` / `−` with line numbers for committed + uncommitted changes, plus binary & truncation guards), cross-task conflicts, `allow`/`deny` scope pills, clickable upstream `depends` / downstream `blocks` chips, expandable **Last agent run log**, linked agent sessions, rendered Markdown sheet, acceptance checklist, and timeline.
- **Live Agent Performance Analytics**: Async non-blocking analytics card showing per-agent Done, Active, Rework rate, Median/P90 cycle time, and Test failure rate alongside token budgets.
- **Spotlight Command Palette, Shortcuts & Themes**: Press `⌘K` / `Ctrl+K` to jump to tasks or run actions, `?` for keyboard shortcuts help, floating toast notifications, Apple-style Dark / Soft-Light / System Auto / High-Contrast themes (`t`), instant English / 中文 toggle, and zero CDN calls.

![Interactive task detail drawer with evidence chips, changed files, notes, and merge actions](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-detail-drawer.png)

![Glare-free soft-light mode list view with conflict and stale banners](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-light-list.png)

## 30-Second Quickstart (Your Own Repo)

```bash
cd your-repo

# 1. Initialize .taskboard/ (auto-detects default branch & test command for Python/Node/Rust/Go)
#    and write an idempotent workflow block into AGENTS.md (or pass CLAUDE.md)
atb init --agent-rules

# 2. Create scoped task sheets for parallel agents
atb new "Add rate limiter" --agent claude --allow "src/api/**" --allow "tests/**" --deny "src/auth/**"
atb new "Refactor profile DTO" --agent codex --allow "src/models/**" --allow "tests/**"

# 3. Start isolated worktrees & copy self-contained handoff prompts
atb start T001 && atb prompt T001 --lang en --copy
atb start T002 && atb prompt T002 --lang en --copy

# 4. Monitor & manage from the live console or terminal
atb serve --open
# or in terminal:
atb watch --stall 30 --activity --notify
atb check T001 --test && atb conflicts && atb review T001

# 5. Merge safely with evidence gate & clean up worktree
atb done T001 --merge --clean
```

Run a full end-to-end executable demo in a temporary git repository (touches nothing in your checkout):

```bash
bash examples/walkthrough.sh
```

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

Pass `--cmd TEMPLATE` for one-off overrides and `--json` for structured machine output (command, exit code, duration, log path, output tail, and optional `check` result).

## Native MCP Server (`atb mcp`)

`atb mcp` exposes a zero-dependency stdio **Model Context Protocol** server (**17 tools** and **4 resources**) so your AI coding agents can inspect status, review inline diffs, check scope violations and conflicts, read performance stats, sync branches safely, add progress notes, and manage tasks natively.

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

- **10 read-only tools** (always available, including with `--read-only`): `atb_status`, `atb_next`, `atb_show`, `atb_prompt`, `atb_conflicts`, `atb_lint`, `atb_doctor`, `atb_log`, `atb_diff`, `atb_stats`.
- **7 write tools** (disabled under `--read-only`): `atb_new`, `atb_start`, `atb_check`, `atb_note`, `atb_review`, `atb_rework`, `atb_sync` (defaults to `dry_run: true`).
- **4 resources**: `atb://status`, `atb://conflicts`, `atb://stats`, `atb://tasks/<ID>`.

## Built-in Local Session Observers

`atb sessions`, `atb serve`, `atb stats`, and `atb export` observe local sessions read-only (never writing to or locking tool databases) across **6 built-in coding tools**:

| Adapter | Store Observed (Read-Only) | Env Override |
|---|---|---|
| `antigravity` | `~/.gemini/antigravity/conversations/*.db` | `ATB_ANTIGRAVITY_DIR` |
| `claude-code` | `~/.claude/projects/**/*.jsonl` | `ATB_CLAUDE_HOME` |
| `codex` | `~/.codex/sessions/**/*.jsonl[.zst]` | `ATB_CODEX_HOME` |
| `cursor` | `Cursor/User/workspaceStorage/*/state.vscdb` | `ATB_CURSOR_HOME` |
| `gemini-cli` | `~/.gemini/tmp/**/chats/session-*.json` | `ATB_GEMINI_HOME` |
| `opencode` | `~/.local/share/opencode/opencode.db` | `ATB_OPENCODE_HOME` |

Third-party adapters plug in via the `agent_taskboard.adapters` Python entry-point group. All session parsing is accelerated by an automatic per-file parse cache (`ATB_NO_CACHE=1` to disable).

## Multi-Repo Workspace (`--workspace`)

Manage multiple repositories from one console by creating `~/.config/atb/workspace.toml`:

```toml
[[repos]]
name = "agent-taskboard"
path = "~/code/agent-taskboard"

[[repos]]
name = "api-service"
path = "~/code/api-service"
```

```bash
atb serve --workspace ~/.config/atb/workspace.toml --open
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
| `atb init [--target B] [--test CMD] [--agent-rules [FILE]] [--json]` | Initialize `.taskboard/` with auto-detected branch & test command; optionally write idempotent `AGENTS.md`/`CLAUDE.md` rules |
| `atb new "title" (--agent X \| --like ID) [--allow G] [--deny G] [--depends ID] [--body @FILE\|-] [--copy-to DIR] [--dry-run] [--no-lint] [--json]` | Create a task sheet (runs `atb lint` automatically unless `--no-lint`) |
| `atb edit ID [--body @FILE\|-] [--title T] [--agent A] [--add-allow G] [--remove-allow G] [--add-deny G] [--remove-deny G]` | Edit a sheet cleanly without hand-editing TOML |
| `atb list [--status S] [--json]` / `atb show ID [--json]` | List or inspect task sheets |
| `atb lint [ID ...] [--json]` | Preflight-check task sheets for wrong IDs, scope gaps, allow/deny overlaps, missing acceptance items or dependencies |
| `atb start ID [--base REV] [--force] [--strict \| --no-lint] [--json]` | Validate dependencies & lint, create isolated git worktree, record `base` & `branch` |
| `atb prompt ID [--lang zh\|en] [--copy] [--json]` | Render self-contained handoff prompt (rework hoisted to top); `--copy` copies to clipboard |
| `atb dispatch [--lang zh\|en] [--copy] [--strict \| --no-lint] [--json]` | Print per-window forwarding checklist for active tasks |
| `atb check ID [--test] [--strict] [--isolate-home] [--json]` | Scope-check committed & uncommitted diffs; optionally run tests in an isolated `HOME` |
| `atb status [--stale] [--json]` | Show board with ahead/behind, dirty count, violations, idle/stale flags, test result, and `READY` gate |
| `atb next [--agent NAME] [--json]` | Fast read-only triage: awaiting review, in progress, dispatchable |
| `atb conflicts [--json]` | Pairwise `git merge-tree` conflict detection and target baseline drift |
| `atb sync ID [--rebase \| --merge] [--dry-run]` | Bring a task branch up to date with the target safely (auto-aborts on conflict) |
| `atb review ID [--out FILE] [--lang zh\|en] [--json]` / `atb review --peer ...` | Generate single-task review sheet/JSON (`ready`/`blockers`) or bundled cross-review sheet |
| `atb rework ID --note "..."` | Set status to `rework` and append feedback hoisted on next `atb prompt` |
| `atb done ID [--merge] [--clean] [--reviewed FILE \| --force] [--push \| --no-push]` | Verify readiness gate, merge locally with `--no-ff`, optionally clean worktree/branch |
| `atb run [ID] [--cmd TEMPLATE] [--start] [--check] [--lang zh\|en] [--timeout SECONDS] [--dry-run] [--list-presets] [--json]` | Opt-in headless agent runner inside the task worktree (logs to `.taskboard/agent-runs/`, optional auto `check --test`) |
| `atb serve [--port 8766] [--host 127.0.0.1] [--poll S] [--open] [--demo] [--workspace FILE] [--read-only] [--observe] [--redact]` | Local live Web Console (Kanban + List, inline git diff, DAG, analytics, `⌘K`, CSRF-protected actions) & JSON API v1 |
| `atb mcp [--repo PATH] [--read-only] [--print-config [CLIENT]]` | Zero-dependency stdio MCP server (17 tools, 4 resources) + ready-to-paste client config printer |
| `atb board --html out.html [--stall MIN] [--lang zh\|en]` | Export standalone offline static HTML board |
| `atb watch [--interval S] [--timeout S] [--stall MIN] [--activity] [--notify] [--notify-on LIST] [--json]` | Block until status/commit/stall/activity changes, with optional desktop notifications |
| `atb note ID [TEXT\|@FILE] [--by NAME] [--json]` / `atb log ID [--verbose] [--json]` | Append/list milestone notes and view chronological task history |
| `atb report ID [--output FILE] [--json]` | Generate a fill-in Markdown completion report skeleton |
| `atb sessions [--since SPEC] [--adapter NAME] [--redact] [--json]` | Observe local sessions across 6 built-in adapters mapped to tasks |
| `atb stats [--since DATE] [--agent NAME] [--json]` | Per-agent throughput, rework rate, cycle median/P90, test failure rate, and token budgets |
| `atb export --json [--since DATE] [--max-days N] [--no-cache]` | Versioned read-only JSON export of tasks, segmented sessions, and token usage |
| `atb ci [--repo OWNER/NAME] [--branch NAME] [--limit N] [--json]` | Read-only GitHub Actions summary separating real failures from runner-capacity cancellations |
| `atb gc [ID...] [--apply] [--foreign ...] [--json]` / `atb doctor [--json]` | Clean merged leftovers safely / run one-shot environment & adapter health checks |
| `atb completion zsh\|bash\|fish` | Dynamic shell completions with live task-ID lookup |

## Token Budgets (Optional)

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
- **Dogfooded end-to-end**: `atb` itself is built and tracked using `.taskboard/` with cross-platform CI on Linux, macOS, and Windows across Python 3.11–3.14.

## Contributing

Contributions and new agent adapters are very welcome! See [CONTRIBUTING.md](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.md) ([中文](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.zh-CN.md)).
