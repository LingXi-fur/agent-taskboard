"""Concurrent, local task-sheet storage shared by taskboard entry points."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import AtbError, SheetError
from .sheet import Sheet, dump, next_id, validate_task_id


_MAX_SHEET_BYTES = 4 * 1024 * 1024


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_reparse_tag", 0)
        or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    )


def _is_linked(path: Path) -> bool:
    if not isinstance(path, os.PathLike) and not hasattr(path, "lstat"):
        return bool(path.is_symlink())
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or _is_reparse(info)


def _native_path(path: Path) -> Path:
    """Normalize macOS root aliases ``/tmp`` and ``/var`` to ``/private/...``."""
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        head = path.parts[1]
        try:
            if os.readlink(f"/{head}") == f"private/{head}":
                return Path("/private").joinpath(*path.parts[1:])
        except OSError:
            pass
    return path


def prepare_safe_output_path(path: Path) -> Path:
    """Return a normalized output path after rejecting symlink/reparse target or nearest ancestor."""
    normalized = _native_path(Path(path).absolute())
    try:
        target_info = normalized.lstat()
    except FileNotFoundError:
        target_info = None
    if target_info is not None and (
        stat.S_ISLNK(target_info.st_mode)
        or _is_reparse(target_info)
        or not stat.S_ISREG(target_info.st_mode)
    ):
        raise OSError(errno.ELOOP, "refusing to write linked or non-regular target", str(normalized))
    ancestor = normalized.parent
    while True:
        try:
            anc_info = ancestor.lstat()
        except FileNotFoundError:
            parent = ancestor.parent
            if parent == ancestor:
                break
            ancestor = parent
            continue
        if (
            stat.S_ISLNK(anc_info.st_mode)
            or _is_reparse(anc_info)
            or not stat.S_ISDIR(anc_info.st_mode)
        ):
            raise OSError(errno.ELOOP, "refusing to write under linked or non-directory ancestor", str(ancestor))
        break
    return normalized


def _require_plain_dir(path: Path, *, allow_missing: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if allow_missing:
            return
        raise
    if stat.S_ISLNK(info.st_mode) or _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise OSError(errno.ELOOP, "refusing to operate on linked or non-directory path", str(path))


def _read_regular_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read a regular non-linked file atomically with ``O_NOFOLLOW``, ``O_NONBLOCK``, and size cap."""
    limit = _MAX_SHEET_BYTES if max_bytes is None else max_bytes
    before = path.lstat()
    if stat.S_ISLNK(before.st_mode) or _is_reparse(before) or not stat.S_ISREG(before.st_mode):
        raise OSError(errno.ELOOP, "refusing to read non-regular or linked file", str(path))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (
            _is_reparse(info)
            or not stat.S_ISREG(info.st_mode)
            or not os.path.samestat(before, info)
        ):
            raise OSError(errno.ELOOP, "file changed or linked during read", str(path))
        handle = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise OSError(errno.EFBIG, f"file exceeds {limit} bytes", str(path))
    return data


class RevisionConflictError(AtbError):
    """A sheet has changed since the caller read it."""


def sheet_revision(path: Path) -> str:
    """Hash the actual bytes, including any BOM or CRLF, or return '' if absent."""
    try:
        return hashlib.sha256(_read_regular_bytes(path)).hexdigest()
    except FileNotFoundError:
        return ""


