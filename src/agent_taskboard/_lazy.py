"""Defer package imports until a caller actually uses a module."""

from __future__ import annotations

import importlib
from _thread import allocate_lock
from types import ModuleType


class LazyModule:
    """Replace a proxy in the caller's globals once, even for concurrent users."""

    __slots__ = ("_name", "_namespace", "_global_name", "_lock", "_module")

    def __init__(self, name: str, namespace: dict, *, global_name: str | None = None) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_namespace", namespace)
        object.__setattr__(self, "_global_name", global_name or name)
        object.__setattr__(self, "_lock", allocate_lock())
        object.__setattr__(self, "_module", None)

    def _load(self) -> ModuleType:
        mod = object.__getattribute__(self, "_module")
        if mod is not None:
            return mod

        # Let importlib handle recursive and concurrent imports. Holding our
        # publication lock during module initialization can deadlock a cycle.
        mod = importlib.import_module(f".{self._name}", __package__)
        with self._lock:
            if self._module is None:
                object.__setattr__(self, "_module", mod)
                if self._namespace.get(self._global_name) is self:
                    self._namespace[self._global_name] = mod
            return self._module

    def __getattr__(self, item: str):
        return getattr(self._load(), item)

    def __setattr__(self, item: str, value) -> None:
        setattr(self._load(), item, value)

    def __delattr__(self, item: str) -> None:
        delattr(self._load(), item)

    def __dir__(self) -> list[str]:
        return dir(self._load())

    def __repr__(self) -> str:
        return f"<LazyModule {__package__}.{self._name}>"
