# The `atb serve` JSON API (v1)

`atb serve` (default <http://127.0.0.1:8766>) exposes a small versioned JSON
API. It is standard-library-only, read-only under `--read-only` or non-loopback
bindings (with CSRF-protected interactive actions on loopback), and reuses the
exact payload builders of `atb status`, `atb review --json`, `atb pr --json`,
`atb diff --json`, `atb standup --json`, `atb log`, and `atb sessions`: what
the CLI prints is what the API returns. The web UI under `/` is a client of
this API and the extension point for other tools.

All timestamps are ISO-8601 with offset (`...+00:00`); `time_local` fields are
rendered in the server's local timezone. JSON responses use `application/json; charset=utf-8`. The live stream uses `text/event-stream`.

## Conventions

- Unknown routes return `404` with `{"error": "..."}`; unknown task ids too.
- Unexpected failures return `500` with `{"error": "..."}` and never kill the
  server.
- Every request's `Host` header must be one of `127.0.0.1:<port>`,
  `localhost:<port>`, `[::1]:<port>` or the address given with `--host`;
  anything else — including a DNS name that resolves to 127.0.0.1 (DNS
  rebinding) — is rejected with `403` before any data is read. Requests
  carrying a non-local `Origin` header are rejected the same way. Requests
  without `Origin` (curl, tests) are fine.
- The server binds to `127.0.0.1` unless `--host` says otherwise; any
  non-loopback `--host` prints a warning (and when `--host` is a non-loopback
  hostname rather than an IP, reminds you to match the `Host` allow-list).
  To serve another machine on a LAN, pass the interface's actual IP or
  hostname rather than `0.0.0.0` so remote clients' `Host` headers are in the
  allow-list.

### HTTP compression and cache validation

Send `Accept-Encoding: gzip` to request compression. Successful (`200 OK`)
responses that benefit from compression carry `Content-Encoding: gzip`, and
all compressible `200 OK` responses (including static assets, console HTML, and
JSON API responses regardless of size) include `Vary: Accept-Encoding`. Error
responses are never compressed.

- **Static assets.** Packaged scripts, styles and translations use
  `Cache-Control: private, no-cache`. Identity and gzip representations carry
  distinct strong SHA-256 `ETag` values. The server selects a representation
  before comparing `If-None-Match`. A match returns `304 Not Modified` without
  a body. The server retains at most one compressed copy per file up to
  256 KiB and never caches task data or the token-bearing page in this store.
- **Console HTML.** `GET /` supports gzip when smaller but always sends
  `Cache-Control: no-store` with no `ETag` because the page embeds the current
  server run’s CSRF token.
- **JSON API.** The server compresses `200 OK` JSON bodies of 1024 bytes or
  more when the client advertises gzip and compression reduces size. Smaller
  bodies stay uncompressed (still carrying `Vary: Accept-Encoding`).

### Console security headers

The console sends a strict Content-Security-Policy (CSP). Only same-origin
scripts and connections are allowed. Inline styles and data images are the
exceptions. Objects, base URLs and framing are disabled.

```text
default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'
```

## Observe mode

`atb serve --observe` (or `atb serve` outside an atb repository, which falls
back automatically with a printed hint) serves **sessions only**: no git
repository and no `.taskboard/` are needed.

- `GET /api/v1/overview` returns `{"mode": "observe", "repo_root": null,
  "budgets": [], "generated_at"}` (task mode returns `"mode": "task"`).
- `GET /api/v1/sessions` behaves exactly as in task mode; sessions are all
  unmapped because there are no task worktrees to match.
- Every task endpoint (`/api/v1/tasks`, `/api/v1/tasks/{id}`,
  `/api/v1/tasks/{id}/prompt`, `/api/v1/tasks/{id}/diff`,
  `/api/v1/tasks/{id}/pr`, `/api/v1/tasks/{id}/run-log`,
  `/api/v1/tasks/{id}/run`, `/api/v1/tasks/{id}/run/cancel`,
  `/api/v1/tasks/{id}/pr-checks`, `/api/v1/issues/preview`, `/api/v1/conflicts`,
  `/api/v1/templates`, `/api/v1/standup`, `/api/v1/stats`, `/api/v1/events`,
  `/api/v1/archive`, `/api/v1/archive/restore`, `/api/v1/batch/check`,
  `/api/v1/batch/sync-preview`, `/api/v1/runners`, `/api/v1/scan`,
  `/api/v1/handoff`, `/api/v1/adopt`, `/api/v1/doctor`, `/api/v1/mcp-config` —
  both `GET` and `POST`) returns `404` with
  `{"error": "task endpoints are unavailable in observe mode ..."}`.
- `GET /api/v1/stream` keeps sending `refresh` events; in observe mode the
  page refreshes once per poll interval (no repository state to hash).
- The Host allow-list and Origin checks are unchanged.

## `GET /api/v1/overview`

The summary strip: `{"mode", "target", "repo_root", "upstream", "summary",
"active", "awaiting_review", "merged_today", "budgets", "generated_at"}`.

- `target` — the configured target branch (`target` in `config.toml`).
- `repo_root` — the repository being served; the UI uses it to put this
  project's sessions first.
- `upstream` — `{target, upstream, ahead, behind}` from local refs only
  (`upstream` is `null` without a configured upstream; nothing is fetched).
- `summary` — task count per status: `todo`, `doing`, `review`, `rework`,
  `done`, `dropped`.
- `active` — `doing + review + rework`; `awaiting_review` — `review`.
- `merged_today` — commits on the target whose subject matches the merge
  message pattern (`Merge <branch> (<id>: <title>)`), since local midnight.
- `budgets` — one entry per agent with a `[budgets.<agent>]` table in
  `config.toml` (empty list when none): `{agent, tokens_per_day,
  tokens_per_week, used_today, used_week, day_ratio, week_ratio,
  day_status, week_status, status}`. Usage is attributed to the local
  calendar day/week (Monday start) of each session's last activity;
  `used_*` is `null` when no session in that window recorded tokens, and
  `status` is one of `ok`, `near` (>= 80%), `over` (>= 100%), `no_data`.
  Tokens only — atb does not price anything.

## `GET /api/v1/doctor`

The Web Console’s **Health & MCP Setup Studio** reads repository health from
this endpoint. It is strictly read-only in normal, `--read-only` and `--demo`
modes and returns `404` in `--observe` mode. In a workspace, use `?repo=<name>`
to select a configured repository. Each request inspects the configuration
and task sheets in one pass to avoid duplicate disk reads and Git subprocesses.

Returns `{status, exit_code, demo, counts: {ok, info, warn, fail, total}, checks, adapters, generated_at}`.
`checks` contains the core `atb doctor` repository diagnostics (even when
`.taskboard/config.toml` has invalid TOML, returning HTTP `200` with a structured
`config: FAIL` diagnostic). `adapters` reports the eight AI session adapters
separately (inactive adapters have status `INFO` and are counted in `counts.info`).
The server sanitizes local host paths before returning diagnostics and refuses
symlinked or non-regular taskboard files.

## `GET /api/v1/mcp-config`

Generate a portable MCP client configuration without writing any client
files. This endpoint is strictly read-only in normal, `--read-only` and
`--demo` modes and returns `404` in `--observe` mode. In a workspace,
`?repo=<name>` selects a configured repository.

| Parameter | Accepted values | Default |
|---|---|---|
| `client` | `claude`, `codex`, `cursor`, `opencode` (v2), `opencode-v1`, `antigravity` | `claude` |
| `read_only` | `0` or `1`. Set to `1` for a read-only MCP server. | `0` |
| `scan_only` | `0` or `1`. Set to `1` for worktree scanning and handoffs only. | `0` |

Invalid, blank, or duplicate client or flag parameters (such as `read_only=` or
`read_only=0&read_only=1`) return `400`. For example,
`GET /api/v1/mcp-config?client=codex&read_only=1` returns
`{client, clients, read_only, scan_only, demo, tool_count, prompt_count, snippet, generated_at}`.
Copy `snippet` into the selected client’s configuration. It contains no raw
host paths. The flags configure the MCP server described by the snippet.

## `GET /api/v1/tasks`

`{"tasks": [...], "summary": {...}, "conflicts": {...}, "upstream": {...}, "generated_at"}` —
one row per task, the same shape `atb status --json` uses: `id`, `status`,
`agent`, `title`, `branch`, `missing`, `ahead`, `behind`, `changed_files`,
`violations`, `dirty`, `idle_seconds`, `test`, `depends`, `issue`,
`issue_url`, `ready` (`true`/`false`/
`null` outside review), `blockers` (`[{code, message}]`, stable codes:
`missing_branch`, `scope_violation`, `uncommitted`, `test_not_passed`,
`merge_conflict`, `doctor_fail`), plus advisory `warnings`.
`issue` is the optional linked GitHub issue reference (or `null`);
`issue_url` is strictly sanitized to `https://github.com/<owner>/<repo>/issues/<n>`
only — any invalid or unsafe URL is sanitized to `null`.

The console adds `created_at` to task rows and the SSE `progress` snapshot.
It contains the recorded ISO calendar date or timestamp, or `null` for missing
or invalid metadata. Date filtering and sorting run in the browser and do not
change the CLI output or the compact `notes` event.

For active tasks, `test` summarizes the latest evidence as `ok`, `fail`,
`stale` or null. The separate row flag `stale` refers to inactivity.
The server shares concurrent live list reads across tabs with the same
repository, activity mode and board state. Writes bypass this sharing.

Resource saver uses `?activity=paused` on the overview, task list and task
detail reads. The overview omits automatic budget calculations and returns an
empty `budgets` array. The list returns `activity_state: "paused"` and
`activity_source: "none"`. Session-derived idle warnings are suppressed.
Details return `usage_state: "paused"` and an empty `usage` object.
These reads still check worktrees, conflict evidence and test results.
The CLI switch `atb serve --low-resource` sets the tab's initial preference.
It does not disable explicit requests to the normal endpoints.

The standard console uses `?activity=deferred` to avoid waiting for session history.
It returns `activity_state` (`pending`, `ready` or `unavailable`),
`activity_source` (`worktree_or_branch`) and `other_worktrees` (a count,
or null if unavailable). It matches 30 days of session metadata by checkout
or branch. The default request and `atb status` also use tool events and task
time windows. Stale warnings wait for the first successful scan.
Active rows can include `runner_active` or the last `runner_exit`. A writable
console without `--redact` can also include `latest_note` with a timestamp
and up to 160 characters. No runner output is included in the list.

## `GET /api/v1/tasks/{id}`

The optional `?activity=deferred` query returns `usage_state` and fills
token totals in the background. A missing or retired branch returns
`history_only: true`, empty diff files and `ready: false`. The sheet,
notes and recorded test history remain available.

An optional `pr_url` on a sheet is exposed in the task, list and progress
snapshot only for a canonical HTTPS GitHub pull request URL. The link
records a local association. The server does not contact GitHub or infer a
merge from it.

The response adds events, sheet fields and runner details to [`atb review --json`](#atb-review---json).

`{id, title, agent, status, branch, base, body, allow, deny, depends, blocks,
has_runner, last_agent_run, issue, issue_url, scope{denied, outside,
uncommitted}, test{result, last_run}, activity{dirty, idle_seconds,
rework_count, status_history}, doctor_fails, diffstat{files, totals},
conflicts, pending, mergeable, drift, acceptance[{text, checked}], notes, usage,
ready, blockers, warnings, events}`. `issue` and `issue_url` expose optional
GitHub issue metadata with the same strict sanitization (`issue_url` accepts
only `https://github.com/<owner>/<repo>/issues/<n>`; invalid or unsafe URLs
are sanitized to `null`). `usage` is the token usage of the
agent sessions mapped to this task: `{sessions, with_usage, missing}` plus
any of `input`, `output`, `cache_read`, `cache_write`, `total` that were
recorded (tokens only — atb does not price them; for Codex `input`
already includes `cache_read`, so `total` does not add it again). `blockers` are the reasons a merge is
refused, including a conflict with the target or stale test evidence.
Overlaps with other active tasks appear in `warnings` and are advisory.

`events` is the chronological `atb log` event list (`status`, `test`,
`rework`, `merge`), each `{kind, timestamp, time_local, text, ...}`.

## `GET /api/v1/tasks/{id}/prompt`

`{id, text}` — the English handoff prompt for the task (what `atb prompt
--lang en` prints). This is what the UI's "copy handoff" button puts on the
clipboard. No task state is changed.

## `GET /api/v1/events?day=YYYY-MM-DD&days=N&task=ID`

The day's timeline for the swimlanes: `{"events": [{task, title, agent,
kind, timestamp, time_local, text, from, to, exit_code, commit, by, note}],
"count", "range"}`. `kind` is `status`, `test`, `rework`, `merge` or
`note`; `note` events carry the author in `by` and the full text in
`note`. With `day`,
events are filtered to the server's local calendar day; with `days=N`, to
the last N local days (`range` says which). With `task`, to one task.
Without any window, all events are returned (this walks each task's
history, so prefer `day`/`days` for polling).

## `GET /api/v1/sessions?since=SPEC&adapter=NAME`

Exactly what `atb sessions --json` prints: `{"since", "since_spec",
"redacted", "adapters", "sessions", "unmapped"}`. Sessions come from the
read-only adapters (Antigravity, Claude Code, Cline/Roo Code, Codex, Cursor,
Gemini CLI, OpenCode, Windsurf, plus plugins registered under the
`agent_taskboard.adapters` entry-point group) and map to tasks by worktree cwd first, branch second; unmapped
sessions are free sessions. See `atb sessions --help` for `--since` syntax
(`6h`, `3d`, a date, ISO). Message summaries (`last_message`) are truncated
by the adapters; starting the server with `atb serve --redact` sets
`"redacted": true` and replaces every session row's `last_message` with
`null` (matching `atb sessions --redact`). Without `--redact`, `"redacted"`
is `false` and the API returns the truncated summaries as before.

## `GET /api/v1/stream`

Server-sent events. The server re-checks `.taskboard/` (file mtimes/sizes)
and the current `HEAD` every `--poll` seconds (default 5) and emits:

```
event: refresh
data: {"type": "refresh", "checksum": "…"}
```

A refresh is sent on connection, on relevant Git or board changes, and
when background summaries become available. Active branch tips, checkout
registrations and dirty-file metadata are sampled across tabs. At most
256 dirty paths per checkout are inspected per sample. Larger sets get a
periodic refresh after 15 seconds. The poll interval and Git runtime affect
delivery latency.

`GET /api/v1/stream?progress=1` also sends a `progress` event before Git
checks on connection and whenever task sheets or eligible notes change.
Its `tasks` array includes IDs, titles, status, agent, branch, dependencies
and optional note previews under the same restrictions as the task list.
It never asserts merge readiness. Reconcile with the next `refresh`.
The console discards results that predate a newer sheet snapshot, checks
again on return to the tab and retries failed reads. Hidden live tabs close
the event stream and suspend their periodic readers. Tabs for the same board
share the sampled sheet and note snapshot. A new or resumed connection
checks file metadata before its first event, even within an existing tab's
poll interval. Repeated identical Git probes
can wait up to four seconds before the next polling tick schedules a new
probe. Task and note notifications remain independent of those probes.

On a server started with `--low-resource`, the progress stream reuses only
clean results from Git. It still checks registered branches and metadata for
saves, additions, deletions and staging at the normal probe interval. Reuse
expires after 30 seconds even if unchanged. This limit is independent of
task and note delivery. The check covers up to eight registered active
checkouts with up to 512 entries each and indexes up to 64 KiB. Dirty,
large, linked-through-symlink and uncertain layouts use Git directly.
Task lists, reviews, and mutations always perform their own checks.
The resource-saving progress stream samples task sheets, eligible notes
and test receipts separately. For the remaining metadata it checks files
directly under `.taskboard/`, `agent-runs/` and `archive/`. Unrelated
nested exports and build directories do not trigger board refreshes.

### Incremental note previews

The console requests `GET /api/v1/stream?progress=1&delta=notes`.
On writable, unredacted boards, the first `progress` snapshot advertises
`"note_updates":true`. A note-only change then sends a `notes` event
with one entry per affected task. Merge by ID and retain Git results.

```text
event: notes
data: {"updates":[{"id":"T005","latest_note":{"timestamp":"2026-01-01T12:00:00+00:00","text":"Review ready"}}]}
```

A preview contains at most 160 text characters. A null preview clears it.
A note alone does not require a full board read. Task sheet edits, test
receipts and Git changes still cause a refresh. Every connection starts
with a full snapshot, so reconnecting needs no event cursor. Omitting
`delta=notes` keeps the original progress and refresh events.

Use `GET /api/v1/tasks/<ID>/notes` for an open drawer. The response
`{"id":"T005","notes":[...]}` includes up to three entries, oldest
first, with `timestamp`, `by` and full `text`. Read-only and redacted
boards return HTTP 403 and omit note content from the stream.

## `GET /api/v1/conflicts`

Cross-task conflicts and baseline drift across active tasks (same payload as
`atb conflicts --json` plus `generated_at`): `{"conflicts", "mergeable",
"pending", "drift", "errors", "generated_at"}`.

## `GET /api/v1/scan`

Worktree Radar scans the selected repository, including worktrees without
task sheets. Both this endpoint and `GET /api/v1/handoff` work in
`--read-only` and `--demo` modes and return `404` in `--observe` mode.

| Optional query parameter | Meaning |
|---|---|
| `repo` | Workspace repository name. Use the same name for handoff and adoption. |
| `file` | Exact repository-relative Git path, such as `src/cart.ts`. |
| `lines` | `lines=1` (default) requests line reviews. `lines=0` turns off the explicit request. Task matching can still produce reviews. Other values return `400`. |

For example, `GET /api/v1/scan?file=src%2Fcart.ts&lines=1` returns a
snapshot without server-resolved host worktree root paths (only safe checkout
basenames are returned; repository-relative file names, branch names, and
stored task metadata can still be private).

- `worktrees[]` includes each worktree's scan-local `id` (such as `W2`),
  `branch`, linked `task_id` (null if unmanaged) and eligibility flag
  `adoptable`. When false, `adopt_reason` explains why, for example
  `main`, `tracked`, `detached` or `target_branch`.
- `counts.tracked` and `counts.adoptable` count worktrees already linked to
  tasks and those eligible for adoption, respectively.
- `reviews[]` adds English and Chinese locations (`location_en` and
  `location_zh`) to the [line reviews](#atb-scan---lines---json). Only
  findings with an `id` can produce a draft. Pass that `id` and the same
  record's `file` to Handoff Studio.
- Check `errors`, `exit_code` and `unreviewed` before treating an empty
  list of reviews as a clean scan.

## `GET /api/v1/handoff`

Supply `finding` (the 20-hex-digit lowercase review ID) and `file` (the exact
repository-relative Git path). Optional parameters are `repo` (workspace
name), `owner` (an eligible `W<n>` worktree ID, omitted for joint review)
and `lang` (`en` by default, or `zh`). Invalid arguments return `400`.

The server revalidates the finding against the live repository and returns
a private, copy-ready draft (`200` with `id`, `file`, `lang`, `action`,
`owner`, `recipient`, `draft` and `sent: false`). It neither changes Git
state nor sends a message. If the worktrees have changed and the finding
is stale, the response is `409` with `{"stale": true}` and an `error`
message. Scan again and select a fresh finding before requesting another draft.

## `GET /api/v1/templates`

Configured `[templates.<name>]` presets from `.taskboard/config.toml`:
`{"templates": [{name, agent, allow, deny, test, body}], "errors": [...],
"generated_at"}`. Invalid entries are listed in `errors` and skipped so valid
templates remain usable.

## `GET /api/v1/archive`

Read-only archive preview and archived-sheet listing (returns `404` in observe
mode; works in `--read-only` mode; accepts `?repo=<name>` in workspace mode):
`{"candidates", "skipped", "archived", "count", "candidate_count"}`.

- `candidates[]` — eligible `done`/`dropped` sheets safe to archive:
  `{id, status, title, agent, source, destination, created}`.
- `skipped[]` — finished sheets blocked by safety guards (leftover
  worktree/branch or referenced by an active task's `depends`):
  `{id, status, reason}`.
- `archived[]` — task sheets currently under `.taskboard/archive/`:
  `{id, status, agent, title, created, path}`.
- `count` — number of sheets in `archived`; `candidate_count` — number of
  sheets in `candidates`.

## `GET /api/v1/batch/sync-preview`

Strictly read-only dry-run sync prediction across all active tasks (`doing`,
`review`, `rework`) against the repository's configured target branch using
`git merge-tree` without mutating any worktree (returns `404` in observe mode;
works in `--read-only` mode; accepts `?repo=<name>` in workspace mode):
`{"target", "total", "clean", "conflicts", "up_to_date", "results"}`.

- `target` — configured target branch name.
- `total`, `clean`, `conflicts`, `up_to_date` — summary counts across active
  tasks.
- `results[]` — `{id, branch, ahead, behind, state, conflicts}` where `state`
  is `"clean"`, `"conflict"`, `"up_to_date"`, or `"missing"`, and `conflicts`
  is a sorted list of conflicting file paths.

## `GET /api/v1/runners`

Read-only metadata about configured `[runners.<agent>]` entries and built-in
runner presets (returns `404` in observe mode; works in `--read-only` mode;
accepts `?repo=<name>` in workspace mode):
`{"configured": [{agent, timeout, has_command}], "presets": [...]}`.

- Entries using Antigravity's stream protocol include `protocol: "agy"`.
  Raw commands and environment variables are omitted. The optional
  `atb serve --enable-antigravity` switch registers the built-in `antigravity`
  runner for this process only, preserving an existing entry. It requires
  one writable loopback repository and is unavailable in demo mode.

## `GET /api/v1/standup?since=24h&lang=en&agent=NAME`

Strictly read-only daily multi-agent standup digest matching `atb standup --json`
(returns `404` in observe mode; accepts `?repo=<name>` in workspace mode):
`{"window", "summary", "shipped", "ready", "blocked", "in_progress", "up_next",
"waiting_on_deps", "conflicts", "markdown", "text"}`.

- Query parameters:
  - `since` — activity window for `shipped` (`done`) tasks: `12h`, `24h`, `3d`,
    `7d`, `YYYY-MM-DD`, or ISO-8601 (default: `"24h"`; invalid specs return
    `400`).
  - `lang` — rendered `markdown` / `text` language: `"en"` or `"zh"` (default:
    `"en"`).
  - `agent` — optional agent name filter.
- `window` — `{since_spec, since_iso, generated_at, agent_filter}`.
- `summary` — `{shipped, ready, blocked, in_progress, stale, up_next,
  conflicts, total_active}`.
- `shipped[]` — `{id, title, agent, status, branch, finished_at}`.
- `ready[]` — merge-ready `review` tasks: `{id, title, agent, branch, ahead,
  behind, files_changed, last_note}`.
- `blocked[]` — blocked `review` tasks: `{id, title, agent, branch, blockers,
  last_note}` (`blockers` is an array of stable blocker codes).
- `in_progress[]` — active `doing`/`rework` tasks: `{id, title, agent, status,
  branch, ahead, dirty, stale, stale_reason, idle_seconds, last_note}`.
- `up_next[]` — dispatchable `todo` tasks whose `depends` are all `done`:
  `{id, title, agent, depends}`; `waiting_on_deps` counts remaining `todo`
  tasks waiting on unfinished dependencies.
- `conflicts` — same structure as `atb conflicts --json` (`{conflicts,
  mergeable, pending, drift, errors}` when active tasks exist, or `{conflicts: [],
  drift: []}` when none).
- `markdown` / `text` — pre-rendered copy-ready Markdown and terminal text in
  the requested `lang`.

## `GET /api/v1/stats?since=YYYY-MM-DD&agent=NAME&tokens=0|1`

Per-agent throughput, rework rate, median/P90 cycle time, test failure rate,
and configured token budgets (checksum-cached on the server; `tokens=0` by
default to avoid extra session-store scans): `{"since", "agent_filter",
"agents", "missing_history_total", "budgets", "generated_at"}`.

## `GET /api/v1/tasks/{id}/diff?file=PATH`

Structured bounded unified git diff for a started task against its effective
merge-base (`base...branch`), plus any uncommitted worktree diff: `{"id",
"base", "branch", "truncated", "files", "uncommitted_files"}`. Each file entry
includes `{path, old_path, status, scope, binary, additions, deletions,
truncated, hunks[{header, lines[{kind, old_no, new_no, text}]}]}` where
`scope` is `"ok"`, `"outside"`, or `"denied"` (evaluating both sides of
renames and keeping the worst severity). Invalid or traversal `file`
parameters return `400`.

## `GET /api/v1/tasks/{id}/pr?lang=en|zh`

Strictly read-only evidence-backed GitHub Pull Request description payload
matching `atb pr ID --json`: `{"id", "title", "status", "agent", "target",
"base", "base_ref", "branch", "pr_title", "gh_command", "closes", "ready",
"blockers", "summary", "commits", "diffstat", "scope", "test", "merge",
"target_conflicts", "acceptance", "notes", "markdown"}`. `closes` is `"#N"` or
`"owner/repo#N"` when the task sheet links a GitHub issue via `issue` /
`issue_url` (for example from `atb new --from-issue`), or `null` otherwise; when
present, `markdown` automatically appends `Closes <ref>`. Internal `## 返工` /
`## Rework` sections are stripped from `summary` and `markdown`; blockers emit a
GitHub `> [!WARNING]` block. Defaults to `lang=en`.

