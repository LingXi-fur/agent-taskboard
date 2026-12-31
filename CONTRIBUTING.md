# Contributing to `agent-taskboard` (`atb`)

> 中文版：[`CONTRIBUTING.zh-CN.md`](CONTRIBUTING.zh-CN.md)

Thanks for helping improve `atb`! Keep it small, local-first, safe by default, and dependency-free.

## Quick Setup

Requires **Python 3.11+** and **Git 2.38+**.

```bash
git clone https://github.com/LingXi-fur/agent-taskboard.git
cd agent-taskboard
pip install -e .
```

You can also run directly from the checkout without installing:

```bash
PYTHONPATH=src python3 -m agent_taskboard --version
```

Try the interactive console or the end-to-end CLI walkthrough in a throwaway temp repository (touches nothing in your checkout):

```bash
atb serve --demo --open
bash examples/walkthrough.sh
```

## Running Tests

Run the full `unittest` suite under **both** time zones before opening a PR:

```bash
TZ=UTC PYTHONPATH=src python3 -m unittest discover -s tests
TZ=Asia/Shanghai PYTHONPATH=src python3 -m unittest discover -s tests
```

Useful targeted guardrail tests:

```bash
PYTHONPATH=src python3 -m unittest \
  tests/test_recipes_doc.py \
  tests/test_release.py \
  tests/test_docs_commands.py \
  tests/test_web_theme.py \
  tests/test_web_locales.py \
  tests/test_serve_security.py \
  tests/test_packaging.py
```

Optional end-to-end checks use test-only dependencies. Run these in a disposable virtual environment.

```bash
python -m pip install mcp==2.4.1 playwright==1.66.1
python -m playwright install chromium firefox
python scripts/mcp_smoke.py
python scripts/browser_smoke.py chromium firefox
```

The MCP smoke check runs real stdio clients against temporary repositories using both negotiation modes. Add `--installed` to check the wheel in that environment. The browser check covers line review and copying drafts, including denied clipboard access.

## Architecture Overview (`src/agent_taskboard/`)

| Area | Modules | Responsibility |
|---|---|---|
| **CLI & Task Sheets** | `cli.py`, `adopt.py`, `storage.py`, `sheet.py`, `config.py`, `paths.py`, `errors.py`, `prompts.py`, `notes.py`, `history.py`, `lint.py`, `next_cmd.py`, `completion.py`, `clipboard.py` | Subcommand dispatch, worktree adoption, revision-checked writes, `.taskboard/tasks/<ID>.md` TOML+Markdown parsing, `.taskboard/config.toml` defaults, handoff prompts, notes, preflight lint, and shell completion. |
| **Git & Verification** | `gitops.py`, `scope.py`, `checks.py`, `diffview.py`, `review_verdict.py`, `peer_review.py`, `report.py`, `stale.py`, `watch.py`, `gc.py`, `doctor.py`, `ci.py`, `issues.py` | Single `git` subprocess boundary (`GIT_OPTIONAL_LOCKS=0`), `allow`/`deny` scope glob matching, read-only `git merge-tree` conflict detection, structured diffs, readiness gates, stall watching, and cleanup. |
| **Web Console & API** | `serve.py`, `demo.py`, `workspace.py`, `render.py`, `web/` (`index.html`, `app.js`, `style.css`, `locales/*.json`) | Stdlib `ThreadingHTTPServer`, JSON API v1 + SSE `/api/v1/stream`, CSRF-protected local actions, multi-repo workspaces, `--demo` sandbox, static HTML export, and offline vanilla JS/CSS UI. |
| **Worktree scans** | `scan.py`, `line_hints.py`, `handoff.py`, `scan_report.py`, `web/scan.html` | Pair checks, common-base positions, draft validation and offline review. |
| **MCP & Runners** | `mcp_server.py`, `mcp_scan.py`, `runner.py` | Zero-dependency JSON-RPC 2.0 stdio MCP server (`atb mcp`) and opt-in `[runners.<agent>]` launcher (`atb run`). |
| **Session Adapters & Analytics** | `adapters/` (`base.py`, `antigravity.py`, `claude_code.py`, `cline.py`, `codex.py`, `cursor.py`, `gemini_cli.py`, `opencode.py`, `windsurf.py`), `sessions.py`, `cache.py`, `usage.py`, `budgets.py`, `stats.py`, `export.py` | 8 built-in read-only session adapters, entry-point plugin loader, per-file parse cache, token usage/budgets, metrics, and JSON export. |

## Strict Repository Invariants

