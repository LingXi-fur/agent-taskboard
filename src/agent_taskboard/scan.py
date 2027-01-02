"""Inspect existing Git worktrees without task sheets or agent session data."""

from __future__ import annotations

import argparse
import json
import os
import shlex
from datetime import datetime, timezone
from functools import lru_cache
from itertools import combinations
from pathlib import Path, PureWindowsPath
from time import sleep as wait_between_scans

from . import checks, config, gitops
from .errors import AtbError, GitError


def _target(root: Path, entries: list[dict], ref: str | None) -> tuple[str, str]:
    if ref:
        return ref, gitops.resolve_commit(ref, root)
    first = entries[0]
    if (
        not first.get("prunable")
        and not first.get("detached")
        and first.get("branch")
        and first.get("head")
        and first["head"].strip("0")
    ):
        return first["branch"], first["head"]
    # A linked checkout's current topic is not the coordinator's default.
    branch = config.detect_target_branch(Path(first["path"]))
    if gitops.branch_exists(branch, cwd=root):
        return branch, gitops.resolve_commit(f"refs/heads/{branch}", root)
    if not first.get("head") or not first["head"].strip("0"):
        raise GitError("no commits in the primary checkout. Specify --target or make a commit first.")
    return first.get("branch") or first["head"][:12], first["head"]


def _collect_row(
    root: Path, entry: dict, key: str, base: str, statuses: dict | None,
    branches: dict[str, dict] | None = None,
) -> dict:
    path = Path(entry["path"])
    head = entry.get("head")
    row = {
        "id": key, "name": path.name, "head": head, "branch": entry.get("branch"),
        "current": path.resolve() == root.resolve(), "locked": bool(entry.get("locked")),
        "ahead": None, "behind": None, "committed": [], "uncommitted": [],
        "unmerged": [], "error": None,
    }
    if not head or not head.strip("0"):
        row["error"] = "no_commit"
    elif entry.get("prunable") or not (path / ".git").exists():
        row["error"] = "missing_worktree"
    else:
        try:
            changes = gitops.uncommitted_entries(path)
            if statuses is not None:
                statuses[key] = {p: xy for xy, paths in changes for p in paths}
            row["uncommitted"] = sorted({p for _, paths in changes for p in paths})
            row["unmerged"] = sorted({
                p for xy, paths in changes if "U" in xy or xy in ("AA", "DD") for p in paths
            })
            if head == base:
                row["ahead"] = row["behind"] = 0
            else:
                # Worktree enumeration pins the tip even if the branch moves.
                info = None
                if branches and entry.get("branch") and not entry.get("detached"):
                    info = branches.get(entry["branch"])
                if info and info.get("tip") == head and "ahead" in info and "behind" in info:
                    row["ahead"], row["behind"] = info["ahead"], info["behind"]
                else:
                    row["ahead"], row["behind"] = gitops.rev_list_count(base, head, cwd=root)
                if row["ahead"]:
                    row["committed"] = sorted(gitops.changed_files(base, head, cwd=root))
        except (GitError, OSError):
            row["error"] = "inspection_failed"
    return row


def validate_file(file: str) -> None:
    """Require an exact Git path. Never interpret a caller's input as a pathspec."""
    if (not isinstance(file, str) or not file or len(file) > 4096 or "\0" in file
            or PureWindowsPath(file).anchor or "\\" in file
            or any(p in {"", ".", "..", ".git"} for p in file.split("/"))
            or any(0xD800 <= ord(c) <= 0xDFFF for c in file)):
        raise AtbError("file must be a repository-relative Git path using /")


