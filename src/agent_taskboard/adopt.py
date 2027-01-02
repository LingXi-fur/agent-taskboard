"""Attach an existing linked checkout to a task without changing the checkout."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config, gitops, storage
from .errors import AtbError, SheetError
from .sheet import Sheet, parse, validate_task_id

_MAX_PATTERNS = 20
_NO_CHANGES = "No changed files. Review the unrestricted ** scope."
_NO_TARGET = "Target branch missing. Using HEAD as the base."
_CAPPED = f"Scope limited to {_MAX_PATTERNS} patterns. Review uncovered changes."
_WILDCARDS = "A path contains glob characters. Review the suggested ? wildcards."
_ZH_WARNINGS = {
    _NO_CHANGES: "没有变更文件。请确认是否允许全仓库范围 **。",
    _NO_TARGET: "目标分支不存在，使用 HEAD 作为基点。",
    _CAPPED: f"范围已限制为 {_MAX_PATTERNS} 条规则，请检查未覆盖的变更。",
    _WILDCARDS: "路径包含通配符，请检查建议范围中的 ? 通配符。",
}


def _read_sheets(root: Path) -> list[Sheet]:
    from . import storage

    tasks = root / ".taskboard" / "tasks"
    try:
        if storage._is_linked(tasks.parent) or storage._is_linked(tasks):
            raise AtbError(f"refusing to read symlinked task directory: {tasks}")
        if not tasks.is_dir():
            return []
        entries = sorted(
            (p for p in tasks.iterdir() if p.suffix.lower() == ".md"),
            key=lambda p: (p.name.casefold(), p.suffix != ".md", p.name),
        )
    except OSError as exc:
        raise AtbError(f"cannot inspect task directory {tasks}: {exc}") from exc
    sheets = []
    for path in entries:
        try:
            if storage._is_linked(path) or not path.is_file():
                continue
            sheet = parse(storage._read_regular_bytes(path).decode("utf-8"))
        except (OSError, UnicodeError, SheetError) as exc:
            raise SheetError(f"{path.name}: cannot verify task ownership: {exc}") from exc
        sheets.append(sheet)
    return sheets


def _check_ownership(
    root: Path, cfg: config.Config, sheets: list[Sheet], branch: str, path: Path,
) -> None:
    default_root = config.resolve_worktree_root(cfg, root)
    for sheet in sheets:
        if sheet.status not in ("todo", "doing", "review", "rework"):
            continue
        if sheet.branch.removeprefix("refs/heads/") == branch:
            raise AtbError(f"branch {branch!r} already belongs to active task {sheet.id}")
        saved = sheet.extra.get("worktree")
        owned = root / saved if isinstance(saved, str) and saved else default_root / sheet.id
        if owned.resolve() == path:
            raise AtbError(f"worktree {path} already belongs to active task {sheet.id}")


def _dirty_paths(path: Path) -> list[str]:
    # NUL records keep whitespace intact. Renames and copies have a second,
    # unprefixed path which also needs to be in scope.
    status = gitops._run(
        ["--no-optional-locks", "-c", "core.quotePath=false", "status",
         "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=path,
    )
    records = iter(status.stdout.split("\0"))
    paths = set()
    for record in records:
        if record:
            paths.add(record[3:])
            if "R" in record[:2] or "C" in record[:2]:
                paths.add(next(records))
    return sorted(paths)


def _suggest_allow(files: list[str], warnings: list[str]) -> list[str]:
    if not files:
        warnings.append(_NO_CHANGES)
        return ["**"]
    # Keep directory prefixes separate from the generated **. A literal
    # filename like "**" must never grant access to the entire repository.
    prefixes = {name[:name.rfind("/") + 1] if "/" in name else name for name in files}
    if len(prefixes) > _MAX_PATTERNS:
        # Collapse sibling directories before limiting the number of rules.
        prefixes = {name.split("/", 1)[0] + "/" if "/" in name else name for name in prefixes}
    if any("*" in p or "?" in p for p in prefixes):
        warnings.append(_WILDCARDS)
    patterns = {p.replace("*", "?") + ("**" if p.endswith("/") else "") for p in prefixes}
    if len(patterns) > _MAX_PATTERNS:
        warnings.append(_CAPPED)
    return sorted(patterns)[:_MAX_PATTERNS]


@gitops.per_worktree()
def inspect_worktree(
    repo_root: Path,
    cfg: config.Config,
    worktree_path: Path,
    *,
    agent: str,
    title: str | None = None,
    allow: list[str] | None = None,
    deny: list[str] | None = None,
    depends: list[str] | None = None,
    existing_sheets: list[Sheet] | None = None,
    expected_branch: str | None = None,
    expected_head: str | None = None,
) -> dict[str, Any]:
    """Plan adoption without writing to Git or the board. Paths are repo-relative."""
    path = (repo_root / worktree_path).resolve()
    entries = gitops.worktree_list(cwd=repo_root)
    entry = next((e for e in entries if Path(e["path"]).resolve() == path), None)
    if not entry:
        raise AtbError(f"not a registered linked worktree of {repo_root}: {path}")
    if entry is entries[0] or entry.get("bare"):
        raise AtbError("cannot adopt the main worktree")
    if entry.get("prunable") or not (path / ".git").is_file():
        raise AtbError(f"missing linked worktree: {path}")
    if gitops.main_worktree_root(path) != Path(entries[0]["path"]).resolve():
        raise AtbError(f"worktree registration points to another repository: {path}")
    if (repo_root / ".taskboard" / "tasks").resolve().is_relative_to(path):
        raise AtbError("cannot write the task board inside the worktree being adopted")
    branch = entry.get("branch")
    if not branch or entry.get("detached"):
        raise AtbError("cannot adopt a detached HEAD. Check out a local branch first.")
    if expected_branch is not None and branch != expected_branch:
        raise AtbError("worktree branch changed during inspection. Try again.")
    target = cfg.target.removeprefix("refs/heads/")
    if branch == target:
        raise AtbError(f"cannot adopt the target branch {branch!r}")
    head = entry.get("head")
    if not head or not head.strip("0"):
        raise AtbError(f"worktree has no HEAD commit: {path}")
    if expected_head is not None and head != expected_head:
        raise AtbError("worktree HEAD changed during inspection. Try again.")
    # A supplied snapshot can contain pending tasks or miss a newer disk owner.
    if existing_sheets:
        _check_ownership(repo_root, cfg, existing_sheets, branch, path)
    _check_ownership(repo_root, cfg, _read_sheets(repo_root), branch, path)

    warnings = []
    if target and gitops.branch_exists(target, cwd=repo_root):
        mb = gitops._run(
            ["merge-base", gitops.local_branch_ref(f"refs/heads/{target}", repo_root), head],
            cwd=repo_root,
            check=False,
        )
        if mb.returncode == 0 and mb.stdout.strip():
            base = mb.stdout.strip()
        elif mb.returncode == 1:
            base = head
            warnings.append("Branch has no common ancestor with the target branch. Using HEAD as the base.")
        else:
            raise gitops.GitError(
                f"git merge-base failed: {(mb.stderr or mb.stdout).strip()}"
            )
    else:
        base = head
        warnings.append(_NO_TARGET)
    committed = sorted(gitops.changed_files(base, head, cwd=repo_root))
    uncommitted = _dirty_paths(path)
    changed = sorted(set(committed).union(uncommitted))
    # A checkout or commit during inspection would mix two different snapshots.
    ref_proc = gitops._run(["symbolic-ref", "-q", "HEAD"], cwd=path, check=False)
    ref = ref_proc.stdout.strip() if ref_proc.returncode == 0 else ""
    if ref != f"refs/heads/{branch}" or gitops.rev_parse("HEAD", path) != head:
        raise AtbError("worktree changed during inspection. Try again.")
    if title is None:
        words = re.sub(r"[-_]+", " ", branch.split("/")[-1]).strip() or branch
        title = words[:1].upper() + words[1:]
    return {
        "worktree": str(path), "branch": branch, "base": base, "head": head,
        "agent": agent, "title": title,
        "allow": list(allow) if allow is not None else _suggest_allow(changed, warnings),
        "deny": list(deny or []), "depends": [validate_task_id(d) for d in depends or []],
        "changed_files": changed, "committed_files": committed,
        "uncommitted_files": uncommitted, "dirty": bool(uncommitted), "warnings": warnings,
    }


@gitops.per_worktree()
def adopt_worktree(
    repo_root: Path,
    cfg: config.Config,
    worktree_path: Path,
    *,
    agent: str,
    title: str | None = None,
    allow: list[str] | None = None,
    deny: list[str] | None = None,
    depends: list[str] | None = None,
    dry_run: bool = False,
    lang: str = "en",
    existing_sheets: list[Sheet] | None = None,
    expected_branch: str | None = None,
    expected_head: str | None = None,
) -> dict[str, Any]:
    """Preview or create a doing sheet for an existing worktree."""
    plan = inspect_worktree(
        repo_root, cfg, worktree_path, agent=agent, title=title, allow=allow,
        deny=deny, depends=depends, existing_sheets=existing_sheets,
        expected_branch=expected_branch, expected_head=expected_head,
    )
    if dry_run:
        return {**plan, "dry_run": True, "adopted": False, "id": None, "path": None}

    path = Path(plan["worktree"])
    try:
        saved_path = Path(os.path.relpath(path, repo_root.resolve())).as_posix()
    except ValueError:  # Different Windows drives.
        saved_path = path.as_posix()
    branch = plan["branch"]
    head = plan["head"]

    background = "Background" if lang == "en" else "背景 / Background"
    acceptance = "Acceptance" if lang == "en" else "验收 / Acceptance"

    def factory(task_id: str) -> Sheet:
        # Recheck ownership and live checkout identity on every allocation attempt.
        _check_ownership(repo_root, cfg, _read_sheets(repo_root), branch, path)
        ref_proc = gitops._run(["symbolic-ref", "-q", "HEAD"], cwd=path, check=False)
        ref = ref_proc.stdout.strip() if ref_proc.returncode == 0 else ""
        if ref != f"refs/heads/{branch}" or gitops.rev_parse("HEAD", path) != head:
            raise AtbError("worktree changed during inspection. Try again.")
        return Sheet(
            id=task_id, title=plan["title"], status="doing", agent=agent,
            branch=branch, base=plan["base"], allow=plan["allow"], deny=plan["deny"],
            depends=plan["depends"], extra={"worktree": saved_path},
            created=datetime.now(timezone.utc).replace(microsecond=0),
            body=(
                f"\n## {background}\n\n"
                f"Adopted branch `{branch}` from the existing worktree `{saved_path}`.\n\n"
                f"## {acceptance}\n\n"
                "- [ ] Describe the expected behavior and verify it.\n"
                f"- [ ] Run `atb check {task_id} --test`.\n"
            ),
        )

    sheet, sheet_path = storage.create_task_sheet(repo_root, factory, prefix=cfg.id_prefix)
    return {**plan, "dry_run": False, "adopted": True, "id": sheet.id, "path": str(sheet_path)}


def render_adopt(payload: dict[str, Any], *, lang: str = "en") -> str:
    """Render a preview or an adoption receipt."""
    zh = lang == "zh"
    task_id = payload.get("id") or "<ID>"
    if payload.get("adopted"):
        heading = f"已创建任务单 {task_id}" if zh else f"Created task sheet {task_id}"
        heading += f" · {Path(payload['path']).as_posix()}"
    else:
        heading = "接管预览（未写入）" if zh else "Adoption preview (dry-run)"
    dirty = payload["uncommitted_files"]
    lines = [
        heading,
        f"{payload['title']} · {payload['agent']}",
        f"{'分支' if zh else 'Branch'}  {payload['branch']}",
        f"{'基点' if zh else 'Base'}  {payload['base'][:12]}",
        f"{'工作树' if zh else 'Worktree'}  {Path(payload['worktree']).as_posix()}",
        f"{'允许范围' if zh else 'Scope'}  {', '.join(payload['allow']) or '**'}",
    ]
    if payload["deny"]:
        lines.append(f"{'禁止修改' if zh else 'Deny'}  {', '.join(payload['deny'])}")
    paths = ", ".join(dirty[:10])
    if len(dirty) > 10:
        paths += f" … (+{len(dirty) - 10})"
    lines.append(f"{'未提交文件' if zh else 'Dirty files'} ({len(dirty)})  {paths}".rstrip())
    for warning in payload["warnings"]:
        lines.append(f"注意  {_ZH_WARNINGS.get(warning, warning)}" if zh else f"Warning  {warning}")
    lines.append(f"{'下一步' if zh else 'Next'}  atb check {task_id} --test")
    # Keep C0/C1 control characters and BiDi overrides in checkout names and dirty paths off the terminal.
    def _safe_line(line: str) -> str:
        safe = line if line.isprintable() else json.dumps(line, ensure_ascii=False)[1:-1]
        return "".join(
            f"\\u{ord(ch):04x}"
            if (0x7F <= ord(ch) <= 0x9F or 0x2028 <= ord(ch) <= 0x202E or 0x2066 <= ord(ch) <= 0x2069)
            else ch
            for ch in safe
        )

    return "\n".join(_safe_line(line) for line in lines)
