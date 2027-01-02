"""Safe task archiving (``atb archive``).

Moves finished (``done`` / ``dropped``) task sheets from ``.taskboard/tasks/``
into ``.taskboard/archive/`` so active task directories stay fast and tidy,
while refusing to touch active tasks, tasks with leftover worktrees or local
git branches, or tasks still referenced by any non-finished task's ``depends``.

This module is strictly dry-run by default: files are moved only when
``apply=True``, and it never commits or pushes anything to git.
"""

from __future__ import annotations

import os
import stat
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gitops, sheet as sheet_mod, storage
from .errors import AtbError
from .sheet import Sheet

#: Task statuses eligible for archiving.
ARCHIVABLE_STATUSES: tuple[str, ...] = ("done", "dropped")

#: Strict task-id validation regex (alphanumeric, hyphen, underscore; no dots/separators).
_TASK_ID_RE = sheet_mod.TASK_ID_RE

REASON_LEFTOVER_WORKTREE_OR_BRANCH = (
    "has leftover worktree or branch; run atb gc --apply first"
)
REASON_ACTIVE_DEPENDENCY = "referenced by active dependency"
REASON_KEPT_BY_KEEP_RECENT = "kept by --keep-recent"
REASON_UNKNOWN_BRANCHES = "unable to verify local branches"


def archive_dir(repo_root: Path) -> Path:
    """Return ``<repo_root>/.taskboard/archive``."""
    return Path(repo_root) / ".taskboard" / "archive"


def _tasks_dir(repo_root: Path) -> Path:
    return Path(repo_root) / ".taskboard" / "tasks"


def _validate_task_id(task_id: str) -> str:
    """Validate a task ID against path traversal and unexpected characters."""
    return sheet_mod.validate_task_id(task_id)


def _is_zh(lang: str) -> bool:
    return str(lang).lower().startswith("zh")


def _normalize_utc(dt: datetime) -> datetime:
    """Normalize a ``datetime`` to timezone-aware UTC (naive treated as UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _normalize_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_before_date(value: str) -> datetime:
    """Parse an ISO-8601 date or timestamp string into a UTC-aware ``datetime``."""
    if not isinstance(value, str) or not value.strip():
        raise AtbError("invalid --before date/timestamp: value must not be empty")
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
        return _normalize_utc(parsed)
    except (ValueError, OverflowError, OSError) as exc:
        raise AtbError(
            f"invalid --before date/timestamp {value!r}; expected YYYY-MM-DD or ISO-8601"
        ) from exc


def _parse_created_value(value: Any) -> datetime | None:
    """Parse ``sheet.created`` into a UTC-aware ``datetime``, or ``None``."""
    if isinstance(value, datetime):
        try:
            return _normalize_utc(value)
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
            return _normalize_utc(parsed)
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _find_sheet_path(directory: Path, task_id: str) -> Path | None:
    """Locate ``{task_id}.md`` or a case-insensitive ``.md`` variant inside ``directory``."""
    exact = directory / f"{task_id}.md"
    if os.path.lexists(exact):
        return exact
    try:
        entries = sorted(
            directory.iterdir(),
            key=lambda p: (p.name.lower(), p.suffix != ".md", p.name),
        )
    except OSError:
        return None
    for entry in entries:
        if entry.suffix.lower() == ".md" and entry.stem == task_id:
            return entry
    return None


def _sheet_reference_timestamp(repo_root: Path, sheet: Sheet) -> datetime | None:
    """Return a sheet's reference UTC timestamp (``sheet.created`` or file mtime)."""
    parsed = _parse_created_value(sheet.created)
    if parsed is not None:
        return parsed
    if not isinstance(sheet.id, str) or not _TASK_ID_RE.fullmatch(sheet.id):
        return None
    path = _find_sheet_path(_tasks_dir(repo_root), sheet.id)
    if path is None:
        return None
    try:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or storage._is_reparse(info)
            or not stat.S_ISREG(info.st_mode)
        ):
            return None
        return datetime.fromtimestamp(info.st_mtime, tz=timezone.utc)
    except (OSError, ValueError, OverflowError):
        return None


def _local_branches(repo_root: Path) -> set[str] | None:
    """Distinguish a successful empty snapshot from an unavailable one."""
    return gitops.local_branch_names(cwd=repo_root)


