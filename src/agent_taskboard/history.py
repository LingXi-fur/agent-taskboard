"""Read-only per-task chronological history (``atb log``)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from itertools import tee
from pathlib import Path
from string import Formatter
from typing import Any, Iterable, Iterator

from . import config, gitops, notes
from .records import run_history
from .errors import AtbError
from .sheet import TASK_ID_RE, Sheet, parse, section_lines

_REWORK_LINE_RE = re.compile(r"^- \[([^\]]+)\]\s*(.*)$")


def _format_local(dt: datetime) -> str:
    try:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return dt.strftime("%Y-%m-%d %H:%M")


def _safe_timestamp(dt: datetime | None, fallback: float = float("inf")) -> float:
    if dt is None:
        return fallback
    try:
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return fallback


def _safe_fromtimestamp_local(ts: float) -> datetime | None:
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    try:
        return dt.astimezone()
    except (ValueError, OverflowError, OSError):
        return dt


def _parse_iso(text: str) -> datetime | None:
    raw = text.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone()
    except (ValueError, OverflowError, OSError):
        return dt


def _iter_commit_list(lines: Iterable[str]) -> Iterator[tuple[str, str, int, str]]:
    """Only the first two nonblank lines of each --name-only block matter."""
    block = []
    for line in lines:
        line = line.removesuffix("\n").removesuffix("\r")
        if line == "__COMMIT__":
            block.clear()
            continue
        if len(block) == 2 or not line.strip():
            continue
        block.append(line)
        if len(block) < 2:
            continue
        meta = block[0].split("\t")
        if len(meta) != 3:
            continue
        full_hash, short_hash, ct_raw = meta
        try:
            commit_ts = int(ct_raw)
        except ValueError:
            continue
        yield full_hash, short_hash, commit_ts, block[1].strip()


def _parse_commit_list(stdout: str) -> list[tuple[str, str, int, str]]:
    return list(_iter_commit_list(stdout.split("\n")))


def _status_paths(fields: Iterable[str]) -> Iterator[tuple[str, str, int, str]]:
    """Git log -z emits a metadata field, then LF and the literal first path."""
    meta = None
    for field in fields:
        if field.startswith("__COMMIT__\n"):
            meta = field.removeprefix("__COMMIT__\n").split("\t")
        elif meta is not None:
            if len(meta) == 3 and meta[2].isascii() and meta[2].isdigit() and field.startswith("\n"):
                yield meta[0], meta[1], int(meta[2]), field[1:]
            meta = None


def _status_sheet(raw: bytes | None) -> Sheet | None:
    if raw is None:
        return None
    try:
        return parse(raw.decode("utf-8"))
    except (AtbError, UnicodeDecodeError):
        return None


def _status_revisions(
    repo_root: Path, task_id: str,
) -> Iterator[tuple[str, str, int, str, Sheet | None]]:
    fields = gitops.log_fields([
        "--follow", "--name-only", "--format=__COMMIT__%n%H%x09%h%x09%ct",
        "--", f".taskboard/tasks/{task_id}.md",
    ], repo_root)
    # Consume the two cursors in lockstep, retaining only the current batch of metadata.
    requests, metadata = tee(_status_paths(fields))
    specs = (f"{sha}:{path}" for sha, _, _, path in requests)
    blobs = gitops.iter_cat_file_frontmatter(specs, cwd=repo_root, max_header_bytes=None)
    for _, raw in blobs:
        revision = next(metadata)
        sheet = _status_sheet(raw)
        del raw  # Release this blob before the next pipe read.
        yield (*revision, sheet)


def _build_status_events(
    task_id: str,
    revisions: Iterable[tuple[str, str, int, str, Sheet | None]],
) -> tuple[list[dict[str, Any]], int, str | None, str | None]:
    events: list[dict[str, Any]] = []
    parse_errors = 0
    discovered_branch: str | None = None
    # Combining --reverse with --follow can omit the newest revision when
    # Git finds a similar sheet. Walk newest first and reverse only the events.
    newer: tuple[str, str, int] | None = None
    confirmed_path = f".taskboard/tasks/{task_id}.md"
    latest_status = None
    for index, (_, short_hash, commit_ts, file_path, sheet) in enumerate(revisions):
        if sheet is not None and sheet.id != task_id and file_path != confirmed_path:
            # --follow can cross into a different task used as a copy source.
            break
        if sheet is None or sheet.id != task_id:
            parse_errors += 1
            continue
        confirmed_path = file_path
        if index == 0:
            # An older readable sheet cannot establish the state of a corrupt tip.
            latest_status = sheet.status
        if sheet.branch and not discovered_branch:
            discovered_branch = sheet.branch

        if newer and sheet.status != newer[0]:
            status, sha, timestamp = newer
            dt = _safe_fromtimestamp_local(timestamp)
            if dt is not None:
                time_local = _format_local(dt)
                events.append({
                    "kind": "status",
                    "_sort_ts": float(timestamp),
                    "_order": 0,
                    "timestamp": dt.isoformat(),
                    "time_local": time_local,
                    "commit": sha,
                    "from": sheet.status,
                    "to": status,
                    "text": f"{time_local}  {sha}  {sheet.status} → {status}",
                })
        newer = sheet.status, short_hash, commit_ts

    events.reverse()
    return events, parse_errors, discovered_branch, latest_status


def _status_events(
    repo_root: Path, task_id: str
) -> tuple[list[dict[str, Any]], int, str | None, str | None]:
    try:
        return _build_status_events(task_id, _status_revisions(repo_root, task_id))
    except (OSError, gitops.GitError):
        return [], 0, None, None


def _batch_status_events(
    repo_root: Path, task_ids: list[str]
) -> dict[str, tuple[list[dict[str, Any]], int, str | None, str | None]]:
    """Collect status history for many tasks in 2 Git calls (log + cat-file --batch).

    Tasks that experienced renames, copies, deletions, or typechanges under
    ``.taskboard/tasks`` are omitted so the caller falls back to single-task
    ``--follow`` scanning for exact parity.
    """
    wanted = set(task_ids)
    if not wanted:
        return {}
    path_to_id = {f".taskboard/tasks/{tid}.md": tid for tid in wanted}
    entries: list[tuple[str, str, str, int, str]] = []
    fallback_ids: set[str] = set()
    added_commits: list[str] = []
    seen_added_commits: set[str] = set()
    try:
        fields = iter(
            gitops.log_fields(
                [
                    "--full-history", "--name-status", "-M", "--no-relative",
                    "--format=__COMMIT__%n%H%x09%h%x09%ct",
                    "--", ".taskboard/tasks",
                ],
                repo_root,
            )
        )
        meta: tuple[str, str, int] | None = None
        for field in fields:
            stripped = field.lstrip("\n")
            if stripped.startswith("__COMMIT__\n"):
                parts = stripped.split("\n", 1)[1].split("\t")
                if len(parts) == 3:
                    try:
                        meta = (parts[0], parts[1], int(parts[2]))
                    except ValueError:
                        meta = None
                else:
                    meta = None
                continue
            if meta is None or not stripped:
                continue
            code = stripped[0]
            if code in ("R", "C"):
                old_path = next(fields, None)
                new_path = next(fields, None)
                for path in (old_path, new_path):
                    tid = path_to_id.get(path or "")
                    if tid is not None:
                        fallback_ids.add(tid)
                continue
            file_path = next(fields, None)
            tid = path_to_id.get(file_path or "")
            if tid is None:
                continue
            if code not in ("A", "M"):
                fallback_ids.add(tid)
            elif tid not in fallback_ids:
                if code == "A" and meta[0] not in seen_added_commits:
                    seen_added_commits.add(meta[0])
                    added_commits.append(meta[0])
                entries.append((tid, meta[0], meta[1], meta[2], file_path or ""))

        if added_commits:
            # A rename/copy from outside .taskboard/tasks/ appears as 'A' under the
            # pathspec above; one batched diff-tree without pathspec catches those.
            dt_proc = gitops._run(
                [
                    "diff-tree", "--stdin", "-r", "--root", "--no-commit-id",
                    "--name-status", "-M", "--no-relative", "-z",
                ],
                cwd=repo_root,
                stdin="\n".join(added_commits) + "\n",
                raw=True,
            )
            dt_tokens = iter(
                tok.decode("utf-8", errors="surrogateescape")
                for tok in dt_proc.stdout.split(b"\x00")
            )
            for tok in dt_tokens:
                if not tok:
                    continue
                if tok[0] in ("R", "C"):
                    _old = next(dt_tokens, None)
                    new_p = next(dt_tokens, None)
                    tid = path_to_id.get(new_p or "")
                    if tid is not None:
                        fallback_ids.add(tid)
                else:
                    next(dt_tokens, None)

        eligible = wanted - fallback_ids
        kept = [row for row in entries if row[0] in eligible]
        per_task: dict[str, list[tuple[str, str, int, str, Sheet | None]]] = {
            tid: [] for tid in eligible
        }
        if kept:
            specs = (f"{sha}:{path}" for _tid, sha, _short, _ts, path in kept)
            blobs = gitops.iter_cat_file_frontmatter(specs, cwd=repo_root, max_header_bytes=None)
            for row, (_spec, raw) in zip(kept, blobs, strict=True):
                tid, sha, short, ts, path = row
                sheet = _status_sheet(raw)
                del raw
                per_task[tid].append((sha, short, ts, path, sheet))
        return {
            tid: _build_status_events(tid, per_task[tid])
            for tid in eligible
        }
    except (OSError, gitops.GitError, ValueError):
        return {}


def _test_events(
    repo_root: Path, task_id: str, *, verbose: bool, lang: str = "zh"
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for rec in run_history(repo_root, task_id):
        dt = _parse_iso(str(rec.get("timestamp", "")))
        if dt is None:
            continue
        time_local = _format_local(dt)
        exit_code = rec.get("exit_code")
        duration = rec.get("duration")
        dur_f: float | None = None
        if not isinstance(duration, bool) and isinstance(duration, (int, float)):
            try:
                cand_f = float(duration)
            except OverflowError:
                cand_f = None
            if cand_f is not None and cand_f == cand_f and abs(cand_f) < float("inf"):
                dur_f = cand_f
        dur_text = (
            (f" ({dur_f:.1f}s)" if lang == "en" else f"（{dur_f:.1f}s）")
            if dur_f is not None
            else ""
        )
        raw_output = str(rec.get("output", ""))
        tail = raw_output.rstrip("\n").splitlines()[-5:] if raw_output.strip() else []
        event: dict[str, Any] = {
            "kind": "test",
            "_sort_ts": _safe_timestamp(dt, 0.0),
            "_order": 1,
            "timestamp": dt.isoformat(),
            "time_local": time_local,
            "exit_code": exit_code,
            "duration": duration,
            "text": f"{time_local}  test exit {exit_code}{dur_text}" if lang == "en" else f"{time_local}  测试 exit {exit_code}{dur_text}",
        }
        if verbose:
            event["output_tail"] = tail
        events.append(event)
    return events


# Require a marked task reference on single-parent commits. A plain sheet
# maintenance subject such as "add T002" is not evidence of integration.
_ISSUE_SEP = r"(?:\s*[/,;]\s*|\s+)"
_MARKED_ID = (
    rf"(?:#\d+{_ISSUE_SEP}({TASK_ID_RE.pattern})"
    rf"|({TASK_ID_RE.pattern})(?:{_ISSUE_SEP}#\d+)?)"
)
_PAREN_ID = re.compile(rf"(?<![\w-])\(\s*{_MARKED_ID}\s*\)")
_BRACKET_ID = re.compile(rf"(?<![\w-])\[\s*{_MARKED_ID}\s*\](?=[:\s]|$)")
_SUMMARY_ID = re.compile(rf"(?<![\w-])\(\s*({TASK_ID_RE.pattern}):(?=[^)]*\))")
_SCOPE_ID = re.compile(rf"^[A-Za-z][A-Za-z0-9_-]*\(({TASK_ID_RE.pattern})\)!?:\s")
_SQUASH_PREFIX = re.compile(
    rf"""^(?:squash|merge)\s+(?:branch\s+)?['"]?({TASK_ID_RE.pattern})['"]?(?=[:\s]|$)""",
    re.IGNORECASE,
)
_MERGED_BRANCH = re.compile(
    r"""^Merge\s+(?:pull request #\d+ from [^/\s]+/(\S+)"""
    r"""|(?:(?:remote-tracking )?branch\s+)?(?:['"]([^'"]+)['"]|([^\s:'"\[(]+)))""",
    re.IGNORECASE,
)