def replace_atomic(
    src: str | os.PathLike,
    dst: str | os.PathLike,
    *,
    retries: int = 20,
    delay: float = 0.01,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows sharing errors."""
    if os.name != "nt":
        os.replace(src, dst)
        return
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror not in (5, 32, 33) or attempt + 1 >= max(1, retries):
                raise
            time.sleep(delay)


def _wait_for_lock(deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("directory lock busy")
    time.sleep(min(0.01, remaining))


@contextmanager
def _directory_lock(directory: Path, *, timeout: float | None = None) -> Iterator[None]:
    """Serialize cooperating writers across replacement of the underlying file."""
    # Preserve existing task-sheet waits. Best-effort cache writes opt into
    # one short deadline for the whole batch.
    if os.name == "nt":
        # Windows cannot flock directories. Delete-on-close also releases the
        # exclusive claim if the writer exits unexpectedly.
        lock = directory / ".atb-write.lock"
        deadline = time.monotonic() + (10 if timeout is None else timeout)
        retried_absent_access_denied = False
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY)
                break
            except (FileExistsError, PermissionError) as exc:
                if isinstance(exc, PermissionError):
                    winerror = getattr(exc, "winerror", None)
                    if winerror == 5 and not os.path.lexists(lock):
                        # A STATUS_DELETE_PENDING lock can vanish between
                        # os.open() and lexists(); probe once immediately.
                        if not retried_absent_access_denied:
                            retried_absent_access_denied = True
                            continue
                        raise
                    if winerror not in (5, 32, 33):
                        # Sharing/lock violations and O_TEMPORARY lock contention
                        # can clear. Directory-level access denied cannot.
                        raise
                retried_absent_access_denied = False
                if timeout is None:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
                    continue
                _wait_for_lock(deadline)
    else:
        import fcntl

        lock_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(directory, lock_flags)
    try:
        if os.name != "nt":
            if timeout is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        _wait_for_lock(deadline)
        yield
    finally:
        os.close(fd)


def _lock_root(path: Path) -> Path:
    # Archive, restore, create and update must use the same stable lock.
    if path.parent.name in ("archive", "tasks") and path.parent.parent.name == ".taskboard":
        return path.parent.parent
    return path.parent


def stage_atomic_write_text(
    path: Path, content: str, *, encoding: str = "utf-8", create_parents: bool = True
) -> Path:
    """Write and fsync a sibling temporary file ready for ``replace_atomic``."""
    if create_parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        _require_plain_dir(path.parent)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(temp.name)
    try:
        with temp:
            temp.write(content.encode(encoding))
            temp.flush()
            if os.name != "nt":
                try:
                    existing = path.lstat()
                except FileNotFoundError:
                    existing = None
                if (
                    existing is not None
                    and not stat.S_ISLNK(existing.st_mode)
                    and not _is_reparse(existing)
                    and stat.S_ISREG(existing.st_mode)
                ):
                    os.chmod(tmp, stat.S_IMODE(existing.st_mode))
            os.fsync(temp.fileno())
        return tmp
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(
    path: Path, content: str, *, encoding: str = "utf-8", create_parents: bool = True
) -> None:
    """Durably write a sibling temporary file, then publish it in one replace."""
    tmp = stage_atomic_write_text(
        path, content, encoding=encoding, create_parents=create_parents
    )
    try:
        replace_atomic(tmp, path)  # Close the temporary file first on Windows.
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _write_exclusive(path: Path, data: bytes) -> None:
    """Claim a new file and remove only our own claim on write failure."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o666)
    try:
        try:
            remaining = memoryview(data)
            while remaining:
                written = os.write(fd, remaining)
                if written == 0:
                    raise OSError(errno.EIO, "short write", str(path))
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _sheet_text(path: Path, sheet: Sheet) -> str:
    if validate_task_id(sheet.id) != path.stem:
        raise SheetError(f"task id {sheet.id!r} does not match filename {path.name!r}")
    for dep in sheet.depends:
        validate_task_id(dep)
    return dump(sheet)


def create_task_sheet(
    repo_root: Path,
    factory: Callable[[str], Sheet],
    *,
    prefix: str = "T",
    max_attempts: int = 256,
) -> tuple[Sheet, Path]:
    """Allocate the next unused task ID, retrying races with other creators."""
    board = repo_root / ".taskboard"
    tasks = board / "tasks"
    archive = board / "archive"
    validate_task_id(f"{prefix}001")
    for directory in (board, tasks, archive):
        try:
            _require_plain_dir(directory, allow_missing=True)
        except OSError as exc:
            raise AtbError(f"refusing to operate on symlinked or invalid directory: {directory}") from exc
    tasks.mkdir(parents=True, exist_ok=True)
    for _ in range(max_attempts):
        with _directory_lock(board):
            try:
                _require_plain_dir(board)
                _require_plain_dir(tasks)
                _require_plain_dir(archive, allow_missing=True)
            except OSError as exc:
                raise AtbError(f"refusing to operate on symlinked or invalid board directory: {board}") from exc
            task_id = next_id(tasks, prefix)
            path = tasks / f"{task_id}.md"
            sheet = factory(task_id)
            data = _sheet_text(path, sheet).encode("utf-8")
            # Keep guarding against writers that do not take the board lock.
            if os.path.lexists(archive / path.name):
                continue
            try:
                _write_exclusive(path, data)
            except FileExistsError:
                continue
            return sheet, path
    raise AtbError(f"could not allocate a task id after {max_attempts} attempts")


def update_task_sheet(
    path: Path, sheet: Sheet, *, expected_revision: str | None = None
) -> str:
    """Compare and replace a task sheet, returning the new byte revision."""
    content = _sheet_text(path, sheet)
    root = _lock_root(path)
    try:
        _require_plain_dir(root, allow_missing=True)
        _require_plain_dir(path.parent, allow_missing=True)
        if _is_linked(path):
            raise OSError(errno.ELOOP, "symlinked task path", str(path))
    except OSError as exc:
        raise AtbError(f"refusing to update a symlinked task path: {path}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    with _directory_lock(root):
        try:
            _require_plain_dir(root)
            _require_plain_dir(path.parent)
            if _is_linked(path):
                raise OSError(errno.ELOOP, "symlinked task path", str(path))
        except OSError as exc:
            raise AtbError(f"refusing to update a symlinked task path: {path}") from exc
        if expected_revision is not None and sheet_revision(path) != expected_revision:
            raise RevisionConflictError(f"revision conflict for task {sheet.id}. Reload and retry.")
        atomic_write_text(path, content)
        return hashlib.sha256(content.encode("utf-8")).hexdigest()


def move_sheet_no_overwrite(src: Path, dst: Path) -> None:
    """Move a sheet without ever replacing another writer's destination or following links."""
    lock_root = _lock_root(src)
    _require_plain_dir(lock_root)
    _require_plain_dir(src.parent)
    _require_plain_dir(dst.parent, allow_missing=True)
    with _directory_lock(lock_root):
        _require_plain_dir(lock_root)
        _require_plain_dir(src.parent)
        _require_plain_dir(dst.parent, allow_missing=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        _require_plain_dir(dst.parent)
        # A competing move may have already removed src. Report the occupied
        # destination consistently. The link/exclusive open still guards races.
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst))
        src_info = src.lstat()
        if (
            stat.S_ISLNK(src_info.st_mode)
            or _is_reparse(src_info)
            or not stat.S_ISREG(src_info.st_mode)
        ):
            raise OSError(errno.ELOOP, "refusing to move non-regular or linked sheet", str(src))
        if os.name == "nt":
            _write_exclusive(dst, _read_regular_bytes(src))
        else:
            linked = False
            try:
                if os.link in os.supports_follow_symlinks:
                    os.link(src, dst, follow_symlinks=False)
                else:
                    os.link(src, dst)
                linked = True
            except FileExistsError:
                raise
            except OSError as exc:
                if exc.errno not in (
                    errno.EXDEV, errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EMLINK,
                ):
                    raise
                _write_exclusive(dst, _read_regular_bytes(src))
            if linked:
                dst_info = dst.lstat()
                if (
                    stat.S_ISLNK(dst_info.st_mode)
                    or _is_reparse(dst_info)
                    or not stat.S_ISREG(dst_info.st_mode)
                    or not os.path.samestat(src_info, dst_info)
                ):
                    dst.unlink(missing_ok=True)
                    raise OSError(errno.ELOOP, "source changed or linked during move", str(src))
        # Both paths now contain the complete sheet. If unlink fails, keep
        # both copies and surface the error rather than risk losing the data.
        os.unlink(src)
