"""Daily multi-agent standup digest (``atb standup``).

Pure Python 3.11+ standard library and strictly read-only: aggregates shipped
work, merge-ready reviews, blocked reviews, active/stale in-progress work,
dispatchable queue items, and cross-task conflicts into a crisp terminal or
copy-pasteable Markdown standup digest.
"""

from __future__ import annotations

import functools
import json
import os
import re
import stat
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import checks, config, gitops, notes, render, stale
from .errors import AtbError
from .sheet import Sheet, load_archived_statuses, scan_markdown, validate_task_id

_REL_SPEC_RE = re.compile(r"^\s*(\d+)\s*([mhdwMHDW])\s*$")
_SUPPORTED_FORMATS = ("text", "markdown")


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _normalize_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        try:
            return _normalize_utc(value)
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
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


def _format_idle(seconds: int | None) -> str:
    if seconds is None:
        return ""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def parse_since(
    spec: str | None = None, *, now: datetime | None = None
) -> tuple[datetime, str]:
    """Parse ``--since`` (``24h``/``3d``/``30m``/``YYYY-MM-DD``/ISO) into ``(utc_dt, normalized_spec)``."""
    now_dt = _normalize_utc(now) if now is not None else datetime.now(timezone.utc)
    raw = (spec or "24h").strip()
    if not raw:
        raw = "24h"

    match = _REL_SPEC_RE.fullmatch(raw)
    if match:
        unit = match.group(2).lower()
        try:
            amount = int(match.group(1))
            if amount <= 0:
                raise AtbError(f"invalid --since {raw!r}: duration must be positive")
            unit_arg = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[unit]
            return now_dt - timedelta(**{unit_arg: amount}), f"{amount}{unit}"
        except (ValueError, OverflowError, OSError) as exc:
            raise AtbError(
                f"invalid --since {raw!r}: duration out of range"
            ) from exc

    parsed = _parse_iso_utc(raw)
    if parsed is not None:
        return parsed, raw

    raise AtbError(
        f"invalid --since {raw!r}: expected duration (e.g. 12h, 24h, 3d), "
        "YYYY-MM-DD, or ISO-8601 timestamp"
    )


def _last_note_for(note_dir: Path | None, task_id: str) -> dict[str, str] | None:
    if note_dir is None:
        return None
    try:
        return notes.latest_note(note_dir / f"{validate_task_id(task_id)}.jsonl")
    except (AtbError, OSError):
        return None


def _done_event(rec: Any) -> datetime | None:
    if not isinstance(rec, dict):
        return None
    status = rec.get("to") or rec.get("status") or rec.get("event") or rec.get("kind") or rec.get("type")
    if status == "done":
        return _parse_iso_utc(rec.get("timestamp") or rec.get("at") or rec.get("ts"))
    return None


# Timestamp-led history entries only, optionally with a list marker or commit ID.
_DONE_LINE = re.compile(
    r"\s*(?:[-*+]\s+)?(?P<bracket>\[)?"
    r"(?P<stamp>\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?)"
    r"(?(bracket)\])\s+(?:[0-9a-f]{7,64}\s+)?"
    r"(?:(?:todo|doing|review|rework|dropped)\s*(?:->|→|\bto\b)|status\s*[:=])\s*done\s*",
    re.I,
)


def _sheet_transitions(item: Sheet) -> Iterator[datetime]:
    history = item.extra.get("history", [])
    if isinstance(history, list):
        for record in history:
            if stamp := _done_event(record):
                yield stamp
    for line in scan_markdown(item.body):
        if not line.fenced and (match := _DONE_LINE.fullmatch(line.text)):
            if stamp := _parse_iso_utc(match["stamp"]):
                yield stamp


_MAX_EVENT_LINE = 1024 * 1024
_MAX_EVENTS_BYTES = 16 * 1024 * 1024


