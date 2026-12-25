# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-30D158.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)

[简体中文](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.zh-CN.md) · [Guide](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md) · [Multi-Agent Cookbook](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.md) · [API](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md)

**Catch conflicts between parallel AI coding agents before you merge.**

`atb scan` checks the Git worktrees you already have, including detached checkouts.
It shows where commits conflict and where two agents are still editing the same file.
No board setup, hooks, account or model key required.

## Scan your worktrees

With Python 3.11+, Git 2.38+ and [pipx](https://pipx.pypa.io/), run this in a trusted repository.

```bash
pipx install git+https://github.com/LingXi-fur/agent-taskboard
atb scan
```

Example terminal output from a shop with three checkouts

```text
3 worktrees  ·  W1 = main @ ba396bc128
 * W1  main  (storefront)  ↑0 ↓0  0 dirty
   W2  claude/checkout  (checkout)  ↑1 ↓0  1 dirty
   W3  codex/payments  (payments)  ↑1 ↓0  0 dirty
 CONFLICT  W2 ↔ W3  src/routes.ts
 PENDING  W2 ↔ W3  src/cart.ts
Resolve conflicts and scan again after committing.
```

Start with `src/routes.ts`. Git found conflicting commits there.
For `src/cart.ts`, ask the checkout agent to coordinate with payments before committing.
A `CLEAN OVERLAP` means Git can combine the commits. Test the combined behavior too.

**Offline HTML report** · `atb scan --html review.html`

![HTML report showing committed conflicts, pending edits and clean overlaps](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/scan.png)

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

Press `/` to search, `j` or `k` to select a task and Enter to inspect it.
`t` cycles through **3 themes** (Dark / Soft-Light / System Auto).
For high contrast, open the console with `?theme=contrast`. Press `?` for shortcuts.

## How it works

One Markdown sheet records each task’s owner, scope and acceptance criteria.
Each agent works on a separate branch. You review the diff, test results and conflicts
before approving a local merge.

![From scoped task sheets to separate Git worktrees, checks and review](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/architecture.svg)

## 30-second quickstart

Start in the main worktree of a trusted repo with at least one commit.
Use your own paths and the ID printed by `atb new`.

```bash
atb init
atb new "Fix cart totals" --agent codex --allow "src/cart/**" --allow "tests/**"
atb start T001
atb prompt T001 --lang en --copy
```

Check the detected target branch and test command in `.taskboard/config.toml`.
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

### Already have a worktree?

After `atb init`, use `atb adopt` in place of `new` and `start`.
Preview the suggested scope before registering a linked checkout on its own branch.

```bash
atb adopt ../payments --agent codex --dry-run
atb adopt ../payments --agent codex --allow "src/payments/**" "tests/**"
```

Adoption creates a `doing` sheet and preserves local edits. Continue with the returned ID.
A detached HEAD can be scanned. Check out a local branch before adopting it.

## Core commands

| Command | What it does |
|---|---|
| `atb scan` | Check every registered worktree, even without a board. |
| `atb init` | Detect the target branch and test command. |
| `atb new` | Assign an agent and define allowed and denied paths. |
| `atb start` | Create a task branch and worktree. |
| `atb adopt` | Register an existing linked worktree. |
| `atb prompt` | Prepare a handoff for an agent. |
| `atb serve --open` | Open the local board and inspect tasks. |
| `atb conflicts` | Compare branches tracked by the board. |
| `atb diff` | See changes with scope labels. |
| `atb check` | Check scope and optionally run tests. |
| `atb review` | Move work into review and list blockers. |
| `atb done` | Finish a task and optionally merge locally. |

[Full command guide](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md#command-cheat-sheet) · [Six multi-agent recipes](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.md) · [Examples and CI templates](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md)

## Connect an MCP client

Start with `atb mcp --print-config <client> --read-only` in your initialized repo.
Copy the generated snippet into the matching client.

```bash
atb mcp --print-config codex --read-only
atb mcp --print-config opencode --read-only
atb mcp --print-config all --read-only
```

Codex uses TOML. OpenCode uses a local command array under `mcp`.
Claude Code, Cursor and Antigravity have their own generated setup instructions.

- **23 tools** total. Read-only mode exposes **14 read-only tools** including `atb_scan`.
  Removing `--read-only` enables **9 write tools** including `atb_edit`.
- **4 fixed resources** cover status, conflicts, stats and standup.
  Each task adds a resource at `atb://tasks/<ID>`.
- MCP clients can run configured tests in write mode. They cannot supply custom
  test commands, merge into the target or push.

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

### Run an agent from the terminal

Configure a trusted `[runners.<agent>]` command locally. Preview it without writing files,
then start it when ready.

```bash
atb run T002 --dry-run
atb run T002 --start --check
```

Use `atb run T002 --status` or `atb run T002 --tail` from another terminal.
`atb run T002 --cancel` stops the active process group.

## Local data and safety

The console defaults to `127.0.0.1:8766`. Use `atb serve --read-only` for observers.
Non-loopback bindings disable writes. Anyone with access may still read project data.

Task sheets live under `.taskboard/tasks/`. Inspect test commands, runner templates
and logs before executing code or sharing reports. Worktrees separate files but
provide no security sandbox.

[Security policy](https://github.com/LingXi-fur/agent-taskboard/blob/main/SECURITY.md) · [Contributing](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.md) · [Changelog](https://github.com/LingXi-fur/agent-taskboard/blob/main/CHANGELOG.md) · [MIT license](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)