## `GET /api/v1/tasks/{id}/run-log`

Read-only metadata, live execution status, and captured log tail of the most
recent `atb run` execution for a task: `{"id", "has_run", "last_run",
"log_tail", "running", "run_id", "elapsed"}`. `"running"` is a boolean indicating whether a
background runner launched via `POST /api/v1/tasks/{id}/run` is currently
active for this task (the Web Console polls this endpoint every 2.5s while
`"running": true` and displays a pulsing `Running…` badge until completion).

## `GET /api/v1/workspace`

Server capabilities and multi-repository workspace command-center summary:
`{"enabled", "active", "read_only", "demo", "repo_name", "repos", "attention",
"totals", "generated_at"}`.

- `repos[]` — one summary object per configured repository: `{name, available,
  error, active, doing, review, rework, todo, done, dropped, total, ready,
  blocked, stale, conflicts}`. Unavailable or broken repositories are isolated
  with `available: false` and an `error` message without failing the endpoint.
- `attention[]` — priority-sorted cross-repo attention queue (`conflict` →
  `stale` → `blocked` → `ready`, capped at 24 items): `{repo, kind, task, peer,
  title, agent, detail}` (`kind` is `"conflict"`, `"stale"`, `"blocked"`, or
  `"ready"`; `peer` is the conflicting peer task id or `null`).
