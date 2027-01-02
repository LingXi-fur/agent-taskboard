"""Handoff prompt templates (Chinese and English) for ``atb prompt``.

The prompt is self-contained: it gives the agent the worktree location, the
allow/deny scope, the ground rules (never push/merge, run the tests before
committing), the report format and the task body verbatim.  A ``## 返工`` or ``## Rework``
section, when present, is moved to the very top with a prominent marker.
"""

from __future__ import annotations

import os
import re
import shlex

from .errors import AtbError
from .sheet import Sheet, section_ranges


def shell_name() -> str:
    return "powershell" if os.name == "nt" else "bash"


_TERMINAL_ESCAPE_RE = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|\Z)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]",
    re.DOTALL,
)
_UNSAFE_SINGLE_LINE_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)
_LINE_BREAK_RE = re.compile(r"[\r\n\u2028\u2029]+")


def _single_line(value: str) -> str:
    if _UNSAFE_SINGLE_LINE_RE.search(value):
        raise AtbError("unsupported control character in handoff")
    return value


def sanitize_inline_text(value: str) -> str:
    """Flatten line breaks and strip terminal escapes, controls, and BiDi overrides."""
    cleaned = _TERMINAL_ESCAPE_RE.sub("", value)
    cleaned = _LINE_BREAK_RE.sub(" ", cleaned)
    cleaned = _UNSAFE_SINGLE_LINE_RE.sub("", cleaned)
    return cleaned.strip()


def inline_code(value: str) -> str:
    """Choose a Markdown delimiter independently of the shell syntax."""
    runs = re.findall(r"`+", _single_line(value))
    fence = "`" * (1 + max(map(len, runs), default=0))
    if value.startswith(("`", " ")) or value.endswith(("`", " ")):
        value = " " + value + " "
    return fence + value + fence


def quote_path(path: str) -> str:
    _single_line(path)
    if shell_name() == "powershell":
        # PowerShell also treats typographic quotes as string delimiters.
        if any(c in path for c in "‘’‚‛"):
            raise AtbError("unsupported smart quote in PowerShell argument")
        return "'" + path.replace("'", "''") + "'"
    return shlex.quote(path)


def location(path: str) -> str:
    command = "Set-Location -LiteralPath " if shell_name() == "powershell" else "cd "
    return command + quote_path(path)


def test_command(command: str) -> str:
    """Use the same argv as check --test, with no additional shell expansion."""
    from .cli import _WINDOWS_WRAPPERS, _split_test_command

    windows = shell_name() == "powershell"
    try:
        argv = _split_test_command(_single_line(command), is_windows=windows)
    except ValueError as exc:
        raise AtbError(f"invalid test command: {exc}") from exc
    if not argv:
        return ""
    if windows and argv[0].lower() in _WINDOWS_WRAPPERS:
        argv[0] = ".\\" + argv[0]
    return ("& " if windows else "") + " ".join(quote_path(arg) for arg in argv)


def command_block(*commands: str) -> list[str]:
    runs = re.findall(r"`+", "\n".join(commands))
    fence = "`" * max(3, 1 + max(map(len, runs), default=0))
    return [fence + shell_name(), *commands, fence]


def split_rework(body: str) -> tuple[str, str]:
    """Split ``body`` into ``(rework_section, rest)``.

    The ``## 返工`` or ``## Rework`` section (from that heading up to the next ``## `` heading)
    is separated out so the prompt can place it up front.  Returns
    ``("", body)`` when there is no rework section.
    """
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    rework: list[str] = []
    rest: list[str] = []
    previous = 0
    for start, end in section_ranges(lines, "## Rework"):
        rest.extend(lines[previous:start])
        rework.extend(lines[start:end])
        previous = end
    rest.extend(lines[previous:])
    return "\n".join(rework), "\n".join(rest)


def _bullet(items: list[str], empty: str = "（无）") -> str:
    if not items:
        return empty
    return "\n".join(f"- {sanitize_inline_text(item)}" for item in items)


def _rework_hint(sheet: Sheet, lang: str, test_cmd: str) -> str:
    """Fixed follow-up hint appended to the rework block while status is rework."""
    if sheet.status != "rework":
        return ""
    check = f"atb check {sheet.id}" + (" --test" if test_cmd else "")
    if lang == "en":
        return (
            f"After fixing, append commits on the original branch, then run "
            f"`{check}` and report the results."
        )
    return (
        f"在原分支追加提交，完成后运行 `{check}` 并回报结果。"
    )


def render_prompt(
    sheet: Sheet,
    worktree: str,
    branch: str,
    test_cmd: str,
    lang: str = "zh",
    sync_hint: str = "",
) -> str:
    """Render the handoff prompt for ``sheet`` in language ``lang``."""
    test_cmd = (test_cmd or "").strip()
    rework, body = split_rework(sheet.body)
    if lang == "en":
        return _render_en(
            sheet, worktree, branch, test_cmd, rework, body, sync_hint
        )
    return _render_zh(
        sheet, worktree, branch, test_cmd, rework, body, sync_hint
    )


