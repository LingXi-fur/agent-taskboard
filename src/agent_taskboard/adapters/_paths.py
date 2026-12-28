"""Built-in store discovery shared by cold probes and adapter instances.

Keep this module independent of the parsers. A concrete adapter supplies its
own store (including any explicit root) and can override the home lookup.
"""

import os
import sys
from pathlib import Path


def home() -> Path:
    """The user home (``$HOME`` / ``%USERPROFILE%``)."""
    try:
        return Path(os.environ.get("HOME") or Path.home())
    except RuntimeError:
        # A non-directory makes every read-only store probe miss. Never
        # substitute the current checkout for an unknown home directory.
        return Path(os.devnull)


def antigravity_data_dir(*, get_home=home) -> Path:
    """Antigravity's data directory (default ``~/.gemini/antigravity``).

    ``AntigravityAdapter.store()`` reads ``<data_dir>/conversations`` unless
    ``ATB_ANTIGRAVITY_DIR`` points directly at an override directory; when that
    override ends in ``conversations``, return its parent so sibling data
    directories (such as ``brain/``) are covered too -- unless that parent is
    the home directory or a filesystem root, which would make the off-repo
    check ignore every path under it.
    """
    override = os.environ.get("ATB_ANTIGRAVITY_DIR")
    if override:
        path = Path(override)
        if path.name != "conversations":
            return path
        parent = path.parent
        if parent == parent.parent or parent.expanduser() == get_home():
            return path
        return parent
    return get_home() / ".gemini" / "antigravity"


def antigravity_store(root: Path | None = None, *, data_dir=None, get_home=home) -> Path:
    if root is not None:
        return Path(root)
    override = os.environ.get("ATB_ANTIGRAVITY_DIR")
    if override:
        return Path(override)
    directory = data_dir() if data_dir is not None else antigravity_data_dir(get_home=get_home)
    return directory / "conversations"


def antigravity_available(store: Path | None = None, *, get_home=home) -> bool:
    return (store if store is not None else antigravity_store(get_home=get_home)).is_dir()


def claude_code_root(*, get_home=home) -> Path:
    base = os.environ.get("ATB_CLAUDE_HOME")
    return Path(base) if base else get_home() / ".claude"


def claude_code_store(root: Path | None = None, *, get_home=home) -> Path:
    return (root if root is not None else claude_code_root(get_home=get_home)) / "projects"


def claude_code_available(store: Path | None = None, *, get_home=home) -> bool:
    return (store if store is not None else claude_code_store(get_home=get_home)).is_dir()


def _editor_base(get_home) -> Path:
    if sys.platform == "darwin":
        return get_home() / "Library" / "Application Support"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) if appdata else get_home() / "AppData" / "Roaming"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return Path(xdg) if xdg else get_home() / ".config"


_EDITORS = ("Code", "Cursor", "Windsurf", "Code - Insiders")
_EXTENSION_VARIANTS: tuple[tuple[str, str], ...] = (
    ("saoudrizwan.claude-dev", "cline"),
    ("rooveterinaryinc.roo-cline", "roo-code"),
)


def _tasks_dirs_under(root: Path) -> list[tuple[Path, str]]:
    """Discover ``(tasks_dir, variant)`` pairs under an explicit root."""
    results: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    def _add(path: Path, variant: str) -> None:
        if path.is_dir() and path not in seen:
            seen.add(path)
            results.append((path, variant))

    for ext_id, variant in _EXTENSION_VARIANTS:
        _add(root / ext_id / "tasks", variant)
        _add(root / "globalStorage" / ext_id / "tasks", variant)
        _add(root / "User" / "globalStorage" / ext_id / "tasks", variant)

    if (root / "tasks").is_dir():
        variant = "roo-code" if "roo" in root.name.lower() else "cline"
        _add(root / "tasks", variant)

    if not results and root.is_dir():
        variant = "roo-code" if "roo" in str(root).lower() else "cline"
        _add(root, variant)
    return results