def _check_safe_board_dirs(repo_root: Path, *, require_archive_dir: bool = False) -> tuple[Path, Path, Path]:
    """Validate ``.taskboard``, ``tasks``, and ``archive`` are not symlinks/reparse escaping ``repo_root``."""
    root = Path(repo_root)
    board_dir = root / ".taskboard"
    tasks_dir = _tasks_dir(root)
    arch_dir = archive_dir(root)

    for candidate in (board_dir, tasks_dir, arch_dir):
        try:
            if storage._is_linked(candidate):
                raise AtbError(f"refusing to operate on symlinked directory: {candidate}")
        except OSError as exc:
            raise AtbError(f"cannot inspect taskboard directory {candidate}: {exc}") from exc

    try:
        resolved_repo = root.resolve()
        resolved_board = board_dir.resolve()
        resolved_tasks = tasks_dir.resolve()
        resolved_arch = arch_dir.resolve()
    except (OSError, RuntimeError) as exc:
        raise AtbError(f"cannot resolve taskboard paths: {exc}") from exc

    for resolved in (resolved_board, resolved_tasks, resolved_arch):
        if not resolved.is_relative_to(resolved_repo):
            raise AtbError(f"taskboard directory escapes repository root: {resolved}")

    if require_archive_dir and not arch_dir.is_dir():
        raise AtbError(f"archive directory does not exist: {arch_dir}")

    return resolved_repo, resolved_tasks, resolved_arch


