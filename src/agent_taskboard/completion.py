"""Dynamic shell completion generation and fast task-ID lookup.

Completion scripts for zsh, bash, fish and PowerShell are generated directly from the
live ``argparse.ArgumentParser`` so newly added subcommands and flags appear
automatically without maintaining a hand-written list. For example,
``doctor --perf`` is emitted as ``--perf`` in zsh/bash and ``-l perf`` in fish
without importing the doctor module or running any of its probes.
All four shells take the values for ``lint --format`` and ``check --format``
from the parser's choices without importing the CI renderers.
MCP install/uninstall clients and scopes use the same choice handling.
The MCP --target FILE metavar requests path completion in all three shells.

Task-ID completion runs through the hidden ``atb __complete-ids`` fast path,
which walks up from the current working directory to find ``.taskboard/tasks/``
and parses only the TOML header (between the ``+++`` fences) of each task
sheet—no git subprocesses and no session-store scans.  The hot path imports
the shared sheet helpers but avoids the CLI parser, Git and adapters.
"""

from __future__ import annotations

import os
import stat
import sys

from . import sheet

#: Shells supported by ``atb completion <shell>``.
SUPPORTED_SHELLS: tuple[str, ...] = ("zsh", "bash", "fish", "powershell")

#: Known task statuses (kept in sync with ``sheet.STATUSES``).
_STATUSES: tuple[str, ...] = (
    "todo",
    "doing",
    "review",
    "rework",
    "done",
    "dropped",
)

#: Per-subcommand status-filter hints for positional task-ID completion.
#: Mapping of ``subcommand -> (comma_separated_statuses, fallback_to_all)``.
#: Any subcommand not listed here completes all tasks without filtering.
TASK_ID_STATUS_FILTERS: dict[str, tuple[str, bool]] = {
    "start": ("todo", False),
    "review": ("review,doing", True),
    "done": ("review,doing", True),
    "rework": ("doing,review,rework", True),
    "check": ("doing,review,rework", True),
    "diff": ("doing,review,rework", True),
    "pr": ("review,doing,rework", True),
    "sync": ("doing,review,rework", True),
    "run": ("todo,doing,rework", True),
    "edit": ("todo,doing,review,rework", True),
    "gc": ("done,dropped", True),
    "archive": ("done,dropped", True),
}

_FILE_METAVARS = frozenset({"FILE", "@FILE|-"})
_FILE_DESTS = frozenset({"out", "html", "body"})
_DIR_METAVARS = frozenset({"DIR", "WORKTREE"})
_DIR_DESTS = frozenset({"copy_to"})
_TASK_ID_OPTION_DESTS = frozenset({"depends"})

_HEADER_CHUNK_BYTES = 1024
_MAX_HEADER_BYTES = 16384


# --------------------------------------------------------------------------- #
# Fast task-ID completion (__complete-ids) — stdlib os/stat/sys only on hot path
# --------------------------------------------------------------------------- #

