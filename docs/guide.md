# Multi-agent workflow guide

`atb` (agent-taskboard) is built for one coordinator session managing several AI coding agents in parallel. This guide walks through a coordinator's real day from task creation to post-merge cleanup and history audit.

See also [README.md](../README.md) for installation, [Multi-Agent Cookbook](recipes.md) ([中文](recipes.zh-CN.md)) for 6 copy-pasteable engineering workflows, [guide.zh-CN.md](guide.zh-CN.md) for Chinese, [DESIGN.md](../DESIGN.md) for the data model, and [walkthrough.sh](../examples/walkthrough.sh) for an executable demo.

## Scan existing worktrees

`atb scan [--target REF] [--lang en|zh] [--json] [--summary | --html FILE] [--fail-on conflict|overlap|never]`

Run `atb scan` in any checkout of a trusted repository. No `atb init`, task sheets, hooks, credentials, or running agents are required. The scanner discovers the repository from the current directory and uses each checkout’s own index, ignoring inherited overrides such as `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE`. The command uses Git’s registered checkouts, including detached HEADs and the primary checkout. A second clone or a branch without a checkout is outside that list.

```bash
atb scan
atb scan --target origin/main --lang en
atb scan --summary --json
atb scan --html worktrees.html
atb scan --json --fail-on overlap
```