def _done_activity_map(repo_root: Path) -> dict[str, datetime]:
    """Read latest done transition per task ID from ``.taskboard/events.jsonl`` if present."""
    events_path = Path(repo_root) / ".taskboard" / "events.jsonl"
    result: dict[str, datetime] = {}
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    try:
        parent_info = events_path.parent.lstat()
        if (
            stat.S_ISLNK(parent_info.st_mode)
            or not stat.S_ISDIR(parent_info.st_mode)
            or getattr(parent_info, "st_reparse_tag", 0)
            or (getattr(parent_info, "st_file_attributes", 0) & reparse_flag)
        ):
            return result
        file_info = events_path.lstat()
        if (
            stat.S_ISLNK(file_info.st_mode)
            or not stat.S_ISREG(file_info.st_mode)
            or getattr(file_info, "st_reparse_tag", 0)
            or (getattr(file_info, "st_file_attributes", 0) & reparse_flag)
            or file_info.st_nlink != 1
        ):
            return result
    except OSError:
        return result
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(events_path, flags)
    except OSError:
        return result
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_reparse_tag", 0)
            or (getattr(info, "st_file_attributes", 0) & reparse_flag)
            or info.st_nlink != 1
            or not os.path.samestat(file_info, info)
        ):
            os.close(fd)
            return result
        truncated_head = info.st_size > _MAX_EVENTS_BYTES
        if truncated_head:
            # Seek 1 byte before the tail window so an exact newline boundary is preserved.
            os.lseek(fd, info.st_size - _MAX_EVENTS_BYTES - 1, os.SEEK_SET)
            remaining = _MAX_EVENTS_BYTES + 1
        else:
            remaining = info.st_size
        handle = os.fdopen(fd, "rb")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return result
    try:
        with handle:
            if truncated_head:
                while remaining:
                    discard = handle.readline(min(remaining, _MAX_EVENT_LINE))
                    if not discard:
                        return result
                    remaining -= len(discard)
                    if discard.endswith(b"\n"):
                        break
            while remaining:
                raw_line = handle.readline(min(remaining, _MAX_EVENT_LINE + 1))
                if not raw_line:
                    break
                remaining -= len(raw_line)
                if len(raw_line) > _MAX_EVENT_LINE:
                    while remaining and not raw_line.endswith(b"\n"):
                        raw_line = handle.readline(min(remaining, _MAX_EVENT_LINE))
                        if not raw_line:
                            return result
                        remaining -= len(raw_line)
                    continue
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(rec, dict):
                    continue
                tid = rec.get("task") or rec.get("task_id") or rec.get("id")
                ts = _done_event(rec)
                if isinstance(tid, str) and ts is not None:
                    prev = result.get(tid)
                    if prev is None or ts > prev:
                        result[tid] = ts
    except OSError:
        return result
    return result


@gitops.per_worktree()
def _completion_times(
    root: Path, cfg: config.Config, items: list[Sheet], all_sheets: list[Sheet]
) -> dict[str, datetime]:
    """Resolve all shipped times with at most two history passes per board."""
    result = {}
    pending = {}
    for item in items:
        if item.status != "done":
            continue
        stamp = _parse_iso_utc(item.extra.get("done_at")) or _parse_iso_utc(item.extra.get("completed_at"))
        if stamp:
            result[item.id] = stamp
        else:
            pending[item.id] = item
    if not pending:
        return result

    from .stats import _status_history

    events = _done_activity_map(root)
    try:
        transitions, _ = _status_history(root)
    except OSError:
        transitions = {}
    for tid, item in pending.items():
        times = list(_sheet_transitions(item))
        if tid in events:
            times.append(events[tid])
        for ts, _, to in transitions.get(tid, []):
            if to == "done":
                try:
                    times.append(datetime.fromtimestamp(ts, timezone.utc))
                except (ValueError, OverflowError, OSError):
                    continue
        if times:
            result[tid] = max(times)

    missing = pending.keys() - result.keys()
    if not missing:
        return result
    from .history import target_merges

    for tid, (_, raw) in target_merges(root, cfg, all_sheets).items():
        if tid in missing and (stamp := _parse_iso_utc(raw)):
            result[tid] = stamp
    return result


def _sheet_mtime_utc(repo_root: Path, task_id: str) -> datetime | None:
    path = Path(repo_root) / ".taskboard" / "tasks" / f"{task_id}.md"
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    try:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_reparse_tag", 0)
            or (getattr(info, "st_file_attributes", 0) & reparse_flag)
        ):
            return None
        return datetime.fromtimestamp(info.st_mtime, tz=timezone.utc)
    except (OSError, ValueError, OverflowError):
        return None


def _file_activity_ts(
    worktree: Path,
    branch: str,
    repo_root: Path,
    uncommitted_paths: list[str],
    commit_ts: int | None,
) -> float | None:
    latest: float | None = float(commit_ts) if commit_ts is not None else None
    if latest is None:
        try:
            ts = gitops.last_commit_timestamp(branch, cwd=repo_root)
            if ts is not None:
                latest = float(ts)
        except gitops.GitError:
            pass
    for rel in uncommitted_paths[:64]:
        try:
            mtime = (worktree / rel).stat().st_mtime
        except OSError:
            continue
        if latest is None or mtime > latest:
            latest = mtime
    return latest


