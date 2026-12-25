"""Inspect existing Git worktrees without task sheets or agent session data."""

from __future__ import annotations

import argparse
import json
import os
import shlex
from datetime import datetime, timezone
from functools import lru_cache
from itertools import combinations
from pathlib import Path

from . import checks, config, gitops
from .errors import AtbError, GitError


def _target(root: Path, entries: list[dict], ref: str | None) -> tuple[str, str]:
    if ref:
        return ref, gitops.resolve_commit(ref, root)
    for branch in ("main", "master"):
        if gitops.branch_exists(branch, cwd=root):
            return branch, gitops.resolve_commit(f"refs/heads/{branch}", root)
    first = entries[0]
    if not first.get("head") or not first["head"].strip("0"):
        raise GitError("no commits in the primary checkout. Specify --target or make a commit first.")
    return first.get("branch") or first["head"][:12], first["head"]


def _collect_row(root: Path, entry: dict, key: str, base: str) -> dict:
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
            row["uncommitted"] = sorted({p for _, paths in changes for p in paths})
            row["unmerged"] = sorted({
                p for xy, paths in changes if "U" in xy or xy in ("AA", "DD") for p in paths
            })
            if head == base:
                row["ahead"] = row["behind"] = 0
            else:
                row["ahead"], row["behind"] = gitops.rev_list_count(base, head, cwd=root)
                if row["ahead"]:
                    row["committed"] = sorted(gitops.changed_files(base, head, cwd=root))
        except (GitError, OSError):
            row["error"] = "inspection_failed"
    return row


@gitops.per_worktree()
def collect_scan(
    root: Path | None = None, target: str | None = None, *, worktree_paths: dict[str, str] | None = None,
) -> dict:
    """Compare pinned tips and flag overlaps with local changes separately.

    A target without its own checkout gets a synthetic BASE endpoint. A
    checkout at that ref contributes its dirty paths to the same comparison.
    """
    if root is None:
        root = config.find_repo_root()
    entries = [e for e in gitops.worktree_list(cwd=root) if not e.get("bare")]
    if not entries:
        raise GitError("no Git working trees found")
    ref, base = _target(root, entries, target)
    rows = [_collect_row(root, e, f"W{i}", base) for i, e in enumerate(entries, 1)]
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
    workers = [r for r in active if r is not baseline]
    pairs = [(baseline, w) for w in workers] + list(combinations(workers, 2))
    # Do not prefilter on path intersection. File/directory conflicts and
    # renames can affect disjoint sets of paths. Deduplicate detached tips.
    probes: set[tuple[str, str]] = set()
    for left, right in pairs:
        if left["head"] == right["head"]:
            continue
        if left is baseline and (not right["ahead"] or not right["behind"]):
            continue
        probes.add((left["head"], right["head"]))
    verdicts = gitops.merge_tree_pairs(sorted(probes), root)

    @lru_cache(maxsize=256)
    def paths_since(other: str, tip: str) -> set[str]:
        return set(gitops.changed_files(other, tip, cwd=root))

    for left, right in pairs:
        a, b = left["id"], right["id"]
        verdict = verdicts.get((left["head"], right["head"]), [])
        if isinstance(verdict, GitError):
            result["errors"].append({"tasks": [a, b], "code": "merge_check_failed"})
            continue
        local_a, local_b = set(left["uncommitted"]), set(right["uncommitted"])
        paths_a, paths_b = set(left["committed"]), set(right["committed"])
        if left is baseline and right["behind"] and (paths_b or local_b):
            # Target changes since the worker forked can collide with its WIP.
            try:
                paths_a = paths_since(right["head"], base)
            except GitError:
                result["errors"].append({"tasks": [a, b], "code": "diff_failed"})
        elif left["head"] == right["head"]:
            # Same tip (common for Codex): only local edits can overlap.
            paths_a, paths_b = set(), set()
        common = (paths_a | local_a) & (paths_b | local_b)
        # Stacked branches may inherit the same commit. Count only edits
        # made on both sides after the two tips diverged, not shared history.
        if common and left is not baseline and left["head"] != right["head"] and (
            left["ahead"] > 1 or right["ahead"] > 1
        ):
            try:
                fork = gitops.merge_base(left["head"], right["head"], cwd=root)
                if fork != base:
                    common &= paths_since(fork, left["head"]) | local_a
                    common &= paths_since(fork, right["head"]) | local_b
            except GitError:
                result["errors"].append({"tasks": [a, b], "code": "diff_failed"})
                common.clear()
        checks.record_overlap(result, a, b, common, local_a | local_b, verdict)

    # Don't report a green snapshot across a concurrent commit or checkout.
    current = [e for e in gitops.worktree_list(cwd=root) if not e.get("bare")]
    if current != entries or _target(root, current, target) != (ref, base):
        result["errors"].append({"tasks": [], "code": "worktrees_changed"})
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
    return json.dumps(value, ensure_ascii=False)[1:-1]


