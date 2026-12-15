# agent-taskboard 0.2.0 release notes

> Draft. This release has not been tagged or published yet; the version is
> prepared in `pyproject.toml`, and `CHANGELOG.md` still uses a `YYYY-MM-DD`
> date placeholder. The maintainer decides when to tag and upload.

## Highlights

1. **Finish and review tasks safely.** `atb done --merge` now refuses tasks
   that are not ready (scope, uncommitted changes, tests, target conflicts,
   doctor checks), using the same readiness model as `atb review --json`.
   `atb done --reviewed FILE` lets a peer-review verdict file allow
   `doing`/`review` tasks without `--force`. `atb sync`, `atb stats`,
   `atb next`, `atb report`, `atb new --like`, `atb gc --foreign`, and shell
   completion make the day-to-day coordinator loop shorter.
2. **Local live console.** `atb serve` provides a read-only loopback console
   and JSON API v1 with task tables, swimlanes, session/project views, notes,
   budgets, and light/dark/high-contrast themes. Use `--observe` in any
   directory without a repository.
3. **Sessions, Antigravity, and per-task token usage.** `atb sessions` reads
   Claude Code, Codex, Gemini CLI, OpenCode, and Antigravity stores read-only
   and maps them to tasks. `atb export --json` segments long sessions by
   evidence, reports per-segment usage, and keeps a per-file parse cache.
4. **Reliability and security.** CI covers Linux, macOS, and Windows (Python
   3.11–3.13), a noisy macOS reverse-DNS hang was removed, git polling no
   longer takes optional index locks, and `atb serve` gained strict host and
   origin checks, redaction, path-traversal protection, and bounded event
   streams.
5. **Documentation and packaging.** The English/Chinese guides, README,
   API and export references, console design notes, contributor files, and
   PEP 639 packaging metadata are in place.

## Upgrading

- **Python 3.11 or newer** is required (`requires-python = ">=3.11"`).
- **`atb export --json` stays at schema 1** and only adds fields. Existing
  fields keep their meaning; consumers can ignore the new session
  `from`/`to`/`basis`/`usage` fields and the top-level
  `excluded.off_repo_time_window` diagnostics. See the
  [export contract](export.md).
- **Configuration additions**: `require_ready_for_done` and
  `push_after_done` in `.taskboard/config.toml`; pushing via
  `atb done --merge --push` is still never forced. Unknown config keys are
  preserved.
- **Caches and environment**: `ATB_NO_CACHE=1` (or `export --no-cache`)
  disables the export parse cache, `ATB_USAGE_DAYS` bounds per-task token
  scans, and the Antigravity cache key includes the `-wal` sidecar.
- **Local console/API**: `atb serve` binds to `127.0.0.1` by default and
  validates `Host`/`Origin` against loopback plus the `--host` value;
  non-loopback `--host` prints a warning and requires clients to send a
  matching `Host` header. See the [API reference](api.md) and
  [guide](guide.md).
- No PyPI package or GitHub Release for 0.2.0 exists yet; follow the
  [release checklist](release.md) when the maintainer is ready.
