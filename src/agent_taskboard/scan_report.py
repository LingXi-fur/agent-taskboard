"""Render local, self-contained worktree reports. No file contents or fetches."""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path

from .errors import AtbError


def render_report(data: dict, lang: str, *, demo: bool = False) -> str:
    template = files("agent_taskboard").joinpath("web/scan.html").read_text(encoding="utf-8")
    report = {"data": data, "lang": lang, "demo": demo}
    if "reviews" in data or "file" in data:
        from .scan import summary_counts

        report["counts"] = summary_counts(data)
    if data.get("reviews") and not data.get("errors"):
        # A static report can only preview proposals from its original scan.
        # Keep language, task rules and owner choices identical to the CLI.
        from .handoff import draft

        tree = {w["id"]: w for w in data["worktrees"]}
        report["drafts"] = {
            row["id"]: {
                locale: {
                    owner or "joint": draft(data, row, owner, locale, _tree=tree)["draft"]
                    for owner in (None, *row["owners"])
                }
                for locale in ("en", "zh")
            }
            for row in data["reviews"] if "id" in row
        }
    # JSON inside a script element still passes through the HTML parser.
    # Prevent both end tags and comment openers, including in hostile filenames.
    payload = json.dumps(report, ensure_ascii=True)
    return template.replace("<!--SCAN_DATA-->", payload.replace("<", r"\u003c"))


def write_report(data: dict, path: Path, lang: str) -> None:
    from . import storage

    html = render_report(data, lang)
    try:
        safe = storage.prepare_safe_output_path(path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise AtbError(f"cannot write --html report: {exc}") from exc
    try:
        with safe.open("x", encoding="utf-8") as handle:
            handle.write(html)
    except FileExistsError as exc:
        raise AtbError("report already exists. Choose a new --html filename.") from exc
    except OSError as exc:
        raise AtbError(f"cannot write --html report: {exc.strerror}") from exc