- `totals` — aggregate counts across available repositories: `{repos,
  available, active, review, ready, blocked, stale, conflicts, total}`.
- `generated_at` — ISO-8601 UTC timestamp when the summary was collected.

When `atb serve --workspace FILE` is active, any task/overview/events/
conflicts/templates/standup/stats/archive/batch/runners/issues/doctor/mcp-config or write endpoint
accepts `?repo=<name>` to select one configured repository by name (unknown
names return `404`; arbitrary filesystem paths are rejected).

## Interactive write endpoints (`POST`, loopback only)

In observe mode, all `POST` task endpoints return `404` (`task endpoints are
unavailable in observe mode ...`). When `--read-only` or a non-loopback
`--host` is active, write endpoints return `501`. When enabled, every `POST`
requires the per-run CSRF token from `<meta name="atb-token">` in header
`X-ATB-Token` alongside the existing Host, Origin, and `Sec-Fetch-Site` checks
(and supports `?repo=<name>` in workspace mode):

- `POST /api/v1/tasks/{id}/pr-checks` — [read a PR snapshot](#pr-checks) using local
  `gh`. Requires the current action token. No task write or workflow operation.
- `POST /api/v1/adopt` — preview or register an unmanaged worktree from
  Worktree Radar. Both actions require the `X-ATB-Token` CSRF header and
  return `501` under `--read-only` or `404` in `--observe` mode.
  Send JSON `{worktree_id, expected_branch, expected_head?, agent?, title?, allow?, deny?, depends?, dry_run?}`.
  Copy `worktree_id` (matching `^W[1-9][0-9]*$`) and `expected_branch` from
  the same scan row's `id` and `branch`. The server revalidates the branch (and
  optional `expected_head` commit SHA) both before and inside adoption so a
  concurrent checkout or commit cannot silently select a different branch or
  revision. A changed branch or HEAD returns `409` (`{"stale": true}`) and a
  missing worktree returns `404`.
  Rescan in either case. Arbitrary filesystem paths are never accepted.
  Providing `worktree`, `path` or `test` returns `400`.

  ```json
  {"worktree_id":"W2","expected_branch":"feature/cart","agent":"codex","dry_run":true}
  ```

  **Omitting `dry_run` creates a task.** Use a strict JSON boolean
  (`dry_run: true`) for a preview (`200`, `id` and `sheet_path` are null).
  After reviewing the scope, send the previewed `allow` globs and `expected_head`
  with `dry_run: false` to pin the confirmed scope and revision (`201`). Both
  responses use a sanitized `worktree_name` (basename only) rather than the
  server-resolved host worktree root. The new task's `sheet_path` is
  repository-relative, for example `.taskboard/tasks/T002.md`.
