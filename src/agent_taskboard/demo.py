"""Self-contained temporary showcase repository for ``atb serve --demo``.

Creates an isolated git repository under a throwaway temp directory populated
with realistic tasks across every status (``todo``, ``doing``, ``review``,
``rework``, ``done``), a stale alert, a scope violation, a real ``git
merge-tree`` conflict, configured runner presets, a linked GitHub issue, both
an archivable and a dependency-protected finished task, test run records,
progress notes, and sample token budgets — zero changes to any user repository
and zero exposure of real local sessions.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from . import config, gitops, notes, sheet as sheet_mod


@dataclass
class DemoEnv:
    """Lifecycle handle for a temporary ``atb serve --demo`` repository."""

    root: Path
    repo_root: Path
    sessions_env: dict[str, str]
    _directory: tempfile.TemporaryDirectory[str]

    def cleanup(self) -> None:
        # TemporaryDirectory retries read-only Git objects on Windows.
        self._directory.cleanup()
        if self.root.exists():
            warnings.warn(f"Some demo files could not be removed from {self.root}", RuntimeWarning, stacklevel=2)


def _git(cwd: Path, env: dict[str, str], *args: str, date_iso: str | None = None) -> str:
    run_env = dict(env)
    if date_iso:
        run_env["GIT_AUTHOR_DATE"] = date_iso
        run_env["GIT_COMMITTER_DATE"] = date_iso
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _write_sheet(repo: Path, item: sheet_mod.Sheet) -> None:
    path = repo / ".taskboard" / "tasks" / f"{item.id}.md"
    path.write_text(sheet_mod.dump(item), encoding="utf-8")


def _write_run(
    repo: Path, task_id: str, exit_code: int, duration: float, stamp: datetime,
    head_sha: str | None = None,
) -> None:
    runs_dir = repo / ".taskboard" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": stamp.isoformat().replace("+00:00", "Z"),
        "head_sha": head_sha,
        "exit_code": exit_code,
        "duration": duration,
        "command": "python3 -m unittest discover -s tests",
        "output": "Ran 18 tests in 0.42s\nOK\n" if exit_code == 0 else "FAIL: test_profile_scope\n",
    }
    with (runs_dir / f"{task_id}.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _write_demo_claude_sessions(home_dir: Path, wt_root: Path, now: datetime) -> None:
    """Create anonymized local fixture sessions mapped to the demo worktrees."""
    store = home_dir / "claude" / "projects" / "demo-showcase"
    store.mkdir(parents=True, exist_ok=True)
    specs = [
        (
            "demo-sess-t002",
            str((wt_root / "T002").resolve()),
            "opencode/add-rate-limiter-for-api-v1-login",
            "claude-sonnet-4-5",
            now - timedelta(minutes=42),
            now - timedelta(minutes=8),
            "All 18 unit tests pass and diff stays inside src/api/ratelimit.py.",
            False,
            {"input_tokens": 42_000, "output_tokens": 9_800, "cache_read_input_tokens": 185_000},
        ),
        (
            "demo-sess-t004",
            str((wt_root / "T004").resolve()),
            "gemini/stream-sse-updates-for-notifications",
            "gemini-2.5-pro",
            now - timedelta(minutes=25),
            now - timedelta(minutes=1),
            "Wiring heartbeat keepalive into notifications SSE stream",
            True,
            {"input_tokens": 28_500, "output_tokens": 6_400, "cache_read_input_tokens": 94_000},
        ),
        (
            "demo-sess-t005",
            str((wt_root / "T005").resolve()),
            "cursor/migrate-export-cache-to-sqlite",
            "claude-opus-4-5",
            now - timedelta(hours=6),
            now - timedelta(hours=5),
            "Committed initial schema draft; waiting before running test suite.",
            False,
            {"input_tokens": 61_000, "output_tokens": 14_200, "cache_read_input_tokens": 240_000},
        ),
    ]
    for sid, cwd, branch, model, start, end, msg, pending_user, usage in specs:
        lines = [
            {
                "type": "user",
                "timestamp": start.isoformat().replace("+00:00", "Z"),
                "cwd": cwd,
                "gitBranch": branch,
                "sessionId": sid,
                "message": {"role": "user", "content": f"Work on {branch}"},
            },
            {
                "type": "assistant",
                "timestamp": end.isoformat().replace("+00:00", "Z"),
                "cwd": cwd,
                "gitBranch": branch,
                "sessionId": sid,
                "requestId": f"req-{sid}",
                "message": {
                    "role": "assistant",
                    "id": f"msg-{sid}",
                    "model": model,
                    "content": [{"type": "text", "text": msg}],
                    "usage": usage,
                },
            },
        ]
        if pending_user:
            lines.append(
                {
                    "type": "user",
                    "timestamp": (end + timedelta(seconds=15)).isoformat().replace("+00:00", "Z"),
                    "cwd": cwd,
                    "gitBranch": branch,
                    "sessionId": sid,
                    "message": {"role": "user", "content": msg},
                }
            )
        (store / f"{sid}.jsonl").write_text(
            "\n".join(json.dumps(item) for item in lines) + "\n",
            encoding="utf-8",
        )


_ISOLATED_GIT_ENV_LOCK = threading.RLock()


@contextmanager
def isolated_git_environment() -> Iterator[None]:
    """Keep the CLI demo and its child processes out of the caller's repository."""
    with _ISOLATED_GIT_ENV_LOCK:
        saved = {k: v for k, v in os.environ.items() if k.startswith("GIT_")}
        for key in saved:
            del os.environ[key]
        try:
            os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
            yield
        finally:
            for key in tuple(os.environ):
                if key.startswith("GIT_"):
                    del os.environ[key]
            os.environ.update(saved)