- `--target REF` selects a local revision. By default, `scan` detects the branch of the primary checkout, including `trunk` or `develop`. Verify the target on the first line. Refresh remote-tracking refs yourself when needed.
- `--lang en|zh` controls terminal text and the initial language of the offline report. `--json` returns a [structured snapshot](api.md#atb-scan---json). `--html FILE` additionally creates a new file. Existing files are never overwritten. Use a location outside the repository if you want to keep its untracked set unchanged.
- To share counts, use `--summary` (with or without `--json`) or select **Copy counts only** in the report. These counts cover the whole scan, regardless of filters. No worktree names, paths, refs or commit IDs are included. **Copy details** includes names and file paths for your current selection. The HTML file contains the entire scan, so `--summary` and `--html` cannot be used together.
- `--share` is an alias for `--summary`.
- `--fail-on conflict` (default) returns 1 for a committed merge conflict or unmerged index entries. `--fail-on overlap` also returns 1 for pending edits and clean overlaps. `--fail-on never` suppresses exit 1. Incomplete checks always return 2. Otherwise the status is 0.
- `CONFLICT` means Git found conflicting commits or the index has unresolved entries. `PENDING` identifies overlapping paths with at least one local change (staged, unstaged or untracked). Coordinate before committing. `CLEAN OVERLAP` means Git can combine those commits, which still need integration tests.

Only committed tips go through pairwise `git merge-tree`. It can create unreferenced Git objects, leaving files, indexes, branches and commits in place. This is a snapshot. Changes made during a scan may require another run. Ignored files, semantic interactions, and the result of merging three or more branches together are outside the check. Review filenames and branches before sharing JSON or HTML.

Already using the board? `atb conflicts` focuses on active sheets. Pending overlaps are advisory in `atb review`, `atb top` and the Web Console. The live console shares Git checks across tabs and watches branch tips, changed paths and repeated saves. After a quiet period, a Git-only change can take a few seconds to appear. Click the live indicator for an immediate read.

### Check a file before editing

```bash
atb scan --demo --html sample.html --fail-on never
atb scan --file src/cart.ts
atb scan --lines --current --html review.html
atb scan --file src/cart.ts --watch 8 --cycles 5 --json
```

`--demo` builds five temporary checkouts, with one real committed conflict, one pending overlap and one clean overlap. It works outside a repository. Open `sample.html` and select **Handoff** beside `src/cart.ts`. Use `--file src/cart.ts` to narrow the sample. A full sample exits 1 by design unless you choose `--fail-on never`. The sample has a fixed target and no task sheets.

`--file PATH` takes an exact repository-relative Git path with forward slashes. It reports checkouts with edits to that file even when you have no changes yet. `--current` limits pair checks to those involving your checkout. Other checkouts still appear in the inventory. A focused check only gates the selected results. Run an unfiltered scan before merging.

`--lines` adds advisory positions. `--file`, `--with-tasks` and `--watch` imply it. Two edits to lines 9–12 and 11–14 share lines 11–12 on the **common ancestor**, even if an insertion moved the current line numbers. An insertion belongs to a gap, including the gap before line 1.

| Hint | Suggested response |
|---|---|
| Overlapping edits | Agree on the shared range before continuing there. |
| Adjacent edits | Check the boundary together. Adjacent edits may still conflict. |
| Matching text edits | Agree on a single submitter. |
| Separate edits | Continue independently and test the combined behavior. |
| Path only | Inspect both versions yourself. No reliable location is available. |

Git's verdict on committed tips always takes precedence. Line hints never change that verdict. The scanner uses up to 80 pair/file comparisons per snapshot, starting with pending changes. Use `--file` for a focused pass if the report shows more. It can fall back to paths for binary files, new, deleted or non-regular files, multiple merge bases, mixed staged and unstaged versions, files over 512 KiB or more than 120 changed ranges per side. Git attributes, filters and diff heuristics can affect positions.

### Draft a handoff

```bash
atb scan --file src/cart.ts --with-tasks
atb scan --file src/cart.ts --with-tasks --handoff ID --owner W2
```

Replace `ID` and `W2` with the finding ID and an eligible worktree from the first scan. Omit `--owner` for joint review. In a plain Git repository omit `--with-tasks` from both commands. Add `--lang zh` for a Chinese draft. For the sample, use `--demo` on both calls. Keep any `--target`, `--current` and task settings the same.

`--with-tasks` prefers the coordinator board configured in the main worktree, even if the linked checkout has a copy. If the main worktree has no board configuration, the scan uses the linked checkout’s own configured board. A unique active task (`doing`, `review` or `rework`) must match the checkout branch. Denied or out-of-scope matches are excluded from the lead choices. A suggestion appears only if both sides match and just one is in scope. If neither task covers the file, pause edits and review the scope together. Only a joint draft is available when the scan permits one. Missing or ambiguous matches never establish ownership. Check branch names and task assignments yourself.

`--handoff` rescans before drafting. Changed evidence, an incomplete scan or an ineligible lead can invalidate the request. Scan again for a fresh ID. Unresolved indexes and uncertain pending positions have no draft. Use the original exit policy, including exit 1 for a successful draft about a confirmed conflict. A draft never sends messages, assigns tasks, runs tests or edits code. The offline report only previews the original snapshot. Recheck before sharing it.

`--watch [SECONDS]` runs in the foreground, waits 2–300 seconds between scans (default 8) and emits the initial result and subsequent changes. `--cycles N` counts scans, including quiet ones. With `--json` each emitted snapshot occupies one line. With `--summary` only changing counts are printed. The last scan sets the exit code. Ctrl-C returns 130. Watch mode cannot write HTML or draft a handoff. `--summary` also excludes `--with-tasks` and `--handoff`.

## Adopt an existing worktree (`atb adopt`)

`atb adopt WORKTREE --agent AGENT [--title TITLE] [--allow GLOB ...] [--deny GLOB ...] [--depends ID ...] [--dry-run] [--lang en|zh] [--json]`

After `atb init`, use adoption instead of `atb new` and `atb start` for work already in progress.
Use an absolute path or a path relative to the repository root. New sheets store board-relative paths with `/` separators when possible. Existing absolute paths and worktrees on other drives still work. Both `scan` and `adopt` set `GIT_NO_LAZY_FETCH=1` for offline inspection.

```bash
atb adopt ../payments --agent codex --dry-run
atb adopt ../payments --agent codex --title "Retry payments" --allow "src/pay/**" "tests/**" --deny "tests/fixtures/**"
```

The preview reads committed changes since the merge base with the target, plus staged, unstaged and untracked files.
If the target is missing it uses HEAD and warns. Check the suggestions carefully. No changes yields `**`,
and large sets may be grouped or capped at 20 patterns. Explicit `--allow` replaces the suggestions.
Repeat `--allow`, `--deny` or `--depends` as needed. The title defaults to the last part of the branch name.

Without `--dry-run`, the command creates a `doing` sheet and records the existing checkout path.
It leaves the branch, index and files in place. Only registered linked worktrees on local branches qualify.
The main checkout, detached HEAD, target branch and any path or branch owned by an active task are refused.
Use `--lang zh` for Chinese output or `--json` for the [plan or receipt](api.md#atb-adopt---json).

## Roles

| Role | Responsibilities |
|---|---|
| Coordinator (main session) | Writes and scopes task sheets, runs `atb start`, forwards `atb prompt` / `atb dispatch`, watches progress, reviews, requests rework, merges, cleans up with `atb gc`, and commits task-sheet state changes. |
| Agent window | Works inside the absolute worktree path from the handoff, obeys `allow` / `deny`, runs the configured tests, commits on its task branch, and reports changed files, test results, branch name, and problems. Never pushes or merges. |

---

## A coordinator's day, step by step

All example outputs below were captured by running the commands in a temporary repository (`demo-repo`, via `examples/walkthrough.sh` and a temporary watch/review verification script).

### 0. Initialize a repository (`atb init`)

Use `atb init --detect` to preview first-run settings and see whether the config already exists. The preview writes no files and accepts `--lang en` or `--lang zh`. Omit `--json`, `--hooks` and `--agent-rules`. With detached HEAD, detection prefers a local branch matching the remote default and works offline.

```bash
atb init
atb init --target main --test "pytest -q" --agent-rules --hooks
atb init --agent-rules CLAUDE.md
```

`atb init --lang en` saves `lang = "en"`. Switch with `atb init --lang zh`. On an existing board, only an explicit `--lang` updates the language. Other settings stay intact. Bilingual commands use `--lang` first, then `ATB_LANG`, then `lang` in `.taskboard/config.toml`. If none selects a language, commands that do not already default to English use English when the first nonempty value of `LC_ALL`, `LC_MESSAGES` and `LANG` is an English locale. Otherwise each command keeps its default. For example, `zh_CN.UTF-8` leaves `atb pr` in English and preserves the traditional mixed-language `status` output. An explicitly empty `ATB_LANG` skips only locale detection.

First setup selects the current branch and warns if a remote default such as `origin/HEAD` names a different branch, even if that branch is missing locally. Create the local branch from its remote counterpart before using it as the target. Override with `--target main` and `--test CMD` on first setup. Afterwards edit `.taskboard/config.toml`. Plain `init` skips stack detection on existing boards. `atb init --json` still reports `detected_stack` and the configured `test`. Manifest reads skip symlinks, pipes and files over 64 KiB.

Use `--agent-rules [FILE]` to update the workflow snippet in `AGENTS.md` or another file. `atb init --agent-rules --hooks` also installs the opt-in `pre-commit` scope guard and `pre-push` protection.

| Project or marker | Detected test command |
|---|---|
| Rust / Go | `cargo test` / `go test ./...` (`go.work` → module patterns) |
| Deno / Bun | `deno test` / `bun run test`, `bun test` |
| Node.js | `npm test`, `pnpm test`, `yarn test` |
| Vitest / Jest | `npx vitest run`, `pnpm exec vitest run`, `yarn vitest run` / `npx jest`, `pnpm exec jest`, `yarn jest` |
| Python · pytest / uv / Poetry / tox | `pytest`, `uv run pytest`, `poetry run pytest`, `tox` |
| Python · unittest | `python3 -m unittest discover -s tests`, `uv run python -m unittest discover -s tests`, `poetry run python -m unittest discover -s tests` |
| Gradle · POSIX / Windows / PATH | `./gradlew test` / `gradlew.bat test` / `gradle test` |
| Maven · POSIX / Windows / PATH | `./mvnw test` / `mvnw.cmd test` / `mvn test` |
| .NET / Swift / Zig | `dotnet test` / `swift test` / `zig build test` |
| CMake / Make | `ctest --output-on-failure` / `make test` |
| Ruby · RSpec / Rake | `bundle exec rspec` / `bundle exec rake test` |
| Elixir | `mix test` |
| PHP · Composer / Pest / PHPUnit | `composer test` / `./vendor/bin/pest` / `./vendor/bin/phpunit` |
| Plain docs or unknown stack | `test = ""` |

POSIX wrappers must be executable. An empty effective command disables the passing-test requirement. Scope and worktree checks remain active, and a sheet can still specify a command. Tests run directly as an argument list. For `&&` or variable assignments use a wrapper script or explicit `sh -c '...'` on POSIX. For output over 1 MiB, the first and last 512 KiB are kept with a truncation notice between them. Cuts preserve complete UTF-8 characters.

### 1. Write task sheets (`atb new`)

```bash
atb new "Update greeting message" --agent claude --allow "src/app.py" --allow "tests/**" --deny "src/core.py"
atb new "Localize greeting" --agent opencode --allow "src/app.py" --allow "tests/**" --deny "src/core.py"
```

Real output:

```text
/tmp/.../demo-repo/.taskboard/tasks/T001.md
/tmp/.../demo-repo/.taskboard/tasks/T002.md
```

`--allow` and `--deny` are repeatable globs (`deny` always wins over `allow`; an empty `allow` list imposes no allow restriction, though `deny` still applies). A pattern ending with `/` (such as `docs/` or `.github/workflows/`) is equivalent to `<dir>/**` and matches files at any depth under that directory, for both `allow` and `deny`. Fill in the `## 验收` / acceptance checkboxes in `.taskboard/tasks/TNNN.md` before starting.

To reuse an existing sheet's setup, pass `--like T046`:

```bash
atb new "Next cleanup" --like T046 --dry-run
atb new "Next cleanup" --like T046 --add-allow "docs/**"
```

`--like` inherits the sample's `agent`, `allow`, `deny` and `test`, plus the body before its first `## ` heading (the preamble), with the sample id replaced by the new id as a whole word. Explicit `--agent`, `--allow` and `--deny` replace the inherited values; `--add-allow` / `--add-deny` append. Status, base, branch, created and depends are never inherited — a new sheet is always `todo` and only takes `--depends` from the command line. `--body` replaces the default `## 背景` / `## 要做的事` / `## 验收` skeleton placed after the preamble. `--dry-run` prints the complete sheet without writing a file or consuming the next id (it still shows the id); `--json` adds a `like` field.

#### Reusable named task templates (`--template` / `--list-templates`)

For recurring task types (bugfixes, docs updates, migrations), define named presets under `[templates.<name>]` in `.taskboard/config.toml` (all keys optional: `agent`, `allow`, `deny`, `test`, `body`):

```toml
[templates.bugfix]
agent = "claude"
allow = ["src/**", "tests/**"]
deny = ["pyproject.toml"]
test = "pytest -q"
body = "## Context\n\nReproduce and fix.\n\n## Acceptance\n\n- [ ] Regression test passes\n"
```

List configured presets or create a sheet from one:

```bash
atb new --list-templates
atb new --list-templates --json
atb new "Fix pagination edge case" --template bugfix
atb new "Fix auth bug" --template bugfix --add-allow "docs/**" --dry-run
```

- `--template NAME` is mutually exclusive with `--like`. Explicit `--agent`, `--allow`, `--deny`, and `--body` override the template; `--add-allow` / `--add-deny` extend it.
- Invalid `[templates.*]` entries never break unrelated commands; `atb new --list-templates` warns about them and `atb doctor` flags them cleanly.
- Templates are also exposed via `GET /api/v1/templates`, `POST /api/v1/tasks` (`template` field), and MCP `atb_new` (`template`).

#### Import directly from a GitHub Issue (`--from-issue` / `--issue-repo`)

Turn an existing GitHub Issue into a scoped task sheet in one read-only command via the local `gh` CLI (`gh issue view`):

```bash
atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**"
atb new --from-issue owner/repo#42 --template bugfix
atb new --from-issue https://github.com/owner/repo/issues/42 --agent codex --dry-run
atb new "Custom task title" --from-issue 42 --issue-repo owner/repo --agent claude
```

- **Accepted formats**: `42`, `#42`, `owner/repo#42`, or `https://github.com/owner/repo/issues/42`. Pass `--issue-repo OWNER/REPO` to target a repository explicitly (or override the repo inferred from the local git remote).
- **Auto-populated task sheet**: If you omit the positional title, `atb new` fills `#<num> <issue title>` automatically. It writes the issue link, labels, and a clean excerpt under `## Context`, extracts unchecked `- [ ] ...` checkboxes (outside code fences, up to 12 deduplicated items) into `## Acceptance`, and records `issue` / `issue_url` in the sheet's TOML front matter (and in `atb new --json`).
- **Strictly read-only & composable**: Only invokes read-only `gh issue view`; combines cleanly with `--template`, `--like`, `--allow`/`--deny`, `--dry-run`, and explicit `--body` (which overrides the generated body while keeping the issue link).
- **Automatic `Closes #N` in `atb pr`**: Because the sheet records `issue` / `issue_url`, running `atb pr <ID>` later automatically emits `Closes #42` (or `Closes owner/repo#42`) in the PR Markdown description and `"closes"` in `--json`.

### 2. Start isolated worktrees (`atb start`)

```bash
atb start T001
atb start T002
```

Real output:

```text
started T001: branch=claude/update-greeting-message
worktree: /tmp/.../demo-repo-tasks/T001
base: 59af091421ef5cc50735a097e5453aa2dc994d25
status -> doing
task sheet updated (/tmp/.../demo-repo/.taskboard/tasks/T001.md); commit it yourself (not auto-committed)
started T002: branch=opencode/localize-greeting
worktree: /tmp/.../demo-repo-tasks/T002
base: 59af091421ef5cc50735a097e5453aa2dc994d25
status -> doing
task sheet updated (/tmp/.../demo-repo/.taskboard/tasks/T002.md); commit it yourself (not auto-committed)
```

`start` only accepts `todo` or `rework`. It validates `depends`, records the baseline commit, creates `worktree_root/<ID>`, and flips the sheet status to `doing` (`rework` reuses the existing worktree and branch). Commit `.taskboard/tasks/` changes on the main branch when convenient so `atb log` records status timestamps cleanly.

Before creating the worktree, `atb start` runs the same lint checks as `atb lint` on the task and prints each issue; by default it only warns and continues. `--strict` refuses to start when lint reports anything, and `--no-lint` skips the check. `atb dispatch` runs the same preflight lint over its active tasks with the same `--strict` / `--no-lint` switches. `--json` output includes a `lint` field (or `null` when skipped).

### 3. Generate and forward handoffs (`atb prompt` / `atb dispatch`)

```bash
atb prompt T001 --lang en
atb prompt T001 --copy
atb dispatch --lang en
atb dispatch --copy
```

This example uses a POSIX path containing a space.

```markdown
## Project: demo-repo

### claude

| ID | Title | Agent | Status | Message |
|---|---|---|---|---|
| T001 | Update greeting message | claude | doing | Run `cd '/tmp/team projects/demo-repo'`, then `atb prompt T001 --lang en` and follow the handoff. Reply in English; do not push or merge when done. |

### opencode

| ID | Title | Agent | Status | Message |
|---|---|---|---|---|
| T002 | Localize greeting | opencode | doing | Run `cd '/tmp/team projects/demo-repo'`, then `atb prompt T002 --lang en` and follow the handoff. Reply in English; do not push or merge when done. |
```

`atb prompt` includes the absolute worktree path, branch, `allow`/`deny` scope, “do not push / do not merge” rules, test command, report format, and task body (hoisting `## 返工` / rework notes to the very top when present). `atb dispatch --lang zh|en` builds a per-window forwarding table for active tasks.

Pass `--copy` to either command to copy the exact output straight to your clipboard and print a one-line confirmation instead (macOS `pbcopy`, Windows `clip.exe` in UTF-16LE / PowerShell `Set-Clipboard`, Linux `wl-copy` → `xclip` → `xsel`, and OSC 52 in interactive SSH sessions). When no clipboard tool is available, `atb` still exits 0, prints the full text as usual, and notifies you on stderr. A successful `atb prompt ID --copy` also appends a timestamped note to the task's notes/history (`atb log ID`).

### 4. Watch progress (`atb watch`, `atb status`, `atb board`)

For a **human-only board**, put `sessions = false` at the top level of `.taskboard/config.toml` or run `ATB_NO_SESSIONS=1 atb status`. The environment also accepts `true`, `yes` and `on`. Status, review, standup, stats and export skip session stores and token collection. Git and task checks still run. `atb sessions --json` returns empty lists and `"disabled": true`.

`sessions = false` also disables live activity collection. The HTTP sessions endpoint can still scan independently. For process-wide suppression including the HTTP server, start it with `ATB_NO_SESSIONS=1 atb serve`. In PowerShell set `$env:ATB_NO_SESSIONS = "1"` before running `atb serve`.

Below 85 columns, `status` shortens the table. In `--stale` mode each task gets a separate line for idle time and any known reason. Use `--json` for full values. Test output uses UTF-8 first, then the local encoding. Linux runners can verify process identity through `/proc` when `/bin/ps` is missing.

While agent windows are working, run the recommended coordinator watcher so you catch both newly started edits and quiet stalls:

```bash
atb watch --stall 30 --activity --notify --timeout 3600
atb watch --loop --stall 30 --notify --notify-on all --lang en
```

For a quiet long-running watcher, use `atb watch --loop --stall 30`. After the
initial scan, each poll compares board and Git metadata. Changes to task sheets,
notes, test records or checked-out branches trigger a scan on that poll. A note
alone does not produce a notification. An unchanged idle poll starts zero Git
processes. A linked worktree needs one extra Git call at startup to verify its
metadata directories.

A full scan checks for unstaged edits after ten polling intervals or 30 seconds,
whichever is longer (five minutes at the default interval). Use `--activity`
for a full scan every poll. A pending `ready` check, a sheet parse failure or
an incomplete fingerprint also forces a scan. At the `--stall` threshold,
the watcher checks current edits before reporting inactivity.

Real outputs captured in a temporary repository when uncommitted edits start (`--activity`) and when an active task goes silent past the threshold (`--stall`):

```text
T001 未提交改动 0 → 2
T001 已 45m 无活动（阈值 30 分钟，未提交 2 个文件）
```

- When a `doing`/`rework` task receives a new commit and its worktree is clean, `atb watch` also emits a `ready` (`可审`) event (once per commit). A newly recorded failing `atb check --test` emits a `test_fail` event.
- `--loop` keeps watching and streaming updates continuously until interrupted (`Ctrl-C`, exit 0) or `--timeout` expires. When combined with `--json`, `--loop` emits compact NDJSON (one flushed JSON object per event batch).
- `--notify` sends a desktop notification in addition to printing (macOS uses `osascript` with title/body passed as `argv` parameters rather than string interpolation; Linux uses `notify-send` and skips if unavailable; Windows prints only). Use `--lang zh|en` (default: `zh`) to localize desktop notifications (e.g. `atb · T055 ready for review` vs `atb · T055 可审`).
- `--notify-on` selects which events send desktop notifications: comma-separated from `ready`, `review`, `stall`, `test_fail`, `activity`, or `all` (default: `ready`).
- `--activity` fires when uncommitted file counts change so you know an agent started editing.
- `--stall 30` fires as soon as a `doing`/`rework` task reaches 30 minutes without a new commit or recent uncommitted-file mtime (tasks already past the threshold at start time are reported immediately, once per run).
- `atb watch` exits 0 on change/alert (or when `--loop` exits after reporting events / on `Ctrl-C`) and 3 on timeout (`--timeout 3600`) with no events.

For an instant snapshot across all tasks or an HTML overview:

```bash
atb status
atb board --html board.html --lang en --stall 120
```

`atb board --out board.html` is equivalent to `atb board --html board.html`.
Open the file offline. Press `/` to search by ID, title, agent, branch or status.
Search treats line breaks and repeated spaces as a single space and matches
equivalent Unicode spellings of accented letters. The shortcut leaves editing,
input method composition and Ctrl/Meta/Alt combinations alone.

Combine a search with a status or **Stalled** filter. Press `Escape` to clear
the search without changing the filter, even with focus on a filter or column
heading. Select a heading twice to reverse the sort. Missing values stay last.
**Theme** cycles through Auto, Dark and Light.

Counts cover the whole snapshot. **Active** includes doing and rework,
**Stalled** counts those idle for at least the threshold, and **Conflicts**
counts real conflict pairs. The table and conflict details work without
JavaScript. Run the command again to refresh the snapshot.

Real `atb status` output (with the `READY` column showing merge readiness and any leading blocker):

```text
main: no upstream
ID    STATUS  AGENT     TITLE              BRANCH                      AHEAD/BEHIND  FILES  DIRTY  VIOL  IDLE  TEST  READY
T001  review  claude    Update greeting    claude/update-greeting      +1/-0         1      0      1     1s    —     ✗ scope_violation
T002  review  opencode  Localize greeting  opencode/localize-greeting  +1/-0         1      0      0     0s    ✓     ✓
todo: 0  doing: 0  review: 2  rework: 0  done: 0  dropped: 0
```

- `READY` is computed for `review` tasks (including `merge-tree` conflict checks against `target` and active-task conflicts): `✓` when merge-ready, `✗ <code>` showing the first blocker otherwise. Non-`review` tasks (`todo`, `doing`, `rework`, `done`, `dropped`) show `—` (`ready: null`).
- In `atb board --html`, the `Ready` / `可合并` column uses the same logic and shows the full `blockers` list on hover in the selected `--lang`.
- `atb status --json` adds `ready` (`true` / `false` / `null`) and `blockers` to each item under `tasks` without changing top-level keys (`tasks`, `summary`).
- **Stuck tasks.** A `doing` task is flagged stale when its latest activity (file/commit activity or the end of its latest mapped agent session) is strictly older than `stale_hours` in `config.toml` (default `3`) and no uncommitted file is still growing. The `IDLE` column then shows `⚠ <idle>`, followed by a reason only when the evidence is unambiguous: `conflict markers in worktree: <file>`, `last session message is an agent question`, or `commits exist but no check --test record`. `atb status --stale` lists only those tasks; `--json` adds `stale`, `stale_reason`, `file_activity_at` and `session_activity_at` to each task.

#### Quick triage (`atb next`)

Once a repository accumulates dozens of `done` tasks, `atb status` becomes long to scan. Use `atb next` (read-only, skips git queries for `done` tasks) to answer the three coordinator questions at a glance:

```bash
atb next
atb next --agent opencode
atb next --json
```

Example output:

```text
待审：
  T049  gemini    prompt/dispatch --copy …  1 提交  1d 前   0 违规
  T047  opencode  gc: preview and clean m…  2 提交  17m 前  0 违规

在做：
  T057  gemini    lint: catch broken task…  未提交 5  空闲 15h
  T050  opencode  status: flag doing task…  0 提交    空闲 38m

可派：
  gemini: 5 在做 · opencode: 5 在做 · zcode: 0 在做
  T048  gemini  Release prep for 0.2.0 …
```

- **待审 (Awaiting review)**: `doing` or `review` tasks that have commits ahead of the target/base and a clean worktree, ordered oldest last-commit first, showing commit count, wait time, and scope violations.
- **在做 (In progress)**: `doing` tasks with no commits yet, or active tasks with uncommitted worktree changes, showing the same idle time as `atb status`'s `IDLE` column.
- **可派 (Dispatchable)**: `todo` tasks whose `depends` are all `done` (sorted by task ID), along with each agent's current `doing` count so you know which window has capacity.
- Each section prints at most 10 rows (or `无` when empty). Pass `--agent NAME` to focus on one agent and `--json` for structured output (`awaiting_review`, `in_progress`, `dispatchable`, `agent_doing`, `counts`).

### 5. Agent reports back: check scope and tests (`atb check` & `atb conflicts`)

```bash
atb check T001
atb check T002 --test
atb conflicts
```

Real outputs:

```text
# atb check T001 (scope violation, exit 1)
ahead: 1
behind: 0
changed files: 2
denied:
  - src/core.py
outside:
  (none)
uncommitted:
  (none)

# atb check T002 --test (exit 0)
ahead: 1
behind: 0
changed files: 2
denied:
  (none)
outside:
  (none)
uncommitted:
  (none)
test: exit 0 in 0.061s

# atb conflicts (exit 1 on real merge conflict)
真实冲突:
  T001 <-> T002: src/app.py
同文件但能自动合并:
  (none)
基线漂移:
  (none)
无法判断:
  (none)
```

Add `--isolate-home` to `atb check --test` to run tests with a throwaway `HOME` and detect files written to `$HOME`.

#### Batch checks and branch sync (`atb check --all` & `atb sync --all`)

When several agents are active at once, verify or sync every active task (`doing`, `review`, `rework`) in one command:

```bash
atb check --all --test --strict --json
atb sync --all --dry-run --json
atb sync --all --rebase
```

- `atb check --all` runs scope checks (and optional `--test` / `--strict`) on active tasks with both `base` and `branch` recorded and exits 1 if any checked task fails.
- `atb sync --all` previews (`--dry-run`) or updates (`--rebase` default, or `--merge`) every active task branch onto `target`, auto-aborting any conflicting branch cleanly without disturbing the others. Both single-task `atb sync ID` and `atb sync --all` accept `--json`.

#### Terminal unified diff with scope badges (`atb diff`)

Inspect a task's changes right in your terminal — with `[ok]`, `[OUTSIDE]`, and `[DENIED]` scope badges on every file (checking both sides of renames):

```bash
atb diff T001                         # full colorized unified diff (committed + uncommitted)
atb diff T001 src/app.py              # narrow diff to one file
atb diff T001 --stat                  # compact diffstat table with scope badges
atb diff T001 --committed --max-lines 200
atb diff T001 --uncommitted --no-color
atb diff T001 --json                  # structured JSON with per-file scope field
```

- `--stat` renders a compact table (`status`, path, `+ins`/`-del`, and `[ok]`/`[OUTSIDE]`/`[DENIED]` badge).
- `--committed` and `--uncommitted` are mutually exclusive filters (by default both are shown).
- `--no-color` disables ANSI color codes (also disabled automatically when stdout is not a TTY or `NO_COLOR` is set).
- `--max-lines N` caps rendered diff lines per file (default: `400`).

#### Report skeleton (`atb report`)

```bash
atb report T001
atb report T001 --json
atb report T001 --output out/T001-report.md
```

`atb report` prints a Markdown skeleton with the task id/title, branch, commits and diffstat, the same allow/deny scope result as `atb check`, the last `check --test` record (command, time, exit status; missing runs say **未运行**, never "passed"), and every acceptance item extracted from the sheet. Each item gets `- [ ] text` with blank `结果：____` / `证据：____` lines, followed by an empty "需要协调者决定的事" section. Extraction rules: any `- [ ]` / `- [x]` checkbox, plus list bullets under a heading containing `验收` or `acceptance`; duplicates keep their first occurrence. With no items it prints a hint instead of inventing any. `--json` returns the same data; `--output FILE` writes it to a file.

### 6. Review and read the "Activity and history" section (`atb review`)

```bash
atb review T001 --lang en
```

Real output (with 2 uncommitted files left in the worktree and a recorded test run):

```markdown
# Review: T001 Update greeting

> **Warning: 2 uncommitted file(s) remain in the worktree; this review covers committed changes only.**

- ID: T001
- Agent: claude
- Status: review
- Branch: claude/update-greeting
- Base: 60be446044211c788c7a098343f5049e27f834f4

## Check results

- Violations (denied): 0
- Violations (outside): 1
- Uncommitted changes: 2

## Last test run

- ✓ passed

## Activity and history

- DIRTY (uncommitted count): 2
- IDLE: 0s
- Rework count: 0
- Last test detail: 2026-11-18 13:39, exit 0 (0.1s)
- Status history:
  - 2026-11-18 13:39  ddf865c  todo -> doing
  - 2026-11-18 13:39  uncommitted  doing -> review
- Doctor issues: none
```

How to read the enriched review sheet:
- **Top uncommitted warning**: appears whenever `uncommitted > 0`, reminding you that `diffstat` and branch commits do not yet include those files in the worktree.
- **`DIRTY` & `IDLE`**: live uncommitted count and time since last commit/uncommitted edit, matching `atb status`.
- **`Rework count`**: how many rework notes have been appended so far (`## 返工`).
- **`Last test detail`**: exact timestamp, exit code, and duration from `.taskboard/runs/<ID>.jsonl`.
- **`Status history`**: up to the latest 10 status transitions recorded for this sheet.
- **`Doctor issues`**: any `doctor` `FAIL` specifically affecting this task (for example, a missing worktree or mismatched worktree branch), without dumping unrelated repo checks.

#### Structured review output (`atb review ID --json`)

Use `--json` when scripts or orchestrators need to decide programmatically whether a task is ready to merge (pass `--out FILE` to save to disk, and `--lang zh|en` to localize `blockers[*].message` while keeping keys fixed; JSON is serialized with `sort_keys=True`). Like the Markdown form, `atb review --json` transitions `doing`/`rework` to `review`.

- **Top-level fields**: `id`, `title`, `agent`, `status`, `branch`, `base`, `scope` (`denied`, `outside`, `uncommitted`), `test` (`result`, `last_run`), `activity` (`dirty`, `idle_seconds`, `rework_count`, `status_history`), `doctor_fails`, `diffstat` (`files` list + `totals`), `conflicts`, `mergeable`, `drift`, `acceptance` (`[{"text", "checked"}]`), `ready` (boolean), `blockers` (`[{"code", "message"}]`).
- **Blocker codes**:

| Code | Meaning |
|---|---|
| `missing_branch` | Task branch or worktree is missing or unreadable |
| `scope_violation` | Committed or uncommitted changes hit `denied` or `outside` paths |
| `uncommitted` | Worktree still has uncommitted changes |
| `test_not_passed` | Tests are configured but the current commit lacks a valid passing record |
| `merge_conflict` | Conflicts with `target` (`merge-tree`) or active tasks (or target ref unreadable) |
| `doctor_fail` | Task-specific `doctor` `FAIL` (e.g. missing worktree or wrong branch) |

Example — filter merge-ready tasks with `jq`:

```bash
# Quick scan across status --json
atb status --json | jq -r '.tasks[] | select(.ready == true) | .id'

# Or confirm a single task via review --json (note: flips doing/rework -> review)
atb review T002 --json | jq -r 'select(.ready) | .id'
```

#### Cross-review several tasks (`atb review --peer`)

When another agent window should review a batch of tasks, bundle them into one self-contained sheet instead of forwarding several reviews:

```bash
atb review --peer T052 T053 --spec docs/review-rules.md --result reviews/R7.md --out R7-sheet.md
atb review --peer --all-review --lang en
```

- `--peer` is read-only: it never changes task status or sheets. For each task it lists the branch, commit count, worktree and sheet paths, `git merge-tree` conflict checks against `target`, and focus points extracted from the sheet's acceptance and rules sections.
- `--all-review` (only with `--peer`, not combined with IDs) selects every task shown under "Awaiting review" in `atb next`: `doing` or `review`, at least one commit ahead of the target, and a clean worktree.
- `--json` is not supported with `--peer`; `--out FILE` writes the sheet to a file.
- `--spec FILE` names a review-rules file the reviewer should read first; `--result FILE` names where the reviewer should write the verdicts (use that file with `atb done --reviewed`, below).

#### Generate a pull or merge request description (`atb pr`)

`atb pr` builds a strictly read-only, evidence-backed PR Markdown description from the task's commits, structured diffstat, scope verdict, latest recorded test run, `git merge-tree` check, working-tree cleanliness, acceptance checklist, and optional progress notes:

```bash
atb pr T002
atb pr T002 --lang zh --copy
atb pr T002 --out pr-body.md --no-notes
atb pr T002 --json
```

- `atb pr` only prints suggestions. Its text output uses the push URL to suggest `gh pr create` for GitHub, `glab mr create` for GitLab or `git push` for Gitea, Forgejo and Bitbucket. Local-only repositories get setup guidance. GitHub and GitLab suggestions use the upstream base branch when configured. JSON retains the local target in the legacy `gh_command` field.
- **Public-safe summary**: Internal `## 返工` / `## Rework` sections are automatically stripped so coordinator rework chatter never leaks into public PR descriptions.
- **Automatic GitHub Issue closing (`Closes #N`)**: When a task sheet links a GitHub issue (created via `atb new --from-issue` or containing `issue` / `issue_url` in its TOML header), `atb pr` automatically emits `Closes #42` (or `Closes owner/repo#42`) in the Markdown body and populates `"closes"` in `--json`.
- **Prominent blocker warning**: When the branch is not merge-ready (`ready: false`), `atb pr` prepends a GitHub `> [!WARNING]` callout listing every blocker code and message.
- Flags: `--lang en|zh` (default: `en`), `--copy` (clipboard), `--out FILE` (write Markdown file), `--no-notes` (omit collapsible progress notes), and `--json`.
- Also available via `GET /api/v1/tasks/{id}/pr?lang=en|zh`, the Web Console frosted Liquid Glass **PR Description Preview modal** (click `PR description` or press `p` inside the Task Detail Drawer — live `Ready`/`Needs attention` badge, optional `Closes #N` pill, live EN/中文 toggle, blocker summary, copyable suggested PR title, full scrollable Markdown preview, copyable `gh pr create` command bar, and one-click `Copy Markdown` + `Copy gh command` buttons; strictly read-only), and MCP tool `atb_pr`.

### 7. Request rework or finish & merge (`atb rework` / `atb done`)

```bash
# Needs fixes
atb rework T001 --note "Revert changes to src/core.py and resolve conflict in src/app.py."

# Ready to merge
atb done T002 --merge
# Or merge, clean up worktree/branch, and push target branch
atb done T002 --merge --clean --push
```

Real output:

```text
rework T001: note appended
merged 'opencode/localize-greeting' into main with --no-ff
marked T002 done; task sheet updated — commit it yourself (never pushed)
```

Test records include the task commit (`head_sha`) and whether the checkout was dirty. After a new commit or a test run with local edits, rerun `atb check T001 --test` on the clean task branch.

By default `atb done --merge` checks scope, uncommitted changes and, when tests are enabled, passing evidence for the current task commit. Use `--clean` with `--merge` to remove the worktree and branch after merging. Merges stay local (`--no-push`). Legacy `push_after_done` is deprecated and ignored, even when true. With explicit `--push`, incomplete or ambiguous tracking settings and remotes without exactly one push URL are rejected before merging.

Local `develop` tracking `upstream/trunk` pushes to `trunk` on `upstream`. Without tracking, `atb` uses the local branch name on `origin` or the sole remote. A configured `branch.<target>.pushRemote` overrides the remote, followed in priority by `remote.pushDefault`. The push uses the verified merge commit and disables automatic tag following. A rejected push leaves the local merge intact. If the local target moves during a successful push, `atb` reports the published commit and leaves the task and worktree in place.

### 8. Clean up leftover worktrees and branches (`atb gc`)

Tasks merged without `--clean`, merged manually, or marked `dropped` leave worktrees and local branches behind. `atb gc` inspects `done` and `dropped` tasks only (`todo` / `doing` / `review` / `rework` are never touched).

```bash
atb gc            # dry-run preview first (default)
atb gc --apply    # remove eligible clean & merged items
```

Real output:

```text
T002 [done] -> remove: ready to remove worktree and branch (worktree=/tmp/.../demo-repo-tasks/T002, branch=opencode/localize-greeting)
dry-run only; re-run with --apply to remove eligible items

T002 [done] removed worktree and branch (worktree=/tmp/.../demo-repo-tasks/T002, branch=opencode/localize-greeting)
removed 1, skipped 0, failed 0
```

- **Dry-run by default**: `atb gc` only prints planned actions (`remove`, `skip: dirty`, `skip: unmerged`, `skip: missing`).
- **Never force-deletes branches**: `atb gc --apply` calls `git worktree remove` (refuses dirty worktrees) and `git branch -d` (never `-D`). For `dropped` tasks with unmerged commits, `--include-unmerged` still keeps the branch and only removes a clean worktree so unmerged work cannot be lost silently.

#### Foreign worktrees (`atb gc --foreign`)

Agents and sub-agents also create worktrees that no task sheet manages. `--foreign` inspects every worktree not managed by `.taskboard/` task sheets, including repositories without `.taskboard/`:

```bash
atb gc --foreign --repo /path/to/repo --target main
atb gc --foreign --repo /path/to/repo --ignore-untracked 'ui/world/node_modules' --apply
```

- `--repo` defaults to the current repository; `--target` defaults to the repository's default branch (remote HEAD, then `main`/`master`, then the main worktree's branch).
- Each worktree gets one fixed classification: `merged`, `unmerged`, `tracked_dirty`, `untracked`, `locked`, `detached`, `prunable`, `main`, or `current`.
- A worktree is removable only when its branch is an ancestor of the target, no tracked file is modified, every untracked path matches an `--ignore-untracked` pattern (repeatable glob or directory prefix), and it is not locked. The main worktree and the worktree you run from are never removed.
- Default is preview only; `--apply` uses `git worktree remove` (never `--force`) and `git branch -d` (never `-D`). Unmerged branches are never deleted. Ignored untracked paths are deleted first because `git worktree remove` refuses any untracked file; tracked files are never touched.
- `--json` reports `mode`, `repo`, `target`, `ignore_untracked`, `worktrees` (classification, action, reason, tracked/untracked counts, lock/detached/prunable flags) and `summary` (total, removable, per-classification counts). `--include-unmerged` and task ids are rejected in this mode.

### 9. One-shot environment health check (`atb doctor`)

```bash
atb doctor
```

Run `atb doctor --perf` for a read-only runtime audit or `atb doctor --perf --json`
for the `runtime_budget` object. It reports runtime dependencies, raw and gzip
sizes for five console assets, active backdrop filters, idle animations, startup
module counts and timings, the idle fingerprint and peak process RSS where available.
A single isolated Python process measures each entry point with fresh package
imports and a five-second timeout. Unavailable measurements leave the health
status and exit code unchanged. The default command and Web API skip this audit.

On the `Lazy imports` line, `adapters` counts internal modules imported to list
adapters. `sqlite3=deferred` means that step left SQLite unloaded. The corresponding
fields under `runtime_budget.startup_modules` are `adapters_load` and `sqlite3_loaded`
(`null` if unavailable). Built-ins check store paths before loading parsers.
Selecting a built-in with `atb sessions --adapter codex` also skips plugin discovery.

`atb doctor`, `atb gc` and `atb export` batch local branch lookups. If a name
differs only in case, Git checks that spelling directly. A branch name that
cannot be decoded as UTF-8 invalidates the batch and triggers individual checks.

GC checks merged branches in one query. A local target branch takes precedence
over a tag with the same name. Each worktree still needs its own status check.
Before removal, `atb gc --apply` checks for new edits and verifies that any
branch slated for deletion is still merged. For foreign worktrees these checks
also precede deletion of files allowed by `--ignore-untracked`.

On Git 2.41+, `atb export` and `atb scan` batch ahead and behind counts. Older
versions count individually. Export shares one target lookup across active
tasks and rechecks the task tip if a diff or count fails. Scan counts detached
or moved tips individually and reuses merge bases only for the same ordered
pair of commits.

Real output (before running `atb gc --apply` in the walkthrough):

```text
OK    git: git 2.54 (>= 2.38)
OK    config: config loaded (target=main, worktree_root=/tmp/.../demo-repo-tasks)
OK    sheets: 2 task sheet(s) valid
OK    active: all 1 active task(s) healthy
WARN  leftovers: 1 done/dropped task(s) still have worktree or branch: T002 (hint: run: atb gc)
OK    orphans: no orphan worktrees under /tmp/.../demo-repo-tasks
```

`atb doctor` is strictly read-only and checks git ≥ 2.38, config & writability, task-sheet parsing/dependencies, active worktrees/branches, `done`/`dropped` leftovers (reusing `gc`), orphan worktrees, `.gitignore` safety (including `.taskboard/agent-runs/` hygiene when runner logs or `[runners.*]` exist), `.taskboard/archive/` directory integrity & archived sheet count, `[budgets.*]` and `[templates.*]` config validation, configured `[runners.<agent>]` diagnostics (validating command syntax, placeholders, and quoting as `WARN` with hint, and checking executable availability on `PATH` read-only via `shutil.which` — `OK` when all binaries are present, `INFO` when missing on `PATH` so CI / `--demo` stay 0-warn/0-fail, and skipped silently when no runners are configured), optional git hooks (`atb hooks`), and local session adapters. It exits 1 when any check is `FAIL`, and 0 otherwise.

### 10. Trace chronological task history (`atb log`)

Even after `atb gc --apply` has deleted the task branch and worktree, `atb log` reconstructs the full timeline:

```bash
atb log T002
```

Real output:

```text
T002 Localize greeting [done]
2026-11-18 13:29  4e2baf9  todo → doing
2026-11-18 13:29  测试 exit 0（0.1s）
2026-11-18 13:29  2192ef1  doing → review
2026-11-18 13:29  e7d5acc  review → done
2026-11-18 13:29  已合并（621ccb1）
返工记录：0 条
```

Pass `--verbose` to also print the last 5 lines of each recorded test run output, or `--json` for structured history events.

#### Per-task notes (`atb note`)

Agents and the coordinator can leave short status lines on a task without editing its sheet:

```bash
atb note T002 "tests green, waiting for review"
atb note T002 @status.md --by coordinator
atb note T002              # list notes
atb note T002 --json --lang en
```

Notes are stored under the board root in `.taskboard/notes/<ID>.jsonl`. A configured coordinator board in the main worktree takes precedence for all linked checkouts. If the main worktree has no board configuration, a standalone linked board keeps its own notes. `--by` sets the author (default: the sheet's `agent`); `@FILE` reads the text from a UTF-8 file. Notes show up in `atb log`'s timeline and the last three appear in `atb review`.

### 11. Check whether CI is really red (`atb ci`)

GitHub Actions "CI failed" emails are often noise from hosted runner capacity shortages (for example, macOS jobs cancelled before acquiring a runner) or superseded runs rather than real regressions. `atb ci` is strictly read-only: it queries recent runs on the default branch via the local `gh` CLI (or another repository with `--repo OWNER/NAME`) and classifies each run into `ok`, `real-failure`, `runner-capacity`, `superseded`, `running`, or `unknown`.

```bash
atb ci --limit 10 --lang en
atb ci --repo LingXi-fur/tokens --limit 10 --json
```

Real output:

```text
main: green
TIME              WORKFLOW                    BRANCH  EVENT         CONCLUSION  CLASS
2026-12-10 06:08  CI Retry (Runner Capacity)  main    workflow_run  skipped     ok
2026-12-10 05:54  CI                          main    push          success     ok
2026-12-09 20:33  CI Retry (Runner Capacity)  main    workflow_run  skipped     ok
2026-12-09 20:26  CI Retry (Runner Capacity)  main    workflow_run  success     ok
2026-12-09 20:11  CI                          main    push          success     ok (rerun ×1, first: runner-capacity)
2026-12-09 20:03  CI Retry (Runner Capacity)  main    workflow_run  success     ok
2026-12-09 19:55  CI                          main    push          failure     real-failure [test (windows-latest, 3.13) / Run unit tests (TZ=UTC)]
2026-12-09 19:12  CI                          main    push          failure     runner-capacity
2026-12-09 18:54  CI                          main    push          failure     runner-capacity
2026-12-09 18:15  CI                          main    push          success     ok
```

- **Top summary line**: summarizes the default branch (`main: green`, `main: red (real failure)`, or `main: red (runner capacity only)`) from the latest run of each workflow.
- **Reruns**: runs with multiple attempts show the final classification plus `(rerun ×N, first: <category>)` so you can immediately tell whether an earlier failure email was just runner capacity.
- **Mixed failures**: if any job/step genuinely failed alongside runner-capacity cancellations, the run is always classified as `real-failure` and lists up to 3 failing `job / step` pairs.
- **Error handling**: missing `gh`, unauthenticated `gh`, offline network, or running outside a git repo without `--repo` exits 2 with a concise message and no traceback.

#### Inspect a PR commit

Use a full github.com URL with a local `gh` account that can read the PR and its Actions.

```bash
atb ci --pr https://github.com/OWNER/REPO/pull/42 --lang en
atb ci --pr https://github.com/OWNER/REPO/pull/42 --limit 5 --json
```

Each row is one workflow run on the PR head SHA. Multiple attempts of that run share a row. Another event on the same commit can produce a separate run. A successful retry does not erase a different workflow's failure. Open the run to verify job details. This view does not evaluate branch protection, external checks, test merge commits or approvals.

The default is 10 runs, with a range of 1–20. The reader looks up job history for at most two runs. Failures come first, followed by retries. Spare slots go to single-attempt cancellations, which can still contain failed jobs. The run remains cancelled and any visible failure is called out separately. A limited history or an empty list is not evidence of a pass. The final PR read checks that the head and state still match. Use `--pr` separately from `--repo` and `--branch`.

In a task sheet, optional `pr_url` and `review_head` (40 lowercase hex digits) in the TOML header identify a review. The [console](console-interactions.md#checking-a-pull-request) can also look up a URL without saving it. The query makes no edits and never reruns a workflow.

---

## State machine

This is the behavior in the current `main` implementation (`cmd_start`, `cmd_review`, `cmd_rework`, `cmd_done`; statuses in `sheet.py`, active statuses in `checks.py`):

```mermaid
stateDiagram-v2
    [*] --> todo: atb new
    todo --> doing: atb start
    rework --> doing: atb start
    doing --> review: atb review
    rework --> review: atb review
    doing --> rework: atb rework
    review --> rework: atb rework
    rework --> rework: atb rework
    review --> done: atb done
    doing --> done: atb done --force
    todo --> dropped: manual status edit
    doing --> dropped: manual status edit
    review --> dropped: manual status edit
    rework --> dropped: manual status edit
    done --> [*]
    dropped --> [*]
```

Notes:

- `atb check` and `atb prompt` do not change status.
- `atb review` changes `doing` or `rework` to `review`.
- `dropped` is a valid sheet status (`status = "dropped"` edited manually when a task is abandoned).
- `done --merge` and `done --clean` require: main worktree, target branch checked out, no overlapping uncommitted files, and, when a test command is configured, a passing record for the current commit.

## Command cheat sheet

| Command | Use |
|---|---|
| `atb scan [--target REF] [--lang en\|zh] [--json] [--summary \| --html FILE] [--fail-on conflict\|overlap\|never]` | Inspect registered worktrees without initialization. |
| `atb init [--lang en\|zh] [--target B] [--test CMD] [--agent-rules [FILE]] [--hooks] [--json]` | Create `.taskboard/` with auto-detected branch/test command; optionally write `AGENTS.md`/`CLAUDE.md` rules and install worktree-aware git hooks (`--hooks`). |
| `atb new ["title"] (--agent X \| --like ID \| --template NAME \| --list-templates) [--from-issue REF] [--issue-repo OWNER/REPO] [--allow G]... [--deny G]... [--add-allow G]... [--add-deny G]... [--depends ID]... [--body @FILE\|-] [--copy-to DIR] [--dry-run] [--no-lint] [--json]` | Create a task sheet in `todo` (or list `[templates.<name>]` presets with `--list-templates`); `--from-issue REF` (`42`, `#42`, `owner/repo#42`, or GitHub issue URL, with optional `--issue-repo OWNER/REPO`) imports title, context link, and `- [ ]` acceptance checkboxes read-only via `gh` and records `issue`/`issue_url` for automatic `Closes #N` in `atb pr`; `--like ID` or `--template NAME` (mutually exclusive) prefill agent/allow/deny/test/body (`--add-allow`/`--add-deny` extend, `--allow`/`--deny` replace), `--dry-run` prints without writing; `--body` writes the Markdown body from a UTF-8 file or stdin, `--copy-to DIR` also copies the sheet to `DIR/ATB_TASK_<ID>.md`. Runs `atb lint` automatically unless `--no-lint` is passed. |
| `atb adopt WORKTREE --agent AGENT [--title TITLE] [--allow GLOB ...] [--deny GLOB ...] [--depends ID ...] [--dry-run] [--lang en\|zh] [--json]` | Preview or register an existing linked worktree. |
| `atb edit ID [--body @FILE\|-] [--title T] [--agent A] [--add-allow G] [--remove-allow G] [--add-deny G] [--remove-deny G] [--copy-to DIR]` | Edit a sheet without hand-editing TOML (repeatable add/remove options). |
| `atb list [--status S] [--json]` / `atb show ID [--json]` | Inspect sheets. |
| `atb start ID [--base REV] [--force] [--strict \| --no-lint] [--json]` | Open/reuse the worktree and set `doing`. |
| `atb prompt ID [--lang zh\|en] [--copy] [--json]` | Print the complete handoff (with a "run atb sync first" line when the branch is behind); `--copy` copies it to the clipboard and records a note in task history. |
| `atb dispatch [--json] [--lang zh\|en] [--copy] [--strict \| --no-lint]` | Print a per-window forwarding checklist (`--copy` copies it to the clipboard). |
| `atb watch [--interval S] [--timeout S] [--stall MIN] [--activity] [--loop] [--notify] [--notify-on LIST] [--lang zh\|en] [--json]` | Wait for status/commits/ready/test_fail/new-task changes, stalls, or activity changes (`--loop` streams continuously and emits NDJSON with `--json`); optional localized desktop notifications (`--notify-on`: `ready`, `review`, `stall`, `test_fail`, `activity`, or `all`; default `ready`). |
| `atb check (ID \| --all) [--test] [--strict] [--isolate-home] [--format FORMAT] [--json]` | Scope check one task or `--all` active tasks; optionally run tests (isolated `HOME` option). |
| `atb diff ID [FILE] [--stat] [--committed \| --uncommitted] [--no-color] [--max-lines N] [--json]` | Show colorized terminal unified diff or `--stat` diffstat table with `[ok]` / `[OUTSIDE]` / `[DENIED]` scope badges. |
| `atb pr ID [--lang en\|zh] [--copy] [--out FILE] [--no-notes] [--json]` | Read-only PR Markdown description (strips internal rework notes, auto-emits `Closes #N` for issue-linked sheets, warns on blockers, suggests a command for your host and never pushes). |
| `atb hooks (install \| uninstall \| status \| run [pre-commit\|pre-push]) [--pre-commit-only] [--no-push-guard] [--append \| --force] [--json]` | Opt-in worktree-aware git `pre-commit` scope guard and `pre-push` protection (instant no-op on main worktree). |
| `atb report ID [--json] [--output FILE]` | Fill-in Markdown report skeleton from the sheet, check scope and last test record. |
| `atb status [--json] [--stale]` | Board metrics, `DIRTY`, `IDLE` (with `⚠` and a reason for stuck `doing` tasks), last test, `READY` (`ready`/`blockers`), upstream state, and a `sync` suggestion for the first three tasks behind target; `--stale` lists only stuck tasks. |
| `atb top [--interval SECONDS] [--lang en\|zh] [--once] [--stale-only] [--no-color]` | Pure-stdlib live interactive terminal dashboard (strictly read-only; keyboard navigation `↑/↓`/`j/k`, `d`/`Enter` task detail inspector with scopes/depends/issue/test/blockers/notes, `u` live 24h daily standup overlay, `s` stale-only, `r` Worktree Radar, `p` pause/resume, `R`/`Space` refresh once, `l` zh/en, `?` help, `Esc` close overlay, `q`/`Ctrl-C` quit; single-frame snapshot with `--once` or non-TTY). |
| `atb next [--agent NAME] [--json]` | Read-only triage: awaiting review, in progress, and dispatchable tasks with per-agent `doing` counts. |
| `atb standup [--since SPEC] [--agent NAME] [--lang en\|zh] [--format text\|markdown] [--copy] [--json]` | Strictly read-only daily multi-agent standup digest (shipped in `--since`, merge-ready reviews, blocked reviews, in-progress/rework with stale warnings & latest notes, dispatchable `todo`, and cross-task conflicts) as terminal text, GitHub/Slack Markdown (`--format markdown`, `--copy`), or JSON. |
| `atb conflicts [--json]` | File overlap, merge-tree conflicts, and drift. |
| `atb review ID [--out FILE] [--lang zh\|en] [--json]` | Build an enriched review sheet or structured JSON (`ready`/`blockers`); flips `doing`/`rework` to `review`. |
| `atb review --peer (ID... \| --all-review) [--spec FILE] [--result FILE] [--out FILE] [--lang zh\|en]` | Read-only cross-review sheet bundling several tasks (merge-tree checks, commit counts, paths, acceptance/rules focus points); never changes status. |
| `atb rework ID --note TEXT` (or `@file`) | Send back and append rework notes. |
| `atb done ID [--merge] [--clean] [--reviewed FILE \| --force] [--push \| --no-push]` | Verify and finish; `--merge` refuses not-ready tasks (same blockers as `review --json`) unless `--force` or `require_ready_for_done = false`; `--reviewed FILE` accepts `doing`/`review` when the peer-review verdict marks the task mergeable (other blockers still enforced); optional cleanup and non-forced push. |
| `atb sync (ID \| --all) [--rebase \| --merge] [--dry-run] [--json]` | Bring the target up to date inside one or `--all` active task worktrees (default `--rebase`; refuses dirty worktrees, aborts conflicts back to the original state, predicts them with `--dry-run`). |
| `atb run ID [--cmd TEMPLATE \| --preset NAME] [--start] [--check] [--lang zh\|en] [--timeout SECONDS] [--dry-run] [--json]` | Opt-in headless agent runner inside the task worktree (logs to `.taskboard/agent-runs/`, optional auto `check --test`). |
| `atb run ID (--status \| --tail \| --cancel) [--json]` | Inspect or cancel a run. Use `atb run --list-presets [--json]` for templates. |
| `atb mcp [--repo PATH \| --demo] [--scan-only] [--read-only] [--print-config [CLIENT]]` | Print client settings or start a stdio server. Optionally expose only the two worktree tools. |
| `atb mcp (--install CLIENT \| --uninstall CLIENT) [--scope project\|user] [--target FILE] [--apply] [--json]` | Preview or apply a client configuration change. |
| `atb mcp-config [--format v1\|v2] [--repo PATH \| --demo] [--read-only] [--scan-only]` | Print an OpenCode client configuration (default v2). |
| `atb stats [--since YYYY-MM-DD] [--agent NAME] [--json] [--lang zh\|en]` | Per-agent throughput, rework rate, cycle times and test health. |
| `atb sessions [--since SPEC] [--adapter NAME] [--redact] [--json] [--lang zh\|en]` | Read-only view of local Antigravity / Claude Code / Cline & Roo Code / Codex / Cursor / Gemini CLI / OpenCode / Windsurf sessions, mapped to tasks. |
| `atb gc [ID...] [--apply] [--include-unmerged] [--json]` / `atb gc --foreign [--repo PATH] [--target BRANCH] [--ignore-untracked PATTERN]... [--apply]` | Preview or safely clean up leftover worktrees and branches for `done`/`dropped` tasks; `--foreign` inspects worktrees atb did not create. |
| `atb archive [ID ...] [--before DATE] [--older-than DAYS] [--keep-recent N] [--apply] [--list] [--restore ID] [--lang en\|zh] [--json]` | Dry-run by default: safely move eligible `done`/`dropped` sheets from `.taskboard/tasks/` into `.taskboard/archive/`, list archived sheets (`--list`), or restore one (`--restore ID`). |
| `atb workspace (init [DIR ...] [--out FILE] [--max-depth N] [--force] \| status [--file FILE]) [--lang en\|zh] [--json]` | Auto-discover initialized repos into `workspace.toml` (`init`) and display a cross-repo summary table plus priority-sorted attention queue (`status`). |
| `atb doctor [--perf] [--json]` | One-shot read-only environment and board health check (including templates, configured `[runners.*]` validation & `PATH` availability, git hooks, `.taskboard/agent-runs/` `.gitignore` hygiene, `.taskboard/archive/` integrity, and one line per session adapter). |
| `atb lint [ID ...] [--format FORMAT] [--json]` | Read-only check of task sheets (default: all `todo` sheets) for wrong IDs, missing allow paths, scope gaps, allow/deny overlaps, missing acceptance criteria, missing dependencies, and empty allow lists. Exits 1 on any `error`, 0 otherwise. |
| `atb log ID [--json] [--verbose]` | Chronological status changes, rework notes, test runs, and merges. |
| `atb note ID [TEXT\|@FILE] [--by NAME] [--json] [--lang zh\|en]` | Append a short per-task note, or list notes when TEXT is omitted; shown in `atb log` and (last three) `atb review`. |
| `atb export --json [--since YYYY-MM-DD] [--max-days N] [--no-cache]` | Schema-versioned read-only JSON export of tasks, agent session IDs and token usage (see `docs/export.md`). |
| `atb board (--html FILE \| --out FILE) [--stall MINUTES] [--lang zh\|en]` | Export a standalone static HTML board (default `zh`, stall threshold `120` min). |
| `atb serve [--port 8766] [--host 127.0.0.1] [--poll SECONDS] [--open] [--demo] [--workspace FILE] [--read-only] [--observe] [--redact] [--enable-antigravity] [--low-resource]` | Serve the local interactive console (Liquid Glass topbar with Live SSE pill, guarded Kanban drag-and-drop, `+ New task` GitHub Issue quick-import, Linear/Raycast keyboard navigation `j`/`k`/`Enter`/`a`/`p`/`⌘K`/`/`/`v`/`n`/`s`/`c`/`t`/`?`/`Esc`, read-only frosted Liquid Glass PR Description Preview modal `p`, graceful zero-active/all-done hero card, Archive Manager modal, one-click Check all & Sync preview batch controls, safe in-drawer configured runner preview/launch & live `Running…` status, clickable sanitized GitHub Issue tile, Daily Standup modal via `s` / `⌘K`, inline diff, DAG, upgraded `--demo` showcase, responsive layout) and JSON API v1 (stdlib only, no CDN); `--observe` serves local agent sessions only; `--redact` hides session message summaries. |
| `atb ci --pr URL [--limit N] [--json] [--lang zh\|en]` | Read-only snapshot of GitHub Actions for the PR head SHA. |
| `atb ci [--repo OWNER/NAME] [--branch NAME] [--limit N] [--json] [--lang zh\|en]` | Read-only CI status via local `gh`: distinguishes `real-failure` (up to 3 failing jobs/steps) from `runner-capacity`, `superseded`, `running`, `ok`, and `unknown`, with rerun annotations. |
| `atb completion zsh\|bash\|fish\|powershell` | Print a shell completion script with live task-ID completion, generated dynamically from the CLI parser. |

All commands accept `--help`. Run `atb --version` to check the installed version.

## Sheet bodies, readiness, statistics, sync, sessions and serve

- **Bodies without hand-editing.** `atb new "Fix login" --agent opencode
  --body @task.md` (or `--body -` for stdin) writes the Markdown body in one
  step; bodies are normalized to one blank line after the closing `+++` and a
  single trailing newline. `atb edit T001 --body @new.md --add-allow
  "tests/**" --remove-deny "docs/**" --title "New title"` edits metadata and
  scope without touching the TOML by hand; `done`/`dropped` tasks are
  refused. `--copy-to DIR` (on `new` and `edit`) writes an extra copy to
  `DIR/ATB_TASK_<ID>.md` for editors that only open one directory; the
  directory must already exist.
- **Copy an existing sheet.** `atb new "Fix logout" --like T001` copies
  `agent`, `allow`, `deny`, `test` and the body preamble from T001;
  `--allow`/`--deny` replace the copied lists while `--add-allow`/`--add-deny`
  extend them. `--dry-run` prints the complete sheet without writing it, and
  `--no-lint` skips the automatic `atb lint` run. `init`, `new`, `list`,
  `show` and `start` also accept `--json` for scripting.
- **`done --merge` is gated.** It refuses tasks with blockers, using exactly
  the same evaluation as `review --json` (scope violations, uncommitted
  changes, failing or missing configured tests, merge conflicts, doctor failures).
  An empty effective command (`test = ""`) skips the test gate. `--force` merges anyway and lists what it ignored (it
  still allows finishing a `doing` task, as before). `--reviewed FILE`
  (mutually exclusive with `--force`) takes a peer-review verdict Markdown
  file: when the task's section (e.g. `## T052: …`) has a verdict line such
  as `- **结论**：已小修可合并` or `- **Verdict**: mergeable` (and does not ask
  for rework), a `doing` or `review` task may finish and the sheet records
  `reviewed = "FILE#<post-review commit>"` (just `FILE` when the verdict
  names no post-review commit); every other blocker is still enforced. Set
  `require_ready_for_done = false` in `config.toml` to warn instead of
  refusing.
- **`atb stats`** answers "who should get the next task": per agent it shows
  done/dropped/active counts, the share of tasks with at least one rework,
  the start→done cycle median/P90, the review-wait median, and the failure
  rate of the last recorded test run. Tasks without committed history are
  excluded from the cycle metrics and counted in a footer note.
- **`atb sync T001`** updates a task branch inside its worktree: rebase onto
  the target by default (`--merge` for a merge commit), refusal on uncommitted
  changes, automatic `--abort` back to the original state on conflict with
  the conflicted files listed, and `--dry-run` to predict the outcome with
  `git merge-tree`. When the branch is on a remote the output reminds the
  agent to `git push --force-with-lease` themselves — atb never pushes it.
- **`atb sessions`** observes every installed agent read-only across **8 built-in adapters**: Antigravity (`ATB_ANTIGRAVITY_DIR`), Claude Code (`ATB_CLAUDE_HOME`), Cline & Roo Code (`cline`, reading VS Code/Cursor/Windsurf `User/globalStorage/{saoudrizwan.claude-dev,rooveterinaryinc.roo-cline}/tasks/`, override `ATB_CLINE_HOME`), Codex (`ATB_CODEX_HOME`), Cursor (`ATB_CURSOR_HOME`), Gemini CLI (`ATB_GEMINI_HOME`), OpenCode (`ATB_OPENCODE_HOME`), and Windsurf (`windsurf`, reading `~/.codeium/windsurf/cascade/` and `Windsurf/User/workspaceStorage/*/state.vscdb`, override `ATB_WINDSURF_HOME`), plus third-party tools via the `agent_taskboard.adapters` entry point. Sessions map to tasks by working directory or branch; the rest are free sessions. Big JSONL stores are read head+tail only; SQLite databases (OpenCode, Antigravity, Cursor, Windsurf) are opened strictly read-only (`mode=ro`) so a running app is never disturbed. Antigravity keeps no working directory: its tool-call file paths and the task time window decide which task a segment belongs to. `--redact` hides message summaries entirely.
- **`atb serve`** serves the local console (<http://127.0.0.1:8766>): summary
  strip, per-agent swimlanes for today, task detail with evidence chips, and
  live updates over SSE — pure standard-library Python with vanilla JS/CSS,
  fully offline. Pass `--redact` to hide message summaries (`last_message`) in
  `/api/v1/sessions` (matching `atb sessions --redact`), and when binding
  another interface with `--host`, pass that interface's IP or hostname rather
  than `0.0.0.0` so remote requests match the `Host` allow-list. See
  `docs/api.md` for the JSON API v1 contract.
- **`atb export --json`** prints a schema-versioned, read-only JSON export of
  tasks, their native agent session IDs and token usage for other tools
  (`--json` is required). `--since YYYY-MM-DD` keeps tasks whose last activity
  is on or after that local date, `--max-days N` only scans sessions active in
  the last N days, and `--no-cache` bypasses the parse cache for this export.
  See `docs/export.md` for the schema.
- OpenCode reads messages newest first and looks up text parts only when
  inline text is missing. The local cache stores the last message summary,
  role and any requested events per session. Changes to the database or its
  write-ahead log trigger revalidation. Set `ATB_NO_CACHE=1` to disable cache
  reads and writes across commands.

## Shell completion

`atb completion zsh|bash|fish|powershell` generates completion scripts directly from the live CLI parser, so newly added subcommands and flags are always included automatically.

Task-ID arguments (such as `T047`) are completed live from `.taskboard/tasks/` by reading only task-sheet headers (no git calls, no session scans):

- `atb start <Tab>` completes `todo` tasks only.
- `atb review <Tab>` and `atb done <Tab>` prioritize `review` and `doing` tasks (falling back to all tasks when none match).
- `atb show <Tab>` and `atb log <Tab>` complete all tasks.
- In **zsh** and **fish**, each task ID is shown alongside its title as a description.

### zsh

Either evaluate dynamically in `~/.zshrc` (after `compinit`):

```zsh
autoload -Uz compinit && compinit
eval "$(atb completion zsh)"
```

Or save as `_atb` in a directory on your `$fpath` (re-generate after upgrading `atb`):

```zsh
mkdir -p ~/.zsh/completions
atb completion zsh > ~/.zsh/completions/_atb
# Ensure ~/.zsh/completions is in fpath before compinit in ~/.zshrc:
# fpath=(~/.zsh/completions $fpath)
# autoload -Uz compinit && compinit
```

### bash

Add to `~/.bashrc` (or `~/.bash_profile` on macOS):

```bash
eval "$(atb completion bash)"
```

Or install into the user `bash-completion` directory:

```bash
mkdir -p ~/.local/share/bash-completion/completions
atb completion bash > ~/.local/share/bash-completion/completions/atb
```

### fish

Write directly to Fish's completions directory (loaded automatically in new shells):

```fish
mkdir -p ~/.config/fish/completions
atb completion fish > ~/.config/fish/completions/atb.fish
```

### PowerShell

Save the generated script and dot-source it in PowerShell. Task IDs are matched as literal prefixes.

```powershell
atb completion powershell | Set-Content -Encoding utf8 ./atb-completion.ps1
. ./atb-completion.ps1
```

## Linting task sheets before dispatch (`atb lint`)

A brand-new agent window only sees what is written in its task sheet, so a copy-pasted task ID, missing path in `allow`, or contradictory `deny` rule can stall a run. `atb lint` is a read-only check that catches these issues before you hand off a task:

```bash
atb lint              # check all todo task sheets
atb lint T048 T057    # check specific task sheets (any status)
atb lint --json       # structured JSON output
```

- **Output format**: one line per finding, `<level> <ID> <rule>: <detail>` (`error` or `warn`). When nothing is flagged, it prints `ok: N task(s) checked, 0 error(s), 0 warning(s)`.
- **Exit code**: `1` when at least one `error` is found; `0` when there are only `warn` findings or no findings at all.
- **Automatic check on `atb new`**: `atb new` runs `atb lint` on the newly created sheet and prints any findings to `stderr` without blocking creation (exit code stays `0`). Pass `--no-lint` to disable it.

### Rules

| Rule | Level | What it checks | Example |
|---|---|---|---|
| `id-mismatch` | `error` | `atb start`, `check`, `atb prompt`, `worktree .../ID`, or `cd .../ID` commands in the body reference a different task ID than the sheet's own `id`. | Sheet `T057` has `atb start T056` or `cd .../agent-taskboard-tasks/T056` in its preamble. |
| `allow-missing-path` | `warn` | A non-glob entry in `allow` does not exist in `base` (or `HEAD` when `base` is empty). Suppressed when the body mentions the path together with `新文件` or `新建`. | `allow = ["src/typo.py"]` when `src/typo.py` is not in `HEAD` and not described as a new file. |
| `body-path-not-allowed` | `warn` | Backticked paths listed under `## 规则` / `## Rules` or `只改以下文件` are not allowed by the sheet's `allow`/`deny` scope (evaluated directly with `scope.classify` / `scope.match`, ignoring negated "do not edit" clauses). | `## 规则` lists `` `docs/release.md` `` while `allow = ["src/**"]`. |
| `allow-deny-overlap` | `error` | An `allow` entry is shadowed by `deny` (matched by `scope.match`, or identical pattern). Narrowing a broader `allow` glob with a specific `deny` file (e.g. `allow = ["src/**"]`, `deny = ["src/secret.py"]`) is permitted because `deny` takes precedence. | `allow = ["CHANGELOG.md"]` together with `deny = ["CHANGELOG.md"]`, or `allow = ["docs/guide.md"]` with `deny = ["docs/**"]`. |
| `no-acceptance` | `warn` | The body has no acceptance section (`## 验收` / `## Acceptance`), or the section contains no non-empty `- [ ]` checkbox or list item. | `## 验收` contains only prose or blank `- [ ] ` placeholders. |
| `depends-missing` | `error` | A task ID listed in `depends` does not exist in `.taskboard/tasks/`. | `depends = ["T999"]` when `T999.md` does not exist. |
| `empty-allow` | `warn` | The `allow` list is empty (imposes no allow restriction). | `allow = []`. |

Example output:

```text
error T058 id-mismatch: body references T057 instead of T058 (atb start T057)
warn T058 body-path-not-allowed: `docs/api.md` is not allowed by scope (outside)
```

## Interactive local console, demo & multi-repo workspace (`atb serve`)

Open the [coordination inbox](console-interactions.md#coordination-inbox) beside the task count to compare open tasks, follow prerequisites across assignees and preview a short brief. Open a task for the full review and current checks. A local readiness check alone does not settle dependencies or remote CI.

On a laptop, try `atb serve --low-resource --open`. Tasks, notes and Git conflicts stay live. **Resource saver** beside the task count switches this tab between modes.

Start the server with `--low-resource` to reduce background Git work across tabs. It checks small, clean worktrees for changes before repeating `git status`. The page toggle controls analytics in that tab. [Motion](console-interactions.md#motion-and-feedback) has its own setting. The console loads templates when you create a task and runner settings when you create or inspect one. Reviews and writes always consult current repository state.

When the completed count stays still, choose **Latest note** beside the count to open the most recently annotated active task. On writable, unredacted boards, a note updates its card without reloading the whole list. You can keep typing in the drawer.

Resource saver pauses automatic session attribution, idle alerts, usage and budget reads, statistics and timeline reads. Switch it off to restore them. The preference stays in this tab and leaves the repository configuration alone. Explicit actions such as a standup can still read their inputs. Sessions-only `--observe` requires session reads and does not support this option.

Motion follows user actions in either mode. High contrast and the system’s reduced motion setting show the final state immediately. The server negotiates gzip and revalidates scripts, styles and translations individually. Unchanged assets can return `304`. The HTML page and API responses stay out of the asset cache.

In either mode, hiding a live page closes its stream and suspends scheduled reads. Returning to it reconnects and reconciles the board without discarding draft notes. Sheets and notes retain the `--poll` cadence. Git-only edits can take a few more seconds after an idle period as unchanged probes back off. Click the live indicator to refresh immediately.

To run [scripts/bench_board.py](../scripts/bench_board.py) on GitHub, select **Actions → CI → Run workflow** on the feature branch. For a paired comparison enter a compatible ancestor’s 40-character SHA in `compare_commit`. The `board-cost` job uses 80 synthetic tasks, a three-tab idle window, five HTTP reads per median and a multilingual log. Its `tested-console` artifact contains `atb.pyz` and measurement JSON for three days. CPU and peak log-reader allocations describe that runner and fixture. The full suite runs separately.

Press `t` to cycle through Dark / Soft-Light / System Auto. Open `?theme=contrast` for high contrast.

```bash
atb serve --open                       # start local interactive console and open in browser
atb serve --demo --open                # try a self-contained showcase repo (auto-cleaned on exit)
atb serve --workspace ~/.config/atb/workspace.toml --open
atb serve --read-only                  # disable write endpoints (GET-only mode)
```

### Worktree Radar & Handoff Studio

Open the radar from the Web Console’s top bar, press `r`, or find it in the `⌘K` command palette.

1. Check the overlapping line ranges for each file alongside Git’s conflict verdict.
2. Open a handoff for joint review or choose a lead worktree. Pick English or Chinese. The console rechecks the finding before showing the brief. Copy it yourself, or rescan if it’s stale. Nothing is sent automatically.
3. For an eligible unmanaged worktree, preview the branch and suggested scope, then adopt it in one click. The new `doing` task preserves local edits.

`--read-only` allows scanning and copying briefs. Adoption requires a writable board. The radar is unavailable in `--observe` mode.

### Health & MCP Setup Studio

Click the Web Console’s health button in the top bar, press `d`, or choose **Health & MCP Setup Studio** from `⌘K`.
Review the `atb doctor` checks and the status of all eight AI session adapters. Choose Claude Code, Codex, Cursor, OpenCode v1/v2 or Antigravity and copy the MCP configuration in one click.
The studio works in `--read-only` and `--demo` modes. It leaves client files untouched.

### Live progress and task sources

See the [console guide](console-interactions.md) for keyboard shortcuts, task table filters, touch navigation and local file previews.

Start `atb serve --poll 1 --open` in an initialized repository. In another terminal, run `atb note T001 "API tests passed"` with an active task ID. Sheets and recent notes arrive first, followed by Git checks and session activity. The time at the top records the last successful board read. After a disconnect the console retains its data and retries. Click the time to refresh manually.

The total counts task sheets. Creating a pending task increases the total while completed stays unchanged. Commits do not automatically create sheets or change task status. Expand the total to see unlinked worktrees and check them with `atb scan --lines`. Offline HTML shows a snapshot.

To link a review, add `pr_url = "https://github.com/owner/repo/pull/123"` in the task header. The drawer links to the PR without contacting GitHub to infer merge status.

After signing in to Antigravity locally, run `atb serve --enable-antigravity --open` to enable `agy` for one writable repository on loopback. An existing runner with the same name takes precedence. Choose **Antigravity (agy)** when creating a task. Click **Preview runner** and expand the handoff text. Preview runs locally. Preview again after edits since **Run agent** sends the latest sheet.

- On loopback (`127.0.0.1`, `localhost`, `[::1]`), `atb serve` launched from the primary checkout enables CSRF-protected interactive task actions (create/edit task sheet — including the **GitHub Issue quick-import bar** inside the `+ New task` modal powered by read-only `POST /api/v1/issues/preview` / `gh issue view`, accepting `#42`, `owner/repo#42`, or a GitHub issue URL to auto-fill title, context/acceptance checkboxes, and linked `issue`/`issue_url` so `atb pr` emits `Closes #N`; automatically hidden in `--demo`/`--read-only` — start worktree, sync with target / dry-run preview, run `check --test`, append notes, move to review, request rework, and local `done --merge` — never pushes). Pass `--read-only` to disable write actions; non-loopback `--host` values always force `--read-only`, and launching `atb serve` from a linked Git worktree automatically defaults to `--read-only` (launch from the primary checkout for writable/merge actions).
- **Guarded Kanban Drag-and-Drop**: In Kanban view (when writes are enabled), drag task cards across valid state transitions: `todo → doing` (starts worktree), `rework → doing` (resumes worktree), `doing`/`rework → review`, `doing`/`review → rework` (opens a modal requiring rework feedback, hoisted to the top of the next handoff), and `review → done` (opens a confirmation modal that refreshes live readiness/blockers and confirms a local-only `--no-ff` merge into `target`, never pushing). Invalid moves (such as dragging out of `done`, skipping `review`, or moving back to `todo`) are blocked with a toast explaining the required workflow step.
- The live console includes a floating Liquid Glass topbar with a **Live SSE Connection Indicator Pill** (glowing emerald dot when connected to `/api/v1/stream`, amber when reconnecting), a view switcher for the list, board and sortable table, an active filter summary bar (`Showing X of Y` + one-click Reset), dependency count pills on Kanban/List cards, clickable inline unified git diff viewer inside the task drawer with per-file scope badges (`In scope` / `Outside scope` / `Denied path`), a click-to-copy branch name tile and a **clickable `Issue` frosted glass tile** (for GitHub-linked tasks, strictly sanitized to `https://github.com/<owner>/<repo>/issues/<n>` and opened in a new tab with `rel="noopener noreferrer"`), a read-only frosted Liquid Glass **PR Description Preview modal** (click `PR description` or press `p` inside the detail drawer, powered by `GET /api/v1/tasks/{id}/pr?lang=en|zh` — featuring a live `Ready` / `Needs attention` badge, optional `Closes #N` pill, live EN/中文 toggle, blocker summary, copyable suggested PR title, full scrollable Markdown preview, copyable `gh pr create` command bar, and one-click `Copy Markdown` + `Copy gh command` buttons; strictly read-only, never pushes or creates PRs), pure-SVG Dependency Graph (DAG) when tasks declare `depends`, live Agent Analytics table, a **Daily Standup Digest modal** (open from the toolbar `Standup` button, press `s`, or run `Open Daily Standup Digest` in `⌘K` — featuring `12h`/`24h`/`3d`/`7d` window toggles, a live KPI strip, Markdown preview, and one-click Copy Markdown), an **Archive Manager Crystal Glass modal** (open from the toolbar `Archive` button, press `a`, or `⌘K` → `Open Archive Manager` to preview eligible/skipped completed sheets, archive eligible sheets via `POST /api/v1/archive`, and restore archived sheets via `POST /api/v1/archive/restore`), one-click batch actions (**Check all** via `POST /api/v1/batch/check` and read-only **Sync preview** via `GET /api/v1/batch/sync-preview`, available in both the toolbar and `⌘K`), narrow-screen responsive layout polish (`<= 720px`), and **Linear/Raycast keyboard-first navigation**: `j`/`k` + `Enter` to move focus and open tasks across all task views, `a` for Archive Manager, `p` to open the PR Description Preview modal and `c` to copy handoff prompt inside the detail drawer, alongside `⌘K` / `Ctrl+K` (Spotlight Command Palette), `/` (search), `v` (list, board, table), `n` (new task), `s` (Daily Standup), `t` (cycle theme), `?` (refreshed shortcuts help that updates live on language toggle), and `Esc` (close drawer/dialog).
- **Graceful Zero-Active / All-Done Empty State**: When a repository has zero active tasks (all tasks completed, or a brand-new empty board), the board renders a centered Apple Liquid Glass hero card with one-click `+ New task`, `Show completed (N)`, and `Archive manager` buttons (or `+ Create first task` alongside a copyable `atb new --from-issue` CLI tip on empty repos).
- **Runner controls**. Preview or launch a configured runner in the drawer, including the local preset enabled by `--enable-antigravity`. Sending `cmd`, `command`, `cmd_override`, `preset` or `protocol` to `POST /api/v1/tasks/{id}/run` returns 400. Demo mode allows previews only. A second launch for an active task returns 409. Inspect `GET /api/v1/tasks/{id}/run-log` or stop the run with `POST /api/v1/tasks/{id}/run/cancel`.
- **Task edits**. HTTP and MCP reject the `test` field on create and edit. HTTP edits can include `expected_revision`. On a 409 revision conflict, reload the sheet and reconcile concurrent changes before retrying.
- If the requested port is already in use, `atb serve` exits cleanly with a clear error message (`cannot listen on ... try --port <other>`) and exit code 2 instead of a traceback.
- `--open` opens the console URL in your default browser right after binding.
- `--demo` creates a throwaway showcase repository populated with sample tasks across every status, a stale alert, a scope violation, a real `git merge-tree` conflict, a dependency chain, safe `[runners.*]` command preview (`dry_run: true`, with live execution blocked), the GitHub Issue `#42` → `Closes #42` PR bridge on `T002`, both an archivable finished task (`T007`) and dependency-protected `T001` in the Archive Manager, and isolated demo sessions so anyone can explore the console with zero setup.
- `--workspace FILE` aggregates multiple local repositories from a TOML file (`[[repos]]` entries with `name` and `path`), displays per-repo alert chips (`conflicts`, `stale`, `blocked`, `ready`) alongside a clickable **Cross-repo attention** queue (`conflict → stale → blocked → ready`) that switches repos and opens the target task drawer directly.

## Daily multi-agent standup digest (`atb standup`)

When coordinating multiple parallel agents across a day or sprint, `atb standup` generates a strictly read-only summary of everything shipped, merge-ready, blocked, in progress (with stale alerts and latest notes), dispatchable next, and conflicting:

```bash
atb standup                                     # crisp terminal digest (default 24h window, English)
atb standup --since 3d --lang zh                # 3-day window in Chinese
atb standup --format markdown --copy            # copy GitHub/Slack-ready Markdown to clipboard
atb standup --agent claude --since 12h --json   # filter to one agent and emit structured JSON
```

- `atb done` records `done_at`. Standup uses `done_at` or `completed_at`, then the latest recorded transition to `done`, a matching merge, the sheet modification time and finally the creation time.
- **Options**:
  - `--since SPEC` — activity window for shipped (`done`) tasks: `12h`, `24h`, `3d`, `7d`, `YYYY-MM-DD`, or an ISO-8601 timestamp (default: `24h`).
  - `--agent NAME` — include only tasks assigned to `NAME`.
  - `--lang en|zh` — output language (default: `en`).
  - `--format text|markdown` — render crisp terminal text (default: `text`) or copy-ready GitHub/Slack Markdown (`markdown`).
  - `--copy` — copy the rendered digest to the system clipboard (falling back gracefully with a stderr warning if no clipboard utility exists).
  - `--json` — print structured JSON (`window`, `summary`, `shipped`, `ready`, `blocked`, `in_progress`, `up_next`, `waiting_on_deps`, `conflicts`, plus pre-rendered `markdown` and `text`).
- **Also available in the Web Console, HTTP API, and MCP**: press `s` or open `⌘K` → `Open Daily Standup Digest` in `atb serve` to switch `12h`/`24h`/`3d`/`7d` windows and copy Markdown with one click; query `GET /api/v1/standup?since=24h&lang=en&agent=...`; or call MCP tool `atb_standup` / read resource `atb://standup`.

## Live interactive terminal dashboard (`atb top`)

When you prefer staying in your terminal instead of opening a browser, `atb top` renders a zero-dependency, strictly read-only live dashboard using ANSI escape sequences and `termios` (POSIX) / `msvcrt` (Windows):

```bash
atb top                                # check for changes every 2 seconds
atb top --interval 1.5 --lang zh       # check more often in Chinese
atb top --stale-only                   # focus only on stale doing/rework tasks
atb top --once --no-color              # single non-interactive snapshot (great for scripts/CI)
```

Each tick checks task sheets, notes, configuration, events, test records in `.taskboard/runs/`, runner logs in `.taskboard/agent-runs/` and Git metadata, including linked worktree indexes. If a monitored board directory has more than 512 entries or Git lists more than 128 linked worktrees, the dashboard refreshes on every tick. When the metadata is unchanged, the dashboard skips Git calls and reuses the active overlay. It redraws only when the frame or terminal size changes. Radar and standup load when you open them.

Some changes, including unstaged edits, may leave the index untouched. To catch these, the dashboard refreshes fully after 15 intervals or 30 seconds, whichever is longer. Press `R` to check sooner.

- **Interactive keyboard shortcuts**:
  - `↑` / `↓` or `j` / `k` — select a task to inspect its branch, blockers, stale reason, and latest note in the footer (also switches tasks while the detail inspector is open)
  - `d` / `Enter` — toggle the full **Task Detail Inspector** overlay showing `allow`/`deny` scopes, `depends`, linked `issue` reference, test status/duration/command, blockers/warnings/stale reason, and up to 3 latest progress notes
  - `u` — toggle the live **24h Daily Standup Digest** overlay (switch language with `l`)
  - `s` — toggle stale-only filter (`--stale-only`)
  - `r` — open the live **Worktree Radar** overlay to inspect Git conflicts, overlapping lines and worktrees eligible for adoption
  - `p` / `P` — pause or resume automatic checks. While `PAUSED` is visible, you can still navigate, filter and open overlays.
  - `R` / `Space` — refresh the dashboard and active standup or radar once, keeping the pause state
  - `l` — switch English / 中文 and refresh task messages once, even while paused
  - `?` — toggle the keyboard shortcuts help overlay
  - `Esc` — close any active overlay (detail inspector, standup digest, radar or help)
  - `q` / `Ctrl-C` — restore the terminal screen/cursor cleanly and exit
- **Graceful non-TTY fallback**: passing `--once`, or piping stdout / running outside a TTY, prints a single clean snapshot frame and exits 0 (respecting `--no-color` and `NO_COLOR`).

## Safe task archiving (`atb archive`)

Long-running repositories accumulate dozens or hundreds of finished task sheets under `.taskboard/tasks/`. `atb archive` safely moves eligible `done` and `dropped` sheets into `.taskboard/archive/` while keeping active work untouched:

```bash
atb archive                                         # dry-run preview of all eligible done/dropped tasks
atb archive --older-than 30 --keep-recent 10        # preview tasks older than 30 days, keeping 10 newest
atb archive --before 2026-06-01 --apply             # move finished tasks created before 2026-06-01
atb archive T001 T002 --apply --lang zh             # archive specific finished tasks
atb archive --list [--json]                         # list archived task sheets in .taskboard/archive/
atb archive --restore T001 [--json]                 # move an archived sheet back to .taskboard/tasks/
```

- **Dry-run by default**: without `--apply`, `atb archive` only prints what would be moved or skipped and never creates directories or moves files. Even with `--apply`, it never auto-commits or pushes to git.
- **Built-in safety guardrails** (tasks failing any check are skipped with a clear reason):
  1. Only `done` and `dropped` tasks are eligible — active tasks (`todo`, `doing`, `review`, `rework`) are always refused.
  2. Tasks that still have a leftover worktree or local git branch are refused (`run atb gc --apply first`).
  3. Tasks still referenced by any non-finished task's `depends` list are refused.
- **Collision-free IDs**: `atb new` (`next_id`) scans both `.taskboard/tasks/` and `.taskboard/archive/`, so newly created tasks never reuse an archived ID and `--restore ID` never collides.

## Multi-repo workspace command center (`atb workspace`)

Manage multiple initialized `atb` repositories from one terminal command or Web Console:

```bash
# Auto-discover initialized repos under ~/code and write ~/.config/atb/workspace.toml
atb workspace init ~/code
atb workspace init ~/code ~/work --max-depth 3 --out ./workspace.toml --force
atb workspace init ~/code --out -                   # print generated TOML to stdout

# Inspect cross-repo health + priority-sorted attention queue
atb workspace status
atb workspace status --file ./workspace.toml --lang zh
atb workspace status --json
```

- **`atb workspace init [DIR ...]`**: walks the given directories (default: current directory) up to `--max-depth` (default `2`) looking for `.taskboard/config.toml`, automatically skipping `.git`, `node_modules`, `.venv`, `venv`, `__pycache__`, linked git worktrees, and symlinked subdirectories. Duplicate directory basenames are disambiguated (`-2`, `-3`, …). Refuses to overwrite an existing file unless `--force` is passed; `--out -` prints valid TOML directly to stdout.
- **`atb workspace status [--file FILE]`**: reads `--file` (default `~/.config/atb/workspace.toml`), isolates any missing/broken repo without aborting, prints a per-repo summary (`active`, `review`, `todo`, `done`, plus `conflicts`/`stale`/`blocked`/`ready` flags), and lists a priority-sorted **cross-repo attention queue** (`conflict → stale → blocked → ready`, up to 24 items). Pass the same file to `atb serve --workspace FILE` to open the Web Console command center.

## Native MCP server (`atb mcp`)

The CLI builds its parser without loading the agent runner. In `atb mcp --scan-only`, initialization and listing tools, resources or prompts load neither the scanner nor the handoff module. Calling `atb_scan` loads the scanner without importing the Web Console or session adapters.

The server uses stdio and the Python standard library. Print settings for the host and review them before connecting. Explicitly set the repository for clients that start in a different directory.

```bash
atb mcp --demo --print-config codex
atb mcp --repo /path/to/repo --scan-only --print-config claude
atb mcp --repo /path/to/repo --read-only --print-config cursor
```

### Install or remove a client entry

Review the target and server entry first. Repeat the command with `--apply` to write it. Use the same client and location for removal. The `install`, `uninstall` and read-only `status` subcommands accept `--client claude-code` as an alias for `--client claude`.

```bash
atb mcp --install cursor --read-only
atb mcp --install cursor --read-only --apply
atb mcp --install codex --scope project --scan-only --json
atb mcp --uninstall cursor --apply
```

Default paths are bold. Project paths start at the checkout root. Use `--repo PATH` to specify that root.

| Client | `--scope project` | `--scope user` |
|---|---|---|
| `claude` | **`.mcp.json`** | `~/.claude.json` |
| `cursor` | **`.cursor/mcp.json`** | `~/.cursor/mcp.json` |
| `opencode`, `opencode-v1` | **`opencode.json`** | `~/.config/opencode/opencode.json` |
| `codex` | `.codex/config.toml` | **`~/.codex/config.toml`** |
| `antigravity` | — | **`~/.gemini/antigravity/mcp_config.json`** |

- For a GUI client with a different PATH, preview `atb mcp install --client generic --config client.json --command "/opt/My Tools/bin/atb" --dry-run --json`. Inspect `entry`, then replace `--dry-run` with `--apply`. `--command PATH` takes one executable (default `atb`), including a pipx or virtual environment path.
- `atb mcp --install generic --config FILE --dry-run` previews an `mcpServers` JSON edit. Generic installs and removals require `--config` or `--target`. User paths honor absolute `XDG_CONFIG_HOME` on Linux and `APPDATA` on Windows.
- `--target FILE` overrides either operation’s location, including for Antigravity. Outside a checkout, project scope needs `--repo` or `--target`. Installation uses the same server arguments as `--print-config`. Demo mode records only `mcp --demo`.
- Both `--install` and `--uninstall` preview by default. Add `--json` for `action`, `applied`, `backup_path` and `preview`. An identical entry (`unchanged`) or missing removal target (`absent`) causes no writes.
- `--apply` saves a sibling `.bak`, `.bak.1`, etc. before atomically replacing an existing file. Backups may contain secrets. Keep them out of version control. Configs must be regular UTF-8 files up to 1 MiB. JSON is reformatted while retaining other settings and servers. Codex updates keep comments and explicit subtables. Removal includes that server’s subtables. Convert inline or dotted `mcp_servers` definitions to separate tables first.

### Manual configuration and server permissions

- `--print-config [CLIENT]` prints configuration and exits. Choose `claude`, `cursor`, `codex`, `antigravity`, `opencode`, `opencode-v1` or `all`. With no configuration action the host starts `atb mcp` and communicates over standard input and output.
- `opencode` emits OpenCode 2 JSON with `mcp.servers`. Select `opencode-v1` for the older `mcp` layout. `all` prints the current version for each client. Merge the selected entry into your settings, keeping other servers.
- For OpenCode you can also run `atb mcp-config --format v2` (default) or `atb mcp-config --format v1`.
- `--demo` creates five disposable worktrees for this server. Try `atb_scan` with `{"file":"src/cart.ts","details":true}`. Pass the returned `file` and `id` as `file` and `finding` to `atb_handoff`. The sample is labeled and cleaned up when the server exits. Omit `--repo` in demo mode.
- `--repo PATH` selects a local checkout. Without it the enclosing checkout is used. `--scan-only` limits repository access to `atb_scan`, `atb_handoff` and the counts resource `atb://scan`. A checkout without a board starts in this mode automatically. The mode is fixed until restart. Use the explicit flag to keep it after `atb init`.
- In a board checkout `--read-only` exposes 15 read-only tools and disables all 9 write tools. The default board mode exposes 24 tools. Both board modes offer five fixed resources plus a resource per task. See the [tool list and result formats](api.md#native-mcp-server-atb-mcp).
- In clients with MCP prompts, select `atb_review_file` with a repository-relative `file` and optional `lang` (`en` or `zh`). The demo uses `src/cart.ts` by default. Previewing the template does not scan. Using it asks your assistant to request detailed results.
- `atb_scan` defaults to counts. Use `details=true` only when the host may see names and paths. To focus on the server's checkout use `current_only=true` on both `atb_scan` and `atb_handoff`. This helps when many checkouts edit one file. For board matches use `with_tasks=true` on both calls. Treat all returned names and drafts as repository data. Confirm scope and any handoff before sharing. No host settings are written by `atb`.
- `atb_new` accepts `template` or `from_issue` with optional `issue_repo`. Both `atb_new` and `atb_edit` reject the `test` field. Configure tests locally.

## Opt-in headless agent runner (`atb run`)

By default `atb` stays manual (copy handoff text via `atb prompt`). If you prefer to launch an agent CLI headlessly inside a task's isolated worktree and capture its log under `.taskboard/agent-runs/` (gitignored), configure `[runners.<agent>]` in `.taskboard/config.toml` or pass `--cmd`:

```bash
atb run --list-presets                 # print ready-to-paste [runners.<agent>] presets
atb run T001 --preset antigravity --dry-run --json  # read prompt_preview, text mode only shows metadata
atb run T001 --start --dry-run         # read-only preview, even with --start
atb run T001 --start --check           # run configured agent inside worktree, then run check --test
atb run T001 --cmd 'codex exec - < {prompt_file}' --lang en --timeout 1800 --json
```

- `--list-presets` prints example `[runners.<agent>]` entries for Claude Code, Codex, OpenCode, Gemini CLI, Antigravity, and Aider (opt-in only).
- `--preset NAME` selects a built-in preset for one run and is mutually exclusive with `--cmd`. The run records the chosen preset and the task keeps its assigned agent.
- `antigravity` passes the handoff to local `agy` over standard input, using the configured default model in plan mode. Check availability with `agy models`. For another model, copy the configuration from `--list-presets`, retain `protocol = "agy"`, add `--model NAME` and use the configured runner. Inspect the local prompt preview first. Running sends task content, paths and test commands to the model provider and may use tools and account quota. The log stores the final answer or a brief error. Use trusted repositories only. The separate `gemini` preset invokes Gemini CLI.
- `--cmd TEMPLATE` overrides `[runners.<agent>].command` for one run. The runner escapes these bare placeholders for the shell — `{prompt_file}`, `{worktree}`, `{branch}`, `{id}`, `{title}`.
- `--start` automatically creates/resumes the task's worktree first if status is `todo` or `rework`.
- `--check` automatically runs scope verification + configured tests (`atb check --test`) after the agent exits.
- `--lang zh|en` selects the handoff prompt language written to `{prompt_file}` (default: `en`).
- `--timeout SECONDS` overrides the per-runner timeout (default: `1800`).
- `--dry-run` is read-only, even with `--start` or `--check`. The preview path is illustrative. No worktree, prompt file, log or test record is created.
- From another terminal, use `atb run T001 --status` to check for an active process or `atb run T001 --tail` for a snapshot of the live or most recent log. `atb run T001 --cancel` stops the active process group.
- Choose one control at a time. Controls cannot be combined with `--dry-run`, `--list-presets`, `--start`, `--check`, `--cmd`, `--preset` or `--timeout`.
- Leave placeholders unquoted. For example, use `codex exec - < {prompt_file}`. The runner rejects directly quoted placeholders.
- `--json` outputs structured JSON (command, exit code, duration, log file path, output tail, and optional `check` result).
- Configured `[runners.<agent>]` entries can also be safely previewed (`dry_run: true`) and launched from the `atb serve` task detail drawer (`POST /api/v1/tasks/{id}/run`, which strictly rejects custom command overrides over HTTP, disables live execution in `--demo`, and polls `GET /api/v1/tasks/{id}/run-log` until exit).
- Read-only diagnostics in `atb doctor`: when `[runners.<agent>]` entries are configured in `.taskboard/config.toml`, `atb doctor` validates their syntax, placeholders, and shell quoting (`WARN` with hint on invalid entries) and checks executable availability on `PATH` strictly read-only via `shutil.which` (`OK` when all binaries are present, `INFO` when missing on `PATH` so CI / `--demo` stay 0-warn/0-fail; skipped silently when no runners are configured).

## Real-time worktree-aware Git hooks (`atb hooks`)

By default, `atb` catches scope violations at verification time (`atb check`). If you want agents to be stopped **immediately at `git commit` / `git push` time** inside linked task worktrees — without ever slowing down human work on the main worktree — install the opt-in POSIX `/bin/sh` git hooks:

```bash
atb hooks install                      # install both pre-commit scope guard & pre-push protection
atb hooks install --pre-commit-only    # scope guard only (skip pre-push)
atb hooks install --no-push-guard      # alias for skipping pre-push
atb hooks install --append             # chain after an existing custom git hook
atb hooks install --force              # overwrite an existing non-atb hook file
atb hooks status --json                # inspect hook installation & executable state
atb hooks uninstall --pre-commit-only --json
atb hooks run pre-commit               # invoke hook check directly (used by the shim)
atb hooks run pre-push
```

- **Worktree-aware & zero friction on main**: Installs into `git rev-parse --git-path hooks` (respects `core.hooksPath`, otherwise `<common-dir>/hooks` shared automatically across all linked worktrees). Commits and pushes from the **main worktree**, unrelated human linked worktrees, or inactive (`done`/`dropped`) task worktrees are an instant no-op.
- **`pre-commit` scope guard**: Matches the current linked worktree to an active task (`doing`/`rework`/`review`) by worktree folder name or branch, inspects all staged paths (checking **both** old and new paths on renames/copies), and blocks commits touching `denied` or `outside` files with actionable hints (`git reset HEAD`, `atb edit <ID>`).
- **`pre-push` protection**: Blocks direct `git push` from active task worktrees so agents hand off via `atb review` / `atb done --merge` instead of pushing half-finished branches.
- **Safe chaining & uninstall**: Refuses to overwrite an existing custom hook unless `--append` (chains after it, preserving exit status) or `--force` is passed. `atb hooks uninstall` strips only the `# >>> atb-hook:start` … `# <<< atb-hook:end` managed block and keeps custom hooks intact.
- **Escape hatches**: Set `ATB_SKIP_HOOKS=1` to bypass either hook once, or `ATB_ALLOW_TASK_PUSH=1` to allow an intentional push from a task worktree. Hook health is also surfaced in `atb doctor`.

## Adopter examples, Multi-Agent Cookbook & GitHub Actions PR checks

See the [Multi-Agent Cookbook](recipes.md) ([中文菜谱](recipes.zh-CN.md)) for 6 end-to-end, copy-pasteable engineering workflows. See [the examples index](../examples/README.md) for the offline walkthrough, workspace and runner templates.

- **Guard every PR** with [`examples/github-action-atb-ci.yml`](../examples/github-action-atb-ci.yml). Copy it into `.github/workflows/` and match `target` to your board. It runs `atb doctor`, `atb lint --format github` and `atb check --all --format github`, then blocks on unready reviews from `atb status --json`. The separate `atb ci --json` report is advisory because the read-only token may lack access to Actions history. Manual runs are also supported.
  If you commit active sheets, make their branches and worktrees available on the runner before `atb doctor`. A full fetch supplies history only. With multiple linked worktrees, uncomment `atb scan --fail-on conflict` to catch conflicts.

- **Lint taskboard changes only** with [`examples/github-actions/taskboard-lint.yml`](../examples/github-actions/taskboard-lint.yml). Copy into `.github/workflows/taskboard-lint.yml` to run strictly read-only `atb lint --json` and `atb doctor --json` automatically on pull requests touching `.taskboard/**` (plus manual `workflow_dispatch`), emit PR annotations, and publish a Markdown table to `$GITHUB_STEP_SUMMARY` (configurable via `ATB_PACKAGE`, `STRICT_WARNINGS`, `LINT_ALL_SHEETS`, and `FAIL_ON_DOCTOR`).

```bash
mkdir -p .github/workflows
cp examples/github-actions/taskboard-lint.yml .github/workflows/taskboard-lint.yml
```

### GitHub annotations and SARIF reports

`atb lint` and `atb check` accept `--format text` (default), `json`, `github` or `sarif`.
`--json` is an alias for `--format json`. You can use them together, but combining
`--json` with any other format exits with code 2.

```bash
atb lint --format github
atb check T001 --format github
atb lint --format sarif > atb-lint.sarif
atb check --all --format sarif > atb-check.sarif
```

GitHub Actions annotations point to the task sheet for lint findings, failed tests,
task errors and uncommitted changes. Scope violations point to each affected file.
When the source is clear, both formats include the sheet line or the first added or modified line in the affected file. Deleted files, binary files and ambiguous changes have no line number. Running `atb lint` without IDs also reports malformed or unreadable sheets as errors.
All locations are repository-relative. For unsafe or ambiguous paths (including
literal backslashes and control characters), GitHub annotations omit `file`.
SARIF uses `.taskboard/tasks/<id>.md` instead, or `.taskboard/config.toml` for
repository errors and invalid task IDs. With no findings, GitHub output is silent
and SARIF 2.1.0 contains an empty `results` array. Preflight errors such as an
invalid board configuration produce a report and exit 2.

`atb check --all` warns about unreadable or malformed sheets and active tasks missing
`base`, `branch` or a worktree. Use `--strict` to fail on incomplete coverage.
A missing worktree also fails `--test`. For complete PR enforcement, pair the scope check with
`atb doctor` and a readiness gate that blocks unready reviews using `atb status --json`.

Format selection preserves exit codes. Lint warnings alone pass. Uncommitted
changes produce a warning by default. With `--strict`, they fail the check and appear as errors in GitHub and SARIF. Scope violations
and failing tests produce a report and exit 1. To publish findings to Code Scanning,
arrange a separate authorized upload step that can run even when the check fails.
The read-only template only generates the report if you enable the commented step.

## Release & distribution tooling

Follow the [release procedure](release.md) for tag checks, PyPI Trusted Publishing and Homebrew assets. A manual run with publishing disabled only verifies and builds.