def _integration_task(subject: str, merge: bool, known: set[str], owners: dict[str, str | None]) -> str | None:
    references = re.sub(r"\s+into\s+\S+$", "", subject) if merge else subject
    match = _MERGED_BRANCH.match(references) if merge else None
    branch = (match[1] or match[2] or match[3]) if match else None
    # A branch name can contain punctuation. Only scan the remaining message
    # for annotations, and never treat "pull" or "remote-tracking" as an ID.
    notes = references[match.end():].lstrip() if match else references
    markers = {first or second for pattern in (_PAREN_ID, _BRACKET_ID)
               for first, second in pattern.findall(notes)}
    markers.update(_SUMMARY_ID.findall(notes))
    if scope := _SCOPE_ID.match(notes):
        markers.add(scope[1])
    if not merge and (prefix := _SQUASH_PREFIX.match(references)):
        markers.add(prefix[1])
    ids = known.intersection(markers)
    if ids:
        return ids.pop() if len(ids) == 1 else None
    return owners.get(branch) if branch else None


def target_merges(
    root: Path, cfg: config.Config, sheets: list[Sheet], *, branches: dict | None = None,
) -> dict[str, tuple[str, str]]:
    """Newest first-parent merge or explicit squash reference per task, in one pass."""
    from . import checks

    owners: dict[str, str | None] = {}
    known = {item.id for item in sheets}
    templates: dict[str, str | None] = {}
    for item in sheets:
        if item.branch:
            owners[item.branch] = None if item.branch in owners else item.id

    # Compare rendered subjects literally. A template with just a constant
    # or title provides no reliable task identity.
    template = cfg.merge_message.split("\n", 1)[0]
    try:
        fields = list(Formatter().parse(template))
    except ValueError:
        fields = []
    if any(name not in (None, "id", "branch", "title") or spec or conversion
           for _, name, spec, conversion in fields):
        fields = []
    names = {name for _, name, _, _ in fields}
    for item in sheets:
        if "id" not in names and not (
            "branch" in names and item.branch and owners[item.branch] == item.id
        ):
            continue
        subject = template.format(id=item.id, branch=item.branch, title=item.title)
        templates[subject] = None if subject in templates else item.id

    if not known:
        return {}
    result = {}
    try:
        # Export already has a branch snapshot. Standalone readers enumerate once.
        target_tip = checks.resolve_target_for_readiness(cfg.target, root, branches=branches)
        if not target_tip:
            return {}
        for line in gitops.log_lines([
            "--first-parent", "--format=%H%x09%cI%x09%P%x09%s", target_tip, "--",
        ], root):
            parts = line.split("\t", 3)
            if len(parts) != 4:
                continue
            sha, stamp, parents, subject = parts
            if subject in templates:
                tid = templates[subject]
            else:
                tid = _integration_task(subject, " " in parents, known, owners)
            if tid:
                result.setdefault(tid, (sha, stamp))
    except (OSError, gitops.GitError):
        return {}
    return result


