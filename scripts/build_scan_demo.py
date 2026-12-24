"""Build a standalone bilingual product preview using only a disposable Git fixture.

Run: python3 scripts/build_scan_demo.py --out dist/preview/index.html
The output directory can be served as static files. Nothing is published here.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_taskboard import gitops, scan, scan_report  # noqa: E402

PROJECT = "https://github.com/LingXi-fur/agent-taskboard"


def sample() -> dict:
    """Generate all three verdicts from actual commits, never the user's checkout."""
    with tempfile.TemporaryDirectory(prefix="atb-sample-") as tmp:
        root = Path(tmp).resolve()
        repo = root / "storefront"
        repo.mkdir()
        # Do not inherit GIT_DIR, alternate indexes, signing or external hooks.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(root), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")
        with patch.dict(os.environ, env, clear=True):
            git = gitops._run
            git(["init", "-q", "-b", "main"], repo)
            git(["config", "user.name", "Example"], repo)
            git(["config", "user.email", "example@example.org"], repo)
            git(["config", "core.autocrlf", "false"], repo)
            (repo / "src").mkdir()
            (repo / "src/routes.ts").write_bytes(b"export const routes = []\n")
            (repo / "src/cart.ts").write_bytes(b"export const cart = []\n")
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
                    (wt / "src/cart.ts").write_bytes(b"export const cart = ['item']\n")
            data = scan.collect_scan(repo)
            if data["errors"] or any(len(data[k]) != 1 for k in ("pending", "conflicts", "mergeable")):
                raise RuntimeError("sample scan did not reproduce the expected Git verdicts")
            return data


def build(ref: str = "main") -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", ref):
        raise ValueError("invalid preview ref")
    page = scan_report.render_report(sample(), "en", demo=True)
    spec = "git+" + PROJECT + ("@" + ref if ref != "main" else "")
    commands = {
        "pipx": f"pipx run --spec {spec} atb scan",
        "uvx": f"uvx --from {spec} atb scan",
        "pip": f"python -m pip install {spec}\natb scan",
    }
    options = "".join(
        f'<option value="{html.escape(command, quote=True)}">{key}</option>'
        for key, command in commands.items()
    )
    install = f"""<div id="install">
      <div class="top"><strong id="get"></strong><select id="method">{options}</select></div>
      <div id="snippet" class="top"><div id="command"></div><button class="action" id="getCopy"></button></div>
      <p id="requirements"></p>
    </div>"""
    return (page.replace("<!--DEMO_INSTALL-->", install)
            .replace("<!--DEMO_LINK-->", f'<a href="{PROJECT}">GitHub ↗</a>')
            .replace("<!--DEMO_FEEDBACK-->", f'<a id="feedback" href="{PROJECT}/issues/new/choose"></a>')
            .replace("<title>Worktree scan", "<title>Check parallel AI coding agents for Git conflicts"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ref", default="main", help="branch or commit to use for preview install commands")
    args = parser.parse_args()
    page = build(args.ref)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page, encoding="utf-8")
    print(args.out)
