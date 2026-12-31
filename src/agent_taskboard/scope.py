"""Allow/deny path matching for task scope (pure functions).

Paths are always repo-relative and use ``/`` as the separator.  Patterns use
gitignore-style globs where ``*`` never crosses a ``/``, ``**`` matches zero or
more directory levels, ``?`` matches a single character, and a trailing ``/``
(e.g. ``docs/``) is shorthand for ``<dir>/**`` matching every file under that
directory.
"""

from __future__ import annotations

import re
from typing import Iterable


def _match_segment(segment: str, pattern: str) -> bool:
    """Match a single path segment (no ``/``) against a segment pattern."""
    regex = []
    for char in pattern:
        if char == "*":
            regex.append(".*")
        elif char == "?":
            regex.append(".")
        else:
            regex.append(re.escape(char))
    return re.fullmatch("".join(regex), segment) is not None


def _match_parts(path_parts: list[str], pattern_parts: list[str]) -> bool:
    """Match path segments against pattern segments in O(|path| * |pattern|)."""
    n, m = len(path_parts), len(pattern_parts)
    memo: dict[tuple[int, int], bool] = {}

    def _go(i: int, j: int) -> bool:
        if j == m:
            return i == n
        key = (i, j)
        cached = memo.get(key)
        if cached is not None:
            return cached
        head = pattern_parts[j]
        if head == "**":
            res = _go(i, j + 1) or (i < n and _go(i + 1, j))
        elif i >= n:
            res = False
        elif _match_segment(path_parts[i], head):
            res = _go(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return _go(0, 0)


def match(path: str, pattern: str) -> bool:
    """Return whether repo-relative ``path`` matches glob ``pattern``.

    A pattern ending with ``/`` (such as ``docs/`` or ``.github/workflows/``)
    is treated as ``<dir>/**`` so it matches files at any depth under that
    directory.
    """
    is_dir_pattern = pattern.endswith("/")
    path = path.strip("/")
    pattern = pattern.strip("/")
    path_parts = path.split("/") if path else []
    pattern_parts = pattern.split("/") if pattern else []
    if is_dir_pattern and pattern_parts and pattern_parts[-1] != "**":
        pattern_parts.append("**")
    return _match_parts(path_parts, pattern_parts)


def classify(
    paths: Iterable[str],
    allow: Iterable[str] = (),
    deny: Iterable[str] = (),
) -> dict[str, str]:
    """Classify each path as ``"ok"``, ``"denied"`` or ``"outside"``.

    ``deny`` wins over ``allow``; an empty ``allow`` means "everything that is
    not denied is allowed".
    """
    allow_list = list(allow)
    deny_list = list(deny)
    result: dict[str, str] = {}
    for path in paths:
        if any(match(path, pattern) for pattern in deny_list):
            result[path] = "denied"
        elif not allow_list or any(match(path, pattern) for pattern in allow_list):
            result[path] = "ok"
        else:
            result[path] = "outside"
    return result
