"""File discovery shared by the session readers."""

from __future__ import annotations

import os
import stat as stat_mod
from collections.abc import Callable
from fnmatch import fnmatch
from pathlib import Path


def _is_junction(entry: os.DirEntry[str] | Path) -> bool:
    check = getattr(entry, "is_junction", None)
    if check is not None:
        return check()
    if os.name != "nt":
        return False
    # Python 3.11 on Windows can classify a junction as a plain directory.
    attrs = entry.stat(follow_symlinks=False).st_file_attributes
    return bool(attrs & getattr(stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def session_files(
    root: Path, pattern: str, *, skip_dir: str | None = None, strict_root: bool = False,
    on_error: Callable[[], None] | None = None,
) -> list[Path]:
    """Walk without following directory links or retaining open parent handles."""
    pending = [os.fspath(root)]
    visited: set[tuple[int, int] | str] = set()
    paths = []
    while pending:
        directory = pending.pop()
        try:
            st = os.stat(directory)
            key = ((st.st_dev, st.st_ino) if st.st_ino
                   else os.path.normcase(os.path.realpath(directory)))
            if key in visited:
                continue
            entries = os.scandir(directory)
        except OSError:
            if on_error is not None:
                on_error()
            if strict_root and directory == os.fspath(root):
                raise
            continue
        visited.add(key)
        with entries as stream:
            iterator = iter(stream)
            failed = False
            while True:
                try:
                    entry = next(iterator)
                except StopIteration:
                    break
                except OSError:
                    if on_error is not None:
                        on_error()
                    if strict_root and directory == os.fspath(root):
                        raise
                    # A failed stream normally closes. Allow an iterator that
                    # can advance past a bad entry, but never spin on a broken one.
                    if failed:
                        break
                    failed = True
                    continue
                failed = False
                try:
                    if entry.name == skip_dir:
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if is_dir:
                        if _is_junction(entry):
                            continue
                        pending.append(entry.path)
                    # Claude reports a directory named *.jsonl as a read error.
                    if fnmatch(entry.name, pattern) and (is_dir or entry.is_file()):
                        paths.append(Path(entry.path))
                except OSError:
                    if on_error is not None:
                        on_error()
                    continue  # inaccessible target or looping file symlink
    return sorted(paths)
