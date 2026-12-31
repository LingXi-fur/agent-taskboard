#!/usr/bin/env python3
"""Generate a Homebrew Formula for ``agent-taskboard`` from ``pyproject.toml``.

Uses only the Python 3.11+ standard library. Because ``agent-taskboard`` has
zero third-party runtime dependencies, the generated formula needs no
``resource`` stanzas.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
DEFAULT_PYTHON_FORMULA = "python@3.13"

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_URL_RE = re.compile(r"^https?://\S+$")


def _ruby_quote(value: str) -> str:
    """Return a safely escaped Ruby double-quoted string literal."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("#{", "\\#{")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def load_project_metadata(pyproject_path: Path = DEFAULT_PYPROJECT) -> dict[str, str]:
    """Read package metadata needed for the Homebrew formula from ``pyproject.toml``."""
    path = Path(pyproject_path)
    if not path.is_file():
        raise ValueError(f"pyproject.toml not found: {path}")
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML in {path}: {exc}") from exc

    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"missing [project] table in {path}")

    version = project.get("version")
    description = project.get("description")
    urls = project.get("urls") if isinstance(project.get("urls"), dict) else {}
    homepage = urls.get("Homepage") or urls.get("Repository") or ""

    raw_license = project.get("license")
    if isinstance(raw_license, str):
        license_id = raw_license
    elif isinstance(raw_license, dict):
        license_id = str(raw_license.get("text") or raw_license.get("file") or "")
    else:
        license_id = ""

    meta = {
        "name": str(project.get("name") or "agent-taskboard").strip(),
        "version": str(version).strip() if isinstance(version, str) else "",
        "description": str(description).strip() if isinstance(description, str) else "",
        "homepage": str(homepage).strip() if isinstance(homepage, str) else "",
        "license": license_id.strip(),
    }
    missing = [key for key in ("version", "description", "homepage", "license") if not meta[key]]
    if missing:
        raise ValueError(f"missing required [project] metadata in {path}: {', '.join(missing)}")
    return meta


def render_formula(
    *,
    url: str,
    sha256: str,
    version: str | None = None,
    description: str | None = None,
    homepage: str | None = None,
    license_id: str | None = None,
    pyproject_path: Path = DEFAULT_PYPROJECT,
    python_formula: str = DEFAULT_PYTHON_FORMULA,
) -> str:
    """Render the ``AgentTaskboard`` Homebrew Formula Ruby source."""
    clean_url = url.strip()
    if not _URL_RE.fullmatch(clean_url):
        raise ValueError(f"invalid release URL (expected http(s)://...): {url!r}")

    clean_sha = sha256.strip().lower()
    if not _SHA256_RE.fullmatch(clean_sha):
        raise ValueError(f"invalid sha256 (expected 64 hex characters): {sha256!r}")

    if any(val is None for val in (version, description, homepage, license_id)):
        meta = load_project_metadata(pyproject_path)
    else:
        meta = {}

    final_version = (meta.get("version", "") if version is None else version).strip()
    final_desc = (meta.get("description", "") if description is None else description).strip()
    final_homepage = (meta.get("homepage", "") if homepage is None else homepage).strip()
    final_license = (meta.get("license", "") if license_id is None else license_id).strip()
    final_python = python_formula.strip() or DEFAULT_PYTHON_FORMULA

    for label, val in (
        ("version", final_version),
        ("description", final_desc),
        ("homepage", final_homepage),
        ("license", final_license),
    ):
        if not val:
            raise ValueError(f"{label} must not be empty")

    # Homebrew infers the version from standard sdist filenames. Keep an
    # explicit version for opaque downloads and mismatched overrides.
    source = urlsplit(clean_url)
    filename = source.path.rsplit("/", 1)[-1]
    standard_sdist = filename in {
        f"agent_taskboard-{final_version}.tar.gz",
        f"agent-taskboard-{final_version}.tar.gz",
    } and (
        source.hostname == "files.pythonhosted.org"
        or (source.hostname == "github.com" and "/releases/download/" in source.path)
    )

    lines = [
        "class AgentTaskboard < Formula",
        "  include Language::Python::Virtualenv",
        "",
        f"  desc {_ruby_quote(final_desc)}",
        f"  homepage {_ruby_quote(final_homepage)}",
        f"  url {_ruby_quote(clean_url)}",
        *([] if standard_sdist else [f"  version {_ruby_quote(final_version)}"]),
        f"  sha256 {_ruby_quote(clean_sha)}",
        f"  license {_ruby_quote(final_license)}",
        "",
        '  depends_on "git"',
        f"  depends_on {_ruby_quote(final_python)}",
        "",
        "  def install",
        "    virtualenv_install_with_resources",
        "  end",
        "",
        "  test do",
        '    assert_match "atb #{version}", shell_output("#{bin}/atb --version")',
        "  end",
        "end",
        "",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate a Homebrew Formula for agent-taskboard from pyproject.toml.",
    )
    parser.add_argument(
        "--url",
        required=True,
        help="Release sdist tarball URL (e.g. PyPI or GitHub archive URL).",
    )
    parser.add_argument(
        "--sha256",
        required=True,
        help="SHA-256 hex digest (64 hex characters) of the release archive.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Write generated formula to FILE instead of stdout.",
    )
    parser.add_argument(
        "--pyproject",
        default=str(DEFAULT_PYPROJECT),
        help="Path to pyproject.toml (defaults to repository pyproject.toml).",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Override version instead of reading [project].version from pyproject.toml.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        formula = render_formula(
            url=args.url,
            sha256=args.sha256,
            version=args.version,
            pyproject_path=Path(args.pyproject),
        )
    except ValueError as exc:
        print(f"gen_homebrew_formula: error: {exc}", file=sys.stderr)
        return 2

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(formula, encoding="utf-8")
    else:
        sys.stdout.write(formula)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
