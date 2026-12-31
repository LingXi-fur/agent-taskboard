# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)

[简体中文](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.zh-CN.md) · [Guide](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md) · [Multi-Agent Cookbook](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.md) · [API](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md)

**Catch overlapping edits while your coding agents are still working.**

Run `atb scan --lines` in a trusted Git repo. It compares registered worktrees, including detached checkouts, and shows which edits touch the same lines. Pick a lead or ask both sides to review. Nothing is sent automatically. No account, task sheet, model key or hook required.

**Zero third-party Python runtime dependencies.** The Python 3.11+ standard library and Git are enough on macOS, Linux, Windows with PowerShell and minimal containers.

| Goal | Start here |
|---|---|
| Set up a project | `atb init --lang en` detects 15+ tech stacks. Plain-docs projects can disable the test gate with `test = ""`. |
| Work without agents | For a human-only board, `sessions = false` skips session scans in board commands and live activity. `ATB_NO_SESSIONS=1` disables scans process-wide, including the HTTP server. |
| Review progress | Use the `atb top` TUI, the Apple Liquid Glass console with `atb serve --open`, or an interactive offline HTML board with `atb board --out board.html`. |
| Connect tools | The generic MCP installer accepts `--config` and `--command`. User locations support XDG and APPDATA. CI emits GitHub PR annotations and SARIF 2.1.0. |

**Lightweight startup** · `atb doctor --perf` reports a budget of `6 / 3 / 3 / 11 / 3 / False`. The first five numbers count package modules for the CLI parser, MCP server, MCP scan, TUI and adapter loader. The last flag means adapter loading leaves `sqlite3` unloaded.

## Scan your worktrees

Install with Python 3.11+, Git 2.38+ and pipx. To try a checked-out branch, use `pipx install .` from the agent-taskboard root. The demo uses five disposable worktrees.

```bash
pipx install git+https://github.com/LingXi-fur/agent-taskboard
atb scan --demo --html sample.html --fail-on never
```

Open `sample.html` and click **Handoff** beside `src/cart.ts`. The checkouts edit base lines 9–12 and 11–14. Only lines **11–12** overlap. Pick a lead and see the draft change.

![Handoff draft for two overlapping edits to the cart](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/handoff.png)

In your own repository, run `atb scan --lines` or narrow the review to one path with `atb scan --file src/cart.ts`.

| In your own repo | What to do next |
|---|---|
| `CONFLICT` | Inspect both commits or resolve the reported unmerged paths. |
| `PENDING` | At least one edit is uncommitted. Agree on who owns that file and scan again after committing. |
| `CLEAN OVERLAP` | Git can combine the committed tips. Test their combined behavior before merging. |
| `INCOMPLETE` | Check for missing worktrees or refs. The scan could not verify everything. |