- `POST /api/v1/issues/preview` — fetch a strictly read-only GitHub Issue
  preview via local `gh issue view` for the `+ New task` quick-import bar
  (CSRF-protected, loopback-only, returns `404` in observe mode, `501` under
  `--read-only`, and `400` in `--demo` mode without ever invoking `gh` or
  touching the network; supports `?repo=<name>` in workspace mode). JSON body:
  `{"ref": "#42", "issue_repo"?: "owner/repo", "lang"?: "en"|"zh"}` (`ref`
  accepts `42`, `#42`, `owner/repo#42`, or a GitHub issue URL). Sanitizes
  `issue_url` strictly to `https://github.com/<owner>/<repo>/issues/<n>` (or
  `null`) and returns `200 {"issue", "issue_url", "number", "title",
  "suggested_title", "body", "labels", "state"}` (invalid arguments or `gh`
  errors return `400 {"error": "..."}`).
- `POST /api/v1/tasks` — create a task sheet (`title`, optional `template`
  referencing `[templates.<name>]`, `agent` required unless supplied by
  `template`, optional `allow`, `deny`, `depends`, `body`, plus
  optional `issue` — string up to 120 chars with no control characters — and
  optional `issue_url`, which is strictly validated against
  `https://github.com/<owner>/<repo>/issues/<n>` only; invalid or non-GitHub
  URLs return `400`). Persisted `issue` / `issue_url` metadata automatically
  enables `Closes #N` in `atb pr` / `GET /api/v1/tasks/{id}/pr`. Returns
  `201 {"task", "lint"}`. A `test` field returns `400`, even if empty or null.
- `POST /api/v1/tasks/{id}/edit` — edit an unfinished task sheet (`title?`,
  `agent?`, `allow?`, `deny?`, `depends?`, `body?`; refuses `done`/`dropped`
  and rejects dependency cycles). Returns `200 {"task", "lint"}`.
  Optionally send `expected_revision`, the SHA-256 hex digest of the exact
  task sheet bytes you read from `.taskboard/tasks/<ID>.md`. If omitted or
  null, the server uses the revision it loaded at the start of this edit.
  Blank strings and values other than strings or null return `400`. The server checks the revision
  under the storage lock before atomically replacing the sheet. A mismatch
  returns `409 Conflict` with an `error` and leaves the newer sheet intact.
  Reload it and reconcile your edits before retrying.
  As on create, the presence of `test` returns `400`.
  Configure test commands in `.taskboard/config.toml` or select a trusted
  `[templates.<name>]` when creating a task. `run_tests` on check is a switch.
- `POST /api/v1/tasks/{id}/start` — start/resume worktree (`force?`).
- `POST /api/v1/tasks/{id}/sync` — preview (`dry_run: true`, read-only
  `git merge-tree`) or sync a task branch onto target (`mode: "rebase"|"merge"`;
  automatically aborts and returns `409` with `conflicts` on merge/rebase conflict).
- `POST /api/v1/tasks/{id}/check` — scope check + optional tests
  (`run_tests?`, `strict?`).
- `POST /api/v1/tasks/{id}/note` — append a milestone note (`text`, `by?`).
- `POST /api/v1/tasks/{id}/review` — move `doing`/`rework` into `review` and
  return the refreshed review payload.