def _review_blockers(
    item: Sheet, cfg: config.Config, root: Path, *,
    actual: str | gitops.GitError, target: str, tip: str,
    verdict: list[str] | gitops.GitError | None,
    all_paths: list[str], uncommitted: list[str], test_result: str | None,
) -> list[str]:
    denied, outside = checks.classify_violations(all_paths, item.allow, item.deny)
    if verdict is None:
        try:
            if not target:
                raise gitops.GitError("local target branch missing")
            verdict = gitops.merge_tree_conflicts(target, tip, cwd=root)
        except gitops.GitError as exc:
            verdict = exc

    doctor_fails = []
    if isinstance(actual, gitops.GitError):
        doctor_fails.append(f"[active] {item.id} worktree error: {actual}")
    elif actual != item.branch:
        doctor_fails.append(
            f"[active] {item.id} worktree is on {actual!r} instead of {item.branch!r}"
        )

    _, blockers, _ = render.evaluate_readiness(
        task_id=item.id, denied=denied, outside=outside, uncommitted=uncommitted,
        test_result=test_result, target=cfg.target, doctor_fails=doctor_fails,
        target_conflicts=verdict if isinstance(verdict, list) else [],
        target_merge_error=str(verdict) if isinstance(verdict, gitops.GitError) else None,
        lang="en",
    )
    return [b["code"] for b in blockers]


def _reftable_owners(
    candidates: list[tuple[Path, str, str, checks.CheckoutIdentity]],
    target: tuple[str, str],
    targets: tuple[str, ...],
    root: Path,
) -> dict[str, Path]:
    """Check all linked HEADs, branch tips and the target in one batch."""
    if not candidates:
        return {}

    def enumerate_owners() -> dict[str, Path]:
        owners = {}
        names = [*targets, *(branch for _, branch, _, _ in candidates)]
        refs = gitops.local_branch_refs(names, cwd=root, worktrees=owners)
        if gitops.unique_branch_ref(targets, refs) != target:
            return {}
        return {
            branch: owners[branch] for _, branch, tip, _ in candidates
            if refs.get(branch) == (branch, tip) and owners.get(branch) is not None
        }

    # Only enumeration can also prove the alternate full-ref name is absent.
    if targets != (target[0],):
        return enumerate_owners()
    heads = []
    refs = []
    for worktree, branch, _, initial in candidates:
        # Git's worktrees/<id>/HEAD syntax addresses other linked checkouts
        # from the first one, including when two branches have the same tip.
        if worktree == candidates[0][0]:
            heads.append("HEAD")
        elif initial.gitdir == initial.common:
            heads.append("main-worktree/HEAD")
        elif initial.gitdir.parent == initial.common / "worktrees":
            heads.append(f"worktrees/{initial.gitdir.name}/HEAD")
        else:
            return {}
        refs.append(f"refs/heads/{branch}")
    # --symbolic-full-name affects only subsequent arguments.
    args = ["rev-parse", *heads, *refs, f"refs/heads/{target[0]}", "--symbolic-full-name", *heads]
    try:
        with gitops.per_worktree():
            output = gitops._run(args, cwd=candidates[0][0]).stdout.removesuffix("\n").split("\n")
    except (gitops.GitError, OSError):
        # A single deleted or renamed ref invalidates the entire rev-parse.
        return enumerate_owners()
    n = len(heads)
    if len(output) != 1 + 3 * n:
        return enumerate_owners()
    if output[2 * n] != target[1]:
        return {}
    live_heads, live_refs, owners = output[:n], output[n:2 * n], output[2 * n + 1:]
    return {
        branch: path for i, (path, branch, tip, _) in enumerate(candidates)
        if live_heads[i] == live_refs[i] == tip and owners[i] == refs[i]
    }


