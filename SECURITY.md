# Security Policy

`agent-taskboard` (`atb`) is designed as a **local-first, zero-dependency** developer tool. It has no cloud backend, sends no telemetry, never calls AI model APIs, and stores all state as plain text under `.taskboard/`.

## Supported Versions

Security fixes are applied to the latest release series and the `main` branch:

| Version | Supported |
|---|---|
| `0.2.x` / `main` | Yes |
| `< 0.2.0` | No |

## Security Model & Built-In Protections

### 1. Local Web Console (`atb serve`)

- **Loopback by default**: `atb serve` binds to `127.0.0.1:8766` unless `--host` is explicitly provided.
- **Non-loopback forces `--read-only`**: binding to any non-loopback `--host` prints a warning to `stderr` and **automatically forces `--read-only`**, disabling all `POST` write endpoints (which return `501 Not Implemented`). Pass `--read-only` explicitly to disable interactive writes on loopback as well.
- **DNS-rebinding & cross-origin defenses**:
  - **Strict `Host` allow-list**: every request must carry exactly one `Host` header matching `127.0.0.1:<port>`, `localhost:<port>`, `[::1]:<port>`, or the configured `--host:<port>` (otherwise rejected with `403` before route dispatch).
  - **Strict `Origin` check**: any request carrying an `Origin` header must match `http://<allowed-host>` with no credentials, path, query, or fragment (`403` otherwise).
  - **`Sec-Fetch-Site` check**: any request with `Sec-Fetch-Site: cross-site` is rejected with `403`.
- **Per-run CSRF protection on write endpoints**: when interactive writes are enabled on loopback, `atb serve` generates a per-process cryptographic token (`secrets.token_urlsafe`) injected only into the same-origin HTML (`<meta name="atb-token">`). Every `POST /api/v1/...` action requires a matching `X-ATB-Token` header verified with constant-time `hmac.compare_digest` (`403` otherwise).
- **Hardened headers & bounds**: responses set `Cross-Origin-Resource-Policy: same-origin`, `Content-Security-Policy: frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`. Request headers (64 KiB), `POST` bodies (64 KiB), socket timeouts, concurrent connections, and SSE streams are bounded.
- **Path & workspace isolation**:
  - Task IDs are strictly validated; path traversal (`../`), absolute paths, symlinks, and git option injection (leading `-`) are rejected on task sheets and diff file queries.
  - Multi-repo `--workspace` requests (`?repo=<name>`) resolve strictly by the declared repository `name` in the workspace TOML file — arbitrary filesystem paths are never accepted.
  - Pass `--redact` to omit `last_message` text from `/api/v1/sessions` and `atb sessions`.

### 2. Opt-In Agent Runners (`[runners.*]`) & Test Commands

- **Strictly opt-in**: `atb` never launches coding agents automatically. `atb run` only executes a command when you explicitly configure `[runners.<agent>]` in `.taskboard/config.toml` or pass `--cmd`.
- **Allowlisted, shell-quoted placeholders**: runner templates only expand `{prompt_file}`, `{worktree}`, `{branch}`, `{id}`, and `{title}`, and every substituted value is shell-quoted (`shlex.quote` on POSIX, `subprocess.list2cmdline` on Windows). Unknown placeholders fail before execution.
- **Untrusted repositories**: because `.taskboard/config.toml` specifies `test` (run by `atb check --test`) and optional `[runners.<agent>]` commands (run by `atb run`), always review `.taskboard/config.toml` before running `atb check --test` or `atb run` in an untrusted repository. Prefer `--isolate-home` when running tests in unfamiliar repos.

### 3. Git, MCP, and Local Session Store Safety

- **Never auto-pushes**: `atb done --merge` performs a local `--no-ff` merge only; pushing requires an explicit `--push` flag on the CLI, and `atb serve` never pushes to any git remote. `atb` never runs `git push --force` or `git reset --hard`.
- **Non-mutating reads**: read-only git calls set `GIT_OPTIONAL_LOCKS=0`, and cross-task conflict checks use read-only `git merge-tree --write-tree` without modifying any worktree.
- **Read-only session observers**: built-in adapters open local coding-agent stores read-only (SQLite `mode=ro`) and never write to or lock third-party databases.
- **MCP access**. Use `atb mcp --demo` for disposable worktrees or pin a trusted checkout with `--repo PATH --scan-only`. This restricts the host to scan counts, worktree findings and unsent drafts. Without a board, the server starts in scan-only mode automatically. Restarting after initialization can enable board access unless you set `--scan-only` explicitly. On a board, `--read-only` disables writes but still allows task and diff reads.
- **Scan data**. Counts omit identifiers. Details and HTML may include branch names, filenames, positions and draft text. Opt-in task matches include IDs, agents and scope results. Treat names as untrusted data and review the draft before sharing it with a person or model. References check for stale evidence and convey no permissions. Static HTML cannot revalidate a live checkout.
- **Trusted checkouts**. Line inspection disables external diffs and text conversion. Git itself may still run locally configured filters, file system monitors or merge drivers, and `merge-tree` may store unreferenced Git objects. Only scan repositories and registered worktrees you trust.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Report vulnerabilities privately via **GitHub Security Advisories**:

- https://github.com/LingXi-fur/agent-taskboard/security/advisories/new

Please include:
1. Affected `atb --version` and OS / Python / Git versions.
2. Clear reproduction steps or a minimal proof of concept.
3. Expected security boundary vs. observed impact (e.g., CSRF bypass, DNS rebinding, path traversal, command injection, or unintended git write).

We aim to acknowledge reports within **72 hours** and coordinate a fix and disclosure timeline with you before publishing an advisory.
