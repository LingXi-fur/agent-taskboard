# agent-taskboard (`atb`)

> [中文文档](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.zh-CN.md) · [Workflow Guide](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.md) · Status: pre-alpha, under active development. See [DESIGN.md](https://github.com/LingXi-fur/agent-taskboard/blob/main/DESIGN.md).

Run several AI coding agents (Antigravity, Claude Code, Codex, Gemini CLI, OpenCode, ...) in parallel without losing control: write a task sheet, hand it off in its own git worktree, check scope and tests, catch cross-task conflicts before merging, and review against an acceptance checklist.

```console
$ atb new "Update greeting message" --agent claude --allow "src/app.py" --deny "src/core.py"
$ atb start T001 && atb prompt T001 --lang en | head -n 1
started T001: branch=claude/update-greeting-message
# Task handoff: T001 Update greeting message
$ atb check T001
denied:
  - src/core.py
$ atb status && atb review T001 | head -n 1
T001  doing   claude    Update greeting message  claude/update-greeting-message  +1/-0         2      1     —
# 审查：T001 Update greeting message
```

## Why `atb`?

- **Agents edit files outside their scope** -> `atb check` validates committed and uncommitted diffs against `allow` / `deny` globs and exits non-zero on violations.
- **Two parallel agents edit the same file** -> `atb conflicts` detects overlapping files across active tasks and runs `git merge-tree` (without touching any worktree) to separate real merge conflicts from clean auto-merges.
- **You don't know if tests actually ran before merging** -> `atb check --test` runs the configured test command inside the task's worktree and logs the result; `atb review` compiles scope checks, test runs, diffstat, and acceptance checkboxes into one Markdown review sheet.
- **Rework feedback gets lost in chat history** -> `atb rework` appends review notes to the task sheet's rework section, and `atb prompt` puts that rework section at the very top of the next handoff.

## Installation

Requires **Python 3.11+** and **Git 2.38+** (for `git merge-tree --write-tree`). Zero third-party Python dependencies.

Install directly from GitHub with `pipx`:

```bash
pipx install git+https://github.com/LingXi-fur/agent-taskboard
```

Or install from source (needs network access once to fetch the build dependency `setuptools>=77.0`):

```bash
git clone https://github.com/LingXi-fur/agent-taskboard.git
cd agent-taskboard
pip install -e .
```

Confirm the install with:

```bash
atb --version
```

If you are offline, skip the install and run straight from `src`:

```bash
PYTHONPATH=src python3 -m agent_taskboard --help
```

A shell alias keeps that short:

```bash
alias atb='PYTHONPATH=/path/to/agent-taskboard/src python3 -m agent_taskboard'
```

To see a complete end-to-end demo in a temporary git repository (no changes made to this repo):

```bash
bash examples/walkthrough.sh
```

To preview the static HTML board (supports `--lang zh|en`, defaults to `zh`, and `--stall MIN`, defaults to `120`), generate it in any repository that has task sheets and open the file in a browser:

```bash
atb board --html board.html --lang en --stall 120
```

Then double-click `board.html`, or run `python3 -m http.server` in that
directory and open the printed URL. The board is a single self-contained file
(inline CSS, dark-first, shows `Dirty` / `Idle` columns and highlights stalled tasks) and loads no external resources.

## Task Sheet Format

Tasks live in `.taskboard/tasks/<ID>.md` as a TOML front-matter block (`+++ ... +++`) followed by a Markdown body:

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
- `*` matches within a single path segment (does not cross `/`).
- `**` matches across multiple directory levels.
- `deny` always takes precedence over `allow`.
- An empty `allow` list means no restriction (though `deny` still applies).
- File renames are checked against both the old and new paths.

## Commands

| Command | Description | Status |
|---|---|---|
| `atb init [--json]` | Initialize `.taskboard/` and default `config.toml`; check git version | Implemented |
| `atb new "title" (--agent X \| --like ID) [--allow G] [--deny G] [--add-allow G] [--add-deny G] [--depends ID] [--body @FILE\|-] [--copy-to DIR] [--dry-run] [--no-lint] [--json]` | Create a task sheet; `--body` writes the Markdown body from a UTF-8 file or stdin, `--copy-to DIR` also copies the sheet to `DIR/ATB_TASK_<ID>.md`; `--like ID` copies agent/allow/deny/test and the preamble from another sheet, `--dry-run` prints without writing, and `atb lint` runs on the new sheet unless `--no-lint` | Implemented |
| `atb edit ID [--body @FILE\|-] [--title T] [--agent A] [--add-allow G] [--remove-allow G] [--add-deny G] [--remove-deny G] [--copy-to DIR]` | Edit a sheet's body/title/agent and add/remove allow/deny globs without hand-editing TOML (`done`/`dropped` refused; repeatable options) | Implemented |
| `atb list [--status S] [--json]` / `atb show ID [--json]` | List task sheets / inspect a single task sheet | Implemented |
| `atb start ID [--base REV] [--force] [--json]` | Validate dependencies, create a git worktree, record `base` & `branch` | Implemented |
| `atb prompt ID [--lang zh\|en] [--copy] [--json]` | Generate a full handoff prompt (rework notes first, then scope & body); `--copy` copies it to the clipboard and records a note | Implemented |
| `atb check ID [--test] [--strict] [--isolate-home] [--json]` | Scope-check committed & uncommitted changes; optionally run tests in a throwaway isolated `HOME` | Implemented |
| `atb report ID [--json] [--output FILE]` | Fill-in Markdown report skeleton from the sheet, scope check and last test record | Implemented |
| `atb status [--json] [--stale]` | Show board: status, branch, ahead/behind, files, dirty (uncommitted), violations, idle time, last test, `READY` (`✓` / `✗ blocker`), and target upstream status; stuck `doing` tasks show `⚠` with a reason in the idle column, and `--stale` lists only those | Implemented |
| `atb next [--agent NAME] [--json]` | Read-only triage: tasks awaiting review, in progress, and dispatchable, with per-agent `doing` counts | Implemented |
| `atb conflicts [--json]` | Compare active tasks for file overlap, real `merge-tree` conflicts, and base drift | Implemented |
| `atb review ID [--out FILE] [--lang zh\|en] [--json]` | Generate a Markdown or structured JSON (`ready`/`blockers`) review sheet combining checks, tests, activity & history, doctor hints, diffstat, conflicts, and checklist (flips `doing`/`rework` to `review`) | Implemented |
| `atb review --peer (ID... \| --all-review) [--spec FILE] [--result FILE] [--out FILE] [--lang zh\|en]` | Read-only: bundle several tasks into one self-contained cross-review sheet with `git merge-tree` conflict checks, commit counts, worktree/sheet paths, and focus points extracted from each sheet's acceptance and rules sections (never modifies task sheets) | Implemented |
| `atb rework ID --note "..."` | Set status to `rework` and append notes so `atb prompt` highlights them first | Implemented |
| `atb done ID [--merge] [--clean] [--reviewed FILE \| --force] [--push \| --no-push]` | Verify checks pass, merge with `--no-ff` — refusing tasks that are not ready (the same blockers as `review --json`; `--reviewed FILE` accepts `doing`/`review` when the peer-review verdict file marks the task mergeable and records `reviewed = "FILE#hash"` while still enforcing every other blocker; `--force` lists and ignores them, `require_ready_for_done = false` only warns) — optionally clean up worktree/branch, and push only on `--push` (or `push_after_done = true` unless `--no-push`) | Implemented |
| `atb sync ID [--rebase \| --merge] [--dry-run]` | Bring the target up to date inside the task worktree (default `--rebase`; refuses dirty worktrees, aborts conflicts back to the original state, `--dry-run` predicts them with `git merge-tree`) | Implemented |
| `atb stats [--since YYYY-MM-DD] [--agent NAME] [--json] [--lang zh\|en]` | Per-agent throughput, rework rate, cycle median/P90, review-wait median, and last-test failure rate | Implemented |
| `atb sessions [--since SPEC] [--adapter NAME] [--redact] [--json] [--lang zh\|en]` | Read-only observation of local Antigravity / Claude Code / Codex / Gemini CLI / OpenCode sessions, mapped to tasks by cwd or branch (other tools via the `agent_taskboard.adapters` entry point) | Implemented |
| `atb serve [--port 8766] [--host 127.0.0.1] [--poll SECONDS] [--read-only] [--observe] [--redact]` | Local live console and JSON API v1 (stdlib only, no CDN, fully offline; see `docs/api.md`). `--observe` serves local agent sessions only and works in any directory; `--redact` hides session message summaries | Implemented |
| `atb gc [ID...] [--apply] [--include-unmerged] [--json]` / `atb gc --foreign [--repo PATH] [--target BRANCH] [--ignore-untracked PATTERN]... [--apply]` | Preview or safely clean up leftover worktrees and branches (`git branch -d` only) for `done`/`dropped` tasks; `--foreign` inspects worktrees atb did not create | Implemented |
| `atb doctor [--json]` | One-shot read-only health check: git version, config, task sheets, active worktrees, leftovers, and orphans | Implemented |
| `atb lint [ID ...] [--json]` | Read-only check of task sheets (default: all `todo` sheets) for wrong IDs, missing allow paths, scope gaps, allow/deny overlaps, missing acceptance criteria and dependencies; exits 1 on any `error` | Implemented |
| `atb ci [--repo OWNER/NAME] [--branch NAME] [--limit N] [--json] [--lang zh\|en]` | Read-only CI status via local `gh`: separates real failures from runner-capacity cancellations, superseded and running runs | Implemented |
| `atb log ID [--json] [--verbose]` | Show chronological per-task history: status changes, rework notes, test runs, and merges | Implemented |
| `atb note ID [TEXT] [--by NAME] [--json] [--lang zh\|en]` | Append a short per-task note (`@FILE` reads a UTF-8 file) or list the notes; notes appear in `atb log`'s timeline and the last three in `atb review` | Implemented |
| `atb board --html out.html [--stall MIN] [--lang zh\|en]` | Export a standalone static HTML board with `Dirty`/`Idle`/`Ready` columns (hover shows all blockers), stall highlighting, and zh/en localization (default `zh`) | Implemented |
| `atb dispatch [--json] [--lang zh\|en] [--copy]` | Print a forwarding checklist (project → window/agent → task) for active tasks; `--copy` copies it to the clipboard | Implemented |
| `atb watch [--interval S] [--timeout S] [--stall MIN] [--activity] [--notify] [--notify-on LIST] [--json]` | Block until a task status/commit/new-sheet change, a stall, or an activity change, then print a summary and exit (exit 3 on timeout); `--notify` adds desktop notifications for the events chosen by `--notify-on` (`ready`, `stall`, `activity`; default `ready`) | Implemented |
| `atb export --json [--since YYYY-MM-DD] [--max-days N] [--no-cache]` | Versioned, read-only JSON export of tasks, native agent session ids and token usage for other tools; see `docs/export.md` | Implemented |
| `atb completion zsh\|bash\|fish` | Print a shell completion script with live task-ID completion | Implemented |

### Watching for progress

`atb watch` is meant to sit in a coordinator's terminal: it blocks until
something worth looking at happens, then exits. Add `--stall` to catch agents
that quietly stopped, and `--activity` to notice when they start editing:

```bash
atb watch --stall 30 --activity --timeout 3600
```

- `--stall MINUTES` — alert when a `doing`/`rework` task has had no activity
  (no new commit and no recent uncommitted-file mtime) for MINUTES. Tasks that
  are already stalled when the watch starts are reported immediately, and each
  task is reported at most once per run.
- `--activity` — alert when a task's uncommitted file count changes
  (e.g. `T009 未提交改动 0 → 5`), i.e. the agent just started editing.
- `--json` — emit structured changes (`id`, `kind`, `from`, `to`, `text`), with
  `kind` one of `status`/`commits`/`new_task`/`stall`/`activity`/`branch_deleted`/`branch_rewritten`/`sheet_error`.

## Token budgets (optional)

`.taskboard/config.toml` can cap how many tokens each agent may use. Tokens
only — `atb` has no price table and never reports money:

```toml
[budgets.opencode]
tokens_per_day = 50000000
tokens_per_week = 200000000

[budgets.claude-code]
tokens_per_day = 30000000
```

Both keys are optional; the agent name is the adapter name shown by
`atb sessions` (`antigravity`, `claude-code`, `codex`, `gemini-cli`,
`opencode`). Usage is
attributed to the local day/week (Monday start) of each session's last
activity. `atb stats` prints a "Token budgets" section (✓ ok / ◔ near limit
from 80% / ✗ over budget at 100% / ○ no data), the console shows a budget
panel below the task table, and `/api/v1/overview` exposes `budgets`.
Invalid entries are reported by `atb doctor`.

## Principles

- **Local-only & zero dependencies**: Standard-library Python + `git` CLI. All state lives as plain text under `.taskboard/`.
- **Never pushes by default**: `atb` only pushes the target branch on `atb done --merge --push` (or when `push_after_done = true` in `.taskboard/config.toml`, overrideable with `--no-push`), and never uses `--force`.
- **Never auto-merges**: No implicit merges or destructive `reset --hard`.
- **Agent-agnostic**: `atb` never calls model APIs or modifies your agent tools' files; it only produces handoff prompts and verifies git worktrees.

## Compared to Opening Multiple Terminals

Running several agent sessions in separate terminals works fine for ad-hoc tasks, but you still have to manually create worktrees, repeat scope rules in every prompt, spot out-of-scope edits by eye, discover merge conflicts only when merging, and dig through chat logs for review notes. `atb` turns those manual steps into plain-text task sheets and scriptable CLI checks without getting in the way of whichever coding agent you prefer.