def _adopt_hint(data: dict, paths: dict[str, str], zh: bool) -> str | None:
    rows = data["worktrees"]
    conflicts = {pair[key] for pair in data["conflicts"] for key in ("a", "b")}
    for row in rows[1:]:  # Git lists the primary checkout first.
        branch = row["branch"]
        if row["error"] or not branch or branch == "main" or row["id"] == data["target"]["id"]:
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
    for row in rows:
        label = row["branch"] or f"detached @ {(row['head'] or '')[:10]}"
        mark = "*" if row["current"] else " "
        counts = f"↑{row['ahead']} ↓{row['behind']}  " + (
            f"{len(row['uncommitted'])} 未提交" if zh else f"{len(row['uncommitted'])} dirty"
        )
        lines.append(f" {mark} {row['id']}  {_display(label)}  ({_display(row['name'])})  {row['error'] or counts}")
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
    return {
        "worktrees": len(data["worktrees"]),
        "conflicting_pairs": len(data["conflicts"]),
        "pending_pairs": len(data["pending"]),
        "mergeable_pairs": len(data["mergeable"]),
        "unmerged_worktrees": sum(bool(w["unmerged"]) for w in data["worktrees"]),
        "errors": len(data["errors"]),
    }


def render_summary(counts: dict[str, int], lang: str) -> str:
    if lang == "zh":
        return (
            "atb scan · {worktrees} 个工作树\n"
            "提交冲突 {conflicting_pairs} 对 · 未提交重叠 {pending_pairs} 对 · 可自动合并重叠 {mergeable_pairs} 对\n"
            "存在未解决冲突的工作树 {unmerged_worktrees} · 未完成检查 {errors}"
        ).format(**counts)
    return (
        "atb scan · Worktrees {worktrees}\n"
        "Conflicting pairs {conflicting_pairs} · Pending pairs {pending_pairs} · Clean overlaps {mergeable_pairs}\n"
        "Checkouts with unresolved conflicts {unmerged_worktrees} · Incomplete checks {errors}"
    ).format(**counts)


def run_scan(args: argparse.Namespace) -> int:
    summary = args.summary or getattr(args, "share", False)
    if summary and args.html:
        raise AtbError(
            "HTML 报告包含名称和路径，--summary 不能与 --html 同用。" if args.lang == "zh" else
            "--summary cannot be combined with --html because reports contain names and paths."
        )
    paths = None if summary or args.json else {}
    try:
        data = collect_scan(target=args.target, worktree_paths=paths)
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
    if summary:
        counts = summary_counts(data)
        print(json.dumps(counts) if args.json else render_summary(counts, args.lang))
        return exit_code(data, args.fail_on)
    if args.html:
        from .scan_report import write_report

        write_report(data, Path(args.html), args.lang)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(render_text(data, args.lang, worktree_paths=paths))
        if args.html:
            print(("已保存报告 " if args.lang == "zh" else "Report saved to ") + _display(args.html))
    return exit_code(data, args.fail_on)
