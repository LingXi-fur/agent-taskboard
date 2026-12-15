# `atb export --json` — stable read-only export (schema 1)

`atb export --json` prints one JSON object on stdout for other tools (for
example a cost dashboard) to consume via a subprocess. It is **read-only**:
it never writes an agent session store and never changes `.taskboard/`.

```bash
atb export --json > export.json
atb export --json --since 2026-11-01          # tasks active on/after a date
atb export --json --max-days 30               # bound the session scan
atb export --json --no-cache                  # bypass the per-file parse cache
```

Without `--json` the command prints a usage line and exits with code 2 —
JSON is the only output format, and stdout contains nothing else.

## Stability contract

- `schema` identifies the payload shape. **Within one schema version fields
  are only added** — never removed, renamed, or given a different meaning.
- A breaking change bumps `schema` to the next integer. Consumers should
  refuse a schema they do not know.
- Unknown extra fields must be ignored by consumers.
- The file stays UTF-8 JSON; no HTML, no NDJSON.

## Fields

| Field | Type | Meaning |
|---|---|---|
| `schema` | int | Export format version (currently `1`). |
| `generated` | ISO-8601 string (UTC) | When the export was produced. |
| `repo` | string | Absolute path of the **main** worktree (even when run from a linked task worktree). |
| `target` | string | Target branch from `config.toml`. |
| `tasks` | array | One object per task, ordered by id. |
| `tasks[].id` | string | Task id, e.g. `T036`. |
| `tasks[].title` | string | Sheet title. |
| `tasks[].agent` | string | Agent/window from the sheet. |
| `tasks[].status` | string | `todo`, `doing`, `review`, `rework`, `done`, `dropped`. |
| `tasks[].branch` | string \| null | Task branch, `null` when never started. |
| `tasks[].created` | ISO-8601 string (UTC) \| null | Sheet creation time. |
| `tasks[].done_at` | ISO-8601 string (UTC) \| null | When the sheet last moved to `done`. |
| `tasks[].merged` | bool | A merge commit for this task exists on the target. |
| `tasks[].merge_commit` | string \| null | That merge commit's full sha. |
| `tasks[].rework_count` | int | Number of rework notes in the sheet. |
| `tasks[].sessions` | array | Agent sessions mapped to this task (worktree cwd first, branch second). |
| `tasks[].sessions[].adapter` | string | `antigravity`, `claude-code`, `codex`, `gemini-cli`, `opencode`, or a plugin adapter name. |
| `tasks[].sessions[].id` | string | The tool's **native** session id (Antigravity conversation uuid, Claude Code `sessionId`, Codex rollout session id, Gemini `sessionId`, OpenCode session id) — use it to join your own data. |
| `tasks[].sessions[].started_at` | ISO-8601 string (UTC) \| null | Session start (the whole session). |
| `tasks[].sessions[].last_active_at` | ISO-8601 string (UTC) \| null | Last activity (the whole session). |
| `tasks[].sessions[].from` | ISO-8601 string (UTC) \| null | Start of this **segment** of the session. |
| `tasks[].sessions[].to` | ISO-8601 string (UTC) \| null | End of this segment. |
| `tasks[].sessions[].basis` | string | How the segment was attributed: `worktree`, `command` or `time_window`. |
| `tasks[].sessions[].usage` | object \| null | Token totals of **this segment** (`input`, `output`, `cache_read`, `cache_write`, `total`); `null` when the store recorded nothing for it. `total` follows each tool's own count: for Codex, `input` already includes `cache_read`, so `total` is Codex's `total_tokens` (or `input + output`) and does not add cache reads again. |
| `tasks[].usage` | object \| null | Sum of the task's segment usages, `null` when no segment recorded tokens. Tokens only — atb has no price table. |
| `tasks[].file_activity_at` | ISO-8601 string (UTC) \| null | Latest file/commit activity (branch tip commit, uncommitted file mtime, worktree creation). |
| `tasks[].session_activity_at` | ISO-8601 string (UTC) \| null | Latest agent session segment end. |
| `tasks[].stale` | bool | `doing` only: latest activity is strictly older than `stale_hours` (default 3) and no uncommitted change is growing. |
| `tasks[].stale_reason` | string \| null | Reason from fixed rules only; `null` when evidence is not conclusive. |
| `excluded` | object | Diagnostics for evidence that was deliberately not attributed (added for #45; consumers can ignore it). |
| `excluded.off_repo_time_window` | object | Time-window segments skipped because the no-cwd session referenced an existing file outside this repository and its task worktrees. |
| `excluded.off_repo_time_window.sessions` | int | Number of such sessions. |
| `excluded.off_repo_time_window.segments` | int | Number of `time_window` segments that would have been produced under the old rule. |
| `excluded.off_repo_time_window.usage` | object \| null | Token totals those segments would have contributed (`input`, `output`, `cache_read`, `cache_write`, `total`); `null` when none recorded. |

## Session segmentation

One long agent session can span several tasks (one OpenCode window doing
T001, then T002, …). Sessions are split into segments with evidence,
highest priority first:

1. `worktree` — a tool call or message mentions a task worktree path
   exactly as recorded in the task sheets (longest match wins).
2. `command` — a tool call or message contains
   `atb start|check|review|sync|done|prompt|note T0xx`.
3. `time_window` — the event falls between a task's `start` and its first
   `review` (or `done` when there is no review) and **exactly one** task's
   window matches. Overlapping windows with no other evidence stay
   unattributed — atb never guesses.

The off-repo guard below only applies to sessions without a working directory
(Antigravity and similar stores); sessions with one still use time windows as
before. If a session without a working directory has evidence that mentions any existing
absolute path outside this repository root and every task worktree, atb
assumes it was working on another project and does not use the time window
for that session at all; `excluded.off_repo_time_window` counts what was
removed. Paths under Antigravity's own data directory (`~/.gemini/antigravity`,
or the directory derived from `ATB_ANTIGRAVITY_DIR`) and system temporary
directories (`tempfile.gettempdir()`, plus `/private/var/folders` and
`/private/tmp` on macOS) are ignored by this check — they count neither as
inside the repository nor as outside. Tool-call `worktree` and `command`
evidence still apply, and sessions with a working directory are unaffected.

