"""Tests for ``atb serve``: JSON API v1, static UI, SSE and host safety."""

import contextlib
import http.client
import io
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_taskboard import serve, sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FIXTURES = ROOT / "tests" / "fixtures" / "adapters"
PLACEHOLDER = "REPO_WT_PLACEHOLDER"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ServeTests(unittest.TestCase):
    #: Keep the in-process server off this machine's real agent stores; the
    #: sessions test points the adapters at fixtures for its own duration.
    EMPTY_HOMES = (
        "ATB_ANTIGRAVITY_DIR",
        "ATB_CLAUDE_HOME",
        "ATB_CLINE_HOME",
        "ATB_CODEX_HOME",
        "ATB_CURSOR_HOME",
        "ATB_GEMINI_HOME",
        "ATB_OPENCODE_HOME",
        "ATB_WINDSURF_HOME",
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls.base = Path(tempfile.mkdtemp(prefix="atb-serve-"))
        empty = cls.base / "empty-home"
        empty.mkdir()
        cls._saved_homes = {}
        for var in cls.EMPTY_HOMES:
            cls._saved_homes[var] = os.environ.get(var)
            os.environ[var] = str(empty)
        cls.repo = cls._setup(cls.base)
        cls.server = serve.build_server(cls.repo, host="127.0.0.1", port=0, poll=0.2)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        for var, saved in cls._saved_homes.items():
            if saved is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = saved

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _env(base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    @classmethod
    def _git(cls, *args: str, cwd: Path = None) -> None:
        subprocess.run(
            ["git", *args], cwd=str(cwd or cls.repo), env=cls._env(cls.base),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=True,
        )

    @classmethod
    def _atb(cls, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(cls.repo), env=cls._env(cls.base), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    @classmethod
    def _setup(cls, base: Path) -> Path:
        repo = base / "repo"
        repo.mkdir()
        cls.repo = repo
        cls._git("init", "-q", "-b", "main", cwd=repo)
        cls._git("config", "user.name", "t", cwd=repo)
        cls._git("config", "user.email", "t@t", cwd=repo)
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("line\n", encoding="utf-8")
        cls._git("add", "-A", cwd=repo)
        cls._git("commit", "-qm", "base", cwd=repo)
        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'worktree_root = "../wts"\n', encoding="utf-8"
        )

        sheet = sheet_mod.Sheet(
            id="T001", title="Serve task", agent="opencode", status="todo",
            allow=["src/**"], test="python3 -c 'pass'",
            body="\n## 背景\n\nx\n\n## 验收\n\n- [ ] item one\n- [x] item two\n",
        )
        (repo / ".taskboard" / "tasks" / "T001.md").write_text(
            sheet_mod.dump(sheet), encoding="utf-8"
        )
        cls._git("add", ".taskboard", cwd=repo)
        cls._git("commit", "-qm", "add T001", cwd=repo)

        assert cls._atb("start", "T001").returncode == 0
        worktree = base / "wts" / "T001"
        (worktree / "src" / "app.py").write_text("T001\n", encoding="utf-8")
        cls._git("add", "-A", cwd=worktree)
        cls._git("commit", "-qm", "agent work", cwd=worktree)
        cls.task_head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(worktree),
            env=cls._env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout.strip()
        cls._git("add", ".taskboard", cwd=repo)
        cls._git("commit", "-qm", "mark doing", cwd=repo)

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "head_sha": cls.task_head_sha,
            "dirty": False,
            "exit_code": 0, "duration": 0.1,
            "command": "python3 -c 'pass'", "output": "",
        }
        (repo / ".taskboard" / "runs").mkdir(parents=True, exist_ok=True)
        with (repo / ".taskboard" / "runs" / "T001.jsonl").open(
            "a", encoding="utf-8"
        ) as handle:
            handle.write(json.dumps(record) + "\n")

        assert cls._atb("review", "T001").returncode == 0
        cls._git("add", ".taskboard", cwd=repo)
        cls._git("commit", "-qm", "mark review", cwd=repo)
        return repo

    def _get(self, path: str, origin: str | None = None) -> tuple[int, dict | str, str]:
        url = f"http://127.0.0.1:{self.port}{path}"
        request = urllib.request.Request(url)
        if origin is not None:
            request.add_header("Origin", origin)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read().decode("utf-8")
                content_type = response.headers.get("Content-Type", "")
                if "json" in content_type:
                    return response.status, json.loads(body), content_type
                return response.status, body, content_type
        except urllib.error.HTTPError as error:
            with error:
                body = error.read().decode("utf-8")
            try:
                return error.code, json.loads(body), error.headers.get("Content-Type", "")
            except json.JSONDecodeError:
                return error.code, body, error.headers.get("Content-Type", "")

    # ------------------------------------------------------------------ #
    # static UI
    # ------------------------------------------------------------------ #

    def test_index_html_structure(self):
        status, body, content_type = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        for marker in ('id="summary"', 'id="swimlanes"', 'id="task-rows"',
                       'id="detail"', 'id="theme-toggle"', 'id="view-table-btn"',
                       'id="inbox-toggle"', 'id="inbox-view"', 'id="check-pr"', 'id="pr-checks"',
                       "/interactions.js", "/interactions.css", "/app.js", "/style.css"):
            self.assertIn(marker, body)
        for path in ("/inbox.js", "/inbox.css", "/pr-checks.js", "/pr-checks.css"):
            self.assertNotIn(path, body)  # Only fetch these on demand.

    def test_static_assets_and_locales(self):
        status, js, content_type = self._get("/app.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", content_type)
        self.assertIn("EventSource", js)  # live updates without any CDN
        self.assertNotIn("http://", js.replace("http://127.0.0.1", ""))

        for path, mime, marker in (
            ("/interactions.js", "text/javascript", "const BoardUI"),
            ("/interactions.css", "text/css", ".task-table"),
            ("/inbox.js", "text/javascript", "export function buildInbox"),
            ("/inbox.css", "text/css", ".inbox-list"),
            ("/pr-checks.js", "text/javascript", "export function mountChecks"),
            ("/pr-checks.css", "text/css", ".checks-run"),
        ):
            status, asset, content_type = self._get(path)
            self.assertEqual(status, 200)
            self.assertIn(mime, content_type)
            self.assertIn(marker, asset)

        status, css, _ = self._get("/style.css")
        self.assertEqual(status, 200)
        self.assertIn("prefers-color-scheme", css)
        self.assertIn('[data-theme="contrast"]', css)

        status, zh, _ = self._get("/locales/zh.json")
        self.assertEqual(status, 200)
        self.assertEqual(zh["taskList"], "任务")
        status, en, _ = self._get("/locales/en.json")
        self.assertEqual(status, 200)
        self.assertEqual(en["taskList"], "Tasks")

    def test_unknown_route_404(self):
        status, payload, _ = self._get("/api/v1/nope")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

    # ------------------------------------------------------------------ #
    # JSON API v1
    # ------------------------------------------------------------------ #

    def test_overview_structure(self):
        status, payload, _ = self._get("/api/v1/overview")
        self.assertEqual(status, 200)
        self.assertEqual(
            set(payload),
            {
                "mode", "target", "repo_root", "upstream", "summary", "active",
                "awaiting_review", "merged_today", "budgets", "generated_at",
            },
        )
        self.assertEqual(payload["mode"], "task")
        self.assertEqual(payload["target"], "main")
        self.assertEqual(payload["repo_root"], str(self.repo))
        self.assertEqual(payload["active"], 1)
        self.assertEqual(payload["awaiting_review"], 1)
        self.assertEqual(payload["merged_today"], 0)  # no merge commits today
        self.assertEqual(payload["summary"]["review"], 1)
        self.assertIn("upstream", payload["upstream"])

    def test_tasks_structure(self):
        status, payload, _ = self._get("/api/v1/tasks")
        self.assertEqual(status, 200)
        self.assertIn("tasks", payload)
        self.assertEqual(payload["summary"]["review"], 1)
        row = next(item for item in payload["tasks"] if item["id"] == "T001")
        self.assertEqual(row["agent"], "opencode")
        self.assertEqual(row["status"], "review")
        self.assertIn("ready", row)
        self.assertIn("blockers", row)
        self.assertIn("ahead", row)
        self.assertIn("behind", row)

    def test_task_detail_and_prompt(self):
        status, payload, _ = self._get("/api/v1/tasks/T001")
        self.assertEqual(status, 200)
        for key in (
            "id", "title", "status", "scope", "test", "activity", "diffstat",
            "conflicts", "acceptance", "ready", "blockers", "events",
            "body", "allow", "deny",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["id"], "T001")
        self.assertEqual(payload["allow"], ["src/**"])
        self.assertEqual(payload["deny"], [])
        self.assertIn("item one", payload["body"])
        self.assertEqual(payload["test"]["result"], "ok")
        self.assertEqual(payload["acceptance"][0]["text"], "item one")
        self.assertFalse(payload["acceptance"][0]["checked"])
        self.assertTrue(payload["acceptance"][1]["checked"])
        self.assertTrue(
            any(event["kind"] == "status" for event in payload["events"])
        )

        status, prompt, _ = self._get("/api/v1/tasks/T001/prompt")
        self.assertEqual(status, 200)
        # Windows temp dirs may come back as 8.3 short names (RUNNER~1)
        # while atb reports the long path, so accept either spelling.
        worktree = self.base / "wts" / "T001"
        spellings = {str(worktree), str(worktree.resolve())}
        self.assertTrue(
            any(path in prompt["text"] for path in spellings),
            f"none of {sorted(spellings)} in prompt text",
        )
        self.assertIn("Do NOT push", prompt["text"])

    def test_task_not_found(self):
        status, payload, _ = self._get("/api/v1/tasks/T999")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

    def test_events_today_and_task_filter(self):
        today = time.strftime("%Y-%m-%d")
        status, payload, _ = self._get(f"/api/v1/events?day={today}")
        self.assertEqual(status, 200)
        kinds = {event["kind"] for event in payload["events"]}
        self.assertIn("status", kinds)
        self.assertIn("test", kinds)
        for event in payload["events"]:
            self.assertIn(event["task"], ("T001",))

        status, filtered, _ = self._get("/api/v1/events?task=T999")
        self.assertEqual(status, 404)

    def _stage_fixture_homes(self) -> dict[str, str]:
        worktree = self.base / "wts" / "T001"
        posix = str(worktree).replace(os.sep, "/")
        homes = {
            "ATB_CLAUDE_HOME": "claude_code",
            "ATB_CODEX_HOME": "codex",
            "ATB_GEMINI_HOME": "gemini_cli",
        }
        for var, fixture in homes.items():
            target = self.base / f"{fixture}-copy"
            for path in (FIXTURES / fixture).rglob("*"):
                if path.is_dir():
                    continue
                destination = target / path.relative_to(FIXTURES / fixture)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(
                    path.read_text(encoding="utf-8").replace(PLACEHOLDER, posix),
                    encoding="utf-8",
                )
            os.environ[var] = str(target)
        empty = self.base / "empty-oc"
        empty.mkdir(exist_ok=True)
        os.environ["ATB_OPENCODE_HOME"] = str(empty)
        return homes

    def _restore_empty_homes(self, homes: dict[str, str]) -> None:
        empty = str(self.base / "empty-home")
        for var in list(homes) + ["ATB_OPENCODE_HOME", "ATB_ANTIGRAVITY_DIR"]:
            os.environ[var] = empty

    def test_sessions_endpoint_wired_to_adapters(self):
        # point every adapter at the anonymized fixtures: T001's worktree is
        # the mapped cwd in the fixture stores
        homes = self._stage_fixture_homes()
        try:
            # the fixture sessions are dated 2026-11-19: widen the window
            status, payload, _ = self._get(
                "/api/v1/sessions?since=2026-01-01"
            )
            self.assertEqual(status, 200)
            self.assertFalse(payload["redacted"])
            self.assertGreater(len(payload["sessions"]), 0)
            names = {entry["name"] for entry in payload["adapters"]}
            self.assertIn("claude-code", names)
            self.assertIn("codex", names)
            self.assertIn("gemini-cli", names)
            mapped = [
                row for row in payload["sessions"] if row["task"] == "T001"
            ]
            self.assertGreater(len(mapped), 0)
            messages = [
                row["last_message"]
                for row in payload["sessions"]
                if row["last_message"]
            ]
            self.assertTrue(
                any("rate limiting" in msg for msg in messages),
                f"expected fixture summary in {messages!r}",
            )
        finally:
            self._restore_empty_homes(homes)

    def test_sessions_redact_mode_hides_message_summaries(self):
        homes = self._stage_fixture_homes()
        redacted_server = serve.build_server(
            self.repo, host="127.0.0.1", port=0, poll=0.2, redact=True
        )
        redacted_port = redacted_server.server_address[1]
        thread = threading.Thread(
            target=redacted_server.serve_forever, daemon=True
        )
        thread.start()
        try:
            # Default server (redact=False) still includes message summaries
            status, plain, _ = self._get("/api/v1/sessions?since=2026-01-01")
            self.assertEqual(status, 200)
            self.assertFalse(plain["redacted"])
            self.assertTrue(
                any(
                    row["last_message"] and "rate limiting" in row["last_message"]
                    for row in plain["sessions"]
                )
            )

            # Redacted server (redact=True) hides all message summaries
            url = f"http://127.0.0.1:{redacted_port}/api/v1/sessions?since=2026-01-01"
            with urllib.request.urlopen(url, timeout=10) as response:
                self.assertEqual(response.status, 200)
                raw_body = response.read().decode("utf-8")
            payload = json.loads(raw_body)
            self.assertTrue(payload["redacted"])
            self.assertEqual(len(payload["sessions"]), len(plain["sessions"]))
            self.assertGreater(len(payload["sessions"]), 0)
            for row in payload["sessions"]:
                self.assertIsNone(row["last_message"])
            self.assertNotIn("rate limiting", raw_body)
        finally:
            redacted_server.shutdown()
            redacted_server.server_close()
            self._restore_empty_homes(homes)

    def test_serve_cli_help_and_redact_flag(self):
        help_result = self._atb("serve", "--help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--redact", help_result.stdout)
        self.assertIn("hide message summaries", help_result.stdout)

        canary = "CANARY_SECRET_SESSION_SUMMARY"
        store_root = self.base / "cli-redact-claude"
        store = store_root / "projects" / "demo"
        store.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        line = {
            "type": "user", "timestamp": stamp, "cwd": "/redact-demo",
            "sessionId": "redact-1", "uuid": "u-1",
            "message": {"role": "user", "content": canary},
        }
        (store / "redact-1.jsonl").write_text(
            json.dumps(line) + "\n", encoding="utf-8"
        )

        def query_cli_server(*extra_args: str) -> tuple[dict, str]:
            port = _free_port()
            env = self._env(self.base)
            env["ATB_CLAUDE_HOME"] = str(store_root)
            for var in (
                "ATB_ANTIGRAVITY_DIR", "ATB_CODEX_HOME",
                "ATB_GEMINI_HOME", "ATB_OPENCODE_HOME",
            ):
                env[var] = str(self.base / "empty-home")
            process = subprocess.Popen(
                [sys.executable, "-m", "agent_taskboard", "serve",
                 "--observe", "--port", str(port), *extra_args],
                cwd=str(self.repo), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
            )
            try:
                deadline = time.time() + 15
                last_err = None
                while time.time() < deadline:
                    if process.poll() is not None:
                        break
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/v1/sessions",
                            timeout=2,
                        ) as resp:
                            body = resp.read().decode("utf-8")
                            return json.loads(body), body
                    except Exception as exc:
                        last_err = exc
                        time.sleep(0.1)
                self.fail(f"atb serve did not respond: {last_err!r}")
            finally:
                process.terminate()
                process.wait(timeout=10)
                process.stdout.close()
                process.stderr.close()

        plain_payload, plain_body = query_cli_server()
        self.assertFalse(plain_payload["redacted"])
        self.assertIn(canary, plain_body)
        self.assertEqual(plain_payload["sessions"][0]["last_message"], canary)

        redacted_payload, redacted_body = query_cli_server("--redact")
        self.assertTrue(redacted_payload["redacted"])
        self.assertNotIn(canary, redacted_body)
        self.assertEqual(len(redacted_payload["sessions"]), 1)
        self.assertIsNone(redacted_payload["sessions"][0]["last_message"])

    # ------------------------------------------------------------------ #
    # live updates and host safety
    # ------------------------------------------------------------------ #

    def test_sse_stream_pushes_changes(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/api/v1/stream")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("text/event-stream", response.headers.get("Content-Type", ""))

        def read_event() -> str:
            collected = b""
            while b"\n\n" not in collected:
                chunk = response.read(1)  # blocks until data or timeout
                if not chunk:
                    raise AssertionError("stream closed before an event")
                collected += chunk
            return collected.decode("utf-8")

        first = read_event()
        self.assertIn("event: refresh", first)

        marker = self.repo / ".taskboard" / "runs" / "T001.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "head_sha": self.task_head_sha,
            "dirty": False,
            "exit_code": 0,
            "duration": 0.2, "command": "python3 -c 'pass'", "output": "",
        }
        with marker.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

        second = read_event()
        self.assertIn("event: refresh", second)
        connection.close()

    def test_non_local_origin_rejected(self):
        local = f"http://127.0.0.1:{self.port}"
        status, _, _ = self._get("/", origin="http://evil.example")
        self.assertEqual(status, 403)

        status, _, _ = self._get("/", origin=local)
        self.assertEqual(status, 200)
        status, _, _ = self._get("/api/v1/overview", origin=local)
        self.assertEqual(status, 200)
        # no Origin header at all (curl, EventSource same-origin): allowed
        status, _, _ = self._get("/api/v1/overview")
        self.assertEqual(status, 200)

    def _raw_get(
        self, path: str, host: str, origin: str | None = None
    ) -> tuple[int, dict]:
        """Issue a request with a forged Host header (bypasses urllib)."""
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.port, timeout=10
        )
        try:
            connection.putrequest("GET", path, skip_host=True)
            connection.putheader("Host", host)
            if origin is not None:
                connection.putheader("Origin", origin)
            connection.endheaders()
            response = connection.getresponse()
            body = response.read().decode("utf-8")
            return response.status, json.loads(body)
        finally:
            connection.close()

    def test_dns_rebinding_forged_host_is_rejected(self):
        """Host+Origin from an attacker domain that resolves here: 403.

        This is the DNS-rebinding case: the browser sends the attacker's
        hostname in both headers and they agree, so comparing Origin to Host
        alone would let the page read local task data. The Host allow-list
        must reject it.
        """
        status, payload = self._raw_get(
            "/api/v1/tasks",
            host="evil.example:8766",
            origin="http://evil.example:8766",
        )
        self.assertEqual(status, 403)
        self.assertIn("host", payload["error"])

        # requests without Origin are Host-checked too
        status, payload = self._raw_get(
            "/api/v1/tasks", host="evil.example:8766"
        )
        self.assertEqual(status, 403)
        self.assertIn("host", payload["error"])

        # the overview and sessions payloads must be unreachable the same way
        for path in ("/api/v1/overview", "/api/v1/sessions"):
            status, _ = self._raw_get(
                path, host="evil.example:8766",
                origin="http://evil.example:8766",
            )
            self.assertEqual(status, 403, path)

    def test_local_hosts_are_accepted(self):
        for host in (
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
        ):
            status, payload = self._raw_get("/api/v1/overview", host=host)
            self.assertEqual(status, 200, host)
            self.assertEqual(payload["target"], "main")

    def test_allowed_hosts_list(self):
        server = serve.build_server(self.repo, host="0.0.0.0", port=0, poll=5)
        try:
            port = server.server_address[1]
            for name in (
                f"127.0.0.1:{port}",
                f"localhost:{port}",
                f"[::1]:{port}",
                f"0.0.0.0:{port}",
            ):
                self.assertIn(name, server.allowed_hosts)
            self.assertNotIn("evil.example:8766", server.allowed_hosts)
            self.assertNotIn(f"127.0.0.2:{port}", server.allowed_hosts)
        finally:
            server.server_close()

    def test_nonlocal_host_warning(self):
        for loopback in (
            "127.0.0.1",
            " 127.0.0.1 ",
            "127.0.0.2",
            "127.255.255.254",
            "::1",
            " ::1 ",
            "[::1]",
            " [::1] ",
            "0:0:0:0:0:0:0:1",
            "[0:0:0:0:0:0:0:1]",
            "localhost",
            "LOCALHOST",
            " localhost ",
            "",
            "   ",
        ):
            self.assertIsNone(
                serve.nonlocal_host_warning(loopback), loopback
            )

        for ip_host, expected in (
            ("0.0.0.0", "0.0.0.0"),
            ("192.168.1.50", "192.168.1.50"),
            ("::", "::"),
            ("[::]", "::"),
            ("fe80::1", "fe80::1"),
            ("[FE80::1]", "fe80::1"),
        ):
            warning = serve.nonlocal_host_warning(ip_host)
            self.assertIsNotNone(warning, ip_host)
            self.assertIn("warning", warning)
            self.assertIn(f"'{expected}'", warning)
            self.assertNotIn("allow-list", warning)

        for hostname in ("example.lan", " Example.LAN "):
            warning = serve.nonlocal_host_warning(hostname)
            self.assertIsNotNone(warning, hostname)
            self.assertIn("warning", warning)
            self.assertIn(f"'{hostname.strip().lower()}'", warning)
            self.assertIn("Host", warning)
            self.assertIn("allow-list", warning)
            self.assertIn("example.lan:<port>", warning)

        self.assertIn(
            "example.lan:8766", serve._allowed_hosts(" Example.LAN ", 8766)
        )

    def test_normalize_host_single_source_of_truth(self):
        cases = (
            (" localhost ", "localhost"),
            ("LOCALHOST", "localhost"),
            ("127.0.0.1", "127.0.0.1"),
            (" 127.0.0.1 ", "127.0.0.1"),
            ("127.0.0.2", "127.0.0.2"),
            ("::1", "::1"),
            (" ::1 ", "::1"),
            ("[::1]", "::1"),
            (" [::1] ", "::1"),
            ("0:0:0:0:0:0:0:1", "::1"),
            ("[0:0:0:0:0:0:0:1]", "::1"),
            ("0.0.0.0", "0.0.0.0"),
            ("::", "::"),
            ("[::]", "::"),
            ("fe80::1", "fe80::1"),
            ("[FE80::1]", "fe80::1"),
            ("", "127.0.0.1"),
            ("   ", "127.0.0.1"),
            ("example.lan", "example.lan"),
            (" Example.LAN ", "example.lan"),
            # Brackets are only stripped from IPv6 literals, never IPv4/empty.
            ("[127.0.0.1]", "[127.0.0.1]"),
            ("[]", "[]"),
        )
        for raw, expected in cases:
            normalized = serve.normalize_host(raw)
            self.assertEqual(normalized, expected, raw)
            # Idempotent: normalizing twice changes nothing.
            self.assertEqual(serve.normalize_host(normalized), expected, raw)

    def test_host_consistency_across_bind_allow_list_and_warning(self):
        """Bind address, Host allow-list, and warning all use the same host."""
        cases = (
            # raw, bind_host, family, allow_token, expect_warn, expect_allow_note
            (" localhost ", "localhost", socket.AF_INET, "localhost", False, False),
            ("LOCALHOST", "localhost", socket.AF_INET, "localhost", False, False),
            ("127.0.0.2", "127.0.0.2", socket.AF_INET, "127.0.0.2", False, False),
            ("::1", "::1", socket.AF_INET6, "[::1]", False, False),
            ("[::1]", "::1", socket.AF_INET6, "[::1]", False, False),
            ("0:0:0:0:0:0:0:1", "::1", socket.AF_INET6, "[::1]", False, False),
            ("0.0.0.0", "0.0.0.0", socket.AF_INET, "0.0.0.0", True, False),
            ("", "127.0.0.1", socket.AF_INET, "127.0.0.1", False, False),
            ("   ", "127.0.0.1", socket.AF_INET, "127.0.0.1", False, False),
            ("fe80::1", "fe80::1", socket.AF_INET6, "[fe80::1]", True, False),
            ("[FE80::1]", "fe80::1", socket.AF_INET6, "[fe80::1]", True, False),
            ("::", "::", socket.AF_INET6, "[::]", True, False),
            ("example.lan", "example.lan", socket.AF_INET, "example.lan", True, True),
            (" Example.LAN ", "example.lan", socket.AF_INET, "example.lan", True, True),
        )

        for raw, bind_host, family, token, expect_warn, expect_note in cases:
            captured: list[tuple[tuple[str, int], int]] = []

            def fake_tcp_init(srv, server_address, handler_cls):
                srv.server_address = (server_address[0], 8766)
                captured.append((server_address, srv.address_family))

            with mock.patch.object(
                socketserver.TCPServer, "__init__", fake_tcp_init
            ):
                server = serve.build_server(self.repo, host=raw, port=0, poll=5)

            self.assertEqual(len(captured), 1, raw)
            bound_addr, bound_family = captured[0]
            self.assertEqual(bound_addr, (bind_host, 0), raw)
            self.assertEqual(bound_family, family, raw)

            # Host allow-list matches the same normalized host
            self.assertEqual(
                server.allowed_hosts, serve._allowed_hosts(raw, 8766), raw
            )
            self.assertEqual(
                server.allowed_hosts, serve._allowed_hosts(bind_host, 8766), raw
            )
            self.assertIn(f"{token}:8766", server.allowed_hosts, raw)
            self.assertNotIn(":8766", server.allowed_hosts, raw)
            self.assertNotIn("", server.allowed_hosts, raw)
            if family == socket.AF_INET6:
                self.assertNotIn(f"{bind_host}:8766", server.allowed_hosts, raw)
                self.assertNotIn(f"[[{bind_host}]]:8766", server.allowed_hosts, raw)

            # Standard ports (80/443) also format IPv6 with brackets and skip ""
            port80 = serve._allowed_hosts(raw, 80)
            self.assertIn(token, port80, raw)
            self.assertIn(f"{token}:80", port80, raw)
            self.assertNotIn("", port80, raw)
            self.assertNotIn(":80", port80, raw)
            if family == socket.AF_INET6:
                self.assertNotIn(bind_host, port80, raw)
                self.assertNotIn(f"{bind_host}:80", port80, raw)

            # Warning agrees with the same normalized host
            warning = serve.nonlocal_host_warning(raw)
            self.assertEqual(warning, serve.nonlocal_host_warning(bind_host), raw)
            if not expect_warn:
                self.assertIsNone(warning, raw)
            else:
                self.assertIsNotNone(warning, raw)
                self.assertIn(f"'{bind_host}'", warning, raw)
                if expect_note:
                    self.assertIn("allow-list", warning, raw)
                    self.assertIn(f"'{bind_host}:<port>'", warning, raw)
                else:
                    self.assertNotIn("allow-list", warning, raw)

    def test_build_server_real_bind_normalized_hosts(self):
        # Whitespace, uppercase, and empty string must all bind cleanly to
        # loopback (never crash with gaierror or accidentally bind 0.0.0.0).
        for raw, req_host in (
            (" localhost ", "localhost"),
            ("LOCALHOST", "localhost"),
            (" 127.0.0.1 ", "127.0.0.1"),
            ("", "127.0.0.1"),
            ("   ", "127.0.0.1"),
        ):
            server = serve.build_server(self.repo, host=raw, port=0, poll=5)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.assertEqual(server.address_family, socket.AF_INET, raw)
                self.assertEqual(server.server_address[0], "127.0.0.1", raw)
                self.assertIn(f"{req_host}:{port}", server.allowed_hosts, raw)
                self.assertNotIn(f":{port}", server.allowed_hosts, raw)
                self.assertIsNone(serve.nonlocal_host_warning(raw), raw)

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.putrequest("GET", "/api/v1/overview", skip_host=True)
                    conn.putheader("Host", f"{req_host}:{port}")
                    conn.endheaders()
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200, raw)
                    resp.read()
                finally:
                    conn.close()

                # DNS-rebinding guard still rejects forged Host headers.
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.putrequest("GET", "/api/v1/overview", skip_host=True)
                    conn.putheader("Host", f"evil.example:{port}")
                    conn.endheaders()
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 403, raw)
                    resp.read()
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()

        # Live IPv6 loopback bind for both bare "::1" and bracketed "[::1]".
        for raw in ("::1", "[::1]"):
            try:
                server = serve.build_server(self.repo, host=raw, port=0, poll=5)
            except OSError:
                self.skipTest("IPv6 loopback unavailable in this environment")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.assertEqual(server.address_family, socket.AF_INET6, raw)
                self.assertEqual(server.server_address[0], "::1", raw)
                self.assertIn(f"[::1]:{port}", server.allowed_hosts, raw)
                self.assertNotIn(f"::1:{port}", server.allowed_hosts, raw)
                self.assertIsNone(serve.nonlocal_host_warning(raw), raw)

                conn = http.client.HTTPConnection("::1", port, timeout=5)
                try:
                    conn.request("GET", "/api/v1/overview")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200, raw)
                    resp.read()
                finally:
                    conn.close()

                # Unbracketed IPv6 Host header must be rejected.
                conn = http.client.HTTPConnection("::1", port, timeout=5)
                try:
                    conn.putrequest("GET", "/api/v1/overview", skip_host=True)
                    conn.putheader("Host", f"::1:{port}")
                    conn.endheaders()
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 403, raw)
                    resp.read()
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_run_normalizes_host_once_and_formats_ipv6_url(self):
        class _DummyServer:
            def __init__(self, bound_host: str, port: int):
                self.server_address = (bound_host, port)
                self.closed = False

            def serve_forever(self) -> None:
                return None

            def server_close(self) -> None:
                self.closed = True

        cases = (
            (" localhost ", "localhost", "http://localhost:8766", False),
            ("[::1]", "::1", "http://[::1]:8766", False),
            ("", "127.0.0.1", "http://127.0.0.1:8766", False),
            (" Example.LAN ", "example.lan", "http://example.lan:8766", True),
        )
        for raw, expected_host, expected_url, expect_warn in cases:
            seen_hosts: list[str] = []

            def fake_build(repo_root, *, host, port, poll, observe, redact):
                seen_hosts.append(host)
                return _DummyServer(host, 8766)

            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(serve, "build_server", fake_build),
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                rc = serve.run(self.repo, host=raw, port=8766, poll=5)

            self.assertEqual(rc, 0, raw)
            self.assertEqual(seen_hosts, [expected_host], raw)
            self.assertIn(expected_url, stdout.getvalue(), raw)
            if expect_warn:
                self.assertIn(f"'{expected_host}'", stderr.getvalue(), raw)
                self.assertIn("allow-list", stderr.getvalue(), raw)
            else:
                self.assertEqual(stderr.getvalue(), "", raw)

    def test_serve_prints_warning_for_nonlocal_host(self):
        port = _free_port()
        process = subprocess.Popen(
            [sys.executable, "-m", "agent_taskboard", "serve",
             "--host", "0.0.0.0", "--port", str(port)],
            cwd=str(self.repo), env=self._env(self.base),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        try:
            deadline = time.time() + 10
            stderr = ""
            while time.time() < deadline:
                if process.poll() is not None:
                    break
                # read incrementally without blocking the pipe
                try:
                    process.stderr.flush()
                except Exception:
                    pass
                line = process.stderr.readline()
                if line:
                    stderr += line
                    if "warning" in stderr and "0.0.0.0" in stderr:
                        break
                else:
                    time.sleep(0.05)
            self.assertIn("warning", stderr)
            self.assertIn("0.0.0.0", stderr)
        finally:
            process.terminate()
            process.wait(timeout=10)
            process.stdout.close()
            process.stderr.close()


if __name__ == "__main__":
    unittest.main()