@contextmanager
def scan_repository() -> Iterator[Path]:
    """Five synthetic checkouts for the CLI, MCP and the standalone preview."""
    with tempfile.TemporaryDirectory(prefix="atb-sample-") as tmp, isolated_git_environment():
        root = Path(tmp).resolve()
        repo = root / "storefront"
        repo.mkdir()
        # Ignore the user's global attributes and excludes as well as Git config.
        os.environ.update(
            GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
            GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="core.attributesFile", GIT_CONFIG_VALUE_0=os.devnull,
            GIT_CONFIG_KEY_1="core.excludesFile", GIT_CONFIG_VALUE_1=os.devnull,
        )
        git = gitops._run
        git(["init", "-q", "-b", "main"], repo)
        git(["config", "user.name", "Example"], repo)
        git(["config", "user.email", "example@example.org"], repo)
        git(["config", "core.autocrlf", "false"], repo)
        (repo / "src").mkdir()
        (repo / "src/routes.ts").write_bytes(b"export const routes = []\n")
        cart = [f"export const price{i} = {i * 50}\n" for i in range(1, 41)]
        (repo / "src/cart.ts").write_bytes("".join(cart).encode())
        (repo / "CHANGELOG.md").write_bytes(b"initial\n" + b"line\n" * 12 + b"last\n")
        git(["add", "-A"], repo)
        git(["commit", "-qm", "Initial catalog"], repo)
        for i, branch in enumerate(("claude/checkout", "codex/payments", "cursor/cart", "docs/setup")):
            wt = root / branch.split("/")[1]
            gitops.worktree_add(wt, branch, "main", repo)
            if i < 2:
                (wt / "src/routes.ts").write_bytes(f"export const routes = ['/{wt.name}']\n".encode())
            if i >= 2:
                path = wt / "CHANGELOG.md"
                path.write_bytes(path.read_bytes().replace(b"initial" if i == 2 else b"last", b"updated"))
            git(["commit", "-qam", branch], wt)
            if i in (0, 2):
                edited = cart.copy()
                for n in range(9 + i, 13 + i):
                    edited[n - 1] = f"export const price{n} = {n * (45 + i)}\n"
                (wt / "src/cart.ts").write_bytes("".join(edited).encode())
        yield repo