def _render_zh(
    sheet: Sheet, worktree: str, branch: str, test_cmd: str,
    rework: str, body: str, sync_hint: str = "",
) -> str:
    parts: list[str] = []
    if rework.strip():
        parts.append("## ⚠️⚠️ 返工内容（请优先处理）⚠️⚠️\n")
        parts.append(rework.strip())
        hint = _rework_hint(sheet, "zh", test_cmd)
        if hint:
            parts.append("")
            parts.append(hint)
        parts.append("")

    parts.append(f"# 任务交接：{sheet.id} {sanitize_inline_text(sheet.title)}")
    parts.append("")
    parts.append("## 工作位置")
    parts.append("")
    parts.append(f"- worktree（绝对路径）：{inline_code(worktree)}")
    parts.append(f"- 分支：{inline_code(branch)}")
    parts.append("")
    parts.extend(command_block(location(worktree)))
    parts.append("")
    if sync_hint:
        parts.append(sync_hint)
        parts.append("")
    parts.append("## 允许修改（allow）")
    parts.append("")
    parts.append(_bullet(sheet.allow))
    parts.append("")
    parts.append("## 禁止修改（deny）")
    parts.append("")
    parts.append(_bullet(sheet.deny))
    parts.append("")
    parts.append("## 规则")
    parts.append("")
    parts.append("- 不要 push，不要合并。")
    parts.append("- 不要修改 allow 范围之外的文件。")
    if test_cmd:
        parts.append(f"- 提交前先运行测试：{inline_code(test_command(test_cmd))}。")
    parts.append("")
    parts.append("## 进度备注")
    parts.append("")
    parts.append(
        f"在任务 worktree 里，三个时间点各运行一次 `atb note {sheet.id} \"…\"`："
        f"开工时、遇到阻塞时、提交评审前。阻塞时写清卡在哪、需要谁做什么。"
    )
    parts.append("")
    parts.append(f"- 开工：`atb note {sheet.id} \"开工：…\"`")
    parts.append(f"- 阻塞：`atb note {sheet.id} \"卡在…，需要…\"`")
    milestone = "测试通过，请评审" if test_cmd else "改动已完成，请评审"
    parts.append(f"- 提交评审前：`atb note {sheet.id} \"{milestone}\"`")
    parts.append("")
    parts.append("## 回报格式")
    parts.append("")
    parts.append("请回报以下内容：")
    parts.append("- 改了哪些文件")
    parts.append("- 测试结果（通过/失败的用例数）" if test_cmd else "- 未配置测试命令，请说明实际做过的检查")
    parts.append("- 分支名")
    parts.append("- 遇到的问题")
    parts.append("")
    parts.append("## 任务正文")
    parts.append("")
    parts.append(body)
    return "\n".join(parts)


def _render_en(
    sheet: Sheet, worktree: str, branch: str, test_cmd: str,
    rework: str, body: str, sync_hint: str = "",
) -> str:
    parts: list[str] = []
    if rework.strip():
        parts.append("## ⚠️⚠️ REWORK (handle first) ⚠️⚠️\n")
        parts.append(rework.strip())
        hint = _rework_hint(sheet, "en", test_cmd)
        if hint:
            parts.append("")
            parts.append(hint)
        parts.append("")

    parts.append(f"# Task handoff: {sheet.id} {sanitize_inline_text(sheet.title)}")
    parts.append("")
    parts.append("## Worktree")
    parts.append("")
    parts.append(f"- worktree (absolute path): {inline_code(worktree)}")
    parts.append(f"- branch: {inline_code(branch)}")
    parts.append("")
    parts.extend(command_block(location(worktree)))
    parts.append("")
    if sync_hint:
        parts.append(sync_hint)
        parts.append("")
    parts.append("## Allowed (allow)")
    parts.append("")
    parts.append(_bullet(sheet.allow, "(no restrictions)"))
    parts.append("")
    parts.append("## Forbidden (deny)")
    parts.append("")
    parts.append(_bullet(sheet.deny, "(none)"))
    parts.append("")
    parts.append("## Rules")
    parts.append("")
    parts.append("- Do NOT push. Do NOT merge.")
    parts.append("- Do NOT modify files outside the allow list.")
    if test_cmd:
        parts.append(f"- Run the tests before committing: {inline_code(test_command(test_cmd))}.")
    parts.append("")
    parts.append("## Progress notes")
    parts.append("")
    parts.append(
        f"In the task worktree, run `atb note {sheet.id} \"…\"` at three "
        f"moments: when you start, when you are blocked, and right before "
        f"handing to review. When blocked, say what is stuck and who must "
        f"do what."
    )
    parts.append("")
    parts.append(f"- start: `atb note {sheet.id} \"starting: …\"`")
    parts.append(f"- blocked: `atb note {sheet.id} \"blocked on …; need …\"`")
    milestone = "tests pass, ready for review" if test_cmd else "changes ready for review"
    parts.append(f"- before review: `atb note {sheet.id} \"{milestone}\"`")
    parts.append("")
    parts.append("## Report format")
    parts.append("")
    parts.append("Report the following:")
    parts.append("- which files you changed")
    parts.append("- test results (passed/failed counts)" if test_cmd else "- any checks performed (no test command configured)")
    parts.append("- the branch name")
    parts.append("- any problems you hit")
    parts.append("")
    parts.append("## Task body")
    parts.append("")
    parts.append(body)
    return "\n".join(parts)