def collect_archive_candidates(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    before: datetime | None = None,
    older_than_days: int | None = None,
    keep_recent: int = 0,
    ids: list[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify task sheets into archivable ``candidates`` and refused ``skipped`` entries.

    This function is strictly read-only and never modifies files on disk.
    """
    root = Path(repo_root)

    if older_than_days is not None:
        if (
            not isinstance(older_than_days, int)
            or isinstance(older_than_days, bool)
            or older_than_days < 0
        ):
            raise AtbError("older_than_days must be a non-negative integer")

    if (
        not isinstance(keep_recent, int)
        or isinstance(keep_recent, bool)
        or keep_recent < 0
    ):
        raise AtbError("keep_recent must be a non-negative integer")

    before_dt: datetime | None = None
    if before is not None:
        if isinstance(before, datetime):
            try:
                before_dt = _normalize_utc(before)
            except (ValueError, OverflowError, OSError) as exc:
                raise AtbError(f"invalid --before timestamp {before!r}: {exc}") from exc
        elif isinstance(before, str):
            before_dt = parse_before_date(before)
        else:
            raise AtbError(
                f"before must be a datetime or ISO date string, got {type(before).__name__}"
            )

    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        try:
            now_dt = _normalize_utc(now)
        except (ValueError, OverflowError, OSError) as exc:
            raise AtbError(f"invalid now timestamp {now!r}: {exc}") from exc
    else:
        raise AtbError(f"now must be a datetime, got {type(now).__name__}")

    older_dt: datetime | None = None
    if older_than_days is not None:
        try:
            older_dt = now_dt - timedelta(days=older_than_days)
        except (OverflowError, ValueError) as exc:
            raise AtbError(
                f"invalid older_than_days {older_than_days!r}: out of range"
            ) from exc

    # Guardrail #3 lookup: any non-archived (non-done/dropped) task's depends.
    active_depended_ids: set[str] = set()
    for sheet in sheets:
        if sheet.status not in ARCHIVABLE_STATUSES:
            active_depended_ids.update(sheet.depends)

    skipped: list[dict[str, Any]] = []
    finished_targets: list[Sheet] = []

    if ids is not None:
        by_id = {sheet.id: sheet for sheet in sheets}
        seen: set[str] = set()
        for raw_id in ids:
            task_id = _validate_task_id(raw_id)
            if task_id in seen:
                continue
            seen.add(task_id)
            sheet = by_id.get(task_id)
            if sheet is None:
                raise AtbError(f"task {task_id!r} not found")
            if sheet.status not in ARCHIVABLE_STATUSES:
                skipped.append(
                    {
                        "id": sheet.id,
                        "status": sheet.status,
                        "reason": (
                            f"status is {sheet.status!r}; "
                            "only done/dropped tasks can be archived"
                        ),
                    }
                )
                continue
            finished_targets.append(sheet)
    else:
        finished_targets = [
            sheet for sheet in sheets if sheet.status in ARCHIVABLE_STATUSES
        ]

    # Resolve reference timestamps and apply optional date filters.
    filtered: list[tuple[Sheet, datetime | None]] = []
    has_date_filter = before_dt is not None or older_dt is not None
    for sheet in finished_targets:
        ref_dt = _sheet_reference_timestamp(root, sheet)
        if has_date_filter:
            if ref_dt is None:
                continue
            if before_dt is not None and not (ref_dt < before_dt):
                continue
            if older_dt is not None and not (ref_dt < older_dt):
                continue
        filtered.append((sheet, ref_dt))

    # Evaluate safety guardrails #2 and #3 on filtered finished sheets.
    local_branches = _local_branches(root) if any(s.branch for s, _ in filtered) else set()
    lower_branches = (
        {name.lower() for name in local_branches} if local_branches is not None else None
    )

    eligible: list[tuple[Sheet, datetime | None]] = []
    for sheet, ref_dt in filtered:
        if not isinstance(sheet.id, str) or not _TASK_ID_RE.fullmatch(sheet.id):
            skipped.append(
                {
                    "id": str(sheet.id),
                    "status": sheet.status,
                    "reason": "invalid task id",
                }
            )
            continue

        worktree_path = checks.resolve_worktree(cfg, sheet, repo_root=root)
        has_worktree = os.path.lexists(worktree_path)
        if sheet.branch and local_branches is None:
            skipped.append(
                {"id": sheet.id, "status": sheet.status, "reason": REASON_UNKNOWN_BRANCHES}
            )
            continue
        has_branch = bool(
            sheet.branch
            and gitops.branch_in_snapshot(
                sheet.branch, local_branches, root, _lower=lower_branches
            )[0]
        )
        if has_worktree or has_branch:
            skipped.append(
                {
                    "id": sheet.id,
                    "status": sheet.status,
                    "reason": REASON_LEFTOVER_WORKTREE_OR_BRANCH,
                }
            )
            continue

        if sheet.id in active_depended_ids:
            skipped.append(
                {
                    "id": sheet.id,
                    "status": sheet.status,
                    "reason": REASON_ACTIVE_DEPENDENCY,
                }
            )
            continue

        eligible.append((sheet, ref_dt))

    # Apply --keep-recent on eligible finished sheets (newest first by timestamp then ID).
    kept_ids: set[str] = set()
    if keep_recent > 0 and eligible:
        min_dt = datetime.min.replace(tzinfo=timezone.utc)
        ranked = sorted(
            eligible,
            key=lambda pair: (
                pair[1] is not None,
                pair[1] if pair[1] is not None else min_dt,
                pair[0].id,
            ),
            reverse=True,
        )
        kept_ids = {sheet.id for sheet, _ in ranked[:keep_recent]}

    tasks_dir = _tasks_dir(root)
    arch_dir = archive_dir(root)
    candidates: list[dict[str, Any]] = []
    for sheet, ref_dt in eligible:
        if sheet.id in kept_ids:
            skipped.append(
                {
                    "id": sheet.id,
                    "status": sheet.status,
                    "reason": REASON_KEPT_BY_KEEP_RECENT,
                }
            )
            continue
        source_path = _find_sheet_path(tasks_dir, sheet.id) or (tasks_dir / f"{sheet.id}.md")
        candidates.append(
            {
                "id": sheet.id,
                "status": sheet.status,
                "title": sheet.title,
                "agent": sheet.agent,
                "source": str(source_path),
                "destination": str(arch_dir / f"{sheet.id}.md"),
                "created": _format_utc(ref_dt),
            }
        )

    return {
        "candidates": candidates,
        "skipped": skipped,
    }


def apply_archive(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    before: datetime | None = None,
    older_than_days: int | None = None,
    keep_recent: int = 0,
    ids: list[str] | None = None,
    apply: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Preview or apply archiving of eligible finished task sheets.

    Dry-run by default (``apply=False``): never creates directories or moves
    files unless ``apply=True``. Never commits or pushes to git.
    """
    root = Path(repo_root)
    plan = collect_archive_candidates(
        root,
        cfg,
        sheets,
        before=before,
        older_than_days=older_than_days,
        keep_recent=keep_recent,
        ids=ids,
        now=now,
    )
    candidates = plan["candidates"]
    skipped = plan["skipped"]

    if not apply:
        return {
            "applied": False,
            "moved": [],
            "candidates": candidates,
            "skipped": skipped,
            "errors": [],
        }

    moved: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    if candidates:
        _resolved_repo, resolved_tasks, resolved_arch = _check_safe_board_dirs(root)
        arch_dir = archive_dir(root)
        if arch_dir.exists() and not arch_dir.is_dir():
            raise AtbError(f"archive path exists and is not a directory: {arch_dir}")
        arch_dir.mkdir(parents=True, exist_ok=True)
        try:
            resolved_arch = arch_dir.resolve()
        except (OSError, RuntimeError) as exc:
            raise AtbError(f"cannot resolve archive directory {arch_dir}: {exc}") from exc

        for item in candidates:
            task_id = item["id"]
            src = Path(item["source"])
            dst = Path(item["destination"])

            try:
                src_bad = storage._is_linked(src) or not src.is_file()
            except OSError as exc:
                errors.append({"id": task_id, "error": str(exc)})
                continue
            if src_bad:
                errors.append(
                    {"id": task_id, "error": f"source task sheet not found: {src}"}
                )
                continue
            try:
                if not src.resolve().is_relative_to(resolved_tasks):
                    errors.append(
                        {"id": task_id, "error": f"source escapes tasks directory: {src}"}
                    )
                    continue
            except (OSError, RuntimeError) as exc:
                errors.append({"id": task_id, "error": str(exc)})
                continue

            existing_dst = _find_sheet_path(arch_dir, task_id)
            if os.path.lexists(dst) or existing_dst is not None:
                errors.append(
                    {
                        "id": task_id,
                        "error": f"archive destination already exists: {existing_dst or dst}",
                    }
                )
                continue

            try:
                dst_parent_resolved = dst.parent.resolve()
            except (OSError, RuntimeError) as exc:
                errors.append({"id": task_id, "error": str(exc)})
                continue
            if dst_parent_resolved != resolved_arch:
                errors.append(
                    {
                        "id": task_id,
                        "error": f"destination escapes archive directory: {dst}",
                    }
                )
                continue

            try:
                storage.move_sheet_no_overwrite(src, dst)
            except OSError as exc:
                errors.append({"id": task_id, "error": str(exc)})
                continue
            moved.append(dict(item))

    return {
        "applied": True,
        "moved": moved,
        "candidates": candidates,
        "skipped": skipped,
        "errors": errors,
    }


def list_archived(repo_root: Path) -> list[dict[str, Any]]:
    """Return parsed metadata for task sheets stored in ``.taskboard/archive/*.md``."""
    root = Path(repo_root)
    board_dir = root / ".taskboard"
    arch_dir = archive_dir(root)
    try:
        if storage._is_linked(board_dir) or storage._is_linked(arch_dir) or not arch_dir.is_dir():
            return []
        resolved_repo = root.resolve()
        resolved_arch = arch_dir.resolve()
        entries = sorted(
            (p for p in arch_dir.iterdir() if p.suffix.lower() == ".md"),
            key=lambda p: (p.name.casefold(), p.suffix != ".md", p.name),
        )
    except (OSError, RuntimeError):
        return []
    if not resolved_arch.is_relative_to(resolved_repo):
        return []

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for path in entries:
        try:
            if storage._is_linked(path) or not path.is_file():
                continue
            if not path.resolve().is_relative_to(resolved_arch):
                continue
            raw_bytes = storage._read_regular_bytes(path)
            sheet = sheet_mod.parse(raw_bytes.decode("utf-8"))
        except (AtbError, UnicodeDecodeError, OSError, RuntimeError, RecursionError):
            continue
        if sheet.id != path.stem or sheet.id in seen_ids:
            continue
        seen_ids.add(sheet.id)

        parsed_created = _parse_created_value(sheet.created)
        if parsed_created is not None:
            created_value: str | None = _format_utc(parsed_created)
        elif isinstance(sheet.created, str) and sheet.created.strip():
            created_value = sheet.created
        else:
            created_value = None

        items.append(
            {
                "id": sheet.id,
                "status": sheet.status,
                "agent": sheet.agent,
                "title": sheet.title,
                "created": created_value,
                "path": str(path),
            }
        )
    return items


def restore_archived(repo_root: Path, task_id: str) -> dict[str, Any]:
    """Restore an archived task sheet from ``.taskboard/archive/`` to ``.taskboard/tasks/``."""
    validated_id = _validate_task_id(task_id)
    root = Path(repo_root)
    _resolved_repo, resolved_tasks, resolved_arch = _check_safe_board_dirs(root)

    arch_dir = archive_dir(root)
    tasks_dir = _tasks_dir(root)
    src = _find_sheet_path(arch_dir, validated_id) or (arch_dir / f"{validated_id}.md")
    dst = tasks_dir / f"{validated_id}.md"

    try:
        if storage._is_linked(src) or not src.is_file():
            raise AtbError(f"archived task {validated_id!r} not found")
        resolved_src = src.resolve()
    except (OSError, RuntimeError) as exc:
        raise AtbError(f"cannot access archived task {validated_id!r}: {exc}") from exc
    if not resolved_src.is_relative_to(resolved_arch):
        raise AtbError(f"archived task {validated_id!r} not found")

    existing_active = _find_sheet_path(tasks_dir, validated_id)
    if os.path.lexists(dst) or existing_active is not None:
        raise AtbError(
            f"cannot restore {validated_id!r}: active task sheet already exists at {existing_active or dst}"
        )

    if tasks_dir.exists() and not tasks_dir.is_dir():
        raise AtbError(f"tasks path exists and is not a directory: {tasks_dir}")
    tasks_dir.mkdir(parents=True, exist_ok=True)
    try:
        dst_parent_resolved = dst.parent.resolve()
    except (OSError, RuntimeError) as exc:
        raise AtbError(f"cannot resolve tasks directory {tasks_dir}: {exc}") from exc
    if dst_parent_resolved != resolved_tasks:
        raise AtbError(f"destination escapes tasks directory: {dst}")

    try:
        storage.move_sheet_no_overwrite(src, dst)
    except OSError as exc:
        raise AtbError(f"failed to restore {validated_id!r}: {exc}") from exc

    return {
        "id": validated_id,
        "source": str(src),
        "destination": str(dst),
        "restored": True,
    }


def render_archive(result: dict[str, Any], *, lang: str = "en") -> str:
    """Render a crisp human-readable summary of ``apply_archive`` results."""
    zh = _is_zh(lang)
    applied = bool(result.get("applied"))
    candidates = list(result.get("candidates") or [])
    moved = list(result.get("moved") or [])
    skipped = list(result.get("skipped") or [])
    errors = list(result.get("errors") or [])

    if not candidates and not moved and not skipped and not errors:
        return (
            "没有可归档的任务（未找到符合条件的 done/dropped 任务）"
            if zh
            else "nothing to archive (no eligible done/dropped tasks found)"
        )

    lines: list[str] = []
    if applied:
        if zh:
            lines.append(
                f"已归档 {len(moved)} 个任务（跳过 {len(skipped)} 个，错误 {len(errors)} 个）"
            )
        else:
            lines.append(
                f"Archived {len(moved)} task(s) ({len(skipped)} skipped, {len(errors)} error(s))"
            )
        for item in moved:
            title = item.get("title") or ""
            agent = f" @{item['agent']}" if item.get("agent") else ""
            lines.append(
                f"  [moved]   {item['id']} [{item['status']}]{agent} {title} "
                f"-> .taskboard/archive/{item['id']}.md"
            )
    else:
        if zh:
            lines.append(
                f"归档预览（dry-run）：{len(candidates)} 个待归档，{len(skipped)} 个跳过"
            )
        else:
            lines.append(
                f"Archive preview (dry-run): {len(candidates)} candidate(s), {len(skipped)} skipped"
            )
        for item in candidates:
            title = item.get("title") or ""
            agent = f" @{item['agent']}" if item.get("agent") else ""
            created = item.get("created") or ""
            date_suffix = f" ({created[:10]})" if created else ""
            lines.append(
                f"  [archive] {item['id']} [{item['status']}]{agent} {title}{date_suffix}"
            )

    for item in skipped:
        lines.append(
            f"  [skip]    {item['id']} [{item['status']}] {item['reason']}"
        )

    for item in errors:
        lines.append(f"  [error]   {item['id']}: {item['error']}")

    if applied:
        if moved:
            lines.append(
                "任务单已在本地移动；确认后请自行提交（atb archive 不会自动 commit 或 push）"
                if zh
                else "sheets moved locally; commit when ready (atb archive never commits or pushes)"
            )
    else:
        if candidates:
            lines.append(
                "仅预览（dry-run）；追加 --apply 将符合条件的任务单移动到 .taskboard/archive/"
                if zh
                else "dry-run only; re-run with --apply to move eligible sheets into .taskboard/archive/"
            )
        else:
            lines.append(
                "仅预览（dry-run）；没有符合条件的任务可归档"
                if zh
                else "dry-run only; no eligible tasks to archive"
            )

    return "\n".join(lines)


def render_archived_list(items: list[dict[str, Any]], *, lang: str = "en") -> str:
    """Render a crisp table/list of archived task sheets."""
    zh = _is_zh(lang)
    if not items:
        return (
            "暂无已归档的任务单（.taskboard/archive/ 为空）"
            if zh
            else "no archived tasks (.taskboard/archive/ is empty)"
        )
    header = (
        f"已归档任务（共 {len(items)} 个）："
        if zh
        else f"Archived tasks ({len(items)}):"
    )
    lines = [header]
    for item in items:
        agent = item.get("agent") or "-"
        created = item.get("created") or "-"
        date_str = created[:10] if len(created) >= 10 else created
        lines.append(
            f"  {item['id']}\t[{item['status']}]\t{agent}\t{date_str}\t{item.get('title', '')}"
        )
    return "\n".join(lines)