- `POST /api/v1/tasks/{id}/rework` — move to `rework` with required `note`.
- `POST /api/v1/tasks/{id}/done` — verify readiness and optionally `--merge`
  / `--clean` locally (never pushes; returns `409` with `blockers` when not
  ready).
- `POST /api/v1/tasks/{id}/run` — preview or launch a **strictly
  pre-configured** runner from `.taskboard/config.toml` or the local server switch
  (CSRF-protected, loopback-only, returns `404` in observe mode, `501` under
  `--read-only`, supports `?repo=<name>`). **Security guard**: any request body
  containing `cmd`, `command`, `cmd_override`, `preset` or `protocol` is rejected with
  `400`. Optional JSON body: `{dry_run?: bool, start?: bool, lang?: "en"|"zh"}`:
  - `dry_run` defaults to `true`: previews the shell-quoted command, prompt
    path, log path, timeout, and worktree (`worktree_exists: bool`) without
    creating a worktree, writing files or launching a runner (`200`).
    For `protocol = "agy"` the response includes a local `prompt_preview`.
    The launch request re-reads the task.
  - `dry_run: false`: starts the configured runner asynchronously in the task's
    worktree (`200 {"id", "agent", "dry_run": false, "started": true,
    "running": true, "worktree_started": bool}`). Passing `start: true`
    starts/resumes a `todo`/`rework` worktree first. Live execution returns
    `400` in `--demo` mode, `400` if no `[runners.<agent>]` is configured or
    the task is not started (when `start` is false), and `409` if a run is
    already active for that task.
- `POST /api/v1/tasks/{id}/run/cancel` — send `{}` with the same CSRF header
  to stop the active runner process group. Success returns `200` with `id`,
  `cancelled: true`, `was_running` and `pid`. An idle task or a failed
  cancellation returns `409`.
  Read the final log with `GET /api/v1/tasks/{id}/run-log`.
- `POST /api/v1/archive` — apply safe archiving of eligible `done`/`dropped`
  sheets into `.taskboard/archive/` (never auto-commits or pushes). Optional
  JSON body: `{ids?: string[], older_than_days?: int >= 0, keep_recent?: int >= 0}`
  (invalid IDs or field types return `400`). Returns `200 {"applied": true,
  "moved", "candidates", "skipped", "errors"}`.
  An explicit empty selection (`ids=[]`, JSON `{"ids":[]}`) moves nothing
  and returns four empty arrays. Omitting `ids` or passing `null` considers
  all eligible tasks subject to the filters.
- `POST /api/v1/archive/restore` — restore one archived task sheet back to
  `.taskboard/tasks/`. JSON body: `{"id": "T001"}` (malformed or traversal IDs
  return `400 {"error": "invalid task id"}`; missing archived sheet returns
  `404`). Returns `200 {"id", "source", "destination", "restored": true}`.
- `POST /api/v1/batch/check` — run scope & dirty checks (and optional tests)
  across all active tasks (`doing`, `review`, `rework`). Optional JSON body:
  `{run_tests?: bool, strict?: bool}` (both default to `false`). Returns
  `200 {"total", "ok", "failed", "results": [{id, status, ok, ahead, behind,
  changed_files, denied, outside, uncommitted, error, test?}]}`.

## Native MCP server (`atb mcp`)

`atb mcp` serves JSON-RPC 2.0 over stdio, with newline-delimited JSON and
legacy `Content-Length` framing. Clients can use the `initialize` handshake
(2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25) or per-request metadata
and `server/discover` (2026-07-28). Discovery and resource reads in the latter
mode return `ttlMs=0` and `cacheScope="private"`.

### File review prompt

All server modes advertise `prompts`. Clients can discover `atb_review_file`
with `prompts/list` and request one text message with `prompts/get`.

```json
{"name":"atb_review_file","arguments":{"file":"src/cart.ts","lang":"zh"}}
```

`file` must be a printable, repository-relative path. Only `--demo` supplies
a default (`src/cart.ts`). `lang` accepts `en` (default) or `zh`. Bad arguments
and unknown templates return `-32602`. Fetching a template reads no checkout
data and runs no tools. Using the message asks the host for a detailed file
scan, an explanation of partial results, and a joint draft when there is
one eligible finding. Review the message and the host's access before use.

### Scan tools

`atb mcp --repo PATH --scan-only` exposes just two read-only tools and one
resource. This also applies automatically to a checkout without a board at
startup. `atb mcp --demo` creates a disposable repository, limits access to
the same tools, and includes `demo: true` in successful results. A host can
use `--print-config CLIENT` with either mode. It does not edit host settings.
`--print-config opencode` emits JSON with `mcp.servers.agent-taskboard` for
OpenCode 2. `--print-config opencode-v1` retains `mcp.agent-taskboard`.
The equivalent OpenCode commands are `atb mcp-config --format v2` (default)
and `atb mcp-config --format v1`. Both use an argv array. `--print-config all`
shows the current format for each client.