Attribution carries forward until the next evidence switches it. Adjacent
segments of the same task are merged. The same native session id may appear
under several tasks, each with its own `from`/`to`/`basis`/`usage`.

A session whose working directory (or branch) already belongs to one task
stays a single whole-session segment with `basis: "worktree"`, `from`/`to`
equal to the session bounds — existing data keeps its meaning.

Antigravity sessions have no working directory (its temporary-project
conversations only carry `outside-*` ids), so they are attributed by the
absolute file paths in their tool calls (decoded from `file://` URLs) and by
the task time window. A tool call in another project suppresses the time
window for that session; it is counted under `excluded.off_repo_time_window`
instead of being charged to whichever task happened to be open.

Only tool names, paths, commands, and short text prefixes are read for
evidence; full message bodies and tool outputs are never stored in the
export or in the parse cache.

## Parse cache

Repeated `atb export` runs reuse a per-file parse cache so unchanged session
files are not re-read or re-decompressed on every invocation.

- **Location**: `$ATB_CACHE_DIR`; if unset, `$XDG_CACHE_HOME/agent-taskboard/`;
  otherwise `~/.cache/agent-taskboard/`.
- **Cache key**: real path (`os.path.realpath`), file size, `st_mtime_ns`,
  adapter name, and an internal `CACHE_VERSION` constant. Any file change or
  parser version bump invalidates the entry; unreadable or corrupt cache files
  are silently ignored and re-parsed. Files that no longer exist on disk are
  pruned from the cache after a completed adapter scan.
- **What is cached**: per-file parsed output for file-based adapters
  (`claude-code`, `codex`, `gemini-cli`, `antigravity`): session metadata (`id`, `cwd`,
  `branch`, `started_at`, `last_active_at`, `model`, the 120-character
  `last_message` summary, pending-turn flag, `extra`), session token usage,
  and the `SessionEvent` list (timestamp, evidence string, per-event usage).
  **Note on sensitivity**: evidence summaries may contain file paths, tool
  names, command snippets, and short message text prefixes used for task
  attribution (full message bodies and tool outputs are never cached).
  OpenCode reads its SQLite database directly without file caching.
  Antigravity's cache key also covers the `<uuid>.db-wal` sidecar size and
  mtime, because the running app may write only to the WAL while the main
  database file stays unchanged.
- **File permissions and safety**: each entry is written atomically to a
  temporary file and moved into place via `os.replace`, with permissions set
  to `0600` (owner read/write only).
- **How to disable**: pass `--no-cache` (`atb export --json --no-cache`) or
  set `ATB_NO_CACHE=1`. When disabled, the cache directory is neither read nor
  written and behavior matches an uncached run.

## Windows and performance

- Like every atb command, `export` runs on Windows, macOS and Linux; paths
  in the payload are absolute paths of the machine that produced it.
- Sessions are scanned from all history by default. On a cold cache this
  parses every session file (compressed Codex `.zst` rollouts are decompressed
  once per file); subsequent warm-cache exports skip unchanged files.
  `--max-days N` bounds the scan to sessions active in the last N days.
- Session metadata is read through the adapters' bounded head/tail windows;
  usage is resolved only for sessions that map to a task.
