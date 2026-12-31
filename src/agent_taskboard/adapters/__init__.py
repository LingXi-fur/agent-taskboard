"""Session-store adapters: read-only observers over local agent stores.

The built-in adapters cover Antigravity, Claude Code, Cline/Roo Code, Codex,
Cursor, Gemini CLI, OpenCode, and Windsurf.
Third parties register additional adapters under the
``agent_taskboard.adapters`` entry-point group::

    [project.entry-points."agent_taskboard.adapters"]
    my-tool = "my_pkg.module:MyAdapter"

:func:`load_adapters` returns the built-ins plus every registered adapter
whose module can be imported; a broken registration is reported through
:attr:`LoaderState.errors` and never raises.
"""

from __future__ import annotations

import importlib
import sys
from _thread import allocate_lock
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import _paths, base
from .base import Adapter, AdapterError, Session  # noqa: F401 (re-export)

ENTRY_POINT_GROUP = "agent_taskboard.adapters"


@dataclass
class LoaderState:
    """The adapters plus anything that failed while loading them."""

    adapters: list[Any] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)


_BUILTINS = {
    "antigravity": "AntigravityAdapter",
    "claude-code": "ClaudeCodeAdapter",
    "cline": "ClineAdapter",
    "codex": "CodexAdapter",
    "cursor": "CursorAdapter",
    "gemini-cli": "GeminiCliAdapter",
    "opencode": "OpenCodeAdapter",
    "windsurf": "WindsurfAdapter",
}

_PINNED_ROOT_RESOLVERS = {
    "antigravity": lambda get_home: _paths.antigravity_store(get_home=get_home),
    "claude-code": lambda get_home: _paths.claude_code_root(get_home=get_home),
    "codex": lambda get_home: _paths.codex_root(get_home=get_home),
    "gemini-cli": lambda get_home: _paths.gemini_cli_root(get_home=get_home),
}

_PINNED_AVAILABILITY = {
    "antigravity": lambda root: _paths.antigravity_available(root),
    "claude-code": lambda root: _paths.claude_code_available(_paths.claude_code_store(root)),
    "codex": lambda root: _paths.codex_available(_paths.codex_stores(root)),
    "gemini-cli": lambda root: _paths.gemini_cli_available(_paths.gemini_cli_store(root)),
}


class LazyAdapter:
    """Probe a built-in store without importing its parser."""

    def __init__(self, name: str):
        self.name = name
        self._module = name.replace("-", "_")
        self._class = _BUILTINS[name]
        self._instance: Adapter | None = None
        self._pinned_root: Any = None
        self._lock = allocate_lock()

    def _resolve(self) -> Adapter:
        if self._instance is None:
            # Let importlib handle concurrent module initialization outside the lock.
            module = importlib.import_module(f".{self._module}", __name__)
            with self._lock:
                if self._instance is None:
                    cls = getattr(module, self._class)
                    self._instance = (
                        cls(root=self._pinned_root)
                        if self._pinned_root is not None
                        else cls()
                    )
        return self._instance

    def available(self) -> bool:
        if self._instance is not None:
            return self._instance.available()
        if f"{__name__}.{self._module}" in sys.modules:
            return self._resolve().available()
        resolver = _PINNED_ROOT_RESOLVERS.get(self.name)
        if resolver is not None:
            with self._lock:
                if self._instance is not None:
                    return self._instance.available()
                if self._pinned_root is None:
                    self._pinned_root = resolver(base.home)
                pinned = self._pinned_root
            return _PINNED_AVAILABILITY[self.name](pinned)
        probe = getattr(_paths, f"{self._module}_available")
        return probe(get_home=base.home)

    def sessions(self, since: datetime, *, cache: Any = None) -> Iterator[Session]:
        return iter_sessions(self._resolve(), since, cache)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)

    def __repr__(self) -> str:
        return f"LazyAdapter({self.name!r})"


def _doctor_probe_for(adapter: Any):
    """Only the registered Antigravity class owns the private fast probe."""
    if type(adapter) is LazyAdapter:
        if adapter._class != _BUILTINS["antigravity"]:
            return None
        adapter = adapter._resolve()
    module = sys.modules.get(f"{__name__}.antigravity")
    if module is not None and type(adapter) is vars(module).get(_BUILTINS["antigravity"]):
        return adapter._doctor_probe
    return None


def _accepts_cache_kwarg(
    sessions: Any, *, required_only: bool = False, allow_kwargs: bool = False,
) -> bool:
    """Legacy wrappers may pass every unnamed option to a cache-unaware reader."""
    import inspect

    try:
        try:
            import annotationlib
        except ImportError:
            signature = inspect.signature(sessions)
        else:
            # PEP 649 annotations may refer to imports under TYPE_CHECKING.
            signature = inspect.signature(sessions, annotation_format=annotationlib.Format.STRING)
    except (TypeError, ValueError):
        return False
    if allow_kwargs and any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values()
    ):
        return True
    param = signature.parameters.get("cache")
    return (
        param is not None
        and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and (not required_only or param.default is inspect.Parameter.empty)
    )


def iter_sessions(adapter: Any, since: datetime, cache: Any) -> Iterator[Session]:
    """Shared dispatch for doctor and collection. Never retry a failed reader."""
    sessions = adapter.sessions
    if isinstance(adapter, LazyAdapter) or _accepts_cache_kwarg(
        sessions, required_only=cache is None
    ):
        return sessions(since, cache=cache)
    return sessions(since)


def load_adapters(*, only: str | None = None) -> LoaderState:
    """Return matching adapters. A built-in selection skips plugin discovery."""
    if only in _BUILTINS:
        return LoaderState(adapters=[LazyAdapter(only)])

    state = LoaderState()
    if not only:
        state.adapters = [LazyAdapter(name) for name in _BUILTINS]

    try:
        import importlib.metadata

        entries = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:  # pragma: no cover - packaging edge cases
        return state
    exact_matches: list[Any] = []
    alias_matches: list[Any] = []
    for entry in entries:
        adapter_name: Any = None
        try:
            factory = entry.load()
            adapter = factory() if callable(factory) else factory
            if not hasattr(adapter, "name"):
                raise TypeError("adapter must have a `name` attribute")
            adapter_name = adapter.name
            if not hasattr(adapter, "available") or not hasattr(
                adapter, "sessions"
            ):
                raise TypeError("adapter must implement the Adapter protocol")
            if not only:
                state.adapters.append(adapter)
            elif adapter.name == only:
                exact_matches.append(adapter)
            elif entry.name == only:
                alias_matches.append(adapter)
        except Exception as exc:
            if not only or entry.name == only or adapter_name == only:
                state.errors.append(
                    {"adapter": entry.name, "error": f"{type(exc).__name__}: {exc}"}
                )
    if only:
        state.adapters = exact_matches if exact_matches else alias_matches
    return state
