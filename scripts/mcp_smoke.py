"""Exercise the real MCP stdio transport. Optional test dependency: mcp==2.4.1.

Run from the checkout with python scripts/mcp_smoke.py. Use --installed to
exercise an installed wheel. No model, account, running server or API key needed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters

SOURCE = Path(__file__).resolve().parents[1] / "src"
FILE = "src/购物车[Sale].ts"


def git(cwd: Path, env: dict, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=True, timeout=30)


async def exercise(repo: Path, a: Path, b: Path, env: dict, mode: str) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "agent_taskboard", "mcp", "--repo", str(a), "--scan-only"],
        cwd=repo.parent,
        env=env,
    )
    async with Client(params, mode=mode, read_timeout_seconds=30) as client:
        assert client.protocol_version == ("2025-11-25" if mode == "legacy" else "2026-07-28")
        tools = (await client.list_tools()).tools
        assert {t.name for t in tools} == {"atb_scan", "atb_handoff"}
        assert all(t.annotations.read_only_hint for t in tools)
        assert all("current_only" in t.input_schema["properties"] for t in tools)
        prompt, = (await client.list_prompts()).prompts
        assert prompt.name == "atb_review_file" and prompt.arguments[0].required
        rendered = await client.get_prompt(prompt.name, {"file": FILE, "lang": "zh"})
        message, = rendered.messages
        assert message.role == "user" and FILE in message.content.text
        assert "atb_handoff" in message.content.text and "不发送" in message.content.text
        resources = (await client.list_resources()).resources
        assert [str(r.uri) for r in resources] == ["atb://scan"]
        assert not (await client.list_resource_templates()).resource_templates
        summary = await client.call_tool("atb_scan")
        assert not summary.is_error and summary.structured_content["counts"]["pending_pairs"] == 1
        assert FILE not in summary.content[0].text and "feature/" not in summary.content[0].text
        counts = await client.read_resource("atb://scan")
        assert json.loads(counts.contents[0].text) == summary.structured_content
        details = await client.call_tool("atb_scan", {"file": FILE, "details": True, "current_only": True})
        assert not details.is_error and details.structured_content == json.loads(details.content[0].text)
        result = details.structured_content
        assert len(result["edits"]) == 2
        assert "PRIVATE" not in details.content[0].text
        row, = result["findings"]
        assert row["position"] == "overlap" and row["shared"] == [[2, 1]]
        owner = next(w["id"] for w in result["worktrees"] if w["current"])
        args = {"finding": row["id"], "file": FILE, "owner": owner, "lang": "zh", "current_only": True}
        draft = await client.call_tool("atb_handoff", args)
        assert not draft.is_error
        assert draft.structured_content["sent"] is False
        assert draft.structured_content["recipient"] != owner
        assert FILE in draft.structured_content["draft"] and "保留" in draft.structured_content["draft"]
        assert "PRIVATE" not in draft.content[0].text
        original = (b / FILE).read_bytes()
        (b / FILE).write_bytes(original.replace(b"right", b"other"))
        try:
            stale = await client.call_tool("atb_handoff", args)
            assert stale.is_error and "Stale" in stale.content[0].text
            denied = await client.call_tool("atb_new", {"title": "should be unavailable"})
            assert denied.is_error
        finally:
            (b / FILE).write_bytes(original)
        print(f"{mode} {client.protocol_version}: discovery, prompt, counts, line hints, draft, stale and read-only checks OK")


async def sample_check(cwd: Path, env: dict) -> None:
    params = StdioServerParameters(command=sys.executable, cwd=cwd, env=env,
                                   args=["-B", "-m", "agent_taskboard", "mcp", "--demo"])
    async with Client(params, read_timeout_seconds=60) as client:
        rendered = await client.get_prompt("atb_review_file")
        assert "src/cart.ts" in rendered.messages[0].content.text
        sample = await client.call_tool("atb_scan", {"file": "src/cart.ts", "details": True})
        assert sample.structured_content["demo"] and sample.structured_content["exit_code"] == 0
        finding, = sample.structured_content["findings"]
        assert finding["shared"] == [[11, 2]]
        result = await client.call_tool("atb_handoff", {"finding": finding["id"], "file": finding["file"]})
        assert result.structured_content["demo"] and not result.structured_content["sent"]
        assert "11–12" in result.structured_content["draft"]
        print("demo: sample file and joint handoff OK")


async def main(installed: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="atb mcp ") as tmp:
        home = Path(tmp).resolve()
        env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP",
        }}
        env.update(HOME=str(home), USERPROFILE=str(home), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", PYTHONUTF8="1")
        if not installed:
            env["PYTHONPATH"] = str(SOURCE)
        repo, a, b = home / "store", home / "checkout", home / "coupons"
        (repo / "src").mkdir(parents=True)
        git(repo, env, "init", "-q", "-b", "main")
        git(repo, env, "config", "user.name", "MCP Demo")
        git(repo, env, "config", "user.email", "demo@example.invalid")
        git(repo, env, "config", "core.autocrlf", "false")
        (repo / FILE).write_bytes(b"one\noriginal\nthree\n")
        git(repo, env, "add", "-A")
        git(repo, env, "commit", "-qm", "fixture")
        for wt, text in ((a, "left"), (b, "right")):
            git(repo, env, "worktree", "add", "-q", "-b", f"feature/{wt.name}", str(wt), "main")
            (wt / FILE).write_bytes(f"one\nPRIVATE {text}\nthree\n".encode())
        git(a, env, "add", "-A")
        indexes = [repo / ".git/index", *(repo / ".git/worktrees").glob("*/index")]
        before = [(p.stat().st_mtime_ns, p.read_bytes()) for p in indexes]
        for mode in ("auto", "legacy"):
            await exercise(repo, a, b, env, mode)
        await sample_check(a, env)
        assert len(indexes) == 3 and before == [(p.stat().st_mtime_ns, p.read_bytes()) for p in indexes]
        assert not any((root / ".taskboard").exists() for root in (repo, a, b))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", action="store_true")
    asyncio.run(main(parser.parse_args().installed))
