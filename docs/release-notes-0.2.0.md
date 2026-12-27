# agent-taskboard 0.2.0 release notes

> Draft. This release has not been tagged or published yet; the version is
> prepared in `pyproject.toml`, and `CHANGELOG.md` still uses a `YYYY-MM-DD`
> date placeholder. The maintainer decides when to tag and upload.

## Highlights

### Find overlapping edits before a merge

Run `atb scan --lines` in a Git repository without initializing a board.
The radar compares changed line ranges across worktrees and distinguishes
pending edits from confirmed Git conflicts. Save a report with `--html FILE`,
use `--json` for automation or follow changes with `--watch`.

Choose a finding and run `atb scan --file PATH --handoff ID` to recheck it
and draft a private handoff. Nothing is sent automatically. After `atb init`,
preview an existing worktree with `atb adopt PATH --agent AGENT --dry-run`.
Omit `--dry-run` to register it as a task while preserving local edits.

### Apple Liquid Glass Web Console

`atb serve` is interactive by default on loopback (`127.0.0.1:8766`).
Switch between Kanban and list views, inspect an inline diff with scope
labels, and follow dependencies in the DAG. Import GitHub Issues, copy a
standup digest, preview a PR description in a modal, or archive and restore
tasks. Preview, launch and cancel locally configured `[runners.<agent>]`
from the task drawer.

**Worktree Radar & Handoff Studio** (`r`) shows line overlaps
(`GET /api/v1/scan`), revalidates English or Chinese briefs
(`GET /api/v1/handoff`) and lets you preview and adopt an unmanaged
worktree (`POST /api/v1/adopt`).

Open **Health & MCP Setup Studio** with `d` to inspect repository diagnostics
and eight session adapters (`GET /api/v1/doctor`), then copy a portable
client configuration (`GET /api/v1/mcp-config`). Both endpoints are read-only.
The doctor endpoint now checks configuration and task sheets in one pass.

Built-in gzip cuts the first console download by about 79% (515 KB to 108 KB).
On reload, unchanged assets return `304 Not Modified` after `ETag` validation.
Liquid Glass orbs and status dots trigger no GPU repaints at idle (0 fps).

Live updates stream across tabs. `--low-resource` pauses automatic session
and analytics reads while keeping tasks, notes and Git conflicts live.
Choose `--read-only` to disable writes or `--observe` for sessions alone,
even outside a repository. Non-loopback bindings disable writes.

### Native MCP and session adapters

`atb mcp` runs a zero-dependency stdio server. An initialized board exposes
**24 native MCP tools** (15 read-only + 9 write). `atb_scan` and `atb_handoff`
also work in scan-only mode. Use `atb_edit` to revise a task, `atb_archive_list`
to preview candidates and `atb_archive_apply` to archive or restore
(`restore_id`). Import Issues with `atb_new` and its `from_issue` argument.

The bilingual `atb_review_file` prompt guides a file review in English or
Chinese. Generate OpenCode 2 settings with `atb mcp-config --format v2`
(the default) or use `atb mcp-config --format v1` for OpenCode 1.
`atb sessions` maps local activity to tasks through eight read-only
session adapters, including Antigravity.

### Client setup and project initialization

Preview a project entry with `atb mcp --install claude --scan-only` or its removal with `atb mcp --uninstall claude`. Add `--apply` to write changes and back up existing settings. Cursor, Codex, Antigravity and OpenCode v1/v2 are also supported. Choose a location with `--scope` or `--target` and inspect the plan with `--json`.

`atb init` now detects uv + pytest, Vitest, Jest, Gradle, Maven, .NET, RSpec, Elixir and PHPUnit. Polling compares Git loose-ref contents it already reads, catching updates that share a Windows timestamp.

### Lighter startup and idle checks

The CLI defers the runner, and `atb mcp --scan-only` lists tools, resources and
prompts without loading scan or handoff code. In `atb top`, radar and standup
load on first use. The dashboard watches test records in `.taskboard/runs/`
and runner logs in `.taskboard/agent-runs/`. Between periodic full refreshes,
a complete, unchanged metadata scan skips Git calls. Identical frames are drawn only once per terminal size.
Press `p` to pause or resume automatic checks. `R` or `Space` refreshes the
board and open overlay once without ending a pause.

`atb watch` shares the dashboard’s metadata fingerprint. Unchanged idle polls
launch zero Git processes between full scans. Pending ready checks and sheet
retries still run on schedule. Use `--activity` to inspect edits every poll.

`atb doctor --perf` measures dependencies, console transfer sizes, startup imports,
idle fingerprint availability and peak RSS where supported. Add `--json` for
`runtime_budget`. The default health check and Web API skip the audit.

### GitHub Actions PR checks

The [read-only PR guard](../examples/github-action-atb-ci.yml) runs
`atb lint --format github` and `atb check --all --format github` to annotate
task sheets and out-of-scope files. Both commands can also write SARIF 2.1.0
with `--format sarif`. A failed check still emits the findings and exits nonzero.
Text remains the default and `--json` still works.

### Daily work in the terminal

- Inspect task details and the standup digest in the read-only `atb top` TUI.
  Press `r` for the live **Worktree Radar** overlay to see conflicts,
  overlapping lines and worktrees eligible for adoption.
  Import an Issue with `atb new --from-issue`, triage with `atb next` and
  update a task branch with `atb sync`.
- Use `atb run ID --status`, `--tail` or `--cancel` to check progress,
  read recent output or stop a runner.
- Review throughput with `atb stats`, summarize progress with `atb standup`
  and draft a PR description from task evidence with `atb pr`.
- `atb done --merge` uses the readiness checks from `atb review --json`.
  Preview finished tasks with `atb archive`, apply with `--apply` and
  restore a sheet with `atb archive --restore ID`.

## Security and concurrency

- HTTP and MCP reject arbitrary command and test overrides. Both validate
  boolean values and message framing strictly. Issue import errors
  consistently redact raw `gh` stderr.
- The console enforces a strict CSP (`script-src 'self'`), checks `Host`
  and `Origin`, and requires a CSRF token for writes.
- Passing tests must match the current `head_sha` and a clean worktree.
  The server reads each task sheet and computes its SHA-256 revision from
  the same bytes, so stale writes can be rejected.
- Runner cancellation verifies process identity before stopping a process
  group on POSIX or a process tree on Windows.

## Upgrading

- **`atb` never auto-pushes.** `push_after_done` in `.taskboard/config.toml`
  is deprecated and ignored. Pushing requires an explicit `--push` with
  `atb done --merge`.
- The core runtime needs Python 3.11+ (standard library) and `git`, with
  zero third-party Python runtime dependencies (`dependencies = []`).
  GitHub Issue import also requires an authenticated `gh`.
- `atb export --json` keeps [schema 1](export.md). Session segments add
  `from`, `to`, `basis` and `usage`. Consumers can ignore these fields and
  `excluded.off_repo_time_window`. Disable the parse cache with
  `ATB_NO_CACHE=1` or `--no-cache`. `ATB_USAGE_DAYS` bounds usage scans.

CI covers Python 3.11–3.14 on Linux and Python 3.13 on macOS and Windows.
It also runs the `board-cost` performance benchmark and verifies the
console’s strict CSP with Playwright in Chromium and Firefox.

See the [guide](guide.md), [API reference](api.md) and
[release checklist](release.md).
