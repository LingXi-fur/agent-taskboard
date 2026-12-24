"""Build a standalone bilingual product preview using only a disposable Git fixture.

Run: python3 scripts/build_scan_demo.py --out dist/preview/index.html
The output directory can be served as static files. Nothing is published here.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_taskboard import demo, scan, scan_report  # noqa: E402

PROJECT = "https://github.com/LingXi-fur/agent-taskboard"


def sample() -> dict:
    """Generate all three verdicts from actual commits, never the user's checkout."""
    with demo.scan_repository() as repo:
        data = scan.collect_scan(repo, lines=True, sample=True)
    if data["errors"] or any(len(data[k]) != 1 for k in ("pending", "conflicts", "mergeable")):
        raise RuntimeError("sample scan did not reproduce the expected Git verdicts")
    if data["reviews"][0].get("shared") != [[11, 2]]:
        raise RuntimeError("sample cart edits did not overlap on lines 11–12")
    return data


def build(ref: str = "main") -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", ref):
        raise ValueError("invalid preview ref")
    page = scan_report.render_report(sample(), "en", demo=True)
    spec = "git+" + PROJECT + ("@" + ref if ref != "main" else "")
    commands = {
        "pipx": f"pipx run --spec {spec} atb scan --lines",
        "uvx": f"uvx --from {spec} atb scan --lines",
        "pip": f"python -m pip install {spec}\natb scan --lines",
    }
    options = "".join(
        f'<option value="{html.escape(command, quote=True)}">{key}</option>'
        for key, command in commands.items()
    )
    install = f"""<div id="install" data-spec="{html.escape(spec, quote=True)}">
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