def create_demo_env() -> DemoEnv:
    """Build a disposable showcase even when started inside a Git hook."""
    directory = tempfile.TemporaryDirectory(prefix="atb-demo-", ignore_cleanup_errors=True)
    try:
        with isolated_git_environment():
            return _populate_demo(directory)
    except BaseException:
        directory.cleanup()
        raise


def _populate_demo(directory: tempfile.TemporaryDirectory[str]) -> DemoEnv:
    root = Path(directory.name).resolve()
    repo = root / "showcase-app"
    wt_root = root / "showcase-app-tasks"
    repo.mkdir(parents=True)
    wt_root.mkdir(parents=True)

    env = gitops.git_env()
    env["HOME"] = str(root)

    now = datetime.now(timezone.utc)
    t_base = (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z")
    t_5h = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    t_2h = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    t_40m = (now - timedelta(minutes=40)).isoformat().replace("+00:00", "Z")
    t_10m = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

    _git(repo, env, "init", "-q", "-b", "main")
    _git(repo, env, "config", "user.name", "Demo Coordinator")
    _git(repo, env, "config", "user.email", "demo@example.com")

    # Starter application files
    (repo / "src" / "api").mkdir(parents=True)
    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "cache").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".gitignore").write_text(
        "__pycache__/\n.taskboard/runs/\n.taskboard/notes/\n.taskboard/agent-runs/\n",
        encoding="utf-8",
    )
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "api" / "routes.py").write_text(
        'ROUTES = [\n    "/health",\n    "/api/v1/login",\n    "/api/v1/profile",\n]\n',
        encoding="utf-8",
    )
    (repo / "src" / "api" / "ratelimit.py").write_text(
        "DEFAULT_RPM = 60\n\ndef allow_request(count: int) -> bool:\n    return count < DEFAULT_RPM\n",
        encoding="utf-8",
    )
    (repo / "src" / "auth" / "tokens.py").write_text(
        'SIGNING_ALG = "HS256"\n', encoding="utf-8"
    )
    (repo / "src" / "cache" / "store.py").write_text(
        "BACKEND = 'json'\n", encoding="utf-8"
    )
    (repo / "tests" / "test_api.py").write_text(
        "import unittest\n\nclass ApiTests(unittest.TestCase):\n"
        "    def test_ok(self):\n        self.assertTrue(True)\n",
        encoding="utf-8",
    )

    tb_dir = repo / ".taskboard"
    (tb_dir / "tasks").mkdir(parents=True)
    claude_runner_cmd = (
        "claude -p - < {prompt_file}"
        if os.name == "nt"
        else 'claude -p "$(cat {prompt_file})"'
    )
    opencode_runner_cmd = (
        "opencode run - < {prompt_file}"
        if os.name == "nt"
        else 'opencode run "$(cat {prompt_file})"'
    )
    (tb_dir / "config.toml").write_text(
        config.render_config_toml(target="main", test="python3 -m unittest discover -s tests")
        + "\n[budgets.claude-code]\ntokens_per_day = 1500000\ntokens_per_week = 6000000\n"
        + "\n[budgets.opencode]\ntokens_per_day = 2000000\n"
        + "\n[templates.bugfix]\nagent = \"claude\"\nallow = [\"src/**\", \"tests/**\"]\ndeny = [\"src/auth/tokens.py\"]\n"
        + 'body = "## Context\\n\\nReproduce and fix the issue.\\n\\n## Acceptance\\n\\n- [ ] Regression test added and passing\\n"\n'
        + "\n[templates.feature]\nagent = \"opencode\"\nallow = [\"src/api/**\", \"tests/**\"]\ndeny = [\"src/auth/**\"]\n"
        + 'body = "## Context\\n\\nImplement the requested capability.\\n\\n## Acceptance\\n\\n- [ ] Unit tests cover happy & edge cases\\n"\n'
        + f"\n[runners.claude]\ncommand = '{claude_runner_cmd}'\ntimeout = 600\n"
        + f"\n[runners.opencode]\ncommand = '{opencode_runner_cmd}'\ntimeout = 600\n",
        encoding="utf-8",
    )
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-qm", "chore: initial showcase repository", date_iso=t_base)

    base_sha = _git(repo, env, "rev-parse", "HEAD")

    # T001: done (merged today, with full status transitions for stats cycle time)
    t_7h = (now - timedelta(hours=7)).isoformat().replace("+00:00", "Z")
    t_6h = (now - timedelta(hours=6)).isoformat().replace("+00:00", "Z")
    t_3h = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    t001 = sheet_mod.Sheet(
        id="T001",
        title="Add JWT session middleware",
        agent="claude",
        status="todo",
        base=base_sha,
        branch="claude/add-jwt-session-middleware",
        allow=["src/auth/**", "tests/**"],
        deny=["pyproject.toml"],
        created=now - timedelta(hours=7),
        body="\n## Context\n\nVerify bearer tokens on protected endpoints.\n\n## Acceptance\n\n- [x] Reject expired JWTs with 401\n- [x] Unit tests pass\n",
    )
    _write_sheet(repo, t001)
    _git(repo, env, "add", ".taskboard/tasks/T001.md")
    _git(repo, env, "commit", "-qm", "chore: queue T001", date_iso=t_7h)

    t001.status = "doing"
    _write_sheet(repo, t001)
    _git(repo, env, "add", ".taskboard/tasks/T001.md")
    _git(repo, env, "commit", "-qm", "chore: start T001", date_iso=t_6h)

    t001.status = "review"
    _write_sheet(repo, t001)
    _git(repo, env, "add", ".taskboard/tasks/T001.md")
    _git(repo, env, "commit", "-qm", "chore: review T001", date_iso=t_3h)

    t001.status = "done"
    _write_sheet(repo, t001)
    _git(repo, env, "add", ".taskboard/tasks/T001.md")
    _git(repo, env, "commit", "-qm", "Merge claude/add-jwt-session-middleware (T001: Add JWT session middleware)", date_iso=t_2h)
    base_sha = _git(repo, env, "rev-parse", "HEAD")
    # Finished tasks have no leftover topic refs. Record their merge commits.
    _write_run(repo, "T001", 0, 0.35, now - timedelta(hours=2), head_sha=base_sha)

    # T007: done (clean, independent & archivable; merged before T002..T006 branch)
    t_1h50m = (now - timedelta(hours=1, minutes=50)).isoformat().replace("+00:00", "Z")
    t_1h40m = (now - timedelta(hours=1, minutes=40)).isoformat().replace("+00:00", "Z")
    t_1h15m = (now - timedelta(hours=1, minutes=15)).isoformat().replace("+00:00", "Z")
    t_1h = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    t007 = sheet_mod.Sheet(
        id="T007",
        title="Add healthcheck JSON endpoint",
        agent="claude",
        status="todo",
        base=base_sha,
        branch="claude/add-healthcheck-json-endpoint",
        allow=["src/api/health.py", "tests/**"],
        deny=["pyproject.toml"],
        created=now - timedelta(hours=1, minutes=50),
        body="\n## Context\n\nExpose a lightweight JSON healthcheck payload for load balancers.\n\n## Acceptance\n\n- [x] Return `{\"status\": \"ok\"}` from `src/api/health.py`\n- [x] Unit tests pass\n",
    )
    _write_sheet(repo, t007)
    _git(repo, env, "add", ".taskboard/tasks/T007.md")
    _git(repo, env, "commit", "-qm", "chore: queue T007", date_iso=t_1h50m)

    t007.status = "doing"
    _write_sheet(repo, t007)
    _git(repo, env, "add", ".taskboard/tasks/T007.md")
    _git(repo, env, "commit", "-qm", "chore: start T007", date_iso=t_1h40m)

    t007.status = "review"
    _write_sheet(repo, t007)
    _git(repo, env, "add", ".taskboard/tasks/T007.md")
    _git(repo, env, "commit", "-qm", "chore: review T007", date_iso=t_1h15m)

    (repo / "src" / "api" / "health.py").write_text(
        'def health_payload() -> dict[str, str]:\n    return {"status": "ok"}\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_health.py").write_text(
        "import unittest\nfrom src.api.health import health_payload\n\n"
        "class HealthTests(unittest.TestCase):\n"
        '    def test_health_payload(self):\n        self.assertEqual(health_payload(), {"status": "ok"})\n',
        encoding="utf-8",
    )
    t007.status = "done"
    _write_sheet(repo, t007)
    _git(repo, env, "add", ".taskboard/tasks/T007.md", "src/api/health.py", "tests/test_health.py")
    _git(
        repo,
        env,
        "commit",
        "-qm",
        "Merge claude/add-healthcheck-json-endpoint (T007: Add healthcheck JSON endpoint)",
        date_iso=t_1h,
    )
    base_sha = _git(repo, env, "rev-parse", "HEAD")
    _write_run(repo, "T007", 0, 0.28, now - timedelta(hours=1), head_sha=base_sha)

    # T002: review & READY (mergeable, clean, tests pass, in-scope)
    t002_wt = wt_root / "T002"
    t002_branch = "opencode/add-rate-limiter-for-api-v1-login"
    _git(repo, env, "worktree", "add", "-q", "-b", t002_branch, str(t002_wt), base_sha)
    (t002_wt / "src" / "api" / "ratelimit.py").write_text(
        "DEFAULT_RPM = 120\n\ndef allow_request(count: int, limit: int = DEFAULT_RPM) -> bool:\n"
        "    return 0 <= count < limit\n",
        encoding="utf-8",
    )
    (t002_wt / "tests" / "test_ratelimit.py").write_text(
        "import unittest\nfrom src.api.ratelimit import allow_request\n\n"
        "class RateLimitTests(unittest.TestCase):\n"
        "    def test_limit(self):\n        self.assertTrue(allow_request(10))\n",
        encoding="utf-8",
    )
    _git(t002_wt, env, "add", "-A")
    _git(t002_wt, env, "commit", "-qm", "feat: sliding window rate limiter for login", date_iso=t_40m)
    t002 = sheet_mod.Sheet(
        id="T002",
        title="Add rate limiter for /api/v1/login",
        agent="opencode",
        status="review",
        base=base_sha,
        branch=t002_branch,
        allow=["src/api/ratelimit.py", "tests/**"],
        deny=["src/auth/tokens.py"],
        depends=["T001"],
        created=now - timedelta(hours=3),
        body="\n## Context\n\nProtect `/api/v1/login` against brute-force bursts.\n\n## Acceptance\n\n- [x] Configurable RPM cap in `src/api/ratelimit.py`\n- [x] Unit tests cover boundary values\n- [x] No edits outside allowed scope\n",
        extra={
            "issue": "#42",
            "issue_url": "https://github.com/LingXi-fur/agent-taskboard/issues/42",
        },
    )
    _write_sheet(repo, t002)
    _write_run(repo, "T002", 0, 0.42, now - timedelta(minutes=12),
               head_sha=_git(repo, env, "rev-parse", t002_branch))
    notes.append_note(repo, "T002", "Implemented configurable RPM cap; all 18 tests green.", by="opencode")
    agent_runs = repo / ".taskboard" / "agent-runs"
    agent_runs.mkdir(parents=True, exist_ok=True)
    run_log_path = agent_runs / "T002-agent.log"
    run_log_path.write_text(
        "[opencode] Reading src/api/ratelimit.py and tests/test_api.py\n"
        "[opencode] Updated allow_request() with configurable limit parameter (default 120 RPM)\n"
        "[opencode] Added unit tests in tests/test_ratelimit.py\n"
        "[opencode] Ran: python3 -m unittest discover -s tests -> Ran 18 tests in 0.42s OK\n",
        encoding="utf-8",
    )
    (agent_runs / "T002-agent.jsonl").write_text(
        json.dumps(
            {
                "timestamp": (now - timedelta(minutes=14)).isoformat().replace("+00:00", "Z"),
                "id": "T002",
                "agent": "opencode",
                "command": 'opencode run "$(cat T002-prompt.md)"',
                "exit_code": 0,
                "duration": 48.6,
                "timed_out": False,
                "log_file": str(run_log_path),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # T003: review & BLOCKED (scope_violation on denied src/auth/tokens.py + conflict with T004)
    t003_wt = wt_root / "T003"
    t003_branch = "codex/refactor-user-profile-serializer"
    _git(repo, env, "worktree", "add", "-q", "-b", t003_branch, str(t003_wt), base_sha)
    (t003_wt / "src" / "api" / "routes.py").write_text(
        'ROUTES = [\n    "/health",\n    "/api/v1/login",\n    "/api/v2/profile",\n]\n',
        encoding="utf-8",
    )
    (t003_wt / "src" / "auth" / "tokens.py").write_text(
        'SIGNING_ALG = "RS256"\n', encoding="utf-8"
    )
    _git(t003_wt, env, "add", "-A")
    _git(t003_wt, env, "commit", "-qm", "refactor: profile v2 route and token alg tweak", date_iso=t_40m)
    t003 = sheet_mod.Sheet(
        id="T003",
        title="Refactor user profile serializer",
        agent="codex",
        status="review",
        base=base_sha,
        branch=t003_branch,
        allow=["src/api/routes.py", "tests/**"],
        deny=["src/auth/tokens.py"],
        depends=["T001"],
        created=now - timedelta(hours=3),
        body="\n## Context\n\nMove profile response to v2 schema without touching auth signing.\n\n## Acceptance\n\n- [ ] Profile route updated cleanly\n- [ ] `src/auth/tokens.py` untouched\n",
    )
    _write_sheet(repo, t003)
    _write_run(repo, "T003", 0, 0.39, now - timedelta(minutes=15),
               head_sha=_git(repo, env, "rev-parse", t003_branch))

    # T004: doing (active, overlaps src/api/routes.py with T003 -> real merge-tree conflict!)
    t004_wt = wt_root / "T004"
    t004_branch = "gemini/stream-sse-updates-for-notifications"
    _git(repo, env, "worktree", "add", "-q", "-b", t004_branch, str(t004_wt), base_sha)
    (t004_wt / "src" / "api" / "routes.py").write_text(
        'ROUTES = [\n    "/health",\n    "/api/v1/login",\n    "/api/v1/profile",\n    "/api/v1/notifications/stream",\n]\n',
        encoding="utf-8",
    )
    _git(t004_wt, env, "add", "-A")
    _git(t004_wt, env, "commit", "-qm", "feat: add notifications SSE route", date_iso=t_10m)
    # Add an uncommitted edit so DIRTY badge shows live work
    (t004_wt / "src" / "api" / "stream.py").write_text("# SSE stream draft\n", encoding="utf-8")
    t004 = sheet_mod.Sheet(
        id="T004",
        title="Stream SSE updates for notifications",
        agent="gemini",
        status="doing",
        base=base_sha,
        branch=t004_branch,
        allow=["src/api/**", "tests/**"],
        deny=["src/auth/**"],
        created=now - timedelta(hours=1),
        body="\n## Context\n\nPush live notification updates over Server-Sent Events.\n\n## Acceptance\n\n- [ ] Keepalive frame every 30s\n- [ ] Graceful disconnect cleanup\n",
    )
    _write_sheet(repo, t004)
    notes.append_note(repo, "T004", "Added route handler; drafting SSE keepalive loop.", by="gemini")

    # T005: doing & STALE (old commit 5h ago, no test run -> stale banner!)
    t005_wt = wt_root / "T005"
    t005_branch = "cursor/migrate-export-cache-to-sqlite"
    _git(repo, env, "worktree", "add", "-q", "-b", t005_branch, str(t005_wt), base_sha)
    (t005_wt / "src" / "cache" / "store.py").write_text(
        "BACKEND = 'sqlite'\n", encoding="utf-8"
    )
    _git(t005_wt, env, "add", "-A")
    _git(t005_wt, env, "commit", "-qm", "wip: switch cache backend constant", date_iso=t_5h)
    old_ts = (now - timedelta(hours=5)).timestamp()
    os.utime(t005_wt / "src" / "cache" / "store.py", (old_ts, old_ts))
    os.utime(t005_wt / ".git", (old_ts, old_ts))
    t005 = sheet_mod.Sheet(
        id="T005",
        title="Migrate export cache to SQLite",
        agent="cursor",
        status="doing",
        base=base_sha,
        branch=t005_branch,
        allow=["src/cache/**", "tests/**"],
        deny=["src/auth/**"],
        created=now - timedelta(hours=6),
        body="\n## Context\n\nReplace flat JSON cache files with indexed SQLite.\n\n## Acceptance\n\n- [ ] Atomic writes with 0600 permissions\n- [ ] Benchmark shows < 200ms warm read\n",
    )
    _write_sheet(repo, t005)

    # T006: rework (has rework note hoisted on prompt)
    t006_wt = wt_root / "T006"
    t006_branch = "opencode/fix-windows-path-normalization"
    _git(repo, env, "worktree", "add", "-q", "-b", t006_branch, str(t006_wt), base_sha)
    t006 = sheet_mod.Sheet(
        id="T006",
        title="Fix Windows path normalization in importer",
        agent="opencode",
        status="rework",
        base=base_sha,
        branch=t006_branch,
        allow=["src/cache/**", "tests/**"],
        deny=[],
        created=now - timedelta(hours=4),
        body="\n## 返工\n\n- Handle uppercase and lowercase drive letters (`C:/` vs `c:/`) consistently.\n\n## Context\n\nEnsure cross-platform path matching works on Windows runners.\n\n## Acceptance\n\n- [ ] Drive-letter case tests pass\n",
    )
    _write_sheet(repo, t006)

    # T008: todo (queued, depends on T002)
    t008 = sheet_mod.Sheet(
        id="T008",
        title="Add OpenTelemetry trace exporter",
        agent="antigravity",
        status="todo",
        base="",
        branch="",
        allow=["src/api/**", "tests/**"],
        deny=["src/auth/**"],
        depends=["T002"],
        created=now - timedelta(minutes=30),
        body="\n## Context\n\nExport spans for task review and check latency.\n\n## Acceptance\n\n- [ ] Optional exporter enabled via env var\n- [ ] Zero runtime overhead when disabled\n",
    )
    _write_sheet(repo, t008)

    _git(repo, env, "add", ".taskboard/tasks")
    _git(repo, env, "commit", "-qm", "chore: populate showcase tasks", date_iso=t_10m)

    # Isolated demo sessions directory (never touches or leaks real machine sessions)
    demo_stores = root / "demo-stores"
    empty_store = demo_stores / "empty"
    empty_store.mkdir(parents=True)
    _write_demo_claude_sessions(demo_stores, wt_root, now)
    sessions_env = {
        "ATB_CLAUDE_HOME": str(demo_stores / "claude"),
        "ATB_ANTIGRAVITY_DIR": str(empty_store),
        "ATB_CLINE_HOME": str(empty_store),
        "ATB_CODEX_HOME": str(empty_store),
        "ATB_CURSOR_HOME": str(empty_store),
        "ATB_GEMINI_HOME": str(empty_store),
        "ATB_OPENCODE_HOME": str(empty_store),
        "ATB_WINDSURF_HOME": str(empty_store),
        "ATB_CACHE_DIR": str(root / "cache"),
    }
    return DemoEnv(root=root, repo_root=repo, sessions_env=sessions_env, _directory=directory)
