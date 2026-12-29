"""MCP discovery, access boundaries, file-scoped review and stale-safe drafts."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tomllib
import unittest
from unittest.mock import patch

from agent_taskboard import cli, config, gitops, handoff, mcp_server, scan
from tests.fixtures.worktree_review import WorktreeFixture

MODERN = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "fixture", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def request(method, **params):
    return {"jsonrpc": "2.0", "method": method, "id": 13, "params": params}


def invoke(server, name, **args):
    return server.handle_message(request("tools/call", name=name, arguments=args))["result"]


def success(response):
    if response["isError"]:
        raise AssertionError(response["content"][0]["text"])
    text = json.loads(response["content"][0]["text"])
    if response["structuredContent"] != text:
        raise AssertionError("Text and structured payloads differ")
    return text


class McpScanTests(WorktreeFixture):
    @unittest.skipIf(os.name == "nt", "Windows trims trailing spaces")
    def test_checkout_name_with_trailing_space_keeps_its_own_root(self):
        extra = self.home / "store "
        self.git(self.repo, "worktree", "add", "--detach", "-q", str(extra), "main")
        self.assertEqual(config.find_repo_root(extra / "src"), extra)
        output = self.cli("mcp", "--print-config", "codex", "--scan-only", cwd=extra)
        entry = tomllib.loads(output.stdout)["mcp_servers"]["agent-taskboard"]
        self.assertEqual(entry["args"], ["mcp", "--repo", str(extra), "--scan-only"])
        self.assertIn("--repo", self.cli("mcp", "--repo", str(self.home / "missing"), expected=2).stderr)

    def test_bad_frames_do_not_swallow_next_tool_request(self):
        inp = io.BytesIO(
            b'private-bad-json\n\xff\nnull\n'
            b'Content-Length: invalid\r\n\r\n'
            b'Content-Length: 1\r\n\r\n{'
            + (json.dumps(request("tools/list")) + "\n").encode()
        )
        out = io.BytesIO()
        self.assertEqual(mcp_server.serve_stdio(self.repo, stdin=inp, stdout=out), 0)
        self.assertNotIn(b"private-bad-json", out.getvalue())
        out.seek(0)
        for expected in ("line", "line", "line", "header", "header"):
            result, framing = mcp_server._read_framed_message(out)
            self.assertEqual(framing, expected)
            self.assertIn(result["error"]["code"], (-32600, -32700))
        response, framing = mcp_server._read_framed_message(out)
        self.assertEqual(framing, "line")
        self.assertEqual(len(response["result"]["tools"]), 2)
        server = mcp_server.McpServer(self.repo)
        with patch.object(server, "_call_tool", side_effect=AssertionError):
            self.assertIsNone(server.handle_message({
                "jsonrpc": "2.0", "method": "tools/call", "params": {"name": "atb_scan"}
            }))
            bad = dict(request("tools/call"), params=[])
            self.assertEqual(server.handle_message(bad)["error"]["code"], -32602)

    def test_demo_isolated_from_caller_and_cli_reference_replays_over_stdio(self):
        self.edit(self.a, 5)
        self.edit(self.b, 5)
        old = self.indexes()
        out = self.home / "report.html"
        env = {"GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(self.repo),
               "GIT_INDEX_FILE": str(self.repo / ".git/index"), "TMPDIR": str(self.home)}
        with patch.dict(os.environ, env):
            config_text = self.cli("mcp", "--demo", "--print-config", "codex").stdout
            entry = tomllib.loads(config_text)["mcp_servers"]["agent-taskboard"]
            self.assertEqual(entry["args"], ["mcp", "--demo"])
            sample = self.cli("scan", "--demo", "--json", "--html", str(out), expected=1)
            data = json.loads(sample.stdout)
            self.assertTrue(data["demo"])
            self.assertEqual(len(data["worktrees"]), 5)
            self.assertEqual(len(data["conflicts"]), 1)
            row = data["reviews"][0]
            self.assertEqual(row["shared"], [[11, 2]])
            self.assertIn("src/cart.ts", out.read_text(encoding="utf-8"))
            self.assertNotIn(self.file, sample.stdout)
            request_body = request("tools/call", name="atb_handoff",
                                   arguments={"file": row["file"], "finding": row["id"]})
            reply = subprocess.run([sys.executable, "-m", "agent_taskboard", *entry["args"]],
                                   input=(json.dumps(request_body) + "\n").encode(), cwd=self.a,
                                   capture_output=True, check=True, timeout=90)
            proposal = success(json.loads(reply.stdout)["result"])
            self.assertTrue(proposal["demo"])
            self.assertIsNone(proposal["owner"])
            self.assertIn("Sample repository", proposal["draft"])
            self.assertFalse(list(self.home.glob("atb-sample-*")))
            self.assertEqual(self.indexes(), old)
        self.cli("mcp", "--repo", str(self.a), "--demo", expected=2)
        self.cli("scan", "--watch", "--demo", expected=2)

    def test_automatic_scan_only_is_enforced_until_restart(self):
        server = mcp_server.McpServer(self.repo)
        self.task("T001", "feature/checkout")
        with patch.object(cli, "_load_tasks", side_effect=AssertionError), \
                patch.object(config, "load_config", side_effect=AssertionError):
            tools = server.handle_message(request("tools/list"))["result"]["tools"]
            self.assertEqual({t["name"] for t in tools}, {"atb_scan", "atb_handoff"})
            for tool in tools:
                self.assertTrue(tool["annotations"]["readOnlyHint"])
                self.assertFalse(tool["annotations"]["openWorldHint"])
                self.assertNotIn("with_tasks", tool["inputSchema"]["properties"])
            for name in ("atb_new", "atb_prompt", "atb_diff", "atb_status", "atb_doctor"):
                self.assertTrue(invoke(server, name)["isError"])
            self.assertTrue(invoke(server, "atb_scan", details=True, with_tasks=True)["isError"])
            self.assertIn("counts", success(invoke(server, "atb_scan")))
            resources = server.handle_message(request("resources/list"))["result"]["resources"]
            self.assertEqual([r["uri"] for r in resources], ["atb://scan"])
            denied = server.handle_message(request("resources/read", uri="atb://tasks/T001"))
            self.assertIn("error", denied)
        self.assertEqual(len(mcp_server.McpServer(self.repo)._tools()), 24)
        self.assertEqual(len(mcp_server.McpServer(self.repo, read_only=True)._tools()), 15)
        self.assertEqual(len(mcp_server.McpServer(self.repo, scan_only=True)._tools()), 2)

    def test_plain_repo_stdio_ignores_other_index_and_header_framing_works(self):
        self.edit(self.a, 9)
        self.edit(self.b, 9)
        before = self.indexes()
        args = ["-B", "-m", "agent_taskboard", "mcp", "--repo", str(self.a / "src")]
        msg = request("tools/call", name="atb_scan", arguments={"details": True, "current_only": True})
        env = dict(os.environ, GIT_WORK_TREE=str(self.repo), GIT_INDEX_FILE=str(self.repo / ".git/index"),
                   GIT_DIR=str(self.repo / ".git"))
        p = subprocess.run([sys.executable, *args], input=(json.dumps(msg) + "\n").encode(),
                           env=env, cwd=self.home, capture_output=True, check=True, timeout=60)
        self.assertEqual(p.stderr, b"")
        result = success(json.loads(p.stdout)["result"])
        self.assertEqual(result["findings"][0]["shared"], [[9, 1]])
        self.assertIn({"id": "W2", "branch": "feature/checkout", "current": True}, result["worktrees"])
        data = json.dumps(msg).encode()
        inp = io.BytesIO(f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        out = io.BytesIO()
        self.assertEqual(mcp_server.serve_stdio(self.a, stdin=inp, stdout=out), 0)
        out.seek(0)
        reply, framing = mcp_server._read_framed_message(out)
        self.assertEqual(framing, "header")
        self.assertEqual(success(reply["result"]), result)
        self.assertEqual(self.indexes(), before)
        self.assertFalse((self.a / ".taskboard").exists())

    def test_stateless_discovery_and_legacy_handshake_can_alternate(self):
        server = mcp_server.McpServer(self.repo)
        for method in ("server/discover", "resources/list", "resources/templates/list", "tools/list", "prompts/list"):
            reply = server.handle_message(request(method, _meta=MODERN))["result"]
            self.assertEqual(reply["resultType"], "complete")
            self.assertEqual((reply["ttlMs"], reply["cacheScope"]), (0, "private"))
            if method == "server/discover":
                self.assertIn("2026-07-28", reply["supportedVersions"])
                self.assertIn("tools", reply["capabilities"])
                self.assertIn("prompts", reply["capabilities"])
                self.assertEqual(reply["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "agent-taskboard")
        for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            reply = server.handle_message(request("initialize", protocolVersion=version))["result"]
            self.assertEqual(reply["protocolVersion"], version)
            self.assertIn("prompts", reply["capabilities"])
            self.assertNotIn("resultType", server.handle_message(request("tools/list"))["result"])
        response = server.handle_message(request("tools/call", _meta=MODERN, name="atb_scan"))["result"]
        self.assertEqual(response["resultType"], "complete")
        self.assertNotIn("ttlMs", response)
        for version in ("unknown", 123):
            meta = {**MODERN, "io.modelcontextprotocol/protocolVersion": version}
            error = server.handle_message(request("tools/call", _meta=meta, name="atb_scan"))["error"]
            self.assertEqual(error["code"], -32022 if isinstance(version, str) else -32602)
        invalid = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
        self.assertEqual(server.handle_message(request("tools/list", _meta=invalid))["error"]["code"], -32602)

    def test_review_prompt_is_opt_in_bilingual_and_never_scans(self):
        self.task("T001", "feature/checkout")
        before = self.indexes()
        name = "atb_review_file"
        with patch.object(scan, "collect_scan", side_effect=AssertionError), \
                patch.object(cli, "_load_tasks", side_effect=AssertionError):
            for mode in ({"scan_only": True}, {"read_only": True}, {}):
                server = mcp_server.McpServer(self.repo, **mode)
                spec, = server.handle_message(request("prompts/list"))["result"]["prompts"]
                self.assertEqual(spec["name"], name)
                self.assertTrue(spec["arguments"][0]["required"])
                path = 'src/"quoted" ' + self.file
                for lang in ("zh", "en"):
                    args = {"file": path, "lang": lang}
                    msg = request("prompts/get", name=name, arguments=args, _meta=MODERN)
                    reply = server.handle_message(msg)["result"]
                    self.assertEqual(reply["resultType"], "complete")
                    item, = reply["messages"]
                    self.assertEqual((item["role"], item["content"]["type"]), ("user", "text"))
                    text = item["content"]["text"]
                    self.assertIn(json.dumps({"file": path, "details": True}, ensure_ascii=False), text)
                    for token in ("atb_scan", "atb_handoff", "不发送" if lang == "zh" else "Never edit"):
                        self.assertIn(token, text)
                    for token in ("private", "T001", str(self.home), "atb_start"):
                        self.assertNotIn(token, text)
            demo = mcp_server.McpServer(self.repo, sample=True)
            spec, = demo.handle_message(request("prompts/list"))["result"]["prompts"]
            self.assertFalse(spec["arguments"][0]["required"])
            msg = demo.handle_message(request("prompts/get", name=name))["result"]["messages"][0]
            self.assertIn("src/cart.ts", msg["content"]["text"])
        self.assertEqual(self.indexes(), before)

    def test_invalid_prompt_does_not_return_user_supplied_content(self):
        server = mcp_server.McpServer(self.repo)
        name = "atb_review_file"
        for args in (None, {}, [], {"file": True}, {"file": "../private"}, {"file": "private\n.ts"},
                     {"file": "private\u202e.ts"}, {"file": "private", "lang": "fr"},
                     {"file": "private", "owner": "W1"}):
            err = server.handle_message(request("prompts/get", name=name, arguments=args))["error"]
            self.assertEqual(err["code"], -32602)
            self.assertNotIn("private", str(err))
        err = server.handle_message(request("prompts/get", name="private"))["error"]
        self.assertEqual(err["code"], -32602)
        self.assertNotIn("private", str(err))

    def test_file_lookup_before_edit_excludes_other_paths_and_contents(self):
        self.edit(self.b, 5)
        for tree in (self.a, self.b):
            self.edit(tree, 12, name="src/other.ts")
        server = mcp_server.McpServer(self.a)
        args = {"file": self.file, "current_only": True}
        counts = success(invoke(server, "atb_scan", **args))
        self.assertEqual(counts["counts"]["editing_worktrees"], 1)
        self.assertEqual(counts["counts"]["pending_pairs"], 0)
        for s in (self.file, "other.ts", "coupons", "checkout", "private-", str(self.home), "W2"):
            self.assertNotIn(s, str(counts))
        detail = success(invoke(server, "atb_scan", **args, details=True))
        self.assertEqual(detail["edits"], [{"id": "W3", "pending": True, "committed": False}])
        self.assertEqual(detail["findings"], [])
        self.assertIn("feature/coupons", str(detail))
        self.assertNotIn("other.ts", str(detail))
        self.assertNotIn("private-", str(detail))
        self.assertNotIn(str(self.home), str(detail))
        self.assertNotIn("head", str(detail))
        self.assertIn("pending", self.cli("scan", "--file", self.file).stdout)

    def test_invalid_arguments_cannot_broaden_access(self):
        self.task("T001", "feature/checkout")
        server = mcp_server.McpServer(self.repo, read_only=True)
        with patch.object(scan, "collect_scan", side_effect=AssertionError):
            for args in ({"details": "false"}, {"with_tasks": True}, {"details": True, "offset": -1},
                         {"file": None}, {"file": "../wrong"}, {"file": "C:\\windows"},
                         {"details": True, "offset": True}, {"target": "HEAD"}, {"repo": "/tmp"},
                         {"current_only": 1}, {"offset": 0}, {"with_tasks": []}):
                self.assertTrue(invoke(server, "atb_scan", **args)["isError"], args)
            required = {"file": self.file, "finding": "f" * 20}
            for args in ({}, {"file": self.file}, {**required, "finding": "wrong"},
                         {**required, "current_only": "false"},
                         {**required, "lang": "fr"}, {**required, "owner": "W00"},
                         {**required, "owner": True}, {**required, "send": True}):
                self.assertTrue(invoke(server, "atb_handoff", **args)["isError"], args)
        with patch.object(scan, "collect_scan", side_effect=gitops.GitError("private repository")):
            issue = invoke(server, "atb_scan")
            self.assertTrue(issue["isError"])
            self.assertNotIn("private", str(issue))

    def test_same_path_owner_and_stale_after_content_change(self):
        self.edit(self.a, 3)
        self.edit(self.b, 3)
        server = mcp_server.McpServer(self.a)
        summary = success(invoke(server, "atb_scan"))
        message = server.handle_message(request("resources/read", uri="atb://scan", _meta=MODERN))
        self.assertEqual(summary, json.loads(message["result"]["contents"][0]["text"]))
        item, = success(invoke(server, "atb_scan", details=True))["findings"]
        args = {"file": self.file, "finding": item["id"]}
        proposal = success(invoke(server, "atb_handoff", **args))
        self.assertFalse(proposal["sent"])
        self.assertIsNone(proposal["owner"])
        self.assertTrue(invoke(server, "atb_handoff", **args, owner="W1")["isError"])
        proposal = success(invoke(server, "atb_handoff", **args, owner="W3", lang="zh"))
        self.assertEqual(proposal["recipient"], "W2")
        self.assertIn("保留", proposal["draft"])
        self.assertNotIn("private-", str(proposal))
        self.edit(self.a, 3, text="same place, different patch")
        self.assertTrue(invoke(server, "atb_handoff", **args, owner="W3")["isError"])
        self.assertFalse((self.repo / ".taskboard").exists())

    def test_scopes_are_opt_in_deny_wins_and_proposals_never_assign(self):
        left = self.task("T001", "feature/checkout", allow=["src/**"])
        right = self.task("T002", "feature/coupons", allow=["src/**"], deny=[self.file])
        self.edit(self.a, 12)
        server = mcp_server.McpServer(self.repo, read_only=True)
        query = {"details": True, "file": self.file, "with_tasks": True}
        lookup = success(invoke(server, "atb_scan", **query))
        self.assertIn("agent-T001", str(lookup))
        self.assertNotIn("private task title", str(lookup))
        self.edit(self.b, 12)
        unchanged = [p.read_bytes() for p in (left, right)]
        plain = success(invoke(server, "atb_scan", details=True))
        self.assertNotIn("T001", str(plain))
        item, = success(invoke(server, "atb_scan", **query))["findings"]
        self.assertEqual(item["owners"], ["W2"])
        self.assertEqual(item["suggested_owner"], "W2")
        self.assertEqual(item["tasks"]["W3"]["scope"], "denied")
        args = {"file": self.file, "finding": item["id"], "with_tasks": True}
        self.assertTrue(invoke(server, "atb_handoff", **args, owner="W3")["isError"])
        proposal = success(invoke(server, "atb_handoff", **args, owner="W2"))
        self.assertIn("out of scope", proposal["draft"])
        self.assertNotIn("private", str(proposal))
        self.assertEqual(unchanged, [p.read_bytes() for p in (left, right)])
        self.task("T002", "feature/coupons", allow=["src/**"])
        self.assertTrue(invoke(server, "atb_handoff", **args, owner="W2")["isError"])
        self.task("T003", "feature/checkout", allow=["docs/"])
        duplicate, = success(invoke(server, "atb_scan", **query))["findings"]
        self.assertNotIn("W2", duplicate["tasks"])
        self.assertNotIn("suggested_owner", duplicate)

    def test_neither_task_covers_file_only_joint_review_is_available(self):
        self.task("T001", "feature/checkout", allow=["docs/**"])
        self.task("T002", "feature/coupons", allow=["src/**"], deny=[self.file])
        self.edit(self.a, 11)
        self.edit(self.b, 11)
        server = mcp_server.McpServer(self.repo, read_only=True)
        query = {"file": self.file, "with_tasks": True}
        row, = success(invoke(server, "atb_scan", details=True, **query))["findings"]
        self.assertTrue(row["scope_blocked"])
        self.assertEqual(row["owners"], [])
        self.assertNotIn("suggested_owner", row)
        args = {**query, "finding": row["id"]}
        for owner in ("W2", "W3"):
            self.assertTrue(invoke(server, "atb_handoff", **args, owner=owner)["isError"])
        for lang, warning in [("en", "Pause edits"), ("zh", "暂停编辑")]:
            result = success(invoke(server, "atb_handoff", **args, lang=lang))
            self.assertIn(warning, result["draft"].splitlines()[0])
            self.assertFalse(result["sent"])
            self.assertIsNone(result["owner"])
            self.assertNotIn("Other work can continue" if lang == "en" else "其他位置可以继续", result["draft"])
        output = self.cli("scan", "--file", self.file, "--with-tasks", cwd=self.repo)
        self.assertIn("Pause edits", output.stdout)

    def test_irrelevant_tasks_and_mismatched_filenames_are_excluded(self):
        self.task("T001", "main")
        path = self.task("T002", "feature/checkout")
        path.rename(path.with_name("T003.md"))
        self.edit(self.a, 1)
        server = mcp_server.McpServer(self.repo, read_only=True)
        result = success(invoke(server, "atb_scan", details=True, file=self.file, with_tasks=True))
        self.assertEqual(len(result["edits"]), 1)
        self.assertNotIn("agent-T", str(result))

    def test_paged_detailed_findings_preserve_the_total(self):
        for i in range(13):
            for tree in (self.a, self.b):
                (tree / f"shared-{i}.txt").write_text("private", encoding="utf-8")
        server = mcp_server.McpServer(self.a)
        first = success(invoke(server, "atb_scan", details=True))
        self.assertEqual(first["next_offset"], 10)
        second = success(invoke(server, "atb_scan", details=True, offset=10))
        self.assertIsNone(second["next_offset"])
        self.assertEqual(first["counts"]["unknown"], 13)
        self.assertEqual(len({i["file"] for i in first["findings"] + second["findings"]}), 13)
        self.assertNotIn("private", str(first))

    def test_handoff_preserves_current_checkout_filter_under_line_budget(self):
        for tree in (self.repo, self.a, self.b):
            self.edit(tree, 28)
        server = mcp_server.McpServer(self.b, scan_only=True)
        self.assertTrue(all("current_only" in t["inputSchema"]["properties"] for t in server._tools()))
        args = {"file": self.file, "current_only": True}
        with patch.object(handoff, "REVIEW_LIMIT", 2):
            full = success(invoke(server, "atb_scan", details=True, file=self.file))
            self.assertEqual(full["findings"][-1]["reason"], "budget")
            filtered = success(invoke(server, "atb_scan", details=True, **args))
            self.assertEqual(filtered["counts"]["pending_pairs"], 2)
            row = filtered["findings"][-1]
            self.assertEqual((row["a"], row["b"]), ("W2", "W3"))
            draft = success(invoke(server, "atb_handoff", finding=row["id"], **args))
            self.assertFalse(draft["sent"])
            self.edit(self.b, 28, text="changed again")
            self.assertTrue(invoke(server, "atb_handoff", finding=row["id"], **args)["isError"])

    def test_budget_keeps_conflicts_discoverable_and_focused_scan_gets_a_draft(self):
        for tree in (self.a, self.b):
            self.edit(tree, 12)
            self.commit(tree)
            for i in range(20):
                (tree / f"shared-{i}.txt").write_text("private", encoding="utf-8")
        server = mcp_server.McpServer(self.a)
        with patch.object(handoff, "REVIEW_LIMIT", 3):
            first = success(invoke(server, "atb_scan", details=True))
            self.assertEqual(first["exit_code"], 1)
            self.assertEqual(first["unreviewed"], 18)
            conflict = first["findings"][0]
            self.assertEqual((conflict["file"], conflict["kind"]), (self.file, "conflicts"))
            self.assertEqual(conflict["reason"], "budget")
            self.assertNotIn("id", conflict)
            second = success(invoke(server, "atb_scan", details=True, offset=first["next_offset"]))
            last = success(invoke(server, "atb_scan", details=True, offset=second["next_offset"]))
            names = [r["file"] for page in (first, second, last) for r in page["findings"]]
            self.assertEqual(len(set(names)), 21)
            self.assertIsNone(last["next_offset"])
            focus = success(invoke(server, "atb_scan", details=True, file=conflict["file"]))
            row, = focus["findings"]
            self.assertEqual(row["shared"], [[12, 1]])
            self.assertEqual(focus["unreviewed"], 0)
            draft = success(invoke(server, "atb_handoff", file=row["file"], finding=row["id"]))
            self.assertEqual(draft["action"], "resolve_conflict")

    def test_config_printing_round_trips_without_shell_expansion(self):
        path = self.home / "project $cash 'quoted' 🐱"
        args = ["mcp", "--repo", str(path), "--scan-only"]
        for client in ("codex", "claude", "cursor", "antigravity", "opencode", "opencode-v1"):
            output = mcp_server.format_client_config(client, path, scan_only=True)
            if client == "codex":
                self.assertEqual(tomllib.loads(output)["mcp_servers"]["agent-taskboard"]["args"], args)
                continue
            if client == "claude":
                command = shlex.split(output.splitlines()[1].removeprefix("#"))
                self.assertEqual(command[-len(args):], args)
            if client in ("opencode", "opencode-v1"):
                servers = {"agent-taskboard": {"type": "local", "command": ["atb", *args]}}
                expected = {"servers": servers} if client == "opencode" else servers
                self.assertEqual(json.loads(output), {"mcp": expected})
            else:
                doc = json.loads(output[output.index("{"):])
                self.assertEqual(doc["mcpServers"]["agent-taskboard"]["args"], args)

    def test_opencode_demo_config_is_json_and_uses_one_version_at_a_time(self):
        command = {"agent-taskboard": {"type": "local", "command": ["atb", "mcp", "--demo"]}}
        current = self.cli("mcp", "--demo", "--print-config", "opencode").stdout
        legacy = self.cli("mcp", "--demo", "--print-config", "opencode-v1").stdout
        self.assertEqual(json.loads(current), {"mcp": {"servers": command}})
        self.assertEqual(json.loads(legacy), {"mcp": command})
        snippets = self.cli("mcp", "--demo", "--print-config", "all").stdout
        self.assertIn(current.strip(), snippets)
        self.assertNotIn(legacy.strip(), snippets)


if __name__ == "__main__":
    unittest.main()