def collect_standup(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    since: str | None = None,
    agent: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a structured daily standup digest payload (strictly read-only)."""
    root = Path(repo_root)
    now_dt = _normalize_utc(now) if now is not None else datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    since_dt, since_spec = parse_since(since, now=now_dt)

    agent_filter = agent.strip() if isinstance(agent, str) and agent.strip() else None
    active_ids = {s.id for s in sheets}
    archived_done = {
        tid
        for tid, st in load_archived_statuses(root).items()
        if st == "done" and tid not in active_ids
    }
    done_ids = {s.id for s in sheets if s.status == "done"} | archived_done

    filtered = [
        s for s in sheets if agent_filter is None or s.agent == agent_filter
    ]

    from .cli import _branch_snapshot

    active_sheets = [s for s in filtered if s.status in checks.ACTIVE_STATUSES]
    has_reviews = any(s.status == "review" for s in active_sheets)
    common = None
    try:
        common = config._checkout_info(root)[1] if has_reviews else None
        branches = _branch_snapshot(
            cfg, root, ahead_behind=True, count_local_target=bool(common and (common / "reftable").is_dir()),
        ) if active_sheets else {}
    except (gitops.GitError, OSError):
        branches = None
    if branches is None:
        # Retain the distinction between a missing ref and a failed enumeration.
        entries = {}
        names = {s.branch for s in active_sheets}
        if not cfg.target.startswith("refs/heads/"):
            names.add(cfg.target)
        for name in names:
            if name:
                try:
                    entries[name] = {"tip": gitops.rev_parse(f"refs/heads/{name}", cwd=root)}
                except (gitops.GitError, OSError):
                    continue
    else:
        entries = branches
    target_ref = None
    try:
        if branches is not None and not has_reviews:
            target_tip = checks.snapshot_target_tip(cfg.target, branches, root)
        else:
            if branches is None and cfg.target.startswith("refs/heads/"):
                names = gitops.local_branch_candidates(cfg.target, allow_full_ref=True)
                target_ref = gitops.unique_branch_ref(names, gitops.local_branch_refs(names, cwd=root))
            else:
                target_ref = checks.resolve_snapshot_local_branch(cfg.target, entries, root)
            target_tip = target_ref[1] if target_ref else ""
    except (gitops.GitError, OSError):
        target_tip = ""
    target_failed = not target_tip
    note_dir = (cfg.repo_root if cfg.repo_root.is_absolute() else root) / ".taskboard" / "notes"
    live = {}
    review_tips = set()
    for item in active_sheets:
        if item.status == "review" and item.branch and item.branch not in entries and branches is not None:
            ref = checks.resolve_snapshot_local_branch(item.branch, branches, root, allow_full_ref=False)
            if ref:
                entries[item.branch] = dict(branches[ref[0]], canonical_branch=ref[0])
        if item.branch and item.branch in entries:
            worktree = checks.resolve_worktree(cfg, item)
            if worktree.exists():
                live[item.id] = worktree
                if item.status == "review":
                    review_tips.add(entries[item.branch]["tip"])

    target_merges = {}
    if target_tip and review_tips:
        pairs = [(target_tip, tip) for tip in sorted(review_tips)]
        try:
            target_merges = gitops.merge_tree_pairs(pairs, root)
        except (gitops.GitError, OSError):
            pass  # Retry individually so one failed probe cannot hide other reviews.

    changes: dict[str, tuple[list[str], list[str]]] = {}
    changed_files = functools.cache(gitops.changed_files)
    status = functools.cache(gitops.uncommitted_entries_and_branch)
    count = functools.cache(gitops.rev_list_count)

    event_ts_by_id = _completion_times(root, cfg, filtered, sheets)

    shipped: list[dict[str, Any]] = []
    ready: list[dict[str, Any]] = []
    candidates = []
    blocked: list[dict[str, Any]] = []
    in_progress: list[dict[str, Any]] = []
    up_next: list[dict[str, Any]] = []
    waiting_on_deps = 0

    for item in filtered:
        if item.status == "done":
            done_dt = (
                event_ts_by_id.get(item.id)
                or _sheet_mtime_utc(root, item.id)
                or _parse_iso_utc(item.created)
            )
            if done_dt is not None and since_dt <= done_dt <= now_dt:
                shipped.append(
                    {
                        "id": item.id,
                        "title": item.title,
                        "agent": item.agent,
                        "status": item.status,
                        "branch": item.branch or "",
                        "finished_at": _format_utc(done_dt),
                    }
                )
            continue

        if item.status == "todo":
            missing_deps = [d for d in item.depends if d not in done_ids]
            if not missing_deps:
                up_next.append(
                    {
                        "id": item.id,
                        "title": item.title,
                        "agent": item.agent,
                        "depends": list(item.depends),
                    }
                )
            else:
                waiting_on_deps += 1
            continue

        if item.status not in checks.ACTIVE_STATUSES:
            continue

        last_note = _last_note_for(note_dir, item.id)
        branch_entry = entries.get(item.branch) if item.branch else None
        evidence = checks.evaluate_test_evidence(
            root, cfg, item, current_head=branch_entry["tip"] if branch_entry else None,
            head_resolved=branches is not None,
        )
        test_result = checks.test_status(evidence)
        worktree = live.get(item.id)
        identity = {
            "id": item.id, "title": item.title, "agent": item.agent,
            "branch": item.branch or "",
        }

        ahead = dirty_count = 0
        is_stale = False
        stale_reason = ""
        idle_seconds: int | None = None
        if item.status == "review" and target_failed:
            blocked.append({**identity, "blockers": ["git_error"], "last_note": last_note})
            continue
        if item.status == "review" and worktree is None:
            _, blockers, _ = render.evaluate_readiness(
                task_id=item.id,
                test_result=test_result,
                missing_reason="no branch set" if not item.branch else "branch or worktree missing",
                lang="en",
            )
            blocked.append(
                {
                    **identity,
                    "blockers": [b["code"] for b in blockers] or ["missing_branch"],
                    "last_note": last_note,
                }
            )
            continue

        if worktree is not None and branch_entry is not None:
            try:
                tip = branch_entry["tip"]
                ahead, behind = checks.snapshot_counts(branch_entry, target_tip, item.base, root, count)
                initial = checks.checkout_identity(worktree, root) if item.status == "review" else None
                dirty_entries, actual, live_tip = status(worktree)
                uncommitted_paths = [p for _, paths in dirty_entries for p in paths]
                dirty_count = len(uncommitted_paths)
                # Only a verified ancestor has an empty three-dot diff.
                committed = changed_files(target_tip or item.base, tip, cwd=root) if ahead else []
                changes[item.id] = (committed, uncommitted_paths)
                all_paths = list(dict.fromkeys(committed + uncommitted_paths))

                if item.status == "review":
                    canonical = branch_entry.get("canonical_branch", item.branch)
                    if actual == canonical and live_tip == tip:
                        actual = item.branch
                    elif isinstance(actual, str):
                        actual = gitops.GitError("worktree HEAD differs from the task branch or tip")
                    codes = _review_blockers(
                        item, cfg, root, actual=actual, target=target_tip, tip=tip,
                        verdict=target_merges.get((target_tip, tip)),
                        all_paths=all_paths, uncommitted=uncommitted_paths, test_result=test_result,
                    )
                    if codes:
                        blocked.append({**identity, "blockers": codes, "last_note": last_note})
                    else:
                        candidates.append((worktree, canonical, tip, initial, {
                            **identity, "ahead": ahead, "behind": behind,
                            "files_changed": len(all_paths), "last_note": last_note,
                        }))
                    continue

                activity = _file_activity_ts(
                    worktree,
                    item.branch,
                    root,
                    uncommitted_paths,
                    commit_ts=branch_entry.get("committer_time"),
                )
                if activity is not None:
                    idle_seconds = max(0, int(now_ts - activity))
                stale_info = stale.stale_fields(
                    item,
                    cfg,
                    root,
                    file_ts=activity,
                    session_info=None,
                    ahead=ahead,
                    test_result=test_result,
                    all_paths=all_paths,
                    uncommitted_paths=uncommitted_paths,
                    now=now_ts,
                )
                is_stale = bool(stale_info.get("stale"))
                stale_reason = str(stale_info.get("stale_reason") or "")
            except (gitops.GitError, OSError):
                if item.status == "review":
                    blocked.append({**identity, "blockers": ["git_error"], "last_note": last_note})
                    continue

        in_progress.append(
            {
                "id": item.id,
                "title": item.title,
                "agent": item.agent,
                "status": item.status,
                "branch": item.branch or "",
                "ahead": ahead,
                "dirty": dirty_count,
                "stale": is_stale,
                "stale_reason": stale_reason,
                "idle_seconds": idle_seconds,
                "last_note": last_note,
            }
        )

    conflict_info = (
        checks.compute_conflicts(
            active_sheets,
            cfg,
            root,
            branches=branches,
            changes=changes,
            target_tip=(None if target_failed else target_tip),
            target_error=(f"cannot resolve target branch {cfg.target!r}" if target_failed else None),
        )
        if active_sheets
        else {"conflicts": [], "drift": []}
    )
    # No candidate is final until later tasks and all conflict probes finish.
    tables = [(path, name, tip, initial) for path, name, tip, initial, _ in candidates
              if initial is not None and initial.head_branch is None
              and checks.checkout_identity(path, root) == initial]
    targets = gitops.local_branch_candidates(cfg.target, allow_full_ref=True)
    owners = _reftable_owners(tables, target_ref, targets, root) if tables and target_ref else {}
    if candidates and target_ref and not tables and targets != (target_ref[0],):
        # Files: check the other spelling once for the entire digest. A case
        # alias needs Git to confirm it still resolves to the same branch.
        if common is None or target_ref[0] not in targets:
            if gitops.unique_branch_ref(targets, gitops.local_branch_refs(targets, cwd=root)) != target_ref:
                target_ref = None
        else:
            alternate = targets[1] if targets[0] == target_ref[0] else targets[0]
            if (checks.local_ref_oid(common, alternate) is not None
                    or (common / "refs/heads" / alternate).is_file()):  # symbolic loose ref
                target_ref = None
    for path, name, tip, initial, row in candidates:
        valid = False
        if initial and target_ref:
            if initial.head_branch is None:
                valid = checks.checkout_still_matches(
                    path, root, name, initial, worktrees=owners, allow_git=False,
                )
            elif checks.checkout_still_matches(path, root, name, initial, allow_git=False):
                valid = checks.local_tips_match(initial.common, (name, tip), target_ref)
                if valid is None:
                    refs = gitops.local_branch_refs([name, *targets], cwd=root)
                    valid = refs.get(name) == (name, tip) and gitops.unique_branch_ref(targets, refs) == target_ref
        if valid:
            ready.append(row)
        else:
            identity = {key: row[key] for key in ("id", "title", "agent", "branch", "last_note")}
            blocked.append({**identity, "blockers": ["doctor_fail"]})
    conflict_count = len(conflict_info.get("conflicts") or []) + len(
        conflict_info.get("drift") or []
    )
    stale_count = sum(1 for item in in_progress if item.get("stale"))

    return {
        "window": {
            "since_spec": since_spec,
            "since_iso": _format_utc(since_dt),
            "generated_at": _format_utc(now_dt),
            "agent_filter": agent_filter,
        },
        "summary": {
            "shipped": len(shipped),
            "ready": len(ready),
            "blocked": len(blocked),
            "in_progress": len(in_progress),
            "stale": stale_count,
            "up_next": len(up_next),
            "conflicts": conflict_count,
            "total_active": len(active_sheets),
        },
        "shipped": shipped,
        "ready": ready,
        "blocked": blocked,
        "in_progress": in_progress,
        "up_next": up_next,
        "waiting_on_deps": waiting_on_deps,
        "conflicts": conflict_info,
    }


def render_standup(
    payload: dict[str, Any], *, lang: str = "en", fmt: str = "text"
) -> str:
    """Render a standup digest payload as terminal ``text`` or copy-ready ``markdown``."""
    fmt_clean = str(fmt).strip().lower()
    if fmt_clean not in _SUPPORTED_FORMATS:
        raise AtbError(f"unsupported standup format {fmt!r}: expected 'text' or 'markdown'")

    zh = str(lang).lower().startswith("zh")
    window = payload.get("window") or {}
    summary = payload.get("summary") or {}
    since_spec = window.get("since_spec") or "24h"
    agent_filter = window.get("agent_filter")

    shipped = list(payload.get("shipped") or [])
    ready = list(payload.get("ready") or [])
    blocked = list(payload.get("blocked") or [])
    in_progress = list(payload.get("in_progress") or [])
    up_next = list(payload.get("up_next") or [])
    waiting_deps = int(payload.get("waiting_on_deps") or 0)
    conflicts_box = payload.get("conflicts") or {}
    real_conflicts = list(conflicts_box.get("conflicts") or [])
    drift_items = list(conflicts_box.get("drift") or [])

    if fmt_clean == "markdown":
        scope_note = (
            f" · agent: `{agent_filter}`" if agent_filter else ""
        )
        title = (
            f"## 每日 Agent 进展简报（最近 `{since_spec}`{scope_note}）"
            if zh
            else f"## Daily Agent Standup (`{since_spec}`{scope_note})"
        )
        summary_line = (
            f"- 概览：已交付 **{summary.get('shipped', 0)}** · 待合并就绪 **{summary.get('ready', 0)}**"
            f" · 阻塞 **{summary.get('blocked', 0)}** · 进行中 **{summary.get('in_progress', 0)}**"
            f"（卡住 **{summary.get('stale', 0)}**） · 冲突 **{summary.get('conflicts', 0)}**"
            if zh
            else f"- Summary: **{summary.get('shipped', 0)}** shipped · **{summary.get('ready', 0)}** ready"
            f" · **{summary.get('blocked', 0)}** blocked · **{summary.get('in_progress', 0)}** in progress"
            f" (**{summary.get('stale', 0)}** stale) · **{summary.get('conflicts', 0)}** conflicts"
        )
        lines = [title, "", summary_line]

        def _add_section(heading_en: str, heading_zh: str, bullets: list[str]) -> None:
            if not bullets:
                return
            lines.append("")
            lines.append(f"### {heading_zh if zh else heading_en}")
            lines.extend(bullets)

        _add_section(
            "Shipped",
            "已交付",
            [
                f"- `{item['id']}` {item['title']} (`@{item['agent']}`)"
                for item in shipped
            ],
        )
        _add_section(
            "Ready to Merge",
            "已就绪（可合并）",
            [
                f"- `{item['id']}` {item['title']} (`@{item['agent']}`, `{item['branch']}`, +{item['ahead']} commits, {item['files_changed']} files)"
                for item in ready
            ],
        )
        _add_section(
            "Blocked / Needs Attention",
            "阻塞与冲突告警",
            [
                f"- `{item['id']}` {item['title']} (`@{item['agent']}`) — blockers: `{', '.join(item.get('blockers') or [])}`"
                for item in blocked
            ]
            + [
                f"- Conflict `{c['a']}` ↔ `{c['b']}` ({', '.join(c.get('files') or [])})"
                for c in real_conflicts
            ]
            + [
                f"- Target drift `{d['task']}` ({', '.join(d.get('files') or [])})"
                for d in drift_items
            ],
        )
        prog_bullets: list[str] = []
        for item in in_progress:
            tags: list[str] = []
            if item.get("status") == "rework":
                tags.append("rework")
            if item.get("stale"):
                reason = item.get("stale_reason") or f"idle {_format_idle(item.get('idle_seconds'))}"
                tags.append(f"STALE: {reason}")
            if item.get("dirty"):
                tags.append(f"dirty:{item['dirty']}")
            tag_str = f" [{', '.join(tags)}]" if tags else ""
            note_obj = item.get("last_note")
            note_str = f" — _{note_obj['text'].splitlines()[0][:80]}_" if note_obj and note_obj.get("text") else ""
            prog_bullets.append(
                f"- `{item['id']}` {item['title']} (`@{item['agent']}`){tag_str}{note_str}"
            )
        _add_section("In Progress", "进行中", prog_bullets)
        _add_section(
            "Up Next (Dispatchable)",
            "待派发（无阻塞依赖）",
            [
                f"- `{item['id']}` {item['title']} (`@{item['agent']}`)"
                for item in up_next
            ],
        )
        if not any((shipped, ready, blocked, real_conflicts, drift_items, in_progress, up_next)):
            lines.append("")
            lines.append(
                "当前时间窗口内暂无任务动态。"
                if zh
                else "No task activity in this window."
            )
        elif waiting_deps:
            lines.append("")
            lines.append(
                f"_另有 {waiting_deps} 个 `todo` 任务正在等待前置依赖完成。_"
                if zh
                else f"_{waiting_deps} additional `todo` task(s) waiting on dependencies._"
            )
        return "\n".join(lines)

    # Plain terminal text rendering
    _ansi_escape_re = re.compile(
        r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"
        r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|\Z)"
        r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
        r"|\x1b[ -/]*[0-~]",
        re.DOTALL,
    )
    _bidi_ctrl_re = re.compile(r"[\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

    def _one_line(value: Any) -> str:
        raw = _ansi_escape_re.sub("", str(value or ""))
        for sep in ("\r\n", "\r", "\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\u2028", "\u2029"):
            raw = raw.replace(sep, " ")
        raw = _bidi_ctrl_re.sub("", raw)
        return "".join(ch for ch in raw if ch.isprintable()).strip()

    clean_agent = _one_line(agent_filter) if agent_filter else ""
    clean_since = _one_line(since_spec)
    scope_txt = f" [@{clean_agent}]" if clean_agent else ""
    header = (
        f"每日 Agent 进展简报（最近 {clean_since}）{scope_txt}"
        if zh
        else f"Daily Agent Standup ({clean_since}){scope_txt}"
    )
    kpi_line = (
        f"已交付:{summary.get('shipped', 0)}  可合并:{summary.get('ready', 0)}  "
        f"阻塞:{summary.get('blocked', 0)}  进行中:{summary.get('in_progress', 0)}  "
        f"卡住:{summary.get('stale', 0)}  冲突:{summary.get('conflicts', 0)}"
        if zh
        else f"shipped:{summary.get('shipped', 0)}  ready:{summary.get('ready', 0)}  "
        f"blocked:{summary.get('blocked', 0)}  in-progress:{summary.get('in_progress', 0)}  "
        f"stale:{summary.get('stale', 0)}  conflicts:{summary.get('conflicts', 0)}"
    )
    out = [header, kpi_line]

    _blocker_zh = {
        "missing_branch": "分支缺失",
        "scope_violation": "范围越界",
        "uncommitted": "未提交改动",
        "behind_target": "落后于目标分支",
        "merge_conflict": "合并冲突",
        "test_not_passed": "测试未通过",
        "test_failed": "测试未通过",
        "test_missing": "缺少测试记录",
        "doctor_fail": "环境检查失败",
        "git_error": "Git 检查错误",
        "pending_overlap": "未提交文件重叠",
        "task_conflict": "跨任务冲突",
        "unmet_depends": "前置依赖未完成",
        "dirty_worktree": "工作树有未提交改动",
    }
    _status_zh = {
        "todo": "待办",
        "doing": "进行中",
        "review": "待审查",
        "rework": "返工",
        "done": "已完成",
        "dropped": "已废弃",
    }

    def _fmt_blocker(code: Any) -> str:
        text = _one_line(code)
        return _blocker_zh.get(text, text) if zh else text

    def _add_txt_section(title_en: str, title_zh: str, rows: list[str]) -> None:
        if not rows:
            return
        out.append("")
        out.append(f"{title_zh if zh else title_en}:")
        out.extend(f"  {row}" for row in rows)

    done_tag = "[已完成]" if zh else "[done]  "
    ready_tag = "[就绪]  " if zh else "[ready] "
    block_tag = "[阻塞]  " if zh else "[block] "
    conf_tag = "[冲突]  " if zh else "[conf]  "
    drift_tag = "[漂移]  " if zh else "[drift] "
    todo_tag = "[待办]  " if zh else "[todo]  "

    _add_txt_section(
        "Shipped",
        "已交付",
        [f"{done_tag} {_one_line(i['id'])} @{_one_line(i['agent'])}  {_one_line(i['title'])}" for i in shipped],
    )
    _add_txt_section(
        "Ready to merge",
        "已就绪（可合并）",
        [
            (
                f"{ready_tag} {_one_line(i['id'])} @{_one_line(i['agent'])}  {_one_line(i['title'])}"
                f"  (+{i['ahead']}, {i['files_changed']} {'个文件' if zh else 'files'})"
            )
            for i in ready
        ],
    )
    _add_txt_section(
        "Blocked / Conflicts",
        "阻塞与冲突",
        [
            f"{block_tag} {_one_line(i['id'])} @{_one_line(i['agent'])}  {_one_line(i['title'])}  ({', '.join(_fmt_blocker(b) for b in (i.get('blockers') or []))})"
            for i in blocked
        ]
        + [
            f"{conf_tag} {_one_line(c['a'])} <-> {_one_line(c['b'])}  ({', '.join(_one_line(f) for f in (c.get('files') or []))})"
            for c in real_conflicts
        ]
        + [
            f"{drift_tag} {_one_line(d['task'])}  ({', '.join(_one_line(f) for f in (d.get('files') or []))})"
            for d in drift_items
        ],
    )
    prog_rows: list[str] = []
    for i in in_progress:
        extra: list[str] = []
        if i.get("stale"):
            reason = _one_line(i.get("stale_reason") or _format_idle(i.get("idle_seconds")))
            extra.append(f"卡住:{reason}" if zh else f"STALE:{reason}")
        if i.get("dirty"):
            extra.append(f"未提交={i['dirty']}" if zh else f"dirty={i['dirty']}")
        suffix = f"  [{', '.join(extra)}]" if extra else ""
        raw_st = _one_line(i.get("status") or "")
        st_label = _status_zh.get(raw_st, raw_st) if zh else f"{raw_st:<6}"
        prog_rows.append(
            f"[{st_label}] {_one_line(i['id'])} @{_one_line(i['agent'])}  {_one_line(i['title'])}{suffix}"
        )
    _add_txt_section("In progress", "进行中", prog_rows)
    _add_txt_section(
        "Up next",
        "待派发",
        [f"{todo_tag} {_one_line(i['id'])} @{_one_line(i['agent'])}  {_one_line(i['title'])}" for i in up_next],
    )
    if waiting_deps:
        out.append("")
        out.append(
            f"（另有 {waiting_deps} 个 todo 任务等待前置依赖）"
            if zh
            else f"({waiting_deps} more todo task(s) waiting on dependencies)"
        )
    return "\n".join(out)