@gitops.per_worktree()
def collect_scan(
    root: Path | None = None, target: str | None = None, *,
    lines: bool = False, file: str | None = None, current_only: bool = False,
    with_tasks: bool = False, sample: bool = False,
    worktree_paths: dict[str, str] | None = None, board_root: Path | None = None,
) -> dict:
    """Compare pinned tips and flag overlaps with local changes separately.

    A target without its own checkout gets a synthetic BASE endpoint. A
    checkout at that ref contributes its dirty paths to the same comparison.
    Evaluate history lazily. Local-only overlaps, empty intersections and
    a fork equal to a tip need no further Git queries for those paths.
    """
    if root is None:
        root = config.find_repo_root()
    if file is not None:
        validate_file(file)
    entries = [e for e in gitops.worktree_list(cwd=root) if not e.get("bare")]
    if not entries:
        raise GitError("no Git working trees found")
    ref, base = _target(root, entries, target)
    statuses = {} if lines or with_tasks else None
    branches = None
    if any(e.get("branch") and e.get("head") != base for e in entries):
        try:
            branches = gitops.branch_snapshot(base, cwd=root, ahead_behind=True)
        except (GitError, OSError, ValueError):
            pass  # Older Git lacks %(ahead-behind). Count pinned tips individually.
    rows = [
        _collect_row(root, e, f"W{i}", base, statuses, branches)
        for i, e in enumerate(entries, 1)
    ]
    active = [r for r in rows if not r["error"]]
    baseline = next((
        r for r in active
        if r["head"] == base and (
            r["branch"] == ref.removeprefix("refs/heads/")
            or (ref in {"HEAD", "@"} and r["current"])
            or (target is None and ref == base[:12] and r["id"] == "W1")
        )
    ), None)
    if baseline is None:
        baseline = {"id": "BASE", "head": base, "uncommitted": [], "committed": []}
    result = {
        "target": {"id": baseline["id"], "ref": ref, "head": base},
        "worktrees": rows, "conflicts": [], "pending": [], "mergeable": [],
        "errors": [{"tasks": [r["id"]], "code": r["error"]} for r in rows if r["error"]],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if sample:
        result["demo"] = True
    workers = [r for r in active if r is not baseline]
    if current_only:
        if not any(row["current"] for row in rows):
            raise AtbError("cannot identify the current worktree")
        result["current_only"] = True

    def _iter_pairs():
        if current_only:
            base_current = bool(baseline.get("current"))
            for w in workers:
                if base_current or w.get("current"):
                    yield baseline, w
            current_indices = [idx for idx, w in enumerate(workers) if w.get("current")]
            if len(current_indices) == 1:
                cur_idx = current_indices[0]
                cur_row = workers[cur_idx]
                for idx in range(cur_idx):
                    yield workers[idx], cur_row
                for idx in range(cur_idx + 1, len(workers)):
                    yield cur_row, workers[idx]
            elif len(current_indices) > 1:
                for a, b in combinations(workers, 2):
                    if a.get("current") or b.get("current"):
                        yield a, b
            return
        for w in workers:
            yield baseline, w
        yield from combinations(workers, 2)

    # Do not prefilter on path intersection. File/directory conflicts and
    # renames can affect disjoint sets of paths. Deduplicate detached tips.
    probes: set[tuple[str, str]] = set()
    for left, right in _iter_pairs():
        if left["head"] == right["head"]:
            continue
        if left is baseline and (not right["ahead"] or not right["behind"]):
            continue
        probes.add((left["head"], right["head"]))
    verdicts = gitops.merge_tree_pairs(sorted(probes), root)

    @lru_cache(maxsize=256)
    def paths_since(other: str, tip: str) -> frozenset[str]:
        if other == tip:
            return frozenset()
        return frozenset(gitops.changed_files(other, tip, cwd=root))

    # Preserve argument order. Criss-cross histories can have multiple best bases.
    @lru_cache(maxsize=None)
    def merge_base(a: str, b: str) -> str:
        return gitops.merge_base(a, b, cwd=root)

    local_sets: dict[str, frozenset[str]] = {
        row["id"]: frozenset(row["uncommitted"]) for row in active
    }
    committed_sets: dict[str, frozenset[str]] = {
        row["id"]: frozenset(row["committed"]) for row in active
    }
    local_sets.setdefault(baseline["id"], frozenset(baseline["uncommitted"]))
    committed_sets.setdefault(baseline["id"], frozenset(baseline["committed"]))

    for left, right in _iter_pairs():
        a, b = left["id"], right["id"]
        verdict = verdicts.get((left["head"], right["head"]), [])
        if isinstance(verdict, GitError):
            result["errors"].append({"tasks": [a, b], "code": "merge_check_failed"})
            continue
        local_a, local_b = local_sets[a], local_sets[b]
        paths_a, paths_b = committed_sets[a], committed_sets[b]
        if left is baseline and right["behind"] and (paths_b or local_b):
            # Target changes since the worker forked can collide with its WIP.
            try:
                paths_a = paths_since(right["head"], base)
            except GitError:
                result["errors"].append({"tasks": [a, b], "code": "diff_failed"})
        elif left["head"] == right["head"]:
            # Same tip (common for Codex): only local edits can overlap.
            paths_a, paths_b = frozenset(), frozenset()
        common = set((paths_a | local_a) & (paths_b | local_b))
        # Stacked branches may inherit the same commit. Skip history for local
        # overlaps and stop diffing at an identical tip or empty intersection.
        if (
            common and left is not baseline and left["head"] != right["head"]
            and (left["ahead"] > 1 or right["ahead"] > 1)
            and not common <= (local_a & local_b)
        ):
            try:
                fork = merge_base(left["head"], right["head"])
                if fork != base:
                    # Local edits survive the intersection regardless of history.
                    if not common <= local_a:
                        common &= paths_since(fork, left["head"]) | local_a
                    if common and not common <= local_b:
                        common &= paths_since(fork, right["head"]) | local_b
            except GitError:
                result["errors"].append({"tasks": [a, b], "code": "diff_failed"})
                common.clear()
        checks.record_overlap(result, a, b, common, local_a | local_b, verdict)

    # Scope the result *after* Git's verdict. A rename or file/directory collision
    # can conflict without a common path. Retain errors and blockers for handoffs.
    blocked = {(p["a"], p["b"]) for p in result["conflicts"]}
    unresolved = {row["id"] for row in rows if row["unmerged"]}
    if file is not None:
        result["file"] = file
        for row in rows:
            for key in ("uncommitted", "committed", "unmerged"):
                row[key] = [file] if file in row[key] else []
        for key in ("conflicts", "pending", "mergeable"):
            result[key] = [dict(p, files=[file]) for p in result[key] if file in p["files"]]
    if current_only:
        for row in rows:
            if not row["current"]:
                row["unmerged"] = []
    if statuses is not None:
        from .handoff import add_reviews

        if with_tasks and board_root is None:
            board_root = config.find_board_root(root)
        add_reviews(result, root, entries, statuses, blocked, unresolved,
                    with_tasks=with_tasks, board_root=board_root)

    # Don't report a green snapshot across a concurrent commit or checkout.
    changed = False
    try:
        current = [e for e in gitops.worktree_list(cwd=root) if not e.get("bare")]
        if not current or current != entries or _target(root, current, target) != (ref, base):
            changed = True
    except (gitops.GitError, IndexError, KeyError, OSError):
        changed = True
    if changed:
        result["errors"].append({"tasks": [], "code": "worktrees_changed"})
    if result["errors"]:
        # Partial evidence can still guide a review. It cannot authorize a draft.
        for item in result.get("reviews", ()):
            item.pop("id", None)
            item.pop("suggested_owner", None)
            item["owners"] = []
    elif worktree_paths is not None:
        # Keep local paths out of the scan payload, including JSON and HTML.
        worktree_paths.update((row["id"], entry["path"]) for row, entry in zip(rows, entries))
    return result


def exit_code(data: dict, fail_on: str) -> int:
    if data["errors"]:
        return 2
    conflict = data["conflicts"] or any(w["unmerged"] for w in data["worktrees"])
    overlap = data["pending"] or data["mergeable"]
    return int(fail_on != "never" and bool(conflict or (fail_on == "overlap" and overlap)))


def _display(value: str) -> str:
    escaped = json.dumps(value, ensure_ascii=False)[1:-1]
    return "".join(
        f"\\u{ord(ch):04x}"
        if (0x7F <= ord(ch) <= 0x9F or 0x2028 <= ord(ch) <= 0x202E or 0x2066 <= ord(ch) <= 0x2069)
        else ch
        for ch in escaped
    )


def _adopt_hint(data: dict, paths: dict[str, str], zh: bool) -> str | None:
    rows = data["worktrees"]
    conflicts = {pair[key] for pair in data["conflicts"] for key in ("a", "b")}
    for row in rows[1:]:  # Git lists the primary checkout first.
        branch = row["branch"]
        if (row["error"] or not branch or row["id"] == data["target"]["id"]
                or branch == data["target"]["ref"].removeprefix("refs/heads/")):
            continue
        if not (row["committed"] or row["uncommitted"] or row["unmerged"] or row["id"] in conflicts):
            continue
        # adopt interprets relative paths from the board root, even in a subdirectory.
        path = paths[row["id"]]
        try:
            path = os.path.relpath(path, paths[rows[0]["id"]])
        except ValueError:  # Different Windows drives.
            pass
        path = Path(path).as_posix()
        if not path.isprintable():
            continue
        if path.startswith("-"):
            path = "./" + path
        prefix = branch.partition("/")[0]
        agent = prefix if prefix in {"codex", "claude"} else "agent"
        label = "下一步：" if zh else "Next: "
        return f"{label}atb adopt {shlex.quote(path)} --agent {agent} --dry-run"
    return None


def render_text(data: dict, lang: str, *, worktree_paths: dict[str, str] | None = None) -> str:
    zh = lang == "zh"
    rows = data["worktrees"]
    target = data["target"]
    title = "个工作树" if zh else ("worktree" if len(rows) == 1 else "worktrees")
    lines = [f"{len(rows)} {title}  ·  {target['id']} = {_display(target['ref'])} @ {target['head'][:10]}"]
    if data.get("demo"):
        lines.insert(0, "示例仓库 · 临时工作树" if zh else "Sample repository · disposable worktrees")
    if "file" in data:
        lines.append(("当前文件 " if zh else "File ") + _display(data["file"]))
    if data.get("current_only"):
        lines.append("仅检查与当前工作树相关的组合。" if zh else "Only pairs involving this checkout.")
    for row in rows:
        label = row["branch"] or f"detached @ {(row['head'] or '')[:10]}"
        mark = "*" if row["current"] else " "
        counts = f"↑{row['ahead']} ↓{row['behind']}  " + (
            f"{len(row['uncommitted'])} 未提交" if zh else f"{len(row['uncommitted'])} dirty"
        )
        lines.append(f" {mark} {row['id']}  {_display(label)}  ({_display(row['name'])})  {row['error'] or counts}")
        if "file" in data and (row["uncommitted"] or row["committed"]):
            state = []
            if row["committed"]:
                state.append("已提交" if zh else "committed")
            if row["uncommitted"]:
                state.append("未提交" if zh else "pending")
            if task := row.get("task"):
                state.extend((_display(task["id"]), _display(task["agent"]), task["scope"]))
            lines.append("      " + " · ".join(state))
        if row["unmerged"]:
            lines.append("      " + ("未解决" if zh else "UNMERGED") + "  " +
                         ", ".join(map(_display, row["unmerged"])))
    for kind, label in (
        ("conflicts", "确认冲突" if zh else "CONFLICT"),
        ("pending", "未提交重叠" if zh else "PENDING"),
        ("mergeable", "提交可自动合并" if zh else "CLEAN OVERLAP"),
    ):
        for pair in data[kind]:
            files = ", ".join(map(_display, pair["files"]))
            lines.append(f" {label}  {pair['a']} ↔ {pair['b']}  {files}")
    for error in data["errors"]:
        lines.append((" 未完成" if zh else " INCOMPLETE") + "  " +
                     " ↔ ".join(error["tasks"]) + "  " + error["code"])
    if "reviews" in data:
        from .handoff import render_reviews

        lines.extend(render_reviews(data, lang))
    if data["errors"]:
        lines.append("请检查本地工作树和目标分支后重试。" if zh else
                     "Check local worktrees and target, then retry.")
    elif exit_code(data, "conflict"):
        lines.append("先处理冲突，提交后重新扫描。" if zh else
                     "Resolve conflicts and scan again after committing.")
    elif data["pending"]:
        lines.append("先协调修改范围，提交后重新扫描。" if zh else
                     "Coordinate overlapping edits and scan again after committing.")
    elif len(rows) == 1 and not rows[0]["behind"] and not data["mergeable"]:
        lines.append("仅一个工作树。体验多分支冲突：atb serve --demo --open" if zh else
                     "One checkout. Try parallel work in a sandbox with atb serve --demo --open")
    else:
        lines.append("未发现已提交冲突。合并前请运行测试。" if zh else
                     "No committed conflicts detected. Run tests before merging.")
    if worktree_paths and (hint := _adopt_hint(data, worktree_paths, zh)):
        lines.append(hint)
    return "\n".join(lines)


def summary_counts(data: dict) -> dict[str, int]:
    """An allowlist of aggregate counts for sharing, never raw repository data."""
    counts = {
        "worktrees": len(data["worktrees"]),
        "conflicting_pairs": len(data["conflicts"]),
        "pending_pairs": len(data["pending"]),
        "mergeable_pairs": len(data["mergeable"]),
        "unmerged_worktrees": sum(bool(w["unmerged"]) for w in data["worktrees"]),
        "errors": len(data["errors"]),
    }
    if "file" in data:
        counts["editing_worktrees"] = sum(
            bool(w["uncommitted"] or w["committed"]) for w in data["worktrees"]
        )
    if "reviews" in data:
        from .handoff import POSITIONS

        for position in POSITIONS:
            counts[position] = sum(r["position"] == position for r in data["reviews"])
        counts["unreviewed"] = data["unreviewed"]
    return counts


def render_summary(counts: dict[str, int], lang: str) -> str:
    extra = ""
    if "editing_worktrees" in counts:
        label = "涉及本文件的工作树 " if lang == "zh" else "Checkouts with edits to this file "
        extra += "\n" + label + str(counts["editing_worktrees"])
    if "unreviewed" in counts:
        from .handoff import LABELS

        parts = [f"{label[lang == 'zh']} {counts[key]}" for key, label in LABELS.items()]
        parts.append(("超出范围 " if lang == "zh" else "Over limit ") + str(counts["unreviewed"]))
        extra += "\n" + " · ".join(parts)
    if lang == "zh":
        return (
            "atb scan · {worktrees} 个工作树\n"
            "提交冲突 {conflicting_pairs} 对 · 未提交重叠 {pending_pairs} 对 · 可自动合并重叠 {mergeable_pairs} 对\n"
            "存在未解决冲突的工作树 {unmerged_worktrees} · 未完成检查 {errors}"
        ).format(**counts) + extra
    return (
        "atb scan · Worktrees {worktrees}\n"
        "Conflicting pairs {conflicting_pairs} · Pending pairs {pending_pairs} · Clean overlaps {mergeable_pairs}\n"
        "Checkouts with unresolved conflicts {unmerged_worktrees} · Incomplete checks {errors}"
    ).format(**counts) + extra


def _watch_key(data: dict, summary: bool) -> str:
    """Emit a new ID when a draft goes stale, even for a same-line revision."""
    if summary:
        return json.dumps(summary_counts(data))
    result = {k: data[k] for k in ("pending", "mergeable", "conflicts", "errors")}
    result["trees"] = [
        (r["id"], r["name"], r["branch"], r["unmerged"],
         (r["uncommitted"], r["committed"], r.get("task")) if "file" in data else None)
        for r in data["worktrees"]
    ]
    result["signals"] = data["reviews"]
    return json.dumps(result, sort_keys=True)


def _emit(
    args: argparse.Namespace, data: dict, *, summary: bool, worktree_paths: dict[str, str] | None,
) -> None:
    if summary:
        counts = summary_counts(data)
        print(json.dumps(counts) if args.json else render_summary(counts, args.lang), flush=True)
        return
    if args.handoff is not None:
        from .handoff import find_draft

        proposal = find_draft(data, args.handoff, args.owner, args.lang)
        print(json.dumps(proposal, ensure_ascii=False) if args.json else proposal["draft"])
        return
    if args.html:
        from .scan_report import write_report

        write_report(data, Path(args.html), args.lang)
    if args.json:
        print(json.dumps(data, indent=None if args.watch else 2, ensure_ascii=False), flush=True)
    else:
        print(render_text(data, args.lang, worktree_paths=worktree_paths), flush=True)
        if args.html:
            print(("已保存报告 " if args.lang == "zh" else "Report saved to ") + _display(args.html))


def run_scan(args: argparse.Namespace, *, sample_root: Path | None = None) -> int:
    summary = args.summary or getattr(args, "share", False)
    if summary and args.html:
        raise AtbError(
            "HTML 报告包含名称和路径，--summary 不能与 --html 同用。" if args.lang == "zh" else
            "--summary cannot be combined with --html because reports contain names and paths."
        )
    if args.handoff is not None and (args.file is None or summary or args.html or args.watch is not None):
        raise AtbError("--handoff requires --file and cannot be combined with --summary, --html or --watch.")
    if args.owner is not None and args.handoff is None:
        raise AtbError("--owner requires --handoff.")
    if args.watch is not None and (args.html or not 2 <= args.watch <= 300):
        raise AtbError("--watch requires 2 to 300 seconds and cannot be combined with --html.")
    if args.cycles is not None and (args.watch is None or args.cycles < 1):
        raise AtbError("--cycles requires --watch and a positive integer.")
    if summary and args.with_tasks:
        raise AtbError("--with-tasks cannot be combined with --summary.")
    show_hint = not (summary or args.json or args.handoff is not None or sample_root is not None)
    previous = None
    count = 0
    try:
        while True:
            paths = {} if show_hint else None
            data = collect_scan(
                root=sample_root, sample=sample_root is not None,
                target=args.target, file=args.file, current_only=args.current,
                lines=args.lines or args.file is not None or args.watch is not None or sample_root is not None,
                with_tasks=args.with_tasks, worktree_paths=paths,
            )
            current = _watch_key(data, summary) if args.watch else ""
            if current != previous:
                _emit(args, data, summary=summary, worktree_paths=paths)
                previous = current
            count += 1
            if not args.watch or (args.cycles and count >= args.cycles):
                return exit_code(data, args.fail_on)
            wait_between_scans(args.watch)
    except KeyboardInterrupt:
        return 130
    except (AtbError, OSError) as exc:
        # Git errors can contain a local path, branch or commit ID.
        if summary:
            raise AtbError(
                "扫描未完成。请检查仓库、目标分支和 Git 安装。" if args.lang == "zh" else
                "Scan unavailable. Check the repository, target and Git installation."
            ) from None
        if isinstance(exc, AtbError):
            raise
        raise AtbError(f"cannot scan repository: {exc.strerror}") from exc
