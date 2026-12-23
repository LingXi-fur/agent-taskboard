"""Multi-repository workspace support for ``atb serve --workspace``.

Reads a TOML workspace file (default ``~/.config/atb/workspace.toml``) listing
local repositories that share one console::

    [[repos]]
    name = "agent-taskboard"
    path = "~/code/agent-taskboard"

    [[repos]]
    name = "api-service"
    path = "/path/to/api-service"

Repository lookup from HTTP query parameters (``?repo=<name>``) resolves ONLY
by configured ``name`` — arbitrary filesystem paths are never accepted.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigError


@dataclass(frozen=True)
class WorkspaceRepo:
    """One repository entry declared in a workspace TOML file."""

    name: str
    path: Path
    available: bool
    error: str | None = None


def default_workspace_path() -> Path:
    """Return the default workspace config path (``~/.config/atb/workspace.toml``)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path(os.environ.get("HOME") or Path.home()) / ".config"
    return base / "atb" / "workspace.toml"


def _inspect_repo(name: str, raw_path: str, base_dir: Path) -> WorkspaceRepo:
    expanded = Path(raw_path).expanduser()
    resolved = (base_dir / expanded).resolve() if not expanded.is_absolute() else expanded.resolve()
    if not resolved.is_dir():
        return WorkspaceRepo(name=name, path=resolved, available=False, error="directory not found")
    if not (resolved / ".taskboard" / "config.toml").is_file():
        return WorkspaceRepo(
            name=name,
            path=resolved,
            available=False,
            error="missing .taskboard/config.toml (run 'atb init')",
        )
    return WorkspaceRepo(name=name, path=resolved, available=True, error=None)


def load_workspace(path: str | os.PathLike) -> list[WorkspaceRepo]:
    """Parse a workspace TOML file and validate each declared repository."""
    ws_path = Path(path).expanduser().resolve()
    if not ws_path.is_file():
        raise ConfigError(f"workspace file not found: {ws_path}")
    try:
        data = tomllib.loads(ws_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"invalid workspace file {ws_path}: {exc}") from exc

    raw_repos = data.get("repos")
    if raw_repos is None:
        raise ConfigError(f"workspace file {ws_path} has no [[repos]] entries")

    entries: list[tuple[str, str]] = []
    if isinstance(raw_repos, list):
        for idx, item in enumerate(raw_repos, start=1):
            if not isinstance(item, dict):
                raise ConfigError(f"workspace repos[{idx}] must be a table")
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ConfigError(f"workspace repos[{idx}] is missing a valid 'path'")
            raw_name = item.get("name")
            name = (
                raw_name.strip()
                if isinstance(raw_name, str) and raw_name.strip()
                else Path(raw_path).expanduser().name
            )
            entries.append((name, raw_path.strip()))
    elif isinstance(raw_repos, dict):
        for name, item in raw_repos.items():
            if isinstance(item, str):
                raw_path = item
            elif isinstance(item, dict) and isinstance(item.get("path"), str):
                raw_path = item["path"]
            else:
                raise ConfigError(f"workspace repos.{name} must provide a 'path' string")
            if not raw_path.strip():
                raise ConfigError(f"workspace repos.{name} path must not be empty")
            entries.append((str(name).strip(), raw_path.strip()))
    else:
        raise ConfigError(f"workspace 'repos' in {ws_path} must be an array of tables or table")

    if not entries:
        raise ConfigError(f"workspace file {ws_path} defines 0 repositories")

    seen: set[str] = set()
    repos: list[WorkspaceRepo] = []
    for name, raw_path in entries:
        if not name or name in seen:
            raise ConfigError(f"duplicate or empty workspace repo name: {name!r}")
        seen.add(name)
        repos.append(_inspect_repo(name, raw_path, ws_path.parent))
    return repos


def resolve_repo(
    repos: list[WorkspaceRepo], requested: str | None
) -> WorkspaceRepo | None:
    """Resolve ``requested`` repo name against ``repos`` (or pick first available)."""
    if not repos:
        return None
    if requested:
        for repo in repos:
            if repo.name == requested:
                return repo
        return None
    for repo in repos:
        if repo.available:
            return repo
    return repos[0]
