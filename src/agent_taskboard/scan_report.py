"""Render local, self-contained worktree reports. No file contents or fetches."""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path

from .errors import AtbError


def render_report(data: dict, lang: str, *, demo: bool = False) -> str:
    template = files("agent_taskboard").joinpath("web/scan.html").read_text(encoding="utf-8")
    # JSON inside a script element still passes through the HTML parser.
    # Prevent both end tags and comment openers, including in hostile filenames.
    payload = json.dumps({"data": data, "lang": lang, "demo": demo}, ensure_ascii=True)
    return template.replace("<!--SCAN_DATA-->", payload.replace("<", r"\u003c"))


def write_report(data: dict, path: Path, lang: str) -> None:
    html = render_report(data, lang)
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(html)
    except FileExistsError as exc:
        raise AtbError("report already exists. Choose a new --html filename.") from exc
    except OSError as exc:
        raise AtbError(f"cannot write --html report: {exc.strerror}") from exc
