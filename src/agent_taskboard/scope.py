"""Allow/deny path matching for task scope (pure functions).

Paths are always repo-relative and use ``/`` as the separator.  Patterns use
gitignore-style globs where ``*`` never crosses a ``/``, ``**`` matches zero or
more directory levels, ``?`` matches a single character, and a trailing ``/``
(e.g. ``docs/``) is shorthand for ``<dir>/**`` matching every file under that
directory.
"""

from __future__ import annotations

from typing import Iterable


def _match_segment(segment: str, pattern: str) -> bool:
    """Match a single path segment (no ``/``) in O(|segment| * |pattern|) time.

    Matches every character including ``\\n`` (so filenames with embedded
    newlines cannot bypass ``deny`` rules) and collapses consecutive ``*``
    wildcards without regex backtracking.
    """
    si = pi = 0
    n, m = len(segment), len(pattern)
    star_pi = -1
    star_si = 0
    while si < n:
        if pi < m and pattern[pi] == "*":
            while pi < m and pattern[pi] == "*":
                pi += 1
            star_pi = pi - 1
            star_si = si
        elif pi < m and (pattern[pi] == "?" or pattern[pi] == segment[si]):
            si += 1
            pi += 1
        elif star_pi != -1:
            star_si += 1
            si = star_si
            pi = star_pi + 1
        else:
            return False
    while pi < m and pattern[pi] == "*":
        pi += 1
    return pi == m


def _match_parts(path_parts: list[str], pattern_parts: list[str]) -> bool:
    """Match path segments against pattern segments iteratively in O(|path| * |pattern|)."""
    pi = qi = 0
    n, m = len(path_parts), len(pattern_parts)
    star_qi = -1
    star_pi = 0
    while pi < n:
        if qi < m and pattern_parts[qi] == "**":
            while qi < m and pattern_parts[qi] == "**":
                qi += 1
            star_qi = qi - 1
            star_pi = pi
        elif qi < m and _match_segment(path_parts[pi], pattern_parts[qi]):
            pi += 1
            qi += 1
        elif star_qi != -1:
            star_pi += 1
            pi = star_pi
            qi = star_qi + 1
        else:
            return False
    while qi < m and pattern_parts[qi] == "**":
        qi += 1
    return qi == m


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