| Call | Arguments | Result |
|---|---|---|
| `atb_scan` | `{file?, current_only?, details?, offset?, with_tasks?}` | `{counts, exit_code}` plus the fields below when `details=true` |
| `atb_handoff` | `{file, finding, owner?, lang?, current_only?, with_tasks?}` | A freshly checked [draft](#atb-scan---file-path---handoff-id---json) |
| `resources/read` | `{"uri":"atb://scan"}` | The default scan result as JSON text |

Both tools return the same JSON object as `structuredContent` and as JSON
text in `content[0].text`. Invalid arguments or stale proposals set `isError`.
A committed conflict is a successful scan with `exit_code=1`. An incomplete
scan reports `exit_code=2` and cannot produce a draft.

Boolean options default to false. `current_only` restricts pairs to those
involving the server's checkout. Reuse it on both calls to keep the same
line budget for that checkout, especially when many worktrees touch one file.
`file` is an exact relative Git path. A detailed result adds the following fields.

- `edits[]` contains `{id, pending, committed}` for checkouts touching the requested file, including single-sided edits.
- `findings[]` pages all pair/file matches with confirmed conflicts first. Analyzed files follow the [review schema](#atb-scan---lines---json). `unreviewed` counts comparisons beyond the line budget. Their records retain `kind`, `a`, `b` and `file` with `position: "unknown"`, `reason: "budget"`, `action: "scan_file"`, empty `owners` and no draft ID. Retry with the exact file. If many pairs still share that file, use `current_only=true` for pairs involving the server's checkout. Other pairs can still require manual review.
- `unmerged[]` lists `{id, file}` index conflicts. `errors[]` contains unique error codes.
- `worktrees[]` includes `{id, branch, current, task?}` for this page and the server checkout. A detached checkout has `branch: null`. Absolute directories, commit IDs and code are omitted.
- `next_offset` is null or the next nonnegative integer to send as `offset` with identical filters. Each of `edits`, `findings` and `unmerged` returns up to ten entries per call. Each page rescans, so recheck after concurrent changes.

For example, call `atb_scan` with `{"file":"src/cart.ts","details":true}`.
Copy the chosen record's `id` to `finding` and reuse its `file` for `atb_handoff`.
Set `lang` to `en` (default) or `zh`. Omit `owner` for joint review.
`with_tasks` is available only in board mode and requires `details=true`
on the scan. Use the same value on the handoff. It can add task IDs, agent
names and scope matches. A scan never returns task bodies or session records.

### Board tools

With an initialized board, `atb mcp` exposes **24 tools** by default.
The single bilingual [file review prompt](#file-review-prompt) is listed separately.

- **15 read-only tools** include the [scan tools](#scan-tools) `atb_scan` and `atb_handoff`,
  `atb_status`, `atb_next`, `atb_show`, `atb_prompt`, `atb_conflicts`,
  `atb_lint`, `atb_doctor`, `atb_log`, `atb_diff`, `atb_stats`, `atb_pr`
  (`{id, lang?, include_notes?}`), `atb_standup` (`{since?, agent?, lang?}`),
  and `atb_archive_list` (`{before?, older_than_days?, keep_recent?}` — previews
  eligible/skipped archive candidates and lists archived sheets under
  `.taskboard/archive/`).
- **9 write tools** (disabled under `--read-only`): `atb_new` (accepts
  `{title?, agent?, template?, from_issue?, issue_repo?, allow?, deny?,
  depends?, body?}` — `title` is optional when `from_issue` is provided,
  importing a GitHub Issue via read-only `gh issue view` and persisting
  `issue`/`issue_url` so `atb_pr` emits `Closes #N`; `agent` is optional when
  `template` defines one), `atb_edit` (`{id, title?, agent?, allow?, deny?,
  depends?, body?}` on an unfinished task), `atb_start`, `atb_check`, `atb_note`
  (omitting `text` lists notes), `atb_review`, `atb_rework`, `atb_sync`
  (defaults to `dry_run: true`), `atb_archive_apply` (`{ids?, before?,
  older_than_days?, keep_recent?, restore_id?}` — moves eligible
  `done`/`dropped` sheets into `.taskboard/archive/`, or restores an archived
  sheet back to `.taskboard/tasks/` when `restore_id` is provided).
  For archive moves, `ids=[]` selects nothing, just as in HTTP.
- `atb_new` and `atb_edit` reject any `test` key (including `null`) with
  `isError: true`. Only locally configured tests can run via `atb_check`.
- **5 fixed resources** include `atb://scan`, `atb://status`, `atb://conflicts`, `atb://stats` and
  `atb://standup` (24h standup digest with `markdown` and `text`).
  Each task also exposes `atb://tasks/<ID>`.

# CLI `--json` output contracts

Every command that accepts `--json` (33 commands)
has a machine-readable contract fixture in
`tests/fixtures/json_contracts/<command>.json`. `tests/test_json_contracts.py`
runs each command in a temporary repository and checks that the output contains
every contract key with the same value type. **Adding a key is allowed**;
removing a key or changing its type fails the test with the offending key path.
Fields captured as `null` are only required to exist (their populated type is
unknown), and array item shapes are merged across the whole array.

The fixtures are the full source of truth; the summaries below list the keys
and what they mean. All object keys are required unless marked optional.
Timestamps are ISO-8601 strings with offset; durations are seconds unless noted.

## `atb init --json`

Object: `initialized` (true when this call created `.taskboard/`),
`already_exists`, `config_path`, `gitignore` (paths written), plus `target`,
`test`, `detected_stack`, `agent_rules` (null or `{path, action}`), and
`hooks` (null or `{hooks_dir, installed, updated, unchanged}` when `--hooks`
was passed).

## `atb new --json`

Object: `id`, `path` (new task sheet), `title`; optional `like` (source task
id when `--like` was used), `template` (named template when `--template` was
used), `issue` and `issue_url` (when `--from-issue` linked a GitHub issue),
and `copy_path` (when `--copy-to` copied the sheet). With `--dry-run`
the payload instead has `dry_run: true` and `sheet` (complete sheet text)
alongside `id`, `path`, `title` (and optional `like`/`template`/`issue`/
`issue_url`). With `--list-templates --json`, returns
`{"templates": [{name, agent, allow, deny, test, body}], "errors": [...]}`.

## `atb adopt --json`

`atb adopt WORKTREE --agent AGENT --json` returns `worktree`, `branch`,
`base`, `head`, `agent`, `title`, `allow`, `deny`, `depends`, `dirty`,
`committed_files`, `uncommitted_files`, their union `changed_files` and
`warnings`. With `--dry-run`, `dry_run` is true, `adopted` is false and
`id` and `path` are null. A successful write returns `dry_run: false`,
`adopted: true` and the new task ID and sheet path.

## `atb list --json`

Array of `{id, status, agent, title}`.

## `atb show --json`

Object with the full sheet: `id`, `title`, `agent`, `status`, `base`, `branch`,
`allow` (array of globs), `deny`, `depends` (array of task ids), `test`
(command string), `created`, `body` (markdown).

## `atb start --json`

Object: `id`, `status` (now `doing`), `base` (commit the worktree branched
from), `branch`, `worktree` (absolute path), `lint` (preflight lint payload
matching `atb lint --json`, or `null` with `--no-lint`).

## `atb prompt --json`

Object: `text` (handoff prompt), `worktree`, `branch`. With `--copy` the
prompt may also be copied to the clipboard without changing the JSON on stdout.

## `atb check --json`

Single-task object: `id`, `ahead`, `behind` (task branch vs target),
`changed_files`, `denied` (paths), `outside` (paths), `uncommitted` (paths),
`ok` (no scope violation and, with `--test`, a passing test). With `--test`,
`test` includes `exit_code`, `duration`, `output`, `head_sha` and `dirty`.
With home isolation, `home_writes` flags writes to the temporary home.
`test.home_files` lists up to 20 paths and `test.home_files_more` counts the rest.

Batch mode (`atb check --all [--test] [--strict] --json`):
`{"tasks": [...], "ok": bool}` where each item in `tasks` is a single-task
check result (or `{id, ok: false, error}` if an active task failed to check).

## `atb sync --json`

Single-task object: `id`, `branch`, `target`, `mode` (`"rebase"` or
`"merge"`), `dry_run`, `ahead`, `behind`, `up_to_date`, `synced`, `clean`,
`conflicts` (plus `before`/`after` commits when synced, or `error`/`restored`
with exit code 1 on conflict).

Batch mode (`atb sync --all [--dry-run] [--rebase|--merge] --json`):
`{"tasks": [{ok, ...}], "ok": bool, "mode": "rebase"|"merge", "dry_run": bool}`.

## `atb status --json`

Object: `tasks` and `summary`.

- `tasks[]` — one row per task: `id`, `status`, `agent`, `title`, `branch`,
  `missing` (branch or worktree missing), `ahead`, `behind`,
  `changed_files`, `violations` (count), `test` (last test summary or null),
  `dirty`, `idle_seconds`, `file_activity_at`, `session_activity_at`,
  `stale`, `stale_reason`, `ready` (`true`/`false`/null outside review),
  `blockers` and `warnings` (`[{code, message}]`).
- `summary` — counts per status (`todo`, `doing`, `review`, `rework`, `done`,
  `dropped`) plus `upstream`: `{target, upstream, ahead, behind}` from local
  refs.

## `atb next --json`

Object: `agent` (filter, or null), `awaiting_review`, `in_progress`,
`dispatchable`, `agent_doing`, `counts`.

- `awaiting_review[]` — `{id, status, agent, title, branch, commits,
  last_commit_at, wait_seconds, wait, violations}`.
- `in_progress[]` — `{id, status, agent, title, branch, commits, dirty,
  idle_seconds, idle}`.
- `dispatchable[]` — `{id, status, agent, title, depends}` (todo tasks whose
  dependencies are done).
- `agent_doing` — map of agent name to number of doing/rework tasks.
- `counts` — `{awaiting_review, in_progress, dispatchable}`.

## `atb scan --json`

Independent of `.taskboard` unless `--with-tasks` is requested. Output includes `generated_at` (UTC),
`target: {id, ref, head}`, `worktrees[]`, `conflicts[]`, `pending[]`,
`mergeable[]` and `errors[]`.

- `worktrees[]` contains `{id, name, head, branch, current, locked, ahead, behind, committed, uncommitted, unmerged, error}`. IDs (`W1`, `W2`, …) are local to one scan. `name` is a directory basename. `branch` is null on detached HEADs. `committed` lists changed paths since the merge base with the selected target. `uncommitted` includes untracked paths. `unmerged` lists index conflicts. Counts can be null on incomplete checks. The target id is `BASE` when it has no matching checkout.
- Pair lists use `{a, b, files}`. `conflicts` reports Git merge failures with file names. `pending` reports common paths with uncommitted edits. `mergeable` reports committed overlap for clean pairs, excluding pending paths. A pair can have both a committed conflict and pending edits. No file contents or agent messages are included.
- `errors[]` contains `{tasks: [id, ...], code}`. Missing checkouts remain in `worktrees`. A changed checkout list invalidates the snapshot. Incomplete results exit 2 even with `--fail-on never`. Setup errors such as invalid targets instead return `{"error": "..."}` on stderr and exit 2.
- With no errors, the default `--fail-on conflict` exits 1 on merge conflicts or unmerged entries. `overlap` also includes pending and clean overlaps. `never` always exits 0 on complete results. `--html FILE` can be combined with `--json` without adding text to stdout.

### `atb scan --lines --json`

`--lines` adds `reviews[]` and `unreviewed`. Each review is a single pair and path.
The scanner considers up to 80 such combinations, prioritizing pending edits.
All original pair lists are retained. A line hint never replaces the merge verdict.

| Field | Meaning |
|---|---|
| `a`, `b`, `file`, `kind` | Endpoints, literal Git path and pair list (`pending`, `conflicts`, `mergeable`) |
| `position` | `overlap`, `adjacent`, `identical`, `separate` or `unknown` with a `reason` |
| `a_ranges`, `b_ranges`, `shared` | When available, lists of `[start, count]` on the unique common ancestor. `[11,2]` covers lines 11–12. `[11,0]` inserts after 11. `[0,0]` inserts before the first line. |
| `action` | `coordinate`, `check_neighbors`, `confirm_submitter`, `compare`, `test`, `resolve_conflict` or `resolve_index` |
| `pair_conflict`, `index_blocked` | Committed conflict in this pair or unresolved index on either endpoint, including outside the file filter |
| `file_conflict?`, `local_edits?` | A pending comparison can also have a confirmed conflict on that file. A committed finding with newer local edits loses its draft ID. Recheck the pending version for a single up-to-date proposal. |
| `owners`, `suggested_owner?`, `tasks?` | Eligible checkout IDs, optional scope-based suggestion and task matches keyed by checkout ID (`id`, `agent`, `scope`) |
| `scope_blocked?` | Both matched tasks exclude the file. Pause edits and review together. Neither checkout can be proposed as lead. |
| `id?` | Opaque 20-character reference for revalidation. Missing for incomplete scans, unresolved indexes and pending changes without reliable positions. |

`--file PATH` adds `file` and restricts path lists. `--current` adds
`current_only: true` and restricts pairs and unmerged paths. `--with-tasks`
adds `with_tasks: true` and can include a `task` field on editing worktrees
for single-file results. `--demo` adds `demo: true` to detailed results.
`--watch [SECONDS] --json` emits one complete snapshot per line on changes.
`--cycles N` counts scans, including those that produce no output.

### `atb scan --file PATH --handoff ID --json`

Returns `{id, action, owner, recipient, draft, sent: false}`. Without `--owner`
both checkout fields are null. With an eligible lead the other checkout
becomes the proposed recipient. Nothing is dispatched. The scan exit policy
still applies. An invalid request, stale ID or incomplete scan exits 2.
Keep any `--with-tasks`, `--current` and `--target` options consistent.

### `atb scan --summary --json`

Use `--summary` or its alias `--share` for counts only. It preserves the exit policy and excludes names, paths, issues, commit IDs, and timestamps. It cannot be combined with `--html`. Example output for a scan of five worktrees follows.

```json
{"worktrees": 5, "conflicting_pairs": 1, "pending_pairs": 1, "mergeable_pairs": 1, "unmerged_worktrees": 0, "errors": 0}
```

The three pair counts refer to the corresponding lists in the detailed output. A pair can appear in multiple categories. `unmerged_worktrees` counts checkouts with unresolved index entries. `errors` counts incomplete checks. A setup failure still exits 2 and produces a generic JSON error on stderr.

File queries add `editing_worktrees`. Line review adds counts for `overlap`,
`adjacent`, `identical`, `separate`, `unknown` and `unreviewed`. These count
pair/file comparisons. `--summary` cannot include task details or drafts.

## `atb conflicts --json`

Object: `conflicts` (`[{a, b, files}]` — branches that would conflict),
`mergeable` (`[{a, b, files}]` — committed overlap with clean merge),
`pending` (`[{a, b, files}]` — overlap involving uncommitted changes,
advisory only, also exposed as a pending_overlap review warning), `drift`
(`[{task, files}]` — task branch changed since inspection), `errors`
(`[{tasks, message}]`). Exit code is 1 when `conflicts` is non-empty and 2
when `errors` is non-empty.

## `atb review --json`

The full review payload used by `GET /api/v1/tasks/{id}` (minus the server's
`events`): `id`, `title`, `agent`, `status`, `branch`, `base`, `ready`,
`blockers`, `warnings`, `doctor_fails`, `notes`, `acceptance`
(`[{text, checked}]`), `activity` (`{dirty, idle_seconds, rework_count,
status_history}`), `scope` (`{denied, outside, uncommitted}`), `test`
(`{result, last_run}` with `last_run: {timestamp, time_local, duration,
exit_code}`), `diffstat` (`{files: [{path, insertions, deletions, binary}],
totals: {files, insertions, deletions}}`), `conflicts`, `pending`, `mergeable`, `drift`,
`usage` (`{sessions, with_usage, missing}` plus recorded token fields).

For a task with a branch, `test` also reports `state` (`passed`, `failed`,
`stale` or `missing`), `passed`, `stale`, `reason`, `next_step`, `tested_head`,
`current_head`, `commits_since` and `home_writes`. The test record captures
`head_sha` and `dirty` before execution. A passing run on another commit
or with uncommitted edits is stale. Rerun `atb check ID --test` on a clean
task checkout. Legacy records without a SHA use a timestamp check.

## `atb dispatch --json`

Object: `project` (repository directory name), `groups` (`[{name, tasks}]`),
`lint` (preflight lint payload matching `atb lint --json`, or `null` with
`--no-lint`). Each task is `{id, title, agent, status, window, message}` where
`message` is the short handoff text for that group.

## `atb report --json`

Object: `id`, `title`, `status`, `branch`, `commits` (`[{hash, subject}]`),
`diffstat` (`{files, insertions, deletions}`), `scope` (`{changed_files,
denied, outside, uncommitted, ok}`), `test` (last test record `{timestamp,
exit_code, duration, command, output}` or null), `acceptance` (array of
checklist strings), `acceptance_hint` (null when acceptance items exist),
`decisions` (array).

## `atb gc --json`

Object: `apply` (whether removals were performed), `include_unmerged`,
`candidates` (`[{id, status, worktree, branch, action, reason}]`), `errors`
(`[{id, error}]`). Without `--apply` nothing is removed.

## `atb watch --json`

Object: `changed`, `changes` (array), `timeout`. Each change is `{id, kind,
from, to, text}` where `kind` is one of `new_task`, `status`, `commits`,
`ready`, `stall`, `activity`, `test_fail`, `branch_rewritten`,
`branch_deleted`, `sheet_error`; `from` and `to` are kind-specific values or
null. With `--loop --json`, each batch of changes is flushed immediately as one
compact NDJSON line (`{"changed": true, "changes": [...], "timeout": false}`).
On `--timeout` with no reported changes, prints
`{"changed": false, "changes": [], "timeout": true}` and exits 3.

## `atb doctor --json`

Object: `status`, `exit_code`, `checks` (`[{name, status, message, hint}]`).

## `atb lint --json`

Object: `checked` (task ids), `errors` (count), `warnings` (count), `ok`
(exit code 0), `exit_code` (0 or 1), `findings` (`[{level, id, rule,
message}]`; `level` is `error` or `warn`).

## `atb log --json`

Object: `id`, `title`, `status`, `branch`, `events` (`[{kind, timestamp,
time_local, exit_code, duration, text}]`), `rework_count`, `rework_notes`
(array), `parse_errors` (count of unreadable history entries).

## `atb note --json`

List form (no text): `{id, notes: [{timestamp, by, text}]}`. Append form:
`{id, timestamp, by, text}` for the note just recorded.

## `atb stats --json`

Object: `since` (date filter or null), `agent_filter` (or null), `agents`,
`missing_history_total`, `budgets`.

- `agents[]` — `agent`, `tasks`, `done`, `dropped`, `active`, `rework_rate`,
  `avg_rework_count`, `cycle_median_seconds`, `cycle_p90_seconds`,
  `cycle_samples`, `review_wait_median_seconds`, `review_wait_samples`,
  `test_failure_rate`, `test_samples`, `avg_tokens_per_done_task`,
  `token_samples`, `missing_history`. Rates and medians are null with no
  samples.
- `budgets[]` — same entries as the HTTP overview: `{agent, tokens_per_day,
  tokens_per_week, used_today, used_week, day_ratio, week_ratio, day_status,
  week_status, status}` (empty when no budgets are configured).

## `atb export --json`

Stable schema-versioned export (see `docs/export.md`): `schema`, `generated`,
`repo`, `target`, `tasks`, `excluded` (`{off_repo_time_window: {sessions,
segments, usage}}`). Each task: `id`, `title`, `agent`, `status`, `branch`,
`created`, `done_at`, `merged`, `merge_commit`, `rework_count`, `sessions`,
`usage`, `file_activity_at`, `session_activity_at`, `stale`, `stale_reason`.

## `atb sessions --json`

Object: `since`, `since_spec`, `redacted`, `adapters` (`[{name, available,
error, count}]`), `sessions`, `unmapped`, `off_repo_evidence`. Each session
row: `adapter`, `id`, `cwd`, `branch`, `started_at`, `last_active_at`,
`state`, `model`, `last_message` (null with `--redact`), `usage`, `task`
(mapped task id or null), `mapped`, `off_repo_evidence`.

## `atb ci --json`

Object: `repo`, `branch`, `limit`, `summary` (`{branch, status, text}`),
`runs`. Each run: `id`, `number`, `workflow`, `branch`, `event`, `status`,
`conclusion`, `created_at`, `updated_at`, `attempt`, `reruns`, `category`,
`first_attempt_category`, `failures` (`[{job, step}]`), `url`.

## PR checks

`atb ci --pr URL --json` reads a snapshot for one GitHub PR head. The same
reader powers `POST /api/v1/tasks/{id}/pr-checks`. Only canonical github.com
PR URLs are supported. The HTTP request body for a linked task is

```json
{
  "url": "https://github.com/OWNER/REPO/pull/42",
  "linked": true,
  "review_head": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}
```

Send the exact task URL and its optional recorded SHA from the detail endpoint.
For a task without a link, send `linked: false` with a URL for one lookup. The
server never persists the pasted URL. A mismatched task or a changing PR returns
`409`. Other responses include `400` for invalid input, `403` for demo, redaction
or invalid token, `429` if a lookup is already running and `502` on a failed
upstream read. The standard observe and read-only restrictions apply.

The snapshot includes `url`, `head`, `state`, `checked_at` (UTC), `total`,
`partial` and `runs`. HTTP also returns `linked` and nullable `review_head` and
`local_head`. The latter two are null for a temporary lookup. The local branch
ref is resolved locally, without uploading any task content.

- Each run includes `id`, `name`, `event`, `attempt`, `url`, `conclusion`,
  `outcome`, `history` and `limited`. Outcomes are `passed`, `failed`,
  `unassigned`, `running`, `action`, `skipped`, `cancelled`, `neutral` or `unknown`.
  History summarizes job evidence by attempt. A failure can include the first
  observed failing `job` and `step`. A cancellation with no assigned runner
  and no steps can include `runner_job` and the `unassigned` count. This does
  not establish the cause of cancellation.
- The reader makes at most five `gh api` GET calls with a shared 20-second
  subprocess budget. Two PR reads bracket a [run listing filtered by head SHA](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository)
  and up to two [job listings across attempts](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run)
  (one page of 100 jobs per run). Failures take precedence over retries.
  Remaining slots cover single-attempt cancellations. A cancelled run can
  include a failing `job` and `step` while retaining `outcome: "cancelled"`.
  The reader displays up to eight attempts per run.
  `partial` flags omitted runs. `limited` flags missing or truncated job details
  for a run selected for inspection. No logs, automatic retries or polling.
  Comparing an optional notification commit ID happens entirely in the browser.
  Jobs copied to later attempts are never summed as independent tests.
- A snapshot covers GitHub Actions visible on the requested commit. It can
  include other events on that commit and excludes PR approvals, third-party
  statuses and checks attached only to another SHA.

## `atb diff --json`

Same structured diff payload as `GET /api/v1/tasks/{id}/diff`:
`{"id", "base", "branch", "truncated", "files", "uncommitted_files"}`. Each
entry in `files` / `uncommitted_files` includes `path`, `old_path`, `status`,
`scope` (`"ok"` | `"outside"` | `"denied"`), `binary`, `additions`,
`deletions`, `truncated`, and `hunks`.

## `atb pr --json`

Read-only PR description payload matching `GET /api/v1/tasks/{id}/pr`:
`id`, `title`, `status`, `agent`, `target`, `base`, `base_ref`, `branch`,
`pr_title`, `gh_command`, `closes` (`"#N"`, `"owner/repo#N"`, or `null` when
no issue is linked), `ready`, `blockers`, `summary`, `commits`
(`[{hash, subject}]`), `diffstat` (`{files, totals}`), `scope` (`{ok,
committed, uncommitted, denied, outside, allow, deny}`), `test` (`{ok, result,
last_run}`), `merge` (`{target, clean, conflicts, error}`),
`target_conflicts`, `acceptance` (`[{text, checked}]`), `notes`, and
`markdown`.

## `atb hooks ... --json`

- `atb hooks status --json` — `{"hooks_dir", "hooks": {"pre-commit":
  {installed, custom_present, executable, path}, "pre-push": {...}},
  "installed_count", "total"}`.
- `atb hooks install --json` — `{"hooks_dir", "installed", "updated",
  "unchanged"}`.
- `atb hooks uninstall --json` — `{"hooks_dir", "removed", "stripped",
  "not_installed"}`.

## `atb run --json`

With `--list-presets --json`: `{"presets": {<agent>: {command, note}}}`.
For a task run (`atb run ID [--cmd TEMPLATE | --preset NAME] [--start] [--check] [--dry-run] --json`):
`id`, `agent`, `worktree`, `branch`, `prompt_file`, `command`, `timeout`,
`dry_run`, `started`, plus (when executed) `exit_code`, `duration`, `log_file`,
`output_tail`, and optional `check` (same shape as `atb check --json`).

`--dry-run` is a read-only plan, including when combined with `--start`.
The prompt path is a preview. Choose a single control instead of starting a run.

- `atb run ID --status --json` includes `running`, `pid` and `elapsed`.
- `atb run ID --tail --json` includes `has_run`, `running`, `last_run` and `log_tail`.
- `atb run ID --cancel --json` returns `id`, `cancelled`, `was_running` and `pid`.
  When idle, `cancelled` is false.

## `atb archive --json`

- Dry-run or `--apply`: `{"applied", "moved", "candidates", "skipped",
  "errors"}`. Each entry in `candidates` and `moved` is `{id, status, title,
  agent, source, destination, created}`; each entry in `skipped` is `{id,
  status, reason}`; each entry in `errors` is `{id, error}`.
- With `--list --json`: `{"archived": [{id, status, agent, title, created,
  path}], "count"}`.
- With `--restore ID --json`: `{"id", "source", "destination", "restored"}`.

## `atb workspace ... --json`

- `atb workspace init [DIR ...] --json`: `{"out", "repos": [{name, path}]}`
  (also includes `"toml"` when `--out -` writes to stdout).
- `atb workspace status [--file FILE] --json`: `{"enabled", "active", "repos",
  "attention", "totals", "generated_at"}` — the same multi-repository summary
  shape returned by `GET /api/v1/workspace` (without HTTP-only server flags).

## `atb standup --json`

Strictly read-only daily multi-agent standup digest matching
`GET /api/v1/standup` (and MCP `atb_standup` / `atb://standup`):

- `window` — `{since_spec, since_iso, generated_at, agent_filter}`.
- `summary` — `{shipped, ready, blocked, in_progress, stale, up_next,
  conflicts, total_active}`.
- `shipped[]` — `done` tasks whose activity falls within `--since`:
  `{id, title, agent, status, branch, finished_at}`.
- `ready[]` — merge-ready `review` tasks: `{id, title, agent, branch, ahead,
  behind, files_changed, last_note}`.
- `blocked[]` — blocked `review` tasks: `{id, title, agent, branch, blockers,
  last_note}`.
- `in_progress[]` — active `doing`/`rework` tasks: `{id, title, agent, status,
  branch, ahead, dirty, stale, stale_reason, idle_seconds, last_note}`.
- `up_next[]` — dispatchable `todo` tasks with satisfied dependencies:
  `{id, title, agent, depends}`; `waiting_on_deps` counts `todo` tasks still
  blocked on dependencies.
- `conflicts` — `{conflicts, mergeable, drift, errors}` (or `{conflicts: [],
  drift: []}` when there are no active tasks).
- `markdown` / `text` — pre-rendered copy-ready Markdown and terminal text in
  the requested `--lang`. With `--copy`, the format chosen via `--format` is
  copied to the clipboard without altering JSON on stdout.
