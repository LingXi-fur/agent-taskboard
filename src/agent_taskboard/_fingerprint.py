"""Bounded, descriptor-relative board and Git metadata probes for idle polling."""

from __future__ import annotations

import errno
import os
import re
import stat
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from itertools import islice
from pathlib import Path, PureWindowsPath
from typing import Any

from . import config, gitops
from .errors import ConfigError, GitError


_USE_DIR_FD = (
    os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    and os.scandir in os.supports_fd and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def _plain(info: os.stat_result) -> bool:
    return not (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_reparse_tag", 0)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class _Directory:
    """Keep all lookups relative to a checked, open directory where supported."""

    def __init__(self, path: Path, fd: int | None):
        self.path = path
        self.fd = fd

    def info(self, name: str) -> os.stat_result | None:
        try:
            if self.fd is None:
                info = (self.path / name).lstat()
            else:
                info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not _plain(info):
            raise ValueError("unsafe entry")
        return info

    @contextmanager
    def open_regular(self, name: str) -> Iterator[tuple[int, os.stat_result]]:
        """Pin one checked file for bounded metadata or streaming record reads."""
        if not name or name in (".", "..") or Path(name).name != name:
            raise ValueError("expected a single filename")
        info = self.info(name)
        if info is None:
            raise FileNotFoundError(name)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("unsafe metadata file")
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
        try:
            fd = os.open(name if self.fd is not None else self.path / name, flags, dir_fd=self.fd)
        except FileNotFoundError as exc:
            raise ValueError("metadata disappeared during open") from exc
        try:
            opened = os.fstat(fd)
            if not _plain(opened) or not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                raise ValueError("metadata changed during open")
            yield fd, opened
        finally:
            os.close(fd)

    def read_regular(self, name: str, limit: int) -> bytes | None:
        """Return None for a missing file. Reject links, swaps and oversized reads."""
        try:
            with self.open_regular(name) as (fd, opened):
                if opened.st_size > limit:
                    raise ValueError("metadata too large")
                raw = os.read(fd, opened.st_size + 1)
                if len(raw) != opened.st_size:
                    raise ValueError("incomplete or changing metadata")
                return raw
        except FileNotFoundError:
            return None

    def append_regular(self, name: str, data: bytes) -> None:
        """Pin an existing record or create it exclusively before writing."""
        if Path(name).name != name or name in ("", ".", ".."):
            raise ValueError("invalid record name")
        flags = (os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
        target = name if self.fd is not None else self.path / name
        info = self.info(name)
        if info is None:
            try:
                fd = os.open(target, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.fd)
            except FileExistsError:
                info = self.info(name)
                if info is None:
                    raise
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("unsafe record")
            fd = os.open(target, flags, dir_fd=self.fd)
        try:
            opened = os.fstat(fd)
            if (not _plain(opened) or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or (info is not None and not os.path.samestat(info, opened))):
                raise ValueError("unsafe or changed record")
            if os.write(fd, data) != len(data):
                raise OSError("short record write")
        finally:
            os.close(fd)

    def names(self, cap: int | None = None) -> list[str]:
        with os.scandir(self.fd if self.fd is not None else self.path) as scan:
            entries = list(islice(scan, cap + 1 if cap is not None else None))
        if cap is not None and len(entries) > cap:
            raise ValueError("incomplete fingerprint")
        return sorted(entry.name for entry in entries)


def _native_path(path: Path) -> Path:
    # macOS exposes /var -> private/var and /tmp -> private/tmp aliases.
    # Verify the root symlink exists on this host so tests mocking
    # sys.platform="darwin" on Linux never rewrite /tmp to /private/tmp.
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        head = path.parts[1]
        try:
            if os.readlink(f"/{head}") == f"private/{head}":
                return Path("/private").joinpath(*path.parts[1:])
        except OSError:
            pass
    return path


@contextmanager
def _directory(
    path: Path, parent: _Directory | None = None, *, use_dir_fd: bool | None = None,
) -> Iterator[_Directory]:
    """Walk every component, never following a directory link or junction."""
    if use_dir_fd is None:
        use_dir_fd = _USE_DIR_FD
    # Caller-supplied roots follow native OS syntax (including UNC anchors).
    # Paths from Git files must first pass _pointer_path or _is_valid_ref.
    path = _native_path(path.absolute())
    base = parent.path if parent else Path(path.anchor)
    fd = parent.fd if parent else None
    with ExitStack() as stack:
        if use_dir_fd:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            if fd is None:
                fd = os.open(base, flags)
                stack.callback(os.close, fd)
        for name in path.relative_to(base).parts:
            if name == "..":
                raise ValueError("unsafe directory component")
            base /= name
            if fd is not None:
                fd = os.open(name, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            else:
                info = base.lstat()
                if not _plain(info) or not stat.S_ISDIR(info.st_mode):
                    raise ValueError("unsafe directory")
        yield _Directory(path, fd)


@contextmanager
def board_directory(path: Path, parent: _Directory | None = None) -> Iterator[_Directory]:
    """Allow full scans on filesystems without directory descriptor support."""
    use_fd = _USE_DIR_FD and (parent is None or parent.fd is not None)
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(_directory(path, parent, use_dir_fd=use_fd))
        except (OSError, NotImplementedError) as exc:
            if not use_fd or (isinstance(exc, OSError) and exc.errno not in (
                errno.ENOTSUP, errno.ENOSYS, errno.EINVAL,
            )):
                raise
            # Recheck every component with lstat. Never retry an unsafe file
            # read through an unrestricted path-based config or sheet loader.
            directory = stack.enter_context(_directory(path, use_dir_fd=False))
        yield directory


def read_regular_file(
    parent_dir: Path | _Directory, filename: str, *, max_bytes: int = 256 * 1024,
) -> bytes:
    """Read one bounded file in a checked directory, rejecting links and swaps."""
    if not filename or filename in (".", "..") or Path(filename).name != filename:
        raise ValueError("expected a single filename")
    if isinstance(parent_dir, _Directory):
        raw = parent_dir.read_regular(filename, max_bytes)
    else:
        with _directory(parent_dir) as directory:
            raw = directory.read_regular(filename, max_bytes)
    if raw is None:
        raise FileNotFoundError(filename)
    return raw


def is_markdown_filename(name: str) -> bool:
    return name.lower().endswith(".md")


def _is_directory(path: Path, parent: _Directory | None = None, *, directory_ctx=_directory) -> bool:
    try:
        with directory_ctx(path, parent):
            return True
    except (OSError, ValueError):
        return False


def _git_line(path: Path, parent: _Directory | None = None, *, directory_ctx=_directory) -> str:
    """Read only small, regular Git pointer files. Never block on a FIFO."""
    try:
        if parent is None:
            with directory_ctx(path.absolute().parent) as directory:
                return _git_line(path, directory)
        raw = parent.read_regular(path.name, 4096)
        if not raw:
            return ""
    except (OSError, ValueError):
        return ""
    line = raw.rstrip(b"\r\n")
    if b"\0" in line or b"\n" in line or b"\r" in line:
        return ""
    return os.fsdecode(line)


_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"),
})
_WINDOWS_RESERVED_CHARS = frozenset('<>:"/\\|?*' + "".join(chr(code) for code in range(32)))


def _is_windows_reserved(name: str) -> bool:
    """Match CPython's Windows reserved-name check without deprecated PurePath.is_reserved()."""
    if not name:
        return False
    if name[-1] in (".", " "):
        return name not in (".", "..")
    if _WINDOWS_RESERVED_CHARS.intersection(name):
        return True
    return name.partition(".")[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES


def _pointer_path(base: Path, value: str) -> Path:
    """Normalize Git's relative paths without resolving arbitrary host paths."""
    raw = value.replace("\\", "/")
    if not raw or raw.startswith("//") or ("\\" in value and not (
        os.name == "nt" and PureWindowsPath(value).is_absolute()
    )):
        raise ValueError("invalid Git pointer")
    path = Path(raw)
    if path.anchor and not path.is_absolute():
        raise ValueError("drive-relative Git pointer")
    if path.anchor:
        base = Path(path.anchor)
        parts = path.parts[1:]
    else:
        parts = path.parts
    for name in parts:
        if (name == ".." or ":" in name or name.endswith((" ", "."))
                or _is_windows_reserved(name)):
            raise ValueError("invalid Git component")
    return _native_path(base.joinpath(*parts))


_GIT_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_REFTABLE_HEAD = "ref: refs/heads/.invalid"
_MAX_SYMREF_DEPTH = 8
_MAX_EXTRA_REFS = 256


def _is_valid_ref(ref: str) -> bool:
    names = ref.split("/", 32)
    return not (
        not ref.startswith("refs/")
        or ref == "refs/heads/.invalid"
        or len(names) > 32
        or "\\" in ref
        or ":" in ref
        or any(
            name in ("", ".", "..")
            or name.endswith((" ", "."))
            or _is_windows_reserved(name)
            for name in names
        )
    )


def _is_valid_head(text: str) -> bool:
    if not text:
        return False
    if text.startswith("ref: "):
        return _is_valid_ref(text[5:])
    return bool(_GIT_OID_RE.fullmatch(text))


def resolve_trusted_git(repo_root: Path) -> tuple[Path, Path] | None:
    """Resolve linked worktree git roots once via Git at startup (0 idle forks)."""
    try:
        marker = repo_root / ".git"
        info = marker.lstat()
        if not _plain(info) or not stat.S_ISREG(info.st_mode):
            return None
        proc = gitops._run(
            ["rev-parse", "--git-dir", "--git-common-dir"],
            cwd=repo_root,
            check=False,
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if proc.returncode != 0 or len(lines) != 2:
            return None
        base = _native_path(repo_root.absolute())
        gd = _pointer_path(base, lines[0])
        cd = _pointer_path(base, lines[1])
        if gd.parent.name == "worktrees" and gd.parent.parent == cd:
            return (gd, cd)
    except (OSError, GitError, ValueError):
        return None
    return None


def safe_load_config(
    repo_root: Path, fallback: config.Config | None = None, *, directory_ctx=board_directory,
) -> config.Config:
    """Use the last good config on reload. Fail safely on invalid initial input."""
    try:
        raw = config.read_board_config(repo_root, directory_ctx=directory_ctx)
        return config.parse_config(repo_root, raw or b"")
    except (OSError, ValueError, RecursionError, ConfigError) as exc:
        if fallback is None:
            raise ConfigError(f"cannot load .taskboard/config.toml: {exc}") from exc
        return fallback


def reload_after_sample(
    repo_root: Path, cfg: config.Config, fp_before: tuple[Any, ...] | None,
    sample: Callable, load: Callable,
) -> tuple[config.Config, tuple[Any, ...] | None, bool]:
    """Always read config after sampling the refs used by the upcoming scan."""
    updated = load(repo_root, cfg)
    target_changed = updated.target != cfg.target
    if target_changed:
        fp_before = sample(updated)
        confirmed = load(repo_root, updated)
        if confirmed.target != updated.target:
            fp_before = None  # Two target changes. Retry on the next poll.
        updated = confirmed
    return updated, fp_before, target_changed


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def repo_fingerprint(
    repo_root: Path,
    cfg: config.Config,
    *,
    trusted_git: tuple[Path, Path] | None = None,
    extra_refs: Iterable[str] = (),
    directory_ctx=None,
    git_line_fn=None,
    pointer_path=None,
) -> tuple[Any, ...] | None:
    """Sample a complete bounded set of board and Git metadata without Git.

    Any unsafe or incomplete scan is a cache miss. Periodic full refreshes
    cover unstaged edits and time-based alerts.
    """
    if directory_ctx is None:
        directory_ctx = _directory
    if git_line_fn is None:
        git_line_fn = _git_line
    if pointer_path is None:
        pointer_path = _pointer_path
    parts: list[Any] = []
    refs = {"refs/heads/" + (cfg.target or "").removeprefix("refs/heads/")}

    def stamp(directory: _Directory, name: str) -> None:
        info = directory.info(name)
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("unexpected metadata type")
            parts.append((directory.path / name, *_signature(info)))

    def board(root: _Directory) -> None:
        if root.info(".taskboard") is None:
            return
        with directory_ctx(root.path / ".taskboard", root) as directory:
            parts.append(directory.path)
            stamp(directory, "config.toml")
            stamp(directory, "events.jsonl")
            for name in ("tasks", "notes", "runs", "agent-runs"):
                if directory.info(name) is None:
                    continue
                with directory_ctx(directory.path / name, directory) as folder:
                    rows = []
                    for filename in folder.names(512):
                        # DirEntry.stat() can report zero device/inode on Windows.
                        info = folder.info(filename)
                        if info is None:
                            raise ValueError("record disappeared during scan")
                        if name == "tasks":
                            if not stat.S_ISREG(info.st_mode):
                                raise ValueError("unexpected task entry type")
                            if not is_markdown_filename(filename):
                                continue
                        rows.append((filename, *_signature(info)))
                    parts.append((name, tuple(rows)))

    def ref_stamp(common: _Directory, ref: str) -> None:
        seen: set[str] = set()
        cur = ref
        for _ in range(_MAX_SYMREF_DEPTH):
            if cur in seen or not _is_valid_ref(cur):
                raise ValueError("unsafe or cyclic ref")
            seen.add(cur)
            names = cur.split("/")
            try:
                with directory_ctx(common.path.joinpath(*names[:-1]), common) as directory:
                    info = directory.info(names[-1])
                    if info is None:
                        return  # The loose ref may be absent or packed.
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError("unexpected metadata type")
                    target = git_line_fn(directory.path / names[-1], directory)
                    if not target:
                        raise ValueError("unreadable ref")
                    # Same-size in-place writes can share a filesystem clock tick.
                    parts.append((directory.path / names[-1], *_signature(info), target))
                    if target.startswith("ref: "):
                        cur = target[5:]
                        continue
                    if not _GIT_OID_RE.fullmatch(target):
                        raise ValueError("invalid ref target")
                    return
            except FileNotFoundError:
                return  # The loose ref may be absent or packed.
        raise ValueError("symbolic ref chain too deep")

    reftable_seen: set[Path] = set()

    def reftable_stamp(directory: _Directory) -> None:
        if directory.path in reftable_seen:
            return
        with directory_ctx(directory.path / "reftable", directory) as rdir:
            info = rdir.info("tables.list")
            if info is None or not stat.S_ISREG(info.st_mode):
                raise ValueError("missing or unsafe reftable/tables.list")
            raw = rdir.read_regular("tables.list", 64 * 1024)
            if raw is None:
                raise ValueError("unreadable reftable/tables.list")
            parts.append((rdir.path / "tables.list", *_signature(info), raw))
        reftable_seen.add(directory.path)

    def checkout(directory: _Directory) -> bool:
        stamp(directory, "index")
        stamp(directory, "HEAD")
        head = git_line_fn(directory.path / "HEAD", directory)
        if head == _REFTABLE_HEAD:
            reftable_stamp(directory)
            return True
        if not _is_valid_head(head):
            raise ValueError("invalid or unreadable HEAD")
        if head.startswith("ref: "):
            refs.add(head[5:])
        return False

    def matches_pointer(base: Path, value: str, expected: Path) -> bool:
        # Git writes "../.." in commondir and may use relative worktree
        # links. Only accept these as exact spellings of a verified path.
        if value.startswith("../"):
            if value != Path(os.path.relpath(expected, base)).as_posix():
                return False
            value = expected.as_posix()
        return pointer_path(base, value) == expected

    try:
        monitored: set[str] = set()
        for index, branch in enumerate(extra_refs):
            if index >= _MAX_EXTRA_REFS or not isinstance(branch, str):
                return None
            if branch.startswith("refs/heads/"):
                candidates = (branch,)
            elif branch.startswith("refs/"):
                # A local branch can literally be named ``refs/topic``, whose
                # full Git ref lives under ``refs/heads/refs/topic``.
                candidates = ("refs/heads/" + branch, branch)
            else:
                candidates = ("refs/heads/" + branch,)
            for ref in candidates:
                if not _is_valid_ref(ref):
                    return None
                monitored.add(ref)
        if len(monitored) > _MAX_EXTRA_REFS:
            return None
        if monitored:
            parts.append(("extra_refs", tuple(sorted(monitored))))
            refs.update(monitored)
        with ExitStack() as stack:
            repo = stack.enter_context(directory_ctx(repo_root))
            board(repo)
            marker = repo.path / ".git"
            info = repo.info(".git")
            if info is None:
                return tuple(parts) or None
            if stat.S_ISDIR(info.st_mode):
                common = stack.enter_context(directory_ctx(marker, repo))
                # A normal repository cannot nominate another metadata root.
                if common.info("commondir") is not None:
                    return None
            elif stat.S_ISREG(info.st_mode):
                stamp(repo, ".git")
                pointer = git_line_fn(marker, repo)
                if trusted_git is None or not pointer.startswith("gitdir: "):
                    return None
                gitdir, shared = trusted_git
                if (gitdir.parent.name != "worktrees" or gitdir.parent.parent != shared
                        or not matches_pointer(repo.path, pointer.removeprefix("gitdir: "), gitdir)):
                    return None
                main = stack.enter_context(directory_ctx(shared.parent))
                common = stack.enter_context(directory_ctx(shared, main))
                with directory_ctx(gitdir, common) as linked:
                    if not matches_pointer(gitdir, git_line_fn(gitdir / "commondir", linked), shared):
                        return None
                    if not matches_pointer(gitdir, git_line_fn(gitdir / "gitdir", linked), marker):
                        return None
                    stamp(linked, "commondir")
                shared_head = git_line_fn(shared / "HEAD", common)
                if not (
                    (
                        _is_valid_head(shared_head)
                        or (
                            shared_head == _REFTABLE_HEAD
                            and _is_directory(shared / "reftable", common, directory_ctx=directory_ctx)
                        )
                    )
                    and _is_directory(shared / "objects", common, directory_ctx=directory_ctx)
                    and _is_directory(shared / "refs", common, directory_ctx=directory_ctx)
                ):
                    return None
                if shared.name == ".git":
                    board(main)
                board(common)
            else:
                return None

            parts.append((common.path, info.st_dev, info.st_ino))
            stamp(common, "packed-refs")
            is_reftable_common = checkout(common)
            if common.info("reftable") is not None:
                reftable_stamp(common)
            if common.info("worktrees") is not None:
                with directory_ctx(common.path / "worktrees", common) as worktrees:
                    for name in worktrees.names(128):
                        entry_info = worktrees.info(name)
                        if entry_info is None:
                            raise ValueError("worktree entry disappeared")
                        if not stat.S_ISDIR(entry_info.st_mode):
                            if stat.S_ISREG(entry_info.st_mode):
                                continue
                            raise ValueError("unsafe worktree entry")
                        with directory_ctx(worktrees.path / name, worktrees) as directory:
                            parts.append(name)
                            stamp(directory, "gitdir")
                            checkout(directory)
            if not is_reftable_common:
                for ref in sorted(refs):
                    ref_stamp(common, ref)
            return tuple(parts)
    except (OSError, ValueError, NotImplementedError):
        return None
