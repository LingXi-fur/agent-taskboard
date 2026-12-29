# Multi-Agent Cookbook

> Practical, copy-pasteable engineering workflows for coordinating multiple AI coding agents in parallel with `agent-taskboard` (`atb`) — zero third-party dependencies, strictly local-first, never auto-pushes.
>
> See also: [README](../README.md) · [Workflow Guide](guide.md) · [中文指南](guide.zh-CN.md) · [JSON API & Contracts](api.md) · [Examples & CI](../examples/README.md)

## Recipes at a Glance

| # | Recipe | Best For | Key Commands |
|---|---|---|---|
| 1 | [GitHub Issue to Evidence-Backed PR in 60 Seconds](#recipe-1--github-issue-to-evidence-backed-pr-in-60-seconds) | Turning an issue into a scoped, tested, review-ready PR | `atb init --agent-rules --hooks`, `atb new --from-issue`, `atb diff --stat`, `atb check --test`, `atb pr --copy` |
| 2 | [Running 3 Different Coding Agents in Parallel Without Merge Chaos](#recipe-2--running-3-different-coding-agents-in-parallel-without-merge-chaos) | Running Claude Code, Codex & Cursor/Windsurf side by side | `atb start`, `atb conflicts`, `atb top`, `atb serve --open`, `atb sync --all --dry-run` |
| 3 | [Native MCP Setup Across Claude Code, Cursor, Windsurf, Codex, OpenCode & Antigravity](#recipe-3--native-mcp-setup-across-claude-code-cursor-windsurf-codex-opencode--antigravity) | Giving coding agents native MCP access (with `--read-only` mode) | `atb mcp --print-config all`, `atb mcp --read-only` |
| 4 | [Opt-In Headless Agent Automation (`[runners.<agent>]`)](#recipe-4--opt-in-headless-agent-automation-runnersagent) | Running agent CLIs headlessly inside isolated worktrees | `atb run --list-presets`, `atb run T001 --dry-run`, `atb run T001 --start --check` |
| 5 | [Multi-Repo Command Center Across Microservices](#recipe-5--multi-repo-command-center-across-microservices) | Triaging conflicts, stale work & reviews across many repos | `atb workspace init`, `atb workspace status`, `atb serve --workspace` |
| 6 | [Daily Team Standups, Safe Archiving & PR CI Hygiene](#recipe-6--daily-team-standups-safe-archiving--pr-ci-hygiene) | Morning digests, tidy task boards & automated PR checks | `atb standup --format markdown --copy`, `atb archive --keep-recent 20 --apply`, `atb lint`, `atb doctor` |

> **Prerequisites**: Python 3.11+, Git 2.38+, and `atb` installed (see [README](../README.md)). Recipe 1's `--from-issue` additionally uses a locally authenticated `gh` CLI (strictly read-only). Want to try everything risk-free in a throwaway repo first? Run `atb serve --demo --open` or `bash examples/walkthrough.sh` ([`walkthrough.sh`](../examples/walkthrough.sh)).

---

## Recipe 1 — GitHub Issue to Evidence-Backed PR in 60 Seconds

**Goal**: Turn GitHub Issue `#42` into an isolated, scope-enforced agent task, verify tests, and produce a clean Markdown PR description that automatically closes `#42` — without letting any agent push or touch files outside its scope.

### 1. Onboard the repository in one command

`atb init` auto-detects your default branch and test runner (`pytest`, `unittest`, `cargo test`, `go test ./...`, `npm`/`pnpm`/`yarn`/`bun test`, `make test`). Passing `--agent-rules` writes an idempotent workflow rules block into `AGENTS.md` (or pass `--agent-rules CLAUDE.md`), and `--hooks` installs worktree-aware `pre-commit` scope-guard and `pre-push` protection hooks that remain an instant no-op on your main worktree:

```bash
atb init --detect --lang en
atb init --agent-rules --hooks
```

### 2. Import Issue `#42` into a scoped task sheet

`atb new --from-issue` invokes strictly read-only `gh issue view`, pre-fills the title (`#42 <issue title>`), context link, labels, and unchecked `- [ ]` acceptance checkboxes, and records `issue` / `issue_url` in the task sheet's front matter:

```bash
atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**" --deny "src/auth/**"
```

*(Also accepts `#42`, `owner/repo#42`, or a full GitHub issue URL, and composes cleanly with `--issue-repo OWNER/REPO`, `--template`, `--like`, and `--dry-run`.)*

### 3. Start an isolated worktree and hand off the prompt

Review the imported acceptance items in `.taskboard/tasks/T001.md`. If they are empty, add a reproducible expected result before starting.

```bash
atb start T001
atb prompt T001 --lang en --copy
```

Paste the copied handoff into Claude Code. The agent works strictly inside `T001`'s isolated git worktree (`../<repo>-tasks/T001`). Because `--hooks` is installed, any accidental commit touching `src/auth/**` or files outside `allow` is rejected at `git commit` time, and direct `git push` from the task worktree is blocked.

### 4. Verify diff scope and run tests

Once the agent commits its work and reports back:

```bash
atb diff T001 --stat
atb check T001 --test
```

- `atb diff T001 --stat` shows per-file insertions/deletions with `[ok]`, `[OUTSIDE]`, and `[DENIED]` scope badges (run `atb diff T001` for the full colorized unified diff).
- `atb check T001 --test` validates committed + uncommitted changes against `allow`/`deny` and records the task commit (`head_sha`), dirty state, test command, exit code and duration under `.taskboard/runs/` (add `--strict` to fail on uncommitted files, or `--isolate-home` to run tests with a throwaway `HOME`).

### 5. Generate the PR description (auto-appends `Closes #42`)

```bash
atb pr T001 --copy
```

`atb pr` is strictly read-only (never pushes or runs `gh`) and copies a complete Markdown PR description built from real git evidence:

- Commit list, structured diffstat, scope check verdict, latest recorded test run, `git merge-tree` status, acceptance checklist, and optional progress notes (pass `--no-notes` to omit them).
- Automatically strips internal `## Rework` / `## 返工` chatter so review back-and-forth never leaks into public PRs.
- Automatically appends `Closes #42` (or `Closes owner/repo#42`) because `T001` was created with `--from-issue`.
- Prepends a `> [!WARNING]` banner if any merge blockers remain, and prints a ready-to-inspect `gh pr create ...` command on stderr.

Prefer merging locally instead of opening a PR?

```bash
atb review T001 --lang en
atb done T001 --merge --clean
```

---

## Recipe 2 — Running 3 Different Coding Agents in Parallel Without Merge Chaos

**Goal**: Run **Claude Code**, **Codex**, and **Cursor** (or **Windsurf**) simultaneously on three parallel tasks in the same repo — catching overlapping edits and merge conflicts *before* they wreck anyone's working tree.

### 1. Define three clean, scoped task sheets

Give each agent explicit `allow` / `deny` boundaries (and `--depends` if one task must wait for another):

```bash
atb new "Add API rate limiter" --agent claude --allow "src/api/**" --allow "tests/test_api*.py" --deny "src/auth/**"
atb new "Refactor billing retries" --agent codex --allow "src/billing/**" --allow "tests/test_billing*.py"
atb new "Polish settings panel" --agent cursor --allow "web/settings/**" --deny "src/**"
```

*(Using Windsurf, Cline/Roo Code, OpenCode, Gemini CLI, or Antigravity? Set `--agent windsurf` or any agent label you prefer — `atb` observes 8 built-in local session stores read-only without locking tool databases.)*

### 2. Spin up isolated worktrees and copy the forwarding checklist

```bash
atb start T001
atb start T002
atb start T003
atb dispatch --lang en --copy
```

Every task receives its own branch and worktree folder (`../<repo>-tasks/T001`, `T002`, `T003`), so three agents can edit, build, and run tests in parallel without stomping on each other.

For an existing linked worktree on its own branch, skip creating and starting that task. Preview its scope, then drop `--dry-run` to register it as doing.

```bash
atb adopt ../api-fix --agent codex --dry-run
```

### 3. Monitor all three agents live (terminal TUI or Web Console)

Choose whichever cockpit fits your workflow (or run both side by side):

```bash
# Option A: zero-dependency, read-only live terminal dashboard
# Keys: ↑/↓ or j/k select · s stale-only · r Radar · R / Space refresh · l en/zh · ? help · q quit
atb top

# Option B: offline Apple Liquid Glass Web Console (Kanban + List + Inline Diff + DAG)
atb serve --open
```

Inside `atb serve --open`:

- Press `v` to switch instantly between **List** and **5-column Kanban** (`Todo / Doing / Review / Rework / Done`), `/` to filter, and `⌘K` / `Ctrl+K` for the command palette.
- **Guarded Kanban drag-and-drop** enforces the task state machine automatically:
  - `todo → doing` creates the worktree (`rework → doing` resumes it).
  - `doing` / `rework → review` computes readiness and blockers.
  - `doing` / `review → rework` opens a modal requiring rework feedback (hoisted to the top of the next `atb prompt`).
  - `review → done` refreshes live blockers and confirms a local-only `--no-ff` merge (never pushes).
  - Invalid transitions (e.g., dragging directly from `todo` to `done` or out of `done`) are blocked with an explanatory toast.
- Prefer hands-free desktop alerts while you work elsewhere? Run:
  ```bash
  atb watch --loop --stall 30 --activity --notify --notify-on all --lang en
  ```

### 4. Detect real merge conflicts and preview rebases before merging

```bash
atb conflicts
atb check --all --test
atb sync --all --dry-run
```

- `atb conflicts` runs read-only `git merge-tree --write-tree` pairwise across all active branches — separating **real merge conflicts** from same-file clean auto-merges and baseline drift without touching any worktree.
- `atb check --all --test` checks active tasks and runs configured tests. `atb check --all` warns about incomplete coverage when sheets are malformed or unreadable, or an active task lacks `base`, `branch` or a worktree. Use `atb check --all --test --strict` in CI to fail on gaps and uncommitted changes.
- `atb sync --all --dry-run` predicts rebase collisions against your target branch without mutating a single file.

When `T001` merges into `main` first and `T002`/`T003` fall behind, bring the remaining branches up to date cleanly (any conflicting branch is auto-aborted back to its original commit without disturbing the others):

```bash
atb review T001 --lang en
atb done T001 --merge --clean
atb sync --all --rebase
```

Need an agent to fix a finding before merging? Send focused rework notes so they land at the top of the next handoff:

```bash
atb rework T002 --note "Add retry-after test for HTTP 429 responses"
atb prompt T002 --lang en --copy
```

---

## Recipe 3 — Native MCP Setup Across Claude Code, Cursor, Windsurf, Codex, OpenCode & Antigravity

Try a handoff in a disposable repository, then choose how much of a trusted project the client can see. If your GUI client cannot find `atb` on PATH, pin the executable with `--command`.

### 1. Generate ready-to-paste configs for your editor or CLI

```bash
# Print snippets for every built-in target (claude, cursor, codex, antigravity, opencode)
atb mcp --print-config all --read-only
atb mcp --demo --print-config codex
atb mcp --scan-only --repo /path/to/your-repo --print-config codex

# Or target a single client pinned to a specific repo (optionally read-only)
atb mcp --print-config claude --repo /path/to/your-repo
atb mcp --print-config cursor --repo /path/to/your-repo --read-only

# OpenCode 2 / OpenCode 1
atb mcp-config --format v2 --repo /path/to/your-repo --read-only
atb mcp-config --format v1 --repo /path/to/your-repo --read-only
```

For another client using `mcpServers` JSON, preview the generic installer. `--config` names the client file and `--command` names one executable. Replace `--dry-run` with `--apply` to write.

```bash
atb mcp install --client generic --config client.json --command "/opt/My Tools/bin/atb" --read-only --dry-run --json
```

### 2. Drop the snippet into your client

**Claude Code** (one-liner, or add to `.mcp.json` / `~/.claude.json`):

```bash
claude mcp add agent-taskboard -- atb mcp --repo /path/to/your-repo
```

**Cursor** (`.cursor/mcp.json` or `~/.cursor/mcp.json`), **Windsurf** (`~/.codeium/windsurf/mcp_config.json`), and **Antigravity** (`mcp_config.json`):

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

**Codex** (`~/.codex/config.toml`):

```toml
[mcp_servers.agent-taskboard]
command = "atb"
args = ["mcp", "--repo", "/path/to/your-repo"]
```

**OpenCode 2** reads a project or global `opencode.json`. Generate JSON with `atb mcp --repo /path/to/your-repo --print-config opencode` and merge the entry under [`mcp.servers`](https://opencode.ai/docs/mcp-servers/). For OpenCode 1, use `--print-config opencode-v1` to put the entry directly under `mcp`. Use one format and keep the other servers.

```json
{
  "mcp": {
    "servers": {
      "agent-taskboard": {
        "type": "local",
        "command": ["atb", "mcp", "--repo", "/path/to/your-repo"]
      }
    }
  }
}
```

### 3. Enforce `--read-only` safety mode for reviewers & observers

When connecting an auditor, triage assistant, or untrusted session, append `--read-only`:

```bash
atb mcp --repo /path/to/your-repo --read-only
```

| Mode | Exposed Capabilities |
|---|---|
| `--demo` or `--scan-only` | `atb_scan`, `atb_handoff` and the counts resource `atb://scan`. Repos without boards start in scan-only mode. |
| Board with `--read-only` | 15 read-only tools including `atb_scan`, `atb_handoff`, `atb_status`, `atb_next`, `atb_show`, `atb_prompt`, `atb_conflicts`, `atb_lint`, `atb_doctor`, `atb_log`, `atb_diff`, `atb_stats`, `atb_pr`, `atb_standup`, `atb_archive_list`. |
| **Board default (24 tools)** | All 15 read-only tools + **9 write tools**: `atb_new` (supports `template` and `from_issue`), `atb_edit`, `atb_start`, `atb_check`, `atb_note`, `atb_review`, `atb_rework`, `atb_sync` (`dry_run: true` by default), `atb_archive_apply`. Local merges (`done --merge`) and `git push` are **never** exposed over MCP. |

Both board modes expose five fixed resources including `atb://scan`, `atb://status`, `atb://conflicts`, `atb://stats` and `atb://standup`, plus `atb://tasks/<ID>` per task.
Use `atb_edit` to revise the scope of an unfinished task. Both `atb_new` and `atb_edit` reject the `test` field. Configure test commands locally.

### 4. Copy-pasteable agent prompts using MCP tools

In a client with MCP prompts, select `atb_review_file` with `file=src/cart.ts` and `lang=en` or `lang=zh` for a guided review. Otherwise try this request.

> Before I edit `src/cart.ts`, use `atb_scan` with that file and `details=true`. Look at `edits` even if I haven't started. If `findings` contains an overlap, pass that record's `file` and `id` to `atb_handoff` as `file` and `finding`. Show a joint review draft. Keep both versions. Don't send anything. If the reference is stale, scan again.

- **Pre-flight board & conflict check**:
  > "Call `atb_status` and `atb_conflicts` to see what is active and whether any files overlap, then inspect `T001` with `atb_show` before touching code."
- **Self-check scope, run tests, and post a milestone note**:
  > "Call `atb_check` for `T001` with `run_tests=true` and `strict=true`. If all checks pass, record a concise milestone note via `atb_note` and transition `T001` to review with `atb_review`."
- **Draft an evidence-backed PR body**:
  > "Call `atb_pr` for `T001` with `lang=\"en\"` and return the Markdown body along with any remaining blockers."
- **Morning standup & archive hygiene check**:
  > "Call `atb_standup` with `since=\"24h\"` and `atb_archive_list` with `keep_recent=20`, then summarize shipped/blocked work and list any finished sheets ready to archive."

---

## Recipe 4 — Opt-In Headless Agent Automation (`[runners.<agent>]`)

**Goal**: Keep `atb` manual by default (`atb prompt --copy`), and opt in per agent when you want repeatable headless execution inside an isolated worktree — with captured logs and automatic post-run scope/test verification.

### 1. Inspect built-in presets

```bash
atb run --list-presets
```

Or browse the complete commented template in [`examples/runners.toml`](../examples/runners.toml).

### 2. Configure only the runners you trust in `.taskboard/config.toml`

Use bare placeholders (`{prompt_file}`, `{worktree}`, `{branch}`, `{id}`, `{title}`). The runner quotes their values for the shell. Leave the placeholders themselves unquoted.

POSIX examples

```toml
[runners.claude]
command = 'claude -p "$(cat {prompt_file})"'
timeout = 1800

[runners.codex]
command = "codex exec - < {prompt_file}"
timeout = 1800

[runners.opencode]
command = 'opencode run "$(cat {prompt_file})"'
timeout = 1800
```

On Windows, run `atb run --list-presets` from PowerShell. These templates use stdin redirection in the Windows command shell. Choose one set for your platform.

```toml
[runners.claude]
command = "claude -p < {prompt_file}"

[runners.codex]
command = "codex exec - < {prompt_file}"

[runners.opencode]
command = "opencode run < {prompt_file}"

[runners.gemini]
command = 'gemini -p "Follow the instructions on stdin." < {prompt_file}'
```

### 3. Preview the exact command with `--dry-run` first

```bash
# If T001 is already started:
atb run T001 --dry-run

# Even with --start, this preview creates no worktree.
atb run T001 --start --dry-run
atb run T001 --preset antigravity --dry-run --json
```

The preview shows a proposed prompt path without creating files or starting an agent. Plain text shows command metadata. With Antigravity, `--dry-run --json` includes the local Gemini handoff in `prompt_preview`. Launching that preset sends the handoff to the provider via `agy`.

### 4. Execute headlessly and auto-verify scope + tests

```bash
atb run T001 --start --check
```

- `--start` ensures the isolated worktree exists and transitions `todo`/`rework` → `doing`.
- `atb` launches the configured command with `cwd` set to `T001`'s worktree, enforces `timeout`, and saves stdout/stderr plus structured metadata under `.taskboard/agent-runs/`.
- `--check` automatically runs `atb check T001 --test` right after the runner exits so scope violations and test results are recorded immediately.
- For one-off overrides or scripting, pass `--cmd`, `--timeout`, `--lang`, or `--json`:
  ```bash
  atb run T001 --cmd 'claude -p "$(cat {prompt_file})"' --lang en --timeout 1800 --json
  ```

From a second terminal, inspect the run and the latest log lines. Use the last command only to stop the active process group.

```bash
atb run T001 --status
atb run T001 --tail
atb run T001 --cancel
```

### 5. Watch logs & outcomes in the Web Console

Launch the local console to inspect run output side by side with inline diffs and scope badges:

```bash
atb serve --open
```

Open task `T001`'s detail drawer and expand **Last agent run** (`GET /api/v1/tasks/T001/run-log`) to read the exit code, duration, and captured log tail. For security, `/api/v1/runners` never exposes raw command strings or secrets, and custom command overrides are never accepted over HTTP. Run `atb doctor` any time to confirm `.taskboard/agent-runs/` is properly gitignored.

---

## Recipe 5 — Multi-Repo Command Center Across Microservices

**Goal**: Monitor and triage active agents across a fleet of repositories (`api-service`, `web-app`, `worker`, `shared-sdk`) from a single terminal table and a single Web Console.

### 1. Auto-discover initialized repositories into `workspace.toml`

`atb workspace init` scans one or more root directories for `.taskboard/config.toml` (automatically skipping `.git`, `node_modules`, `.venv`, `venv`, `__pycache__`, linked git worktrees, and symlinked directories):

```bash
atb workspace init ~/code --out ~/.config/atb/workspace.toml
```

Need to scan multiple parent directories, go deeper, or refresh an existing file?

```bash
atb workspace init ~/code ~/work --max-depth 3 --out ~/.config/atb/workspace.toml --force
```

Or hand-craft a workspace file starting from [`examples/workspace.toml`](../examples/workspace.toml):

```toml
[[repos]]
name = "api-service"
path = "~/code/api-service"

[[repos]]
name = "web-app"
path = "~/code/web-app"

[[repos]]
name = "worker"
path = "~/code/worker"
```

### 2. Inspect cross-repo status and the attention queue in your terminal

```bash
atb workspace status
atb workspace status --file ~/.config/atb/workspace.toml --json
```

`atb workspace status` reads `~/.config/atb/workspace.toml` by default, isolates any missing or unhealthy repo without aborting, prints per-repo counts (`active`, `review`, `todo`, `done` plus `conflicts`, `stale`, `blocked`, `ready` flags), and renders a priority-sorted **Cross-repo attention queue** (`conflict → stale → blocked → ready`).

### 3. Open the Multi-Repo Web Console Command Center

```bash
atb serve --workspace ~/.config/atb/workspace.toml --open
```

- Switch between repositories from the topbar (`?repo=<name>`). For safety, only declared workspace `name` entries are accepted — arbitrary filesystem paths are always rejected over HTTP.
- Click any alert chip or item in the **Cross-repo attention** queue to jump straight to that repository and open the task's detail drawer, inline diff, and batch controls.

---

## Recipe 6 — Daily Team Standups, Safe Archiving & PR CI Hygiene

**Goal**: Keep human teammates updated with a zero-effort morning digest, archive finished task sheets safely so your board stays fast and readable, and validate `.taskboard/**` automatically on every GitHub Pull Request.

### 1. Generate and copy the daily standup digest

```bash
atb standup --format markdown --copy
```

`atb standup` is strictly read-only and packages the last `24h` into GitHub/Slack-ready Markdown:

- **Shipped** (`done` within `--since`, e.g. `12h`, `24h`, `3d`, `7d`, or `YYYY-MM-DD`)
- **Merge-ready** vs. **Blocked** reviews (with exact blocker codes)
- **In progress / Rework** (with stale warnings and latest milestone notes)
- **Up next** (dispatchable `todo` tasks whose `depends` are done) & active **Conflicts**

Filter to one agent, adjust the lookback window, or emit structured JSON for automation:

```bash
atb standup --since 3d --agent claude --lang en --json
```

*(In `atb serve`, press `s` or run `⌘K` → **Open Daily Standup Digest** to switch `12h`/`24h`/`3d`/`7d` windows and copy Markdown in one click.)*

### 2. Clean up merged worktrees and safely archive older finished sheets

Both `atb gc` and `atb archive` are **dry-run by default** and never auto-commit or push:

```bash
# 1. Remove eligible clean, merged worktrees and branches for done/dropped tasks
atb gc
atb gc --apply

# 2. Preview archiving finished sheets while keeping the 20 most recent in .taskboard/tasks/
atb archive --keep-recent 20

# 3. Apply the archive (moves eligible done/dropped sheets into .taskboard/archive/)
atb archive --keep-recent 20 --apply
```

Built-in safety guards automatically skip (with a clear reason) any task that is still active (`todo`/`doing`/`review`/`rework`), still has a leftover worktree or local branch, or is still referenced by an unfinished task's `depends`. Task ID allocation (`atb new`) scans both `.taskboard/tasks/` and `.taskboard/archive/`, so archived IDs are never reused.

Inspect or restore archived sheets at any time:

```bash
atb archive --list
atb archive --restore T001
```

*(You can also preview, archive, and restore visually inside `atb serve` via the **Archive** button or `⌘K` → **Open Archive Manager**.)*

### 3. Enforce PR hygiene with the drop-in GitHub Actions workflow

Copy [`examples/github-actions/taskboard-lint.yml`](../examples/github-actions/taskboard-lint.yml) into your repository:

```bash
mkdir -p .github/workflows
cp examples/github-actions/taskboard-lint.yml .github/workflows/taskboard-lint.yml
git add .github/workflows/taskboard-lint.yml
git commit -m "ci: add agent-taskboard lint and doctor workflow"
```

What you get out of the box:

- **Least privilege (`permissions: contents: read`)**: triggers automatically on `pull_request` changes under `.taskboard/**` plus manual `workflow_dispatch`.
- **Two read-only gates**: runs `atb lint --json` (catches ID mismatches, allow/deny overlaps, missing acceptance criteria, and broken dependencies) and `atb doctor --json` (validates git, config, sheets, archive, hooks, and `.gitignore` hygiene).
- **Rich PR feedback**: emits inline workflow annotations and writes a formatted Markdown report table to `$GITHUB_STEP_SUMMARY`.
- **Easy customization**: pin `ATB_PACKAGE` (for example `agent-taskboard==0.2.0`) or toggle `STRICT_WARNINGS: "true"`, `LINT_ALL_SHEETS: "true"`, and `FAIL_ON_DOCTOR` directly in the workflow's `env:` block.

Run the exact same checks locally before pushing:

```bash
atb lint --json
atb doctor
```

---

## Where to Go Next

- Full command reference and coordinator lifecycle: [Workflow Guide](guide.md) ([中文指南](guide.zh-CN.md))
- HTTP JSON API v1, MCP payloads & CLI `--json` contracts: [JSON API & Contracts](api.md)
- Runnable demo & drop-in config templates: [`examples/README.md`](../examples/README.md)