_MERGE_SUBJECT_PREFIX_RE = re.compile(r"(?i)^merge\b")


def _subject_mentions_merge(
    subject: str, task_id: str, branch: str | None
) -> bool:
    if branch:
        if re.search(
            rf"(?<![\w/.-]){re.escape(branch)}(?![\w/.-])", subject
        ):
            return True
    if re.search(rf"\({re.escape(task_id)}:", subject):
        return True
    return False


def collect_batch_merge_events(
    repo_root: Path,
    cfg: config.Config,
    task_specs: Iterable[tuple[str, str | None]],
    *,
    lang: str = "zh",
) -> dict[str, list[dict[str, Any]]]:
    """Collect chronological merge events for multiple tasks in ONE target log pass."""
    specs = list(task_specs)
    results: dict[str, list[dict[str, Any]]] = {tid: [] for tid, _ in specs}
    if not specs:
        return results
    try:
        targets = gitops.local_branch_candidates(cfg.target, allow_full_ref=True)
        if not targets:
            return results
        task_candidates: dict[str, tuple[str, ...]] = {}
        lookup: list[str] = list(targets)
        for _tid, branch in specs:
            if branch and branch not in task_candidates:
                cands = gitops.local_branch_candidates(branch, allow_full_ref=False)
                task_candidates[branch] = cands
                lookup.extend(cands)
        refs = gitops.local_branch_refs(lookup, cwd=repo_root)
        target_ref = gitops.unique_branch_ref(targets, refs)
        if not target_ref:
            return results

        by_parent: dict[str, list[int]] = {}
        matchers: list[tuple[str, str | None, re.Pattern[str] | None, re.Pattern[str]]] = []
        seen_per_task: dict[str, set[str]] = {tid: set() for tid, _ in specs}
        for idx, (tid, branch) in enumerate(specs):
            branch_tip = None
            if branch:
                task_ref = gitops.unique_branch_ref(task_candidates.get(branch, ()), refs)
                branch_tip = task_ref[1] if task_ref else None
            if branch_tip is not None:
                by_parent.setdefault(branch_tip, []).append(idx)
            branch_re = (
                re.compile(rf"(?<![\w/.-]){re.escape(branch)}(?![\w/.-])")
                if branch
                else None
            )
            task_re = re.compile(rf"\({re.escape(tid)}:")
            matchers.append((tid, branch, branch_re, task_re))

        for line in gitops.log_lines([
            "--reverse", "--format=%H%x09%h%x09%ct%x09%P%x09%s", target_ref[1], "--",
        ], repo_root):
            parts = line.split("\t", 4)
            if len(parts) != 5:
                continue
            full_hash, short_hash, ct_raw, parents_str, subject = parts
            parents = parents_str.split()
            is_merge_commit = len(parents) >= 2
            msg_eligible = is_merge_commit or bool(_MERGE_SUBJECT_PREFIX_RE.match(subject))

            matched_indices: set[int] = set()
            if is_merge_commit and by_parent:
                for parent in parents[1:]:
                    if parent in by_parent:
                        matched_indices.update(by_parent[parent])
            if msg_eligible:
                for idx, (tid, _branch, branch_re, task_re) in enumerate(matchers):
                    if idx in matched_indices or full_hash in seen_per_task[tid]:
                        continue
                    if (branch_re is not None and branch_re.search(subject)) or task_re.search(subject):
                        matched_indices.add(idx)
            if not matched_indices:
                continue
            try:
                commit_ts = int(ct_raw)
            except ValueError:
                continue
            dt = _safe_fromtimestamp_local(commit_ts)
            if dt is None:
                continue
            time_local = _format_local(dt)
            text = (
                f"{time_local}  merged ({short_hash})"
                if lang == "en"
                else f"{time_local}  已合并（{short_hash}）"
            )
            iso_stamp = dt.isoformat()
            sort_ts = float(commit_ts)
            for idx in sorted(matched_indices):
                tid, branch, _, _ = matchers[idx]
                if full_hash in seen_per_task[tid]:
                    continue
                seen_per_task[tid].add(full_hash)
                results[tid].append({
                    "kind": "merge",
                    "_sort_ts": sort_ts,
                    "_order": 3,
                    "timestamp": iso_stamp,
                    "time_local": time_local,
                    "commit": short_hash,
                    "branch": branch,
                    "text": text,
                })
    except (OSError, gitops.GitError):
        return {tid: [] for tid, _ in specs}
    return results