1. **Zero third-party runtime dependencies**: use the Python 3.11+ standard library and Git. Keep core operations local and free of model API calls. Optional GitHub reads use `gh` in both `ci.py` (workflow runs) and `issues.py` (issue preview and import).
2. **Read-only commands never mutate worktrees**: route all `git` invocations through `gitops.py` (which sets `GIT_OPTIONAL_LOCKS=0`) so polling (`status`, `conflicts`, `watch`, `serve`) never collides with an agent's `index.lock`.
3. **Never auto-push or run destructive git operations**: never use `git push --force` or `git reset --hard`. `atb done --merge` merges locally with `--no-ff` and pushes only with an explicit `--push`; `atb serve` never pushes. Legacy `push_after_done` is deprecated and ignored.
4. **Local-first Web Console security**: `atb serve` binds to `127.0.0.1` by default, enforces `Host`, `Origin`, and `Sec-Fetch-Site` checks, requires a per-run `X-ATB-Token` CSRF header on `POST` actions, and forces `--read-only` on any non-loopback `--host`. Keep the strict CSP. Reject the `test` field on create and edit over HTTP and MCP. See [`SECURITY.md`](SECURITY.md).
5. **Offline UI & palette guardrails**: `src/agent_taskboard/web/` must contain zero external URLs, zero CSS gradients, and zero monospace font declarations, and must keep `locales/en.json` and `locales/zh.json` in lockstep (`test_web_theme.py`, `test_web_locales.py`).
6. **Docs parity**: every CLI subcommand and `--long-option` must be documented in both `docs/guide.md` and `docs/guide.zh-CN.md` (`test_docs_commands.py`). Keep both READMEs free of relative links. Use `test_recipes_doc.py` to check both cookbooks against the live parser, 24 MCP tools (15 read-only and 9 write) and one prompt (`atb_review_file`). Keep prompts outside the tool tables.
7. **Dogfooded tasks**: `atb` tracks its own development under `.taskboard/tasks/`. Browse existing task sheets for real examples of `allow`/`deny` scopes and acceptance checklists.

## Publishing a Third-Party Session Adapter Plugin

You can add support for another coding agent as a standalone package without modifying `agent-taskboard` by registering an entry point in the `agent_taskboard.adapters` group.

### 1. Implement the `Adapter` protocol

```python
from __future__ import annotations

from datetime import datetime
from typing import Iterator

from agent_taskboard.adapters.base import AdapterError, Session, classify_state


class MyAgentAdapter:
    name = "my-agent"

    def available(self) -> bool:
        """Return True if this tool's local session store exists."""
        ...

    def sessions(self, since: datetime) -> Iterator[Session]:
        """Yield read-only Session objects active on or after `since` (UTC)."""
        try:
            ...
        except OSError as exc:
            raise AdapterError(f"cannot read my-agent store: {exc}") from exc
```

Adapter rules:
- **Strictly read-only**: never write to or lock the tool's store (open SQLite databases with `file:...?mode=ro` and `uri=True`).
- **Fail soft**: raise `AdapterError` on unreadable or unexpected store formats so other adapters continue working.
- **Normalize timestamps & state**: return timezone-aware UTC datetimes and use `classify_state(...)`, `usage_bucket()`, `add_usage()`, and `finish_usage()` from `agent_taskboard.adapters.base` (record only tokens the store actually emits — never fabricate zeros or prices).

### 2. Register the entry point in `pyproject.toml`

```toml
[project.entry-points."agent_taskboard.adapters"]
my-agent = "my_atb_adapter.plugin:MyAgentAdapter"
```

Once installed in the same Python environment as `atb`, `load_adapters()` discovers it automatically. Verify with:

```bash
atb doctor --json
atb sessions --adapter my-agent --json
```

## Reading a Red CI Run

CI runs Python 3.11–3.14 on Ubuntu and Python 3.13 on `macos-15` and `windows-latest`.
Each matrix job runs both time zones and installs the wheel. Windows has a 60-minute timeout.
Ubuntu and macOS have a 45-minute timeout. New commits cancel superseded PR runs.
Every push to `main` keeps its own CI run. Inspect the jobs before retrying a failed run.

```bash
gh run view <run-id> --json jobs
gh run view <run-id> --log-failed
```

- **Runner-capacity cancellation (infrastructure)**: a job is `cancelled` with zero steps executed (`steps: []`, empty runner name) and empty `--log-failed` (*"not acquired by Runner"*). `.github/workflows/ci-retry-infra.yml` automatically retries first-attempt infrastructure cancellations once; if a retry still hits capacity, rerun only failed/cancelled jobs with `gh run rerun <run-id> --failed`.
- **Real failure or timeout**: any job with `failure`, a failed step, or executed steps before timing out. Do not mask it by rerunning blindly; reproduce locally under both `TZ=UTC` and `TZ=Asia/Shanghai`.

## Worktree scan preview and UI tests

Build the bilingual preview locally with `python3 scripts/build_scan_demo.py --out dist/preview/index.html`.
The generator creates a disposable repository with five checkouts and verifies one
conflict, one pending edit and one clean overlap before writing the page. Use
`--ref BRANCH` for preview install commands that point at an unmerged branch.
Opening the HTML requires no server.

The Ubuntu Python 3.13 matrix job exercises the installed MCP tools over stdio.
The separate `console-ui` job runs the [browser checks](#running-tests) on
Chromium and Firefox, with touch interactions on WebKit.
To inspect the checks for a specific PR without retrying them, use `atb ci --pr URL`.
The separate `board-cost` job runs `scripts/bench_board.py` on a synthetic board.
Use its measurement JSON to compare Git calls, session reads and idle CPU on the same runner.

For tagged builds and publication, follow the [release procedure](docs/release.md).