def cline_task_dirs(root: Path | None = None, *, get_home=home) -> list[tuple[Path, str]]:
    if root is not None:
        return _tasks_dirs_under(root)
    override = os.environ.get("ATB_CLINE_HOME")
    if override:
        return _tasks_dirs_under(Path(override))

    base = _editor_base(get_home)
    dirs: list[tuple[Path, str]] = []
    for editor in _EDITORS:
        gs = base / editor / "User" / "globalStorage"
        for ext_id, variant in _EXTENSION_VARIANTS:
            dirs.append((gs / ext_id / "tasks", variant))
    return dirs


def cline_available(dirs: list[tuple[Path, str]] | None = None, *, get_home=home) -> bool:
    if dirs is None:
        dirs = cline_task_dirs(get_home=get_home)
    return any(path.is_dir() for path, _ in dirs)


def codex_root(*, get_home=home) -> Path:
    base = os.environ.get("ATB_CODEX_HOME")
    return Path(base) if base else get_home() / ".codex"


def codex_store(root: Path | None = None, *, get_home=home) -> Path:
    return (root if root is not None else codex_root(get_home=get_home)) / "sessions"


def codex_stores(root: Path | None = None, *, get_home=home) -> list[Path]:
    if root is None:
        root = codex_root(get_home=get_home)
    return [codex_store(root), root / "archived_sessions"]


def codex_available(stores: list[Path] | None = None, *, get_home=home) -> bool:
    if stores is None:
        stores = codex_stores(get_home=get_home)
    return any(directory.is_dir() for directory in stores)


def cursor_store(root: Path | None = None, *, get_home=home) -> Path:
    if root is None:
        override = os.environ.get("ATB_CURSOR_HOME")
        if not override:
            return _editor_base(get_home) / "Cursor" / "User" / "workspaceStorage"
        base = Path(override)
    else:
        base = root
    for candidate in (base / "User" / "workspaceStorage", base / "workspaceStorage", base):
        if candidate.is_dir():
            return candidate
    # A missing explicit root and a missing environment override differ.
    return base if root is not None else base / "workspaceStorage"


def cursor_available(store: Path | None = None, *, get_home=home) -> bool:
    return (store if store is not None else cursor_store(get_home=get_home)).is_dir()


def gemini_cli_root(*, get_home=home) -> Path:
    base = os.environ.get("ATB_GEMINI_HOME")
    return Path(base) if base else get_home() / ".gemini"


def gemini_cli_store(root: Path | None = None, *, get_home=home) -> Path:
    return (root if root is not None else gemini_cli_root(get_home=get_home)) / "tmp"


def gemini_cli_available(store: Path | None = None, *, get_home=home) -> bool:
    return (store if store is not None else gemini_cli_store(get_home=get_home)).is_dir()


def opencode_db_path(root: Path | None = None, *, get_home=home) -> Path:
    if root is not None:
        return Path(root) / "opencode.db"
    override = os.environ.get("ATB_OPENCODE_HOME")
    if override:
        return Path(override) / "opencode.db"
    data_home = os.environ.get("XDG_DATA_HOME")
    if data_home:
        return Path(data_home) / "opencode" / "opencode.db"
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "opencode" / "opencode.db"
    return get_home() / ".local" / "share" / "opencode" / "opencode.db"


def opencode_available(db_path: Path | None = None, *, get_home=home) -> bool:
    return (db_path if db_path is not None else opencode_db_path(get_home=get_home)).is_file()


def _stores_under(root: Path) -> list[Path]:
    found: list[Path] = []
    for sub in (
        root / "cascade",
        root / "windsurf" / "cascade",
        root / "User" / "workspaceStorage",
        root / "workspaceStorage",
    ):
        if sub.is_dir() and sub not in found:
            found.append(sub)
    if not found and root.is_dir():
        found.append(root)
    return found


def windsurf_stores(root: Path | None = None, *, get_home=home) -> list[Path]:
    if root is not None:
        return _stores_under(root)
    override = os.environ.get("ATB_WINDSURF_HOME")
    if override:
        return _stores_under(Path(override))
    return [
        get_home() / ".codeium" / "windsurf" / "cascade",
        _editor_base(get_home) / "Windsurf" / "User" / "workspaceStorage",
    ]


def windsurf_available(stores: list[Path] | None = None, *, get_home=home) -> bool:
    if stores is None:
        stores = windsurf_stores(get_home=get_home)
    return any(path.is_dir() for path in stores)