def _merge_events(
    repo_root: Path, cfg: config.Config, task_id: str, branch: str | None, *, lang: str = "zh"
) -> list[dict[str, Any]]:
    return collect_batch_merge_events(
        repo_root, cfg, [(task_id, branch)], lang=lang,
    ).get(task_id, [])


def _rework_events(
    sheet: Sheet, *, lang: str = "zh",
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    events: list[dict[str, Any]] = []
    notes: list[dict[str, str]] = []
    for line in section_lines(sheet.body, "rework"):
        match = _REWORK_LINE_RE.match(line.strip())
        if not match:
            continue
        raw_ts, first_line = match.group(1), match.group(2).strip()
        if raw_ts.strip().lower() in ("", "x"):
            continue  # Markdown checkboxes are not timestamped rework notes.
        dt = _parse_iso(raw_ts)
        time_local = _format_local(dt) if dt is not None else raw_ts
        sort_ts = _safe_timestamp(dt)
        notes.append({
            "timestamp": raw_ts,
            "time_local": time_local,
            "summary": first_line,
        })
        events.append({
            "kind": "rework",
            "_sort_ts": sort_ts,
            "_order": 2,
            "timestamp": dt.isoformat() if dt is not None else raw_ts,
            "time_local": time_local,
            "summary": first_line,
            "text": f"{time_local}  Rework: {first_line}" if lang == "en" else f"{time_local}  返工：{first_line}",
        })
    return events, notes


def _note_events(repo_root: Path, task_id: str, *, lang: str = "zh") -> list[dict[str, Any]]:
    """Per-task notes as timeline events (kind ``note``)."""
    events: list[dict[str, Any]] = []
    for record in notes.load_notes(repo_root, task_id):
        dt = _parse_iso(record["timestamp"])
        time_local = _format_local(dt) if dt is not None else record["timestamp"]
        sort_ts = _safe_timestamp(dt)
        first_line = record["text"].splitlines()[0] if record["text"] else ""
        by = record.get("by") or "—"
        events.append({
            "kind": "note",
            "_sort_ts": sort_ts,
            "_order": 1,
            "timestamp": dt.isoformat() if dt is not None else record["timestamp"],
            "time_local": time_local,
            "by": by,
            "note": record["text"],
            "text": f"{time_local}  note ({by}): {first_line}" if lang == "en" else f"{time_local}  备注（{by}）：{first_line}",
        })
    return events


def rework_count(sheet: Sheet) -> int:
    """Number of rework notes recorded in the sheet body."""
    _events, notes = _rework_events(sheet)
    return len(notes)


def _collect_local_task_parts(
    repo_root: Path,
    sheet: Sheet,
    *,
    verbose: bool = False,
    lang: str = "zh",
    prefetched_status: tuple[list[dict[str, Any]], int, str | None, str | None] | None = None,
) -> tuple[list[dict[str, Any]], int, str | None, list[dict[str, str]]]:
    """Collect non-merge task history pieces and effective branch for ``sheet``."""
    import stat

    if prefetched_status is not None:
        raw_evts, parse_errors, hist_branch, last_committed_status = prefetched_status
        status_evts = list(raw_evts)
    else:
        status_evts, parse_errors, hist_branch, last_committed_status = _status_events(
            repo_root, sheet.id
        )
    if last_committed_status is not None and sheet.status != last_committed_status:
        sheet_path = repo_root / ".taskboard" / "tasks" / f"{sheet.id}.md"
        mtime: float | None = None
        try:
            info = sheet_path.lstat()
            if (
                not stat.S_ISLNK(info.st_mode)
                and stat.S_ISREG(info.st_mode)
                and not getattr(info, "st_reparse_tag", 0)
                and not (getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
            ):
                mtime = info.st_mtime
        except OSError:
            mtime = None
        if mtime is None:
            mtime = datetime.now(timezone.utc).timestamp()
        dt = _safe_fromtimestamp_local(mtime) or datetime.now(timezone.utc)
        time_local = _format_local(dt)
        status_evts.append({
            "kind": "status",
            "_sort_ts": float(mtime),
            "_order": 0,
            "timestamp": dt.isoformat(),
            "time_local": time_local,
            "commit": "uncommitted",
            "from": last_committed_status,
            "to": sheet.status,
            "text": f"{time_local}  uncommitted  {last_committed_status} → {sheet.status}",
        })
    branch = sheet.branch or hist_branch
    test_evts = _test_events(repo_root, sheet.id, verbose=verbose, lang=lang)
    rework_evts, rework_notes = _rework_events(sheet, lang=lang)
    note_evts = _note_events(repo_root, sheet.id, lang=lang)
    return status_evts + test_evts + note_evts + rework_evts, parse_errors, branch, rework_notes


def _assemble_task_history(
    sheet: Sheet,
    local_evts: list[dict[str, Any]],
    merge_evts: list[dict[str, Any]],
    *,
    branch: str | None,
    rework_notes: list[dict[str, str]],
    parse_errors: int,
) -> dict[str, Any]:
    combined = local_evts + merge_evts
    combined.sort(key=lambda item: (item["_sort_ts"], item["_order"]))

    clean_events: list[dict[str, Any]] = []
    for item in combined:
        cleaned = {k: v for k, v in item.items() if not k.startswith("_")}
        clean_events.append(cleaned)

    return {
        "id": sheet.id,
        "title": sheet.title,
        "status": sheet.status,
        "branch": branch or "",
        "events": clean_events,
        "rework_count": len(rework_notes),
        "rework_notes": rework_notes,
        "parse_errors": parse_errors,
    }


def collect_task_history(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    verbose: bool = False,
    lang: str = "zh",
    merge_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect chronological history events for ``sheet`` without writing anything."""
    local_evts, parse_errors, branch, rework_notes = _collect_local_task_parts(
        repo_root, sheet, verbose=verbose, lang=lang,
    )
    merge_evts = (
        list(merge_events)
        if merge_events is not None
        else _merge_events(repo_root, cfg, sheet.id, branch, lang=lang)
    )
    return _assemble_task_history(
        sheet,
        local_evts,
        merge_evts,
        branch=branch,
        rework_notes=rework_notes,
        parse_errors=parse_errors,
    )


def collect_tasks_history(
    repo_root: Path,
    cfg: config.Config,
    sheets: list[Sheet],
    *,
    verbose: bool = False,
    lang: str = "zh",
    skip_errors: bool = False,
) -> dict[str, dict[str, Any]]:
    """Collect history for multiple tasks sharing ONE status-log and ONE merge-log scan."""
    prefetched_map = (
        _batch_status_events(repo_root, [sheet.id for sheet in sheets])
        if len(sheets) >= 2
        else {}
    )
    collected_parts: list[tuple[Sheet, list[dict[str, Any]], int, str | None, list[dict[str, str]]]] = []
    for sheet in sheets:
        try:
            local_evts, parse_errors, branch, rework_notes = _collect_local_task_parts(
                repo_root,
                sheet,
                verbose=verbose,
                lang=lang,
                prefetched_status=prefetched_map.get(sheet.id),
            )
        except (AtbError, OSError):
            if skip_errors:
                continue
            raise
        collected_parts.append((sheet, local_evts, parse_errors, branch, rework_notes))

    merge_map = collect_batch_merge_events(
        repo_root,
        cfg,
        [(sheet.id, branch) for sheet, _evts, _errs, branch, _notes in collected_parts],
        lang=lang,
    )
    return {
        sheet.id: _assemble_task_history(
            sheet,
            local_evts,
            merge_map.get(sheet.id, []),
            branch=branch,
            rework_notes=rework_notes,
            parse_errors=parse_errors,
        )
        for sheet, local_evts, parse_errors, branch, rework_notes in collected_parts
    }


def render_task_history(payload: dict[str, Any], *, verbose: bool = False, lang: str = "zh") -> str:
    """Render chronological task history lines."""
    lines: list[str] = [
        f"{payload['id']} {payload['title']} [{payload['status']}]"
    ]
    events = payload["events"]
    if not events:
        lines.append("(no history)" if lang == "en" else "(无历史事件)")
    else:
        for event in events:
            lines.append(event["text"])
            if event.get("kind") == "note":
                for extra in event.get("note", "").splitlines()[1:]:
                    lines.append(f"    {extra}")
            if verbose and event["kind"] == "test":
                for out_line in event.get("output_tail", []):
                    lines.append(f"    {out_line}")

    lines.append(f"Rework notes: {payload['rework_count']}" if lang == "en" else f"返工记录：{payload['rework_count']} 条")
    if payload["parse_errors"] > 0:
        lines.append(f"Skipped unreadable revisions: {payload['parse_errors']}" if lang == "en" else f"跳过无法解析的历史版本：{payload['parse_errors']} 个")
    return "\n".join(lines)