The report contains branch names and file paths. Use `atb scan --summary` to share counts only.
An incomplete scan exits with code 2, even with `--fail-on never`.
[Scan limits and exit codes](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md#scan-existing-worktrees)

## Try the board with one checkout

```bash
atb serve --demo --open
```

The demo runs in a temporary repository. Open `T003` to inspect an out-of-scope
edit and its conflict with `T004`. Then open `T002` and preview the PR description.
Press Ctrl-C in the terminal to stop the demo.

![Live board with task status and conflict alerts](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-dark-board.png)

<details>
<summary>Watch 15-second walkthrough GIF (drawer diff, runner preview, PR modal, archive &amp; standup)</summary>

![Interactive walkthrough of the live board, inline diff drawer, PR preview, archive manager and daily standup](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/demo-walkthrough.gif)

</details>

- **Web Console** — Press `r` for **Worktree Radar & Handoff Studio**. Inspect overlapping lines, copy a revalidated handoff or preview an unmanaged worktree before **One-Click Adopt**.
- **Health & MCP Setup Studio** (`d`) — Check repository health and eight session adapters, then copy your MCP client configuration.
- **Coordination inbox** — Beside the task count, open the inbox to see what blocks `T008`. Follow its prerequisite to `T002` and preview a brief before copying it.
- **PR checks** — Open `T002` to compare a recovered retry with a separate failed workflow. The demo uses sample data. On a writable board, choose **Read from GitHub** or run `atb ci --pr URL` to inspect the current commit with local `gh`. Checks never poll or rerun automatically.
- **Resource saver** — In an initialized repo, run `atb serve --low-resource --open` to pause automatic session and analytics reads. Tasks, notes and Git conflicts stay live. If the completed count stays still, open **Latest note** to catch up.

Press `/` to search for `@opencode #review`. Press `v` to switch between the list, board and table. Filter the table by creation date. On a phone, swipe between columns and use a card’s move button to see valid actions. Press `?` for shortcuts.

The [console guide](https://github.com/LingXi-fur/agent-taskboard/blob/fd62b22acc2df7d5d7053fbfb997c60eb8160083/docs/console-interactions.md#coordination-inbox) covers dependencies, keyboard moves, local Markdown import and filter undo. Type `> contrast` in the command palette for high contrast. Motion has a separate control and respects the system’s reduced motion setting.

## How it works

One Markdown sheet records each task’s owner, scope and acceptance criteria.
Each agent works on a separate branch. You review the diff, test results and conflicts
before approving a local merge.

![From scoped task sheets to separate Git worktrees, checks and review](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/architecture.svg)

## 30-second quickstart

Start in the main worktree of a trusted repo with at least one commit.
Use your own paths and the ID printed by `atb new`.

Run `atb init --detect` to preview the target, stack and test command without writing files. After setup, use `test = ""` in `.taskboard/config.toml` to disable tests for a docs-only repo. Set `sessions = false` to skip session reads on a human-only board.

```bash
atb init --lang en
atb new "Fix cart totals" --agent codex --allow "src/cart/**" --allow "tests/**"
```

In `.taskboard/tasks/T001.md`, replace a blank item under `## Acceptance` with `- [ ] Two $15 items show a cart total of $30`. Save the sheet before starting the task.

```bash
atb start T001
atb prompt T001 --lang en --copy
```

Check the detected target branch and test command in `.taskboard/config.toml`.
`atb init` recognizes uv + pytest, Vitest, Jest, Gradle, Maven, .NET, RSpec, Elixir and PHPUnit alongside the existing stacks. Use `--test` on first setup to choose a different command.
Paste the prompt into the agent’s session. Have it commit the fix in the
worktree printed by `atb start`. Back on the target branch, run the checks.

```bash
atb check T001 --test
atb review T001 --lang en
```

Read the review and resolve any blockers. Rerun the tests after new commits.
When ready, merge from the main worktree.

```bash
atb done T001 --merge
```

**Never auto-pushes.** The legacy `push_after_done` setting is deprecated and ignored.
Only an explicit `--push` with `atb done --merge` pushes the target branch.

Watch progress with `atb top`. Press `p` to pause or resume automatic checks and
`R` or `Space` to refresh once, even while paused. Between full refreshes,
unchanged board and Git metadata mean no Git processes or screen redraws.

Share an offline snapshot with `atb board --out board.html --lang en`. Open the
file in a browser to search tasks, filter by status, sort columns or switch
themes. The table and conflict summary remain readable with JavaScript off.

For alerts in a terminal, run `atb watch --loop --stall 30`. Between full scans,
unchanged idle polls start zero Git processes. Add `--activity` to check for
uncommitted file count changes every poll. Run `atb doctor --perf` to inspect
dependencies, console size, startup imports, idle polling and peak memory.

`atb doctor`, `atb gc` and `atb export` batch local branch lookups. On Git 2.41+,
`atb export` and `atb scan` also batch commit counts. Before removing a worktree,
`atb gc --apply` checks for new edits and verifies any branch it plans to delete
is still merged into the target.

Built-in session adapters check for local stores before loading their parsers.
`atb sessions --adapter codex` skips plugin discovery and the other seven parsers.
In `atb doctor --perf`, `sqlite3=deferred` means listing adapters left SQLite unloaded.

`atb sessions`, `atb stats` and `atb export` read OpenCode's SQLite store
in read-only mode and reuse message summaries and events per session.
Set `ATB_NO_CACHE=1` to disable the parse cache.

### Already have a worktree?

After `atb init`, use `atb adopt` in place of `new` and `start`.
Preview the suggested scope before registering a linked checkout on its own branch.

```bash
atb adopt ../payments --agent codex --dry-run
atb adopt ../payments --agent codex --allow "src/payments/**" "tests/**"
```

Adoption creates a `doing` sheet and preserves local edits. Continue with the returned ID.
A detached HEAD can be scanned. Check out a local branch before adopting it.

Use `atb conflicts` to check for collisions across board tasks and `atb diff T001` to inspect scope labels.

[Full command guide](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md#command-cheat-sheet) · [Six multi-agent recipes](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.md) · [Examples and CI templates](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md)

## Connect an MCP client

Preview a scan-only connection in the current repo, apply it to `.mcp.json`, or preview removal.

```bash
atb mcp --install claude --scan-only
atb mcp --install claude --scan-only --apply
atb mcp --uninstall claude --scan-only
atb mcp install --client generic --config client.json --command "/path with spaces/atb" --scan-only --dry-run
```

Only `--apply` writes changes. It backs up an existing config before replacing it atomically. To remove the Claude entry, run `atb mcp --uninstall claude --scan-only --apply`.
Claude, Cursor and OpenCode default to project settings. Codex and Antigravity default to user settings. Use `--scope` to select a location, `--target FILE` for a custom path or `--json` to inspect the plan.

For manual setup, copy one of these snippets. Try the demo before granting access to a project.

```bash
atb mcp --demo --print-config codex
atb mcp --scan-only --print-config claude
atb mcp-config --format v2 --read-only
atb mcp --print-config all --read-only
```

OpenCode 2 uses `mcp.servers` by default. For OpenCode 1 use `atb mcp-config --format v1 --read-only`.
Select the bilingual `atb_review_file` prompt with `file=src/cart.ts` and `lang=en` or `lang=zh`.
If your client lacks prompts, ask it directly.

> Check `src/cart.ts` with `atb_scan` and `details=true`. If exactly one overlap has an ID, pass its `file` and `id` as `file` and `finding` to `atb_handoff`. Recheck the edits and show a joint review draft. Scan again if the result is stale.

The CLI parses commands without loading the runner. With `atb mcp --scan-only`,
clients can list tools, resources and prompts before loading the scanner.
Demo and scan-only modes expose just these two read-only tools. Drafts stay unsent.
The full board has **24 tools**. With `--read-only` you get **15 read-only tools**.
Write mode adds **9 write tools**, including `atb_edit`. Clients can run configured tests.
They cannot supply custom test commands, merge into the target or push.

[Tool inputs and resources](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md#native-mcp-server-atb-mcp)

## Optional next steps

### Import an issue or install hooks

With authenticated GitHub CLI access, import an issue and use `atb pr` to draft
a description after review. The import reads the issue and leaves it unchanged.

```bash
atb new --from-issue 42 --agent claude --allow "src/api/**"
```

Use `atb init --hooks` to opt into commit scope checks and a task-worktree push guard.
Review existing hooks first.

For PR checks, copy [`examples/github-action-atb-ci.yml`](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/github-action-atb-ci.yml) into `.github/workflows/`. Set the target branch and prepare any active task branches and worktrees on the runner.
The guard checks repository health and review readiness. It runs `atb lint --format github`
to annotate task sheets and `atb check --all --format github` to flag out-of-scope files.
For a SARIF 2.1.0 report, run `atb check --all --format sarif > atb-check.sarif`.
Both formats preserve the exit code.

### Run an agent from the terminal

Configure a trusted `[runners.<agent>]` command locally. Preview it without writing files,
then start it when ready.

```bash
atb run T002 --dry-run
atb run T002 --start --check
```

Use `atb run T002 --status` or `atb run T002 --tail` from another terminal.
`atb run T002 --cancel` stops the active process group.

For Gemini in Antigravity, run `atb run T002 --preset antigravity --dry-run --json` to read the handoff locally in `prompt_preview`. The text preview shows command metadata only.
Launching it sends the handoff to the model provider through `agy` and may consume quota.

## Local data and safety

The console defaults to `127.0.0.1:8766`. Use `atb serve --read-only` for observers.
Non-loopback bindings disable writes. Anyone with access may still read project data.

Task sheets live under `.taskboard/tasks/`. Inspect test commands, runner templates
and logs before executing code or sharing reports. Worktrees separate files but
provide no security sandbox.

[Security policy](https://github.com/LingXi-fur/agent-taskboard/blob/main/SECURITY.md) · [Contributing](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.md) · [Changelog](https://github.com/LingXi-fur/agent-taskboard/blob/main/CHANGELOG.md) · [MIT license](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)
