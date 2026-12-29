"""Read-only per-task chronological history (``atb log``)."""

from __future__ import annotations

import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from string import Formatter
from typing import Any

from . import config, gitops, notes
from .records import run_history
from .errors import AtbError
from .sheet import TASK_ID_RE, Sheet, parse, section_lines

_REWORK_LINE_RE = re.compile(r"^- \[([^\]]+)\]\s*(.*)$")


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=gitops.git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _format_local(dt: datetime) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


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
    return dt.astimezone()


def _parse_commit_list(stdout: str) -> list[tuple[str, str, int, str]]:
    """Parse ``git log --follow --name-only --format=__COMMIT__%n%H%t%h%t%ct``."""
    entries: list[tuple[str, str, int, str]] = []
    blocks = stdout.split("__COMMIT__\n")
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip()]
        if len(lines) < 2:
            continue
        meta = lines[0].split("\t")
        if len(meta) != 3:
            continue
        full_hash, short_hash, ct_raw = meta
        try:
            commit_ts = int(ct_raw)
        except ValueError:
            continue
        file_path = lines[1].strip()
        entries.append((full_hash, short_hash, commit_ts, file_path))
    return entries


def _status_events(
    repo_root: Path, task_id: str
) -> tuple[list[dict[str, Any]], int, str | None, str | None]:
    rel_path = f".taskboard/tasks/{task_id}.md"
    proc = _run_git(
        [
            "log",
            "--follow",
            "--reverse",
            "--name-only",
            "--format=__COMMIT__%n%H%x09%h%x09%ct",
            "--",
            rel_path,
        ],
        repo_root,
    )
    if proc.returncode != 0:
        return [], 0, None, None

    events: list[dict[str, Any]] = []
    parse_errors = 0
    prev_status: str | None = None
    discovered_branch: str | None = None

    for full_hash, short_hash, commit_ts, file_path in _parse_commit_list(proc.stdout):
        show = _run_git(["show", f"{full_hash}:{file_path}"], repo_root)
        if show.returncode != 0:
            parse_errors += 1
            continue
        try:
            sheet = parse(show.stdout)
        except AtbError:
            parse_errors += 1
            continue

        if sheet.branch:
            discovered_branch = sheet.branch

        if prev_status is None:
            prev_status = sheet.status
            continue

        if sheet.status != prev_status:
            dt = datetime.fromtimestamp(commit_ts, tz=timezone.utc).astimezone()
            time_local = _format_local(dt)
            events.append({
                "kind": "status",
                "_sort_ts": float(commit_ts),
                "_order": 0,
                "timestamp": dt.isoformat(),
                "time_local": time_local,
                "commit": short_hash,
                "from": prev_status,
                "to": sheet.status,
                "text": f"{time_local}  {short_hash}  {prev_status} → {sheet.status}",
            })
            prev_status = sheet.status

    return events, parse_errors, discovered_branch, prev_status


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
        dur_text = (
            (f" ({float(duration):.1f}s)" if lang == "en" else f"（{float(duration):.1f}s）")
            if isinstance(duration, (int, float))
            else ""
        )
        raw_output = str(rec.get("output", ""))
        tail = raw_output.rstrip("\n").splitlines()[-5:] if raw_output.strip() else []
        event: dict[str, Any] = {
            "kind": "test",
            "_sort_ts": dt.timestamp(),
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


def target_merges(root: Path, cfg: config.Config, sheets: list[Sheet]) -> dict[str, tuple[str, str]]:
    """Newest first-parent merge or explicit squash reference per task, in one pass."""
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
    target = cfg.target.removeprefix("refs/heads/")
    try:
        for line in gitops.log_lines([
            "--first-parent", "--format=%H%x09%cI%x09%P%x09%s", f"refs/heads/{target}", "--",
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


def _merge_events(
    repo_root: Path, cfg: config.Config, task_id: str, branch: str | None, *, lang: str = "zh"
) -> list[dict[str, Any]]:
    if not gitops.branch_exists(cfg.target, cwd=repo_root):
        return []

    branch_tip: str | None = None
    if branch and gitops.branch_exists(branch, cwd=repo_root):
        try:
            branch_tip = gitops.rev_parse(f"refs/heads/{branch}", cwd=repo_root)
        except gitops.GitError:
            branch_tip = None

    proc = _run_git(
        [
            "log",
            "--reverse",
            "--format=%H%x09%h%x09%ct%x09%P%x09%s",
            f"refs/heads/{cfg.target}", "--",
        ],
        repo_root,
    )
    if proc.returncode != 0:
        return []

    events: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 4)
        if len(parts) != 5:
            continue
        full_hash, short_hash, ct_raw, parents_str, subject = parts
        if full_hash in seen_hashes:
            continue
        parents = parents_str.split()
        is_merge_commit = len(parents) >= 2
        matched_by_parent = (
            branch_tip is not None and is_merge_commit and branch_tip in parents[1:]
        )
        matched_by_msg = (
            (is_merge_commit or bool(re.match(r"(?i)^merge\b", subject)))
            and _subject_mentions_merge(subject, task_id, branch)
        )
        if not (matched_by_parent or matched_by_msg):
            continue
        try:
            commit_ts = int(ct_raw)
        except ValueError:
            continue
        seen_hashes.add(full_hash)
        dt = datetime.fromtimestamp(commit_ts, tz=timezone.utc).astimezone()
        time_local = _format_local(dt)
        events.append({
            "kind": "merge",
            "_sort_ts": float(commit_ts),
            "_order": 3,
            "timestamp": dt.isoformat(),
            "time_local": time_local,
            "commit": short_hash,
            "branch": branch,
            "text": f"{time_local}  merged ({short_hash})" if lang == "en" else f"{time_local}  已合并（{short_hash}）",
        })
    return events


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
        sort_ts = dt.timestamp() if dt is not None else float("inf")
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
        sort_ts = dt.timestamp() if dt is not None else float("inf")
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


def collect_task_history(
    repo_root: Path,
    cfg: config.Config,
    sheet: Sheet,
    *,
    verbose: bool = False,
    lang: str = "zh",
) -> dict[str, Any]:
    """Collect chronological history events for ``sheet`` without writing anything."""
    status_evts, parse_errors, hist_branch, last_committed_status = _status_events(
        repo_root, sheet.id
    )
    if last_committed_status is not None and sheet.status != last_committed_status:
        sheet_path = repo_root / ".taskboard" / "tasks" / f"{sheet.id}.md"
        mtime = sheet_path.stat().st_mtime if sheet_path.exists() else datetime.now(timezone.utc).timestamp()
        dt = datetime.fromtimestamp(mtime, tz=timezone.utc).astimezone()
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
    merge_evts = _merge_events(repo_root, cfg, sheet.id, branch, lang=lang)

    combined = status_evts + test_evts + note_evts + rework_evts + merge_evts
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
