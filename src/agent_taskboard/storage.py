"""Concurrent, local task-sheet storage shared by taskboard entry points."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import AtbError, SheetError
from .sheet import Sheet, dump, next_id, validate_task_id


class RevisionConflictError(AtbError):
    """A sheet has changed since the caller read it."""


def sheet_revision(path: Path) -> str:
    """Hash the actual bytes, including any BOM or CRLF, or return '' if absent."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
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

        fd = os.open(directory, os.O_RDONLY)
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


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Durably write a sibling temporary file, then publish it in one replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(temp.name)
    try:
        with temp:
            temp.write(content.encode(encoding))
            temp.flush()
            if os.name != "nt" and path.is_file() and not path.is_symlink():
                os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
            os.fsync(temp.fileno())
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
        if directory.is_symlink():
            raise AtbError(f"refusing to operate on symlinked directory: {directory}")
    tasks.mkdir(parents=True, exist_ok=True)
    for _ in range(max_attempts):
        with _directory_lock(board):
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
    if root.is_symlink() or path.parent.is_symlink() or path.is_symlink():
        raise AtbError(f"refusing to update a symlinked task path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _directory_lock(root):
        if expected_revision is not None and sheet_revision(path) != expected_revision:
            raise RevisionConflictError(f"revision conflict for task {sheet.id}. Reload and retry.")
        atomic_write_text(path, content)
        return hashlib.sha256(content.encode("utf-8")).hexdigest()


def move_sheet_no_overwrite(src: Path, dst: Path) -> None:
    """Move a sheet without ever replacing another writer's destination."""
    with _directory_lock(_lock_root(src)):
        dst.parent.mkdir(parents=True, exist_ok=True)
        # A competing move may have already removed src. Report the occupied
        # destination consistently. The link/exclusive open still guards races.
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst))
        if os.name == "nt":
            _write_exclusive(dst, src.read_bytes())
        else:
            try:
                os.link(src, dst)
            except FileExistsError:
                raise
            except OSError as exc:
                if exc.errno not in (
                    errno.EXDEV, errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EMLINK,
                ):
                    raise
                _write_exclusive(dst, src.read_bytes())
        # Both paths now contain the complete sheet. If unlink fails, keep
        # both copies and surface the error rather than risk losing the data.
        os.unlink(src)