def _plain(path: str, kind) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return (kind(info.st_mode) and not getattr(info, "st_reparse_tag", 0)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _pointer(path: str) -> str:
    if not _plain(path, stat.S_ISREG):
        raise ValueError("expected regular Git pointer")
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 4096:
            raise ValueError("invalid Git pointer size")
        raw = os.read(fd, info.st_size + 1)
        if len(raw) != info.st_size or not os.path.samestat(info, os.lstat(path)):
            raise ValueError("Git pointer changed")
    finally:
        os.close(fd)
    line = os.fsdecode(raw[:-2] if raw.endswith(b"\r\n") else raw.removesuffix(b"\n"))
    if not line.strip() or len(line.splitlines()) != 1 or any(c in line for c in "\r\n\0"):
        raise ValueError("expected a single Git pointer")
    return line


def _pointer_target(base: str, raw: str, *, file: bool = False) -> str:
    """Walk the original components before allowing '..' to cancel a step."""
    path = os.path.join(base, raw)
    if os.altsep:
        path = path.replace(os.altsep, os.sep)
    drive, tail = os.path.splitdrive(path)
    if not tail.startswith(os.sep):
        raise ValueError("expected absolute Git pointer")
    current = drive + os.sep
    parts = tail.split(os.sep)
    for index, part in enumerate(parts):
        if file and index == len(parts) - 1:
            if not part or part in (".", ".."):
                raise ValueError("expected a file pointer")
            current = os.path.join(current, part)
            if not _plain(current, stat.S_ISREG):
                raise ValueError("unsafe Git backlink")
        elif part == "..":
            current = os.path.dirname(current)
        elif part not in ("", "."):
            current = os.path.join(current, part)
            if not _plain(current, stat.S_ISDIR):
                raise ValueError("unsafe Git directory")
    return current


def _linked_board(root: str, marker: str) -> str | None:
    """Require reciprocal Git registration without spawning Git on Tab."""
    try:
        pointer = _pointer(marker)
        if not pointer.startswith("gitdir: ") or not pointer[8:].strip():
            return None
        gitdir = _pointer_target(root, pointer[8:])
        registry = os.path.dirname(gitdir)
        common = os.path.dirname(registry)
        if (os.path.normcase(os.path.realpath(gitdir)) != os.path.normcase(gitdir)
                or os.path.basename(registry) != "worktrees"
                or not all(_plain(p, stat.S_ISDIR) for p in (common, registry, gitdir))):
            return None
        for name, expected in (("commondir", common), ("gitdir", marker)):
            raw = _pointer(os.path.join(gitdir, name))
            target = _pointer_target(gitdir, raw, file=name == "gitdir")
            if os.path.normcase(target) != os.path.normcase(expected):
                return None
        if os.path.basename(common) != ".git":
            # A registered checkout backed by bare storage has no coordinator
            # directory. Never treat the storage parent as a board owner.
            if not (_plain(os.path.join(common, "HEAD"), stat.S_ISREG)
                    and _plain(os.path.join(common, "objects"), stat.S_ISDIR)
                    and _plain(os.path.join(common, "refs"), stat.S_ISDIR)):
                return None
            return os.path.join(root, ".taskboard")
        return os.path.join(os.path.dirname(common), ".taskboard")
    except (OSError, ValueError):
        return None


def find_tasks_dir(start: str | os.PathLike[str] | None = None) -> str | None:
    """Only use a nested board if there is no enclosing Git checkout."""
    try:
        current = os.path.realpath(os.fspath(start) if start is not None else os.getcwd())
        if os.path.isfile(current):
            current = os.path.dirname(current)
        fallback = None
        while True:
            marker = os.path.join(current, ".git")
            board = os.path.join(current, ".taskboard")
            if os.path.lexists(marker):
                if not _plain(marker, stat.S_ISDIR):
                    if not _plain(marker, stat.S_ISREG):
                        return None
                    main = _linked_board(current, marker)
                    if main is None:
                        return None
                    if _configured(main) or not _configured(board):
                        board = main
                return _tasks(board)
            if fallback is None:
                fallback = _tasks(board)
            parent = os.path.dirname(current)
            if parent == current:
                return fallback
            current = parent
    except (OSError, ValueError):
        return None


def _tasks(board: str) -> str | None:
    tasks = os.path.join(board, "tasks")
    if _plain(board, stat.S_ISDIR) and _plain(tasks, stat.S_ISDIR):
        return tasks
    return None


def _configured(board: str) -> bool:
    return _plain(board, stat.S_ISDIR) and _plain(os.path.join(board, "config.toml"), stat.S_ISREG)


def _extract_header_text(path: str) -> str | None:
    """Read only the text between the opening and closing ``+++`` fences."""
    try:
        before = os.lstat(path)
        if (
            not stat.S_ISREG(before.st_mode)
            or getattr(before, "st_reparse_tag", 0)
            or (
                getattr(before, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            )
        ):
            return None
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(path, flags)
        try:
            after = os.fstat(fd)
            if (
                not stat.S_ISREG(after.st_mode)
                or getattr(after, "st_reparse_tag", 0)
                or (
                    getattr(after, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                )
                or not os.path.samestat(before, after)
            ):
                os.close(fd)
                return None
            handle = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            raw = handle.read(_HEADER_CHUNK_BYTES)
            if raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            # Opening line must be +++ followed by \n or \r\n.
            nl = raw.find(b"\n")
            if nl == -1:
                return None
            first = raw[:nl]
            if first.endswith(b"\r"):
                first = first[:-1]
            if first != b"+++":
                return None

            pos = nl + 1
            while True:
                # Scan for a line that is exactly +++
                scan = pos
                while scan < len(raw):
                    line_end = raw.find(b"\n", scan)
                    if line_end == -1:
                        break
                    line = raw[scan:line_end]
                    if line.endswith(b"\r"):
                        line = line[:-1]
                    if line == b"+++":
                        return raw[nl + 1:scan].decode("utf-8", errors="replace")
                    scan = line_end + 1
                else:
                    # Reached end of buffer; check if remaining tail is +++ at EOF
                    tail = raw[scan:]
                    if tail.endswith(b"\r"):
                        tail = tail[:-1]
                    if tail == b"+++":
                        return raw[nl + 1:scan].decode("utf-8", errors="replace")

                if len(raw) >= _MAX_HEADER_BYTES:
                    return None
                more = handle.read(_HEADER_CHUNK_BYTES)
                if not more:
                    tail = raw[scan:]
                    if tail.endswith(b"\r"):
                        tail = tail[:-1]
                    if tail == b"+++":
                        return raw[nl + 1:scan].decode("utf-8", errors="replace")
                    return None
                pos = scan
                raw += more
    except OSError:
        return None


def _parse_simple_toml_header(header_text: str) -> tuple[str, str, str] | None | bool:
    """Fast path for simple ``key = "value"`` TOML headers.

    Returns ``(id, status, title)`` on clean match, ``None`` if required fields
    are clearly missing, or ``False`` to signal that full ``tomllib`` parsing
    is needed (e.g. escaped strings, single quotes, or unusual syntax).
    """
    fields: dict[str, str] = {}
    for raw_line in header_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        eq = line.find("=")
        if eq <= 0:
            return False
        key = line[:eq].strip()
        if key not in ("id", "status", "title"):
            continue
        val = line[eq + 1:].strip()
        if len(val) < 2 or val[0] != '"' or val[-1] != '"':
            return False
        inner = val[1:-1]
        if "\\" in inner or '"' in inner:
            return False
        fields[key] = inner

    task_id = fields.get("id")
    status = fields.get("status")
    if not task_id or not status:
        return None
    title = " ".join(fields.get("title", "").split())
    return task_id, status, title


def _parse_header_fields(path: str) -> tuple[str, str, str] | None:
    """Read ``(id, status, title)`` from a task sheet's TOML header only."""
    header_text = _extract_header_text(path)
    if header_text is None:
        return None

    fast = _parse_simple_toml_header(header_text)
    if fast is not False:
        return fast  # either (id, status, title) or None

    import tomllib

    try:
        data = tomllib.loads(header_text)
    except (ValueError, RecursionError):
        return None

    if not isinstance(data, dict):
        return None
    task_id = data.get("id")
    status = data.get("status")
    title = data.get("title", "")
    if not isinstance(task_id, str) or not task_id:
        return None
    if not isinstance(status, str) or not status:
        return None
    if not isinstance(title, str):
        title = ""
    return task_id, status, " ".join(title.split())


def _read_header_fields(path: str) -> tuple[str, str, str] | None:
    fields = _parse_header_fields(path)
    if fields:
        tid = fields[0]
        # Bound header size for interactive completion.
        if (0 < len(tid) <= 128 and tid.isascii() and tid[0].isalnum()
                and all(c.isalnum() or c in "_-" for c in tid)
                and tid == os.path.splitext(os.path.basename(path))[0]):
            title = "".join(c for c in fields[2] if c.isprintable())
            return tid, fields[1], title
    return None


_task_id_sort_key = sheet.task_id_sort_key


def _parse_status_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def complete_task_ids(
    start: str | os.PathLike[str] | None = None,
    *,
    statuses: list[str] | tuple[str, ...] | None = None,
    fallback: bool = False,
) -> list[tuple[str, str]]:
    """Return ``[(task_id, title), ...]`` from ``.taskboard/tasks/``.

    When ``statuses`` is non-empty, only tasks whose status is in ``statuses``
    are returned, ordered by status position in ``statuses`` and then naturally
    by task ID.  If ``fallback`` is True and no task matches ``statuses``, all
    tasks are returned instead.
    """
    tasks_dir = find_tasks_dir(start)
    if tasks_dir is None:
        return []

    records: list[tuple[str, str, str]] = []
    try:
        with os.scandir(tasks_dir) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".md"):
                    continue
                try:
                    if not _plain(entry.path, stat.S_ISREG):
                        continue
                except OSError:
                    continue
                fields = _read_header_fields(entry.path)
                if fields is not None:
                    records.append(fields)
    except OSError:
        return []

    if not records:
        return []

    ordered_statuses = [s for s in (statuses or ()) if s]
    if ordered_statuses:
        rank = {status: idx for idx, status in enumerate(ordered_statuses)}
        matched = [rec for rec in records if rec[1] in rank]
        if matched:
            matched.sort(key=lambda rec: (rank[rec[1]], _task_id_sort_key(rec[0])))
            return [(tid, title) for tid, _, title in matched]
        if not fallback:
            return []

    records.sort(key=lambda rec: _task_id_sort_key(rec[0]))
    return [(tid, title) for tid, _, title in records]


def main_complete_ids(
    argv: list[str],
    *,
    start: str | os.PathLike[str] | None = None,
    stdout=None,
) -> int:
    """Fast entry point for the hidden ``atb __complete-ids`` subcommand."""
    out = stdout if stdout is not None else sys.stdout
    if stdout is None:
        reconfigure = getattr(out, "reconfigure", None)
        if reconfigure is not None:
            # newline="\n": shells read this through $(...); on Windows a text
            # stdout would emit \r\n and Git Bash would keep the \r in each ID.
            reconfigure(encoding="utf-8", errors="replace", newline="\n")

    status_raw: str | None = None
    fallback = False
    plain = False

    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg in ("-h", "--help"):
            out.write(
                "usage: atb __complete-ids [--status S1,S2] [--fallback] [--plain]\n"
            )
            return 0
        if arg == "--status":
            if idx + 1 >= len(argv):
                return 0
            status_raw = argv[idx + 1]
            idx += 2
            continue
        if arg.startswith("--status="):
            status_raw = arg.split("=", 1)[1]
            idx += 1
            continue
        if arg == "--fallback":
            fallback = True
            idx += 1
            continue
        if arg == "--plain":
            plain = True
            idx += 1
            continue
        idx += 1

    items = complete_task_ids(
        start,
        statuses=_parse_status_list(status_raw),
        fallback=fallback,
    )
    if not items:
        return 0

    if plain:
        lines = [f"{tid}\n" for tid, _ in items]
    else:
        lines = [
            f"{tid}\t{title}\n" if title else f"{tid}\n"
            for tid, title in items
        ]
    out.write("".join(lines))
    return 0


# --------------------------------------------------------------------------- #
# Argparse introspection (only used by ``atb completion <shell>``)
# --------------------------------------------------------------------------- #

class _OptionSpec:
    __slots__ = (
        "flags",
        "dest",
        "help",
        "takes_value",
        "repeatable",
        "choices",
        "value_kind",
        "metavar",
    )

    def __init__(
        self,
        flags: tuple[str, ...],
        dest: str,
        help: str,
        takes_value: bool,
        repeatable: bool,
        choices: tuple[str, ...] = (),
        value_kind: str = "any",
        metavar: str = "",
    ) -> None:
        self.flags = flags
        self.dest = dest
        self.help = help
        self.takes_value = takes_value
        self.repeatable = repeatable
        self.choices = choices
        self.value_kind = value_kind
        self.metavar = metavar

    @property
    def choice_words(self) -> str:
        """Preserve argparse's choice order in all three shell scripts."""
        return " ".join(self.choices)


class _PositionalSpec:
    __slots__ = ("dest", "help", "repeatable", "choices", "value_kind", "task_filter")

    def __init__(
        self,
        dest: str,
        help: str,
        repeatable: bool,
        choices: tuple[str, ...] = (),
        value_kind: str = "any",
        task_filter: tuple[str, bool] | None = None,
    ) -> None:
        self.dest = dest
        self.help = help
        self.repeatable = repeatable
        self.choices = choices
        self.value_kind = value_kind
        self.task_filter = task_filter


class _SubcommandSpec:
    __slots__ = ("name", "help", "options", "positionals")

    def __init__(
        self,
        name: str,
        help: str,
        options: list[_OptionSpec],
        positionals: list[_PositionalSpec],
    ) -> None:
        self.name = name
        self.help = help
        self.options = options
        self.positionals = positionals


class _CliSpec:
    __slots__ = ("prog", "global_options", "subcommands")

    def __init__(
        self,
        prog: str,
        global_options: list[_OptionSpec],
        subcommands: list[_SubcommandSpec],
    ) -> None:
        self.prog = prog
        self.global_options = global_options
        self.subcommands = subcommands


def _clean_help(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(str(text).split())


def _metavar_str(action) -> str:
    mv = getattr(action, "metavar", None)
    if isinstance(mv, tuple):
        return str(mv[0]) if mv else ""
    if isinstance(mv, str):
        return mv
    return ""


def _option_value_kind(action, help_text: str) -> tuple[str, tuple[str, ...]]:
    choices = getattr(action, "choices", None)
    if choices is not None:
        return "choices", tuple(str(c) for c in choices)
    dest = getattr(action, "dest", "")
    mv = _metavar_str(action)
    help_lower = help_text.lower()
    if dest in _TASK_ID_OPTION_DESTS or "task id" in help_lower:
        return "task_id", ()
    if dest == "status" and "status" in help_lower:
        return "choices", _STATUSES
    if mv in _DIR_METAVARS or dest in _DIR_DESTS:
        return "dir", ()
    if mv in _FILE_METAVARS or dest in _FILE_DESTS:
        return "file", ()
    return "any", ()


def _positional_value_kind(
    cmd_name: str, action, help_text: str
) -> tuple[str, tuple[str, ...], tuple[str, bool] | None]:
    choices = getattr(action, "choices", None)
    if choices is not None:
        return "choices", tuple(str(c) for c in choices), None
    dest = getattr(action, "dest", "")
    mv = _metavar_str(action)
    help_lower = help_text.lower()
    if (
        dest in ("id", "ids")
        or mv.upper() in ("ID", "IDS", "TASK_ID")
        or "task id" in help_lower
    ):
        return "task_id", (), TASK_ID_STATUS_FILTERS.get(cmd_name)
    if mv in _DIR_METAVARS:
        return "dir", (), None
    if mv in _FILE_METAVARS:
        return "file", (), None
    return "any", (), None


def _extract_option(action, argparse_mod) -> _OptionSpec | None:
    if getattr(action, "help", None) == argparse_mod.SUPPRESS:
        return None
    flags = tuple(action.option_strings)
    if not flags:
        return None
    help_text = _clean_help(getattr(action, "help", None))
    takes_value = action.nargs != 0
    repeatable = isinstance(
        action,
        (
            argparse_mod._AppendAction,
            argparse_mod._AppendConstAction,
            argparse_mod._ExtendAction,
        ),
    )
    if takes_value:
        value_kind, choices = _option_value_kind(action, help_text)
    else:
        value_kind, choices = "none", ()
    metavar = _metavar_str(action) or getattr(action, "dest", "value")
    return _OptionSpec(
        flags=flags,
        dest=getattr(action, "dest", ""),
        help=help_text,
        takes_value=takes_value,
        repeatable=repeatable,
        choices=choices,
        value_kind=value_kind,
        metavar=metavar,
    )


def _extract_positional(cmd_name: str, action, argparse_mod) -> _PositionalSpec | None:
    if getattr(action, "help", None) == argparse_mod.SUPPRESS:
        return None
    help_text = _clean_help(getattr(action, "help", None))
    nargs = action.nargs
    repeatable = (
        nargs in ("*", "+", argparse_mod.REMAINDER)
        or (isinstance(nargs, int) and nargs > 1)
    )
    value_kind, choices, task_filter = _positional_value_kind(
        cmd_name, action, help_text
    )
    return _PositionalSpec(
        dest=getattr(action, "dest", "arg"),
        help=help_text,
        repeatable=repeatable,
        choices=choices,
        value_kind=value_kind,
        task_filter=task_filter,
    )


def _extract_spec(parser) -> _CliSpec:
    import argparse

    prog = (parser.prog or "atb").split()[0]
    global_options: list[_OptionSpec] = []
    subcommands: list[_SubcommandSpec] = []

    sub_action = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            sub_action = action
        elif action.option_strings:
            opt = _extract_option(action, argparse)
            if opt is not None:
                global_options.append(opt)

    if sub_action is not None:
        help_by_name: dict[str, str] = {}
        for pseudo in getattr(sub_action, "_choices_actions", ()):
            key = getattr(pseudo, "dest", None) or getattr(pseudo, "metavar", None)
            if key:
                help_by_name[str(key)] = _clean_help(getattr(pseudo, "help", None))

        for name, subparser in sub_action.choices.items():
            if name.startswith("__"):
                continue
            cmd_help = help_by_name.get(name) or _clean_help(
                getattr(subparser, "description", None)
            )
            options: list[_OptionSpec] = []
            positionals: list[_PositionalSpec] = []
            for action in subparser._actions:
                if action.option_strings:
                    opt = _extract_option(action, argparse)
                    if opt is not None:
                        options.append(opt)
                elif not isinstance(action, argparse._SubParsersAction):
                    pos = _extract_positional(name, action, argparse)
                    if pos is not None:
                        positionals.append(pos)
            subcommands.append(
                _SubcommandSpec(
                    name=name,
                    help=cmd_help,
                    options=options,
                    positionals=positionals,
                )
            )

    return _CliSpec(
        prog=prog,
        global_options=global_options,
        subcommands=subcommands,
    )


# --------------------------------------------------------------------------- #
# Zsh completion generator
# --------------------------------------------------------------------------- #

def _zsh_sq(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _zsh_escape_desc(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace(":", "\\:")
    )


def _zsh_task_action(task_filter: tuple[str, bool] | None, fn_name: str) -> str:
    if task_filter is None:
        return f"{{{fn_name}}}"
    status_csv, fallback = task_filter
    args = f"--status {status_csv}"
    if fallback:
        args += " --fallback"
    return f"{{{fn_name} {args}}}"


def _zsh_option_specs(opt: _OptionSpec, complete_ids_fn: str) -> list[str]:
    prefix = "*" if opt.repeatable else ""
    desc = f"[{_zsh_escape_desc(opt.help)}]" if opt.help else ""
    suffix = ""
    if opt.takes_value:
        mv = _zsh_escape_desc(opt.metavar.lower())
        if opt.value_kind == "choices":
            suffix = f":{mv}:({opt.choice_words})"
        elif opt.value_kind == "file":
            suffix = f":{mv}:_files"
        elif opt.value_kind == "dir":
            suffix = f":{mv}:_files -/"
        elif opt.value_kind == "task_id":
            suffix = f":task id:{{{complete_ids_fn}}}"
        else:
            suffix = f":{mv}:"
    return [_zsh_sq(f"{prefix}{flag}{desc}{suffix}") for flag in opt.flags]


def _zsh_positional_spec(
    index: int, pos: _PositionalSpec, complete_ids_fn: str
) -> str:
    slot = "*" if pos.repeatable else str(index)
    label = _zsh_escape_desc(pos.dest.replace("_", " "))
    if pos.value_kind == "task_id":
        action = _zsh_task_action(pos.task_filter, complete_ids_fn)
        return _zsh_sq(f"{slot}:task id:{action}")
    if pos.value_kind == "choices":
        choices = " ".join(pos.choices)
        return _zsh_sq(f"{slot}:{label}:({choices})")
    if pos.value_kind == "file":
        return _zsh_sq(f"{slot}:{label}:_files")
    if pos.value_kind == "dir":
        return _zsh_sq(f"{slot}:{label}:_files -/")
    return _zsh_sq(f"{slot}:{label}:")


def _render_zsh(spec: _CliSpec) -> str:
    prog = spec.prog
    fn = f"_{prog}"
    ids_fn = f"_{prog}_complete_ids"

    lines: list[str] = [
        f"#compdef {prog}",
        f"# zsh completion for {prog} (generated dynamically from argparse)",
        "",
        f"{ids_fn}() {{",
        "  local -a _items",
        "  local _id _title _escaped_id _escaped_title _output _line",
        f'  local _cmd="${{_atb_bin:-{prog}}}"',
        '  _output="$("$_cmd" __complete-ids "$@" 2>/dev/null)" || return 0',
        '  [[ -z "$_output" ]] && return 0',
        "  _output+=$'\\n'",
        '  while [[ -n "$_output" ]]; do',
        "    _line=\"${_output%%$'\\n'*}\"",
        "    _output=\"${_output#*$'\\n'}\"",
        "    _id=\"${_line%%$'\\t'*}\"",
        '    _title=""',
        "    if [[ $_line == *$'\\t'* ]]; then _title=\"${_line#*$'\\t'}\"; fi",
        '    [[ -z "$_id" ]] && continue',
        '    _escaped_id="${_id//:/\\\\:}"',
        '    if [[ -n "$_title" ]]; then',
        '      _escaped_title="${_title//\\\\/\\\\\\\\}"',
        '      _items+=("${_escaped_id}:${_escaped_title}")',
        "    else",
        '      _items+=("${_escaped_id}")',
        "    fi",
        "  done",
        "  (( ${#_items[@]} > 0 )) && _describe -V -t tasks 'task id' _items",
        "}",
        "",
        f"{fn}() {{",
        "  local context state state_descr line",
        f'  local _atb_bin="${{words[1]:-{prog}}}"',
        "  typeset -A opt_args",
        "",
        "  _arguments -C \\",
    ]

    for opt in spec.global_options:
        for item in _zsh_option_specs(opt, ids_fn):
            lines.append(f"    {item} \\")
    lines.append("    '1: :->command' \\")
    lines.append("    '*::arg:->args'")
    lines.append("")
    lines.append("  case $state in")
    lines.append("    command)")
    lines.append("      local -a commands")
    lines.append("      commands=(")
    for sub in spec.subcommands:
        escaped_name = sub.name.replace(":", "\\:")
        entry = f"{escaped_name}:{sub.help}" if sub.help else escaped_name
        lines.append(f"        {_zsh_sq(entry)}")
    lines.append("      )")
    lines.append(f"      _describe -t commands '{prog} command' commands")
    lines.append("      ;;")
    lines.append("    args)")
    lines.append('      case "$words[1]" in')

    for sub in spec.subcommands:
        lines.append(f"        {sub.name})")
        arg_specs: list[str] = []
        for opt in sub.options:
            arg_specs.extend(_zsh_option_specs(opt, ids_fn))
        for pos_idx, pos in enumerate(sub.positionals, start=1):
            arg_specs.append(_zsh_positional_spec(pos_idx, pos, ids_fn))
        if arg_specs:
            lines.append("          _arguments \\")
            for idx, item in enumerate(arg_specs):
                cont = " \\" if idx + 1 < len(arg_specs) else ""
                lines.append(f"            {item}{cont}")
        else:
            lines.append("          _arguments")
        lines.append("          ;;")

    lines.extend(
        [
            "      esac",
            "      ;;",
            "  esac",
            "}",
            "",
            f'if [ "$funcstack[1]" = "{fn}" ]; then',
            f'  {fn} "$@"',
            "elif (( $+functions[compdef] )); then",
            f"  compdef {fn} {prog}",
            "fi",
            "",
        ]
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Bash completion generator (Bash 3.2+ compatible)
# --------------------------------------------------------------------------- #

def _bash_dq(text: str) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _bash_task_call(task_filter: tuple[str, bool] | None, ids_fn: str) -> str:
    if task_filter is None:
        return f'{ids_fn} "$cur"'
    status_csv, fallback = task_filter
    extra = f"--status {status_csv}"
    if fallback:
        extra += " --fallback"
    return f'{ids_fn} "$cur" {extra}'


def _render_bash(spec: _CliSpec) -> str:
    prog = spec.prog
    fn = f"_{prog}_completions"
    ids_fn = f"_{prog}_complete_ids"

    global_flags = " ".join(
        flag for opt in spec.global_options for flag in opt.flags
    )
    subcommand_names = " ".join(sub.name for sub in spec.subcommands)

    lines: list[str] = [
        f"# bash completion for {prog} (generated dynamically from argparse)",
        "",
        f"{ids_fn}() {{",
        '    local cur="$1"',
        "    shift",
        "    local ids item",
        f'    ids="$("${{COMP_WORDS[0]:-{prog}}}" __complete-ids --plain "$@" 2>/dev/null)" || return 0',
        '    COMPREPLY=()',
        "    ids+=$'\\n'",
        '    while [[ -n "$ids" ]]; do',
        "        item=\"${ids%%$'\\n'*}\"",
        "        ids=\"${ids#*$'\\n'}\"",
        '        [[ -n "$item" && "$item" == "$cur"* ]] && COMPREPLY+=("$item")',
        "    done",
        '    return 0',
        "}",
        "",
        f"{fn}() {{",
        "    local cur prev cmd cmd_idx i pos_count skip_next word",
        "    COMPREPLY=()",
        '    cur="${COMP_WORDS[COMP_CWORD]}"',
        '    prev=""',
        '    if [ "$COMP_CWORD" -gt 0 ]; then',
        '        prev="${COMP_WORDS[COMP_CWORD-1]}"',
        "    fi",
        "",
        f"    local global_opts={_bash_dq(global_flags)}",
        f"    local subcommands={_bash_dq(subcommand_names)}",
        "",
        '    cmd=""',
        "    cmd_idx=0",
        "    i=1",
        '    while [ "$i" -lt "$COMP_CWORD" ]; do',
        '        case "${COMP_WORDS[$i]}" in',
        "            -*) ;;",
        "            *)",
        '                cmd="${COMP_WORDS[$i]}"',
        '                cmd_idx="$i"',
        "                break",
        "                ;;",
        "        esac",
        "        i=$((i + 1))",
        "    done",
        "",
        '    if [ -z "$cmd" ]; then',
        '        if [[ "$cur" == -* ]]; then',
        '            COMPREPLY=( $(compgen -W "$global_opts" -- "$cur") )',
        "        else",
        '            COMPREPLY=( $(compgen -W "$subcommands" -- "$cur") )',
        "        fi",
        "        return 0",
        "    fi",
        "",
        '    case "$cmd" in',
    ]

    for sub in spec.subcommands:
        lines.append(f"        {sub.name})")
        all_flags = " ".join(flag for opt in sub.options for flag in opt.flags)
        value_opts = [opt for opt in sub.options if opt.takes_value]
        value_flags_pattern = "|".join(
            flag for opt in value_opts for flag in opt.flags
        )

        if value_opts:
            lines.append('            case "$prev" in')
            for opt in value_opts:
                pat = "|".join(opt.flags)
                if opt.value_kind == "choices":
                    choices_str = _bash_dq(opt.choice_words)
                    lines.append(
                        f'                {pat}) COMPREPLY=( $(compgen -W {choices_str} -- "$cur") ); return 0 ;;'
                    )
                elif opt.value_kind == "file":
                    lines.append(
                        f'                {pat}) COMPREPLY=( $(compgen -f -- "$cur") ); return 0 ;;'
                    )
                elif opt.value_kind == "dir":
                    lines.append(
                        f'                {pat}) COMPREPLY=( $(compgen -d -- "$cur") ); return 0 ;;'
                    )
                elif opt.value_kind == "task_id":
                    lines.append(
                        f'                {pat}) {ids_fn} "$cur"; return 0 ;;'
                    )
                else:
                    lines.append(f"                {pat}) return 0 ;;")
            lines.append("            esac")

        lines.append('            if [[ "$cur" == -* ]]; then')
        lines.append(
            f'                COMPREPLY=( $(compgen -W {_bash_dq(all_flags)} -- "$cur") )'
        )
        lines.append("                return 0")
        lines.append("            fi")

        if sub.positionals:
            lines.append("            pos_count=0")
            lines.append("            skip_next=0")
            lines.append("            i=$((cmd_idx + 1))")
            lines.append('            while [ "$i" -lt "$COMP_CWORD" ]; do')
            lines.append('                word="${COMP_WORDS[$i]}"')
            lines.append('                if [ "$skip_next" -eq 1 ]; then')
            lines.append("                    skip_next=0")
            lines.append("                else")
            lines.append('                    case "$word" in')
            if value_flags_pattern:
                lines.append(f"                        {value_flags_pattern})")
                lines.append("                            skip_next=1")
                lines.append("                            ;;")
            lines.append("                        -*) ;;")
            lines.append("                        *)")
            lines.append("                            pos_count=$((pos_count + 1))")
            lines.append("                            ;;")
            lines.append("                    esac")
            lines.append("                fi")
            lines.append("                i=$((i + 1))")
            lines.append("            done")

            lines.append('            case "$pos_count" in')
            for pos_idx, pos in enumerate(sub.positionals):
                pat = "*" if pos.repeatable else str(pos_idx)
                if pos.value_kind == "task_id":
                    call = _bash_task_call(pos.task_filter, ids_fn)
                    lines.append(f"                {pat}) {call} ;;")
                elif pos.value_kind == "choices":
                    choices_str = _bash_dq(" ".join(pos.choices))
                    lines.append(
                        f'                {pat}) COMPREPLY=( $(compgen -W {choices_str} -- "$cur") ) ;;'
                    )
                elif pos.value_kind == "file":
                    lines.append(
                        f'                {pat}) COMPREPLY=( $(compgen -f -- "$cur") ) ;;'
                    )
                elif pos.value_kind == "dir":
                    lines.append(
                        f'                {pat}) COMPREPLY=( $(compgen -d -- "$cur") ) ;;'
                    )
                else:
                    lines.append(f"                {pat}) ;;")
            lines.append("            esac")

        lines.append("            ;;")

    lines.extend(
        [
            "        *)",
            "            ;;",
            "    esac",
            "}",
            "",
            f"complete -F {fn} {prog}",
            "",
        ]
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Fish completion generator
# --------------------------------------------------------------------------- #

def _fish_sq(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _fish_flag_args(opt: _OptionSpec) -> list[str]:
    parts: list[str] = []
    for flag in opt.flags:
        if flag.startswith("--"):
            parts.extend(["-l", flag[2:]])
        elif flag.startswith("-") and len(flag) == 2:
            parts.extend(["-s", flag[1:]])
    return parts


def _fish_task_expr(task_filter: tuple[str, bool] | None, ids_fn: str) -> str:
    if task_filter is None:
        return f"({ids_fn})"
    status_csv, fallback = task_filter
    extra = f"--status {status_csv}"
    if fallback:
        extra += " --fallback"
    return f"({ids_fn} {extra})"


def _render_fish(spec: _CliSpec) -> str:
    prog = spec.prog
    no_sub_fn = f"__{prog}_no_subcommand"
    using_sub_fn = f"__{prog}_using_subcommand"
    ids_fn = f"__{prog}_complete_ids"

    lines: list[str] = [
        f"# fish completion for {prog} (generated dynamically from argparse)",
        "",
        f"function {no_sub_fn}",
        "    set -l cmd (commandline -opc)",
        "    set -e cmd[1]",
        "    for arg in $cmd",
        "        switch $arg",
        "            case '-*'",
        "                continue",
        "            case '*'",
        "                return 1",
        "        end",
        "    end",
        "    return 0",
        "end",
        "",
        f"function {using_sub_fn}",
        "    set -l target $argv[1]",
        "    set -l cmd (commandline -opc)",
        "    set -e cmd[1]",
        "    for arg in $cmd",
        "        switch $arg",
        "            case '-*'",
        "                continue",
        "            case '*'",
        '                test "$arg" = "$target"',
        "                return $status",
        "        end",
        "    end",
        "    return 1",
        "end",
        "",
        f"function {ids_fn}",
        f"    {prog} __complete-ids $argv 2>/dev/null",
        "end",
        "",
        f"complete -c {prog} -f",
        "",
    ]

    for opt in spec.global_options:
        parts = ["complete", "-c", prog, "-n", _fish_sq(no_sub_fn)]
        parts.extend(_fish_flag_args(opt))
        if opt.help:
            parts.extend(["-d", _fish_sq(opt.help)])
        lines.append(" ".join(parts))

    lines.append("")
    for sub in spec.subcommands:
        parts = [
            "complete",
            "-c",
            prog,
            "-f",
            "-n",
            _fish_sq(no_sub_fn),
            "-a",
            _fish_sq(sub.name),
        ]
        if sub.help:
            parts.extend(["-d", _fish_sq(sub.help)])
        lines.append(" ".join(parts))

    for sub in spec.subcommands:
        lines.append("")
        cond = _fish_sq(f"{using_sub_fn} {sub.name}")
        for opt in sub.options:
            flag_parts = _fish_flag_args(opt)
            if not flag_parts:
                continue
            parts = ["complete", "-c", prog]
            if opt.value_kind == "file":
                parts.append("-F")
            else:
                parts.append("-f")
            if opt.value_kind == "task_id":
                parts.append("-k")
            parts.extend(["-n", cond])
            parts.extend(flag_parts)
            if opt.takes_value:
                parts.append("-r")
                if opt.value_kind == "choices":
                    parts.extend(["-a", _fish_sq(opt.choice_words)])
                elif opt.value_kind == "dir":
                    parts.extend(["-a", _fish_sq("(__fish_complete_directories)")])
                elif opt.value_kind == "task_id":
                    parts.extend(["-a", _fish_sq(f"({ids_fn})")])
            if opt.help:
                parts.extend(["-d", _fish_sq(opt.help)])
            lines.append(" ".join(parts))

        for pos in sub.positionals:
            if pos.value_kind == "task_id":
                expr = _fish_task_expr(pos.task_filter, ids_fn)
                lines.append(
                    f"complete -c {prog} -f -k -n {cond} -a {_fish_sq(expr)}"
                )
            elif pos.value_kind == "choices":
                choices_str = _fish_sq(" ".join(pos.choices))
                lines.append(
                    f"complete -c {prog} -f -n {cond} -a {choices_str}"
                )
            elif pos.value_kind == "file":
                lines.append(f"complete -c {prog} -F -n {cond}")
            elif pos.value_kind == "dir":
                lines.append(
                    f"complete -c {prog} -f -n {cond} -a '(__fish_complete_directories)'"
                )

    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def _render_powershell(spec: _CliSpec) -> str:
    def quote(value):
        return "'" + value.replace("'", "''") + "'"

    def words(values):
        return "@(" + ", ".join(map(quote, values)) + ")"

    def table(entries):
        rows = (f"        {quote(key)} = {value}" for key, value in entries.items())
        return "@{\n" + "\n".join(rows) + "\n    }"

    options, choices, tasks, repeats = {}, {}, {}, {}

    def slot(key, arg):
        if arg.value_kind == "task_id":
            task_filter = getattr(arg, "task_filter", None)
            args = []
            if task_filter:
                statuses, fallback = task_filter
                args = ["--status", statuses] + (["--fallback"] if fallback else [])
            tasks[key] = words(args)
        else:
            # Even free-form values consume a token, never a task position.
            choices[key] = words(arg.choices)

    def flags(name, opts):
        options[name] = words(flag for opt in opts for flag in opt.flags)
        for opt in opts:
            if opt.takes_value:
                for flag in opt.flags:
                    slot(f"{name} {flag}", opt)

    flags("", spec.global_options)
    for sub in spec.subcommands:
        flags(sub.name, sub.options)
        for index, pos in enumerate(sub.positionals):
            slot(f"{sub.name} {index}", pos)
            if pos.repeatable:
                repeats[sub.name] = index

    return f"""# PowerShell native completion for atb
Register-ArgumentCompleter -Native -CommandName {quote(spec.prog)} -ScriptBlock {{
    param([string]$wordToComplete, $commandAst, $cursorPosition)
    $options = {table(options)}
    $choices = {table(choices)}
    $tasks = {table(tasks)}
    $repeatAt = {table(repeats)}
    $cmd = ''
    $position = 0
    $pending = $null
    $literal = $false
    $elements = $commandAst.CommandElements
    for ($i = 1; $i -lt $elements.Count; $i++) {{
        if ($elements[$i].Extent.StartOffset -ge ($cursorPosition - $wordToComplete.Length)) {{ break }}
        $token = $elements[$i].Extent.Text
        if ($pending) {{ $pending = $null; continue }}
        if ($token -eq '--') {{ $literal = $true; continue }}
        if (!$literal -and $token.StartsWith('-')) {{
            $key = "$cmd $token"
            if ($choices.ContainsKey($key) -or $tasks.ContainsKey($key)) {{ $pending = $key }}
        }} elseif (!$cmd) {{
            $cmd = $token
        }} else {{
            $position++
        }}
    }}
    $items = @()
    if (!$pending -and !$literal -and $wordToComplete.StartsWith('-')) {{
        $items = $options[$cmd]
    }} elseif (!$pending -and !$cmd) {{
        $items = {words(sub.name for sub in spec.subcommands)}
    }} else {{
        if ($repeatAt.ContainsKey($cmd) -and $position -gt $repeatAt[$cmd]) {{
            $position = $repeatAt[$cmd]
        }}
        $key = if ($pending) {{ $pending }} else {{ "$cmd $position" }}
        if ($tasks.ContainsKey($key)) {{
            $filterArgs = $tasks[$key]
            $items = & {quote(spec.prog)} __complete-ids --plain @filterArgs 2>$null
        }} else {{
            $items = $choices[$key]
        }}
    }}
    foreach ($item in $items) {{
        if ($item.StartsWith($wordToComplete, [System.StringComparison]::Ordinal)) {{
            [System.Management.Automation.CompletionResult]::new($item, $item, 'ParameterValue', $item)
        }}
    }}
}}
"""


def generate_completion(shell: str, parser) -> str:
    """Generate a shell completion script from ``parser`` for ``shell``."""
    spec = _extract_spec(parser)
    if shell == "zsh":
        return _render_zsh(spec)
    if shell == "bash":
        return _render_bash(spec)
    if shell == "powershell":
        return _render_powershell(spec)
    if shell == "fish":
        return _render_fish(spec)
    raise ValueError(
        f"unsupported shell {shell!r}; expected one of {', '.join(SUPPORTED_SHELLS)}"
    )
