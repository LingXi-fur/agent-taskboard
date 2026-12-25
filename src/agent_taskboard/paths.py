"""Cross-platform helpers for paths recorded by other tools (T068).

Session stores may contain paths written on another OS. Host-local filesystem
rules (``os.path``) are still used for real local files, but recorded values
are recognised with both POSIX and Windows rules so a Windows path is never
mistaken for a relative POSIX path (and vice versa).
"""

from __future__ import annotations

import stat
from pathlib import Path, PurePosixPath, PureWindowsPath


def local_record(path: Path, *, allow_missing: bool = False) -> bool:
    """Check a .taskboard/<store>/<record> before displaying or writing it."""
    try:
        if path.parent.is_symlink() or path.parent.parent.is_symlink():
            return False
        info = path.lstat()
    except FileNotFoundError:
        return allow_missing
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def is_abs_any(path: str) -> bool:
    """True for POSIX or Windows absolute paths, whatever the host OS.

    Since Python 3.13 ``os.path.isabs("/x")`` is False on Windows (no drive),
    so recorded paths must be checked with both pure path flavours.
    """
    return PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()


def is_host_abs(path: str) -> bool:
    """True only when the *host* filesystem considers ``path`` absolute.

    Uses :meth:`pathlib.Path.is_absolute` rather than ``os.path.isabs`` so
    Windows on Python 3.11/3.12 also rejects drive-less ``/x`` paths.
    """
    return bool(path) and Path(path).is_absolute()


def basename_any(path: str) -> str:
    """Basename under either POSIX or Windows rules ('' for empty input)."""
    if not path:
        return ""
    windows = PureWindowsPath(path)
    if windows.is_absolute() or "\\" in path:
        return windows.name
    return PurePosixPath(path).name


def parent_any(path: str) -> str:
    """Parent string under the path flavour that recognises the value."""
    if not path:
        return ""
    windows = PureWindowsPath(path)
    if windows.is_absolute() or "\\" in path:
        return str(windows.parent)
    return str(PurePosixPath(path).parent)
