"""Preview or atomically apply one agent-taskboard MCP client entry."""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import secrets
import stat
import sys
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import _fingerprint, mcp_server
from .config import INSTALLABLE_CLIENTS
from .errors import AtbError

_NAME = "agent-taskboard"
_MAX_CONFIG_BYTES = 1024 * 1024
# (project path, user path), relative to the checkout and the home directory.
_PATHS = {
    "claude": (".mcp.json", ".claude.json"),
    "cursor": (".cursor/mcp.json", ".cursor/mcp.json"),
    "codex": (".codex/config.toml", ".codex/config.toml"),
    "antigravity": (None, ".gemini/antigravity/mcp_config.json"),
    "opencode": ("opencode.json", ".config/opencode/opencode.json"),
    "opencode-v1": ("opencode.json", ".config/opencode/opencode.json"),
}


def scope_for(client: str, scope: str | None) -> str:
    return scope or ("user" if client in ("codex", "antigravity") else "project")


def _target(client: str, scope: str, override: str | None, repo: Path | None) -> Path:
    if override is not None:
        if not override:
            raise AtbError("--target requires a file path")
        return Path(override).expanduser().absolute()
    if client == "generic":
        raise AtbError("generic requires --target FILE or --config FILE")
    project, user = _PATHS[client]
    if scope == "user":
        base = None
        if os.name == "nt" or sys.platform == "win32":
            base = os.environ.get("APPDATA")
        elif sys.platform.startswith("linux"):
            base = os.environ.get("XDG_CONFIG_HOME")
        if base and Path(base).is_absolute():
            return Path(base) / user.removeprefix(".config/").lstrip(".")
        return Path.home() / user
    if project is None:
        raise AtbError("antigravity only supports --scope user or explicit --target")
    if repo is None:
        raise AtbError("--scope project requires a Git repository, --repo or --target")
    return repo / project


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise AtbError("duplicate JSON keys would be lost on update")
    return result


def _invalid_number(value: str) -> None:
    raise AtbError(f"invalid JSON number {value}")


def _json_float(token: str) -> float:
    # The encoder uses the shortest round-tripping float representation.
    # Refuse numbers whose decimal value would change in that representation.
    try:
        exact = Decimal(token)
        value = float(exact)
        if math.isfinite(value) and Decimal(repr(value)) == exact:
            return value
    except (InvalidOperation, OverflowError):
        pass
    raise AtbError("JSON number cannot be rewritten losslessly")


def _json_document(data: dict) -> str:
    encoder = json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False)
    output = bytearray()
    for chunk in encoder.iterencode(data):
        encoded = chunk.encode("utf-8")
        if len(output) + len(encoded) + 1 > _MAX_CONFIG_BYTES:
            raise AtbError("edited config exceeds 1 MiB")
        output.extend(encoded)
    output.extend(b"\n")
    return output.decode("utf-8")


def _json_edit(
    client: str,
    text: str | None,
    entry: dict,
    remove: bool,
    *,
    uninstall_flags: str = "",
) -> tuple[str, str, str]:
    path = {"opencode": ("mcp", "servers"), "opencode-v1": ("mcp",)}.get(client, ("mcpServers",))
    data = {} if text is None else json.loads(
        text, object_pairs_hook=_unique_keys, parse_constant=_invalid_number, parse_float=_json_float,
    )
    if not isinstance(data, dict):
        raise AtbError("JSON config root must be an object")
    other_conflict: str | None = None
    if client in ("opencode", "opencode-v1") and isinstance(data.get("mcp"), dict):
        other = "opencode-v1" if client == "opencode" else "opencode"
        alternate = data["mcp"] if other == "opencode-v1" else data["mcp"].get("servers")
        if isinstance(alternate, dict) and _NAME in alternate:
            other_conflict = other
    servers = data
    for key in path:
        servers = servers.setdefault(key, {})
        if not isinstance(servers, dict):
            raise AtbError(f"JSON container {key!r} must be an object")
    if other_conflict is not None and (not remove or _NAME not in servers):
        raise AtbError(
            f"conflicting {other_conflict} registration for {_NAME}. "
            f"Uninstall it first with 'atb mcp --uninstall {other_conflict}{uninstall_flags} --apply'."
        )

    existing = servers.get(_NAME, {})
    if not isinstance(existing, dict):
        raise AtbError(f"JSON entry {_NAME!r} must be an object")
    # Never include other servers or user secrets in previews.
    snippet = {_NAME: entry}
    for key in reversed(path):
        snippet = {key: snippet}
    preview = json.dumps(snippet, ensure_ascii=False, indent=2)
    if remove:
        preview = "Remove " + ".".join((*path, _NAME))
        if _NAME not in servers:
            return "absent", "", preview
        del servers[_NAME]
        action = "remove"
    else:
        merged = {**existing, **entry}
        if existing == merged:
            return "unchanged", "", preview
        servers[_NAME] = merged
        action = "create" if text is None else "update"
    return action, _json_document(data), preview


def _statements(text: str) -> Iterator[tuple[str, str, str]]:
    """Yield (source, header or assignment key, retained comments) in validated TOML.

    Only LF ends a TOML line. An array can contain strings, comments and
    nested arrays that look exactly like table headers on their own lines.
    """
    start = i = depth = 0
    quote = ""
    comments = []
    key_end = None
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\" and quote[0] == '"':
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                # Multiline strings can end with one or two literal quotes.
                if len(quote) == 3:
                    while i < len(text) and text[i] == quote[0]:
                        i += 1
                quote = ""
                continue
        elif c in "'\"":
            quote = c * 3 if text.startswith(c * 3, i) else c
            i += len(quote)
            continue
        elif c == "#":
            end = text.find("\n", i)
            end = len(text) if end == -1 else end
            left = i
            while left > start and text[left - 1] in " \t":
                left -= 1
            comments.append(text[left:end + 1])
            i = end
            continue
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        elif c == "=" and key_end is None:
            key_end = i
        elif c == "\n" and depth == 0:
            raw = text[start:i + 1]
            key = raw.strip(" \t\r\n") if key_end is None else text[start:key_end].strip(" \t")
            yield raw, key, "".join(comments)
            start = i + 1
            comments = []
            key_end = None
        i += 1
    if start < len(text):
        raw = text[start:]
        key = raw.strip(" \t\r\n") if key_end is None else text[start:key_end].strip(" \t")
        yield raw, key, "".join(comments)


def _header_path(header: str) -> tuple[str, ...]:
    """Let tomllib decode quoted names, escapes and arrays of tables."""
    node = tomllib.loads(header)
    path = []
    while node:
        name, node = next(iter(node.items()))
        path.append(name)
        if isinstance(node, list):
            node = node[0]
    return tuple(path)


def _toml_equal(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_toml_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_toml_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and math.isnan(a):
        return math.isnan(b)
    return a == b


def _toml_edit(
    text: str | None, entry: dict, remove: bool,
) -> tuple[str, str, str]:
    source = text or ""
    parsed = tomllib.loads(source)
    servers = parsed.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise AtbError("TOML mcp_servers must be a table")
    old = servers.get(_NAME, {})
    if not isinstance(old, dict):
        raise AtbError("expected a [mcp_servers.agent-taskboard] table")

    server = ("mcp_servers", _NAME)
    newline = "\r\n" if "\r\n" in source else "\n"
    snippet = mcp_server.codex_table(entry["args"], command=entry["command"]).replace("\n", newline)
    preview = "Remove [mcp_servers.agent-taskboard] and its subtables" if remove else snippet.rstrip()
    table = ()
    chunks = []
    explicit_parent = found = False
    missing = {k: v for k, v in entry.items() if k not in old}

    def append_missing() -> None:
        if missing and chunks and not chunks[-1].endswith("\n"):
            chunks.append(newline)
        for key, value in missing.items():
            chunks.append(f"{key} = {json.dumps(value, ensure_ascii=False)}{newline}")

    for raw, key, comments in _statements(source):
        if not key or key.startswith("#"):
            chunks.append(raw)
            continue
        if key.startswith("["):
            if table == server and not remove:
                append_missing()
            table = _header_path(key)
            explicit_parent |= table == ("mcp_servers",)
            found |= table == server
            if not remove and table[:2] == server and len(table) > 2 and table[2] in entry:
                raise AtbError("Codex subtable conflicts with command or args")
        elif table in ((), ("mcp_servers",), server):
            # Decode quoted/dotted names independently of the multiline value.
            fields = _header_path(f"[{key}]")
            full_path = table + fields
            if table != server and (full_path == ("mcp_servers",) or full_path[:2] == server):
                raise AtbError("inline or dotted mcp_servers keys are unsafe to edit, use separate tables")
            first = fields[0]
            if not remove and table == server and first in entry:
                if len(fields) != 1 or isinstance(old[first], dict):
                    raise AtbError("inline or dotted command/args are unsafe to edit")
                if old[first] != entry[first]:
                    # Keep the original spelling, indentation and comments.
                    prefix, _, value = raw.partition("=")
                    spacing = value[:len(value) - len(value.lstrip(" \t"))]
                    suffix = comments or raw[len(raw.rstrip(" \t\r\n")):]
                    raw = prefix + "=" + spacing + json.dumps(entry[first], ensure_ascii=False) + suffix
        chunks.append(comments if remove and table[:2] == server else raw)

    if remove and _NAME not in servers:
        return "absent", "", preview
    if not remove and old.get("command") == entry["command"] and old.get("args") == entry["args"]:
        return "unchanged", "", preview
    if not remove and table == server:
        append_missing()
    merged = "".join(chunks)
    if not remove and not found:
        if merged and not merged.endswith("\n"):
            merged += newline
        merged += snippet

    # Check the entire document against the intended two-field change. An
    # implicit parent disappears with its last child on uninstall.
    if remove:
        del servers[_NAME]
        if not servers and not explicit_parent:
            del parsed["mcp_servers"]
    else:
        parsed.setdefault("mcp_servers", {})[_NAME] = {**old, **entry}
    if not _toml_equal(tomllib.loads(merged), parsed):
        raise AtbError("could not verify the edited Codex server table")
    action = "remove" if remove else "create" if text is None else "update"
    return action, merged, preview


@contextmanager
def _parent(target: Path, *, create: bool) -> Iterator[_fingerprint._Directory | None]:
    """Check each component and pin the final directory where dir_fd is available."""
    parent = _fingerprint._native_path(target.absolute()).parent
    if not target.name or ".." in target.parts:
        raise AtbError("expected a config file path without '..' components")
    with ExitStack() as stack:
        directory = stack.enter_context(_fingerprint.board_directory(Path(parent.anchor)))
        for name in parent.parts[1:]:
            path = directory.path / name
            if directory.info(name) is None:
                if not create:
                    yield None
                    return
                os.mkdir(name if directory.fd is not None else path, 0o700, dir_fd=directory.fd)
            directory = stack.enter_context(_fingerprint.board_directory(path, directory))
        yield directory


def _read(
    directory: _fingerprint._Directory, name: str,
) -> tuple[bytes | None, os.stat_result | None]:
    info = directory.info(name)
    if info is None:
        return None, None
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG_BYTES:
        raise AtbError("expected a regular config file of at most 1 MiB")
    raw = directory.read_regular(name, _MAX_CONFIG_BYTES)
    if raw is None:
        raise AtbError("config disappeared during read, retry")
    return raw, info


def _check_parent(directory: _fingerprint._Directory) -> None:
    if directory.fd is None:
        # No pinned descriptor on this platform. Recheck all components
        # (including Windows junctions) before using a pathname again.
        with _fingerprint._directory(directory.path, use_dir_fd=False):
            pass


def _exclusive_file(directory: _fingerprint._Directory, path: Path) -> int:
    _check_parent(directory)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.open(path.name if directory.fd is not None else path, flags, 0o600, dir_fd=directory.fd)


def _finish_file(stream, path: Path, mode: int) -> None:
    stream.flush()
    if hasattr(os, "fchmod"):
        os.fchmod(stream.fileno(), mode)
    os.fsync(stream.fileno())


def _backup(directory: _fingerprint._Directory, name: str, raw: bytes) -> Path:
    for index in range(10000):
        path = directory.path / (name + ".bak" + (f".{index}" if index else ""))
        try:
            fd = _exclusive_file(directory, path)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as backup:
            backup.write(raw)
            _finish_file(backup, path, 0o600)
        return path
    raise AtbError("no unused backup filename available")


@contextmanager
def _locked_target(directory: _fingerprint._Directory, name: str) -> Iterator[int | None]:
    if os.name != "posix":
        # Windows cannot replace a file open without delete sharing.
        yield None
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    _check_parent(directory)
    fd = os.open(name if directory.fd is not None else directory.path / name, flags, dir_fd=directory.fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AtbError("config changed since preview, retry")
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (ImportError, NotImplementedError):
            pass
        except BlockingIOError as exc:
            raise AtbError("config is locked by another writer, retry") from exc
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
        yield fd
    finally:
        os.close(fd)


def _verify_target(
    directory: _fingerprint._Directory, name: str, fd: int | None,
    expected: os.stat_result, original: bytes,
) -> None:
    _check_parent(directory)
    if fd is None:
        raw, info = _read(directory, name)
    else:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, len(original) + 1)
        info = os.fstat(fd)
    current = directory.info(name)
    if (raw != original or info is None or current is None
            or not os.path.samestat(info, current)
            or _fingerprint._signature(current) != _fingerprint._signature(expected)
            or current.st_mode != expected.st_mode):
        raise AtbError("config changed during write, retry")


def _write(
    target: Path,
    original: bytes | None,
    expected: os.stat_result | None,
    content: bytes,
    *,
    create_backup: bool = True,
    new_mode: int = 0o600,
    preserve_mode_mask: int = 0o600,
) -> Path | None:
    with ExitStack() as stack:
        directory = stack.enter_context(_parent(target, create=True))
        assert directory is not None
        parent_fd = directory.fd
        name = target.name
        backup = None
        if original is not None:
            assert expected is not None
            existing_fd = stack.enter_context(_locked_target(directory, name))
            _verify_target(directory, name, existing_fd, expected, original)
            if create_backup:
                backup = _backup(directory, name, original)

        path = directory.path / (".atb-" + secrets.token_hex(16) + ".tmp")
        temporary = path.name if parent_fd is not None else path
        output = stack.enter_context(os.fdopen(_exclusive_file(directory, path), "wb"))
        info = os.fstat(output.fileno())
        renamed = False
        try:
            output.write(content)
            _finish_file(output, path, 0o600)
            if os.name == "nt":
                output.close()
            _check_parent(directory)
            current = directory.info(path.name)
            if current is None or not os.path.samestat(info, current):
                raise AtbError("temporary file changed during write")
            if original is None:
                if os.name != "nt" and hasattr(os, "fchmod") and new_mode != 0o600:
                    os.fchmod(output.fileno(), new_mode)
                # Publishing a hard link fails atomically if another writer
                # claimed the name. Never replace a newly created config.
                if parent_fd is None:
                    os.link(path, directory.path / name)
                elif os.link in os.supports_follow_symlinks:
                    os.link(path.name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd,
                            follow_symlinks=False)
                else:
                    os.link(path.name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            else:
                _verify_target(directory, name, existing_fd, expected, original)
                # CPython lists rename (which shares replace's dir_fd
                # implementation) even on builds that omit replace itself.
                if parent_fd is None:
                    from . import storage

                    storage.replace_atomic(path, directory.path / name)
                elif os.replace in os.supports_dir_fd or os.rename in os.supports_dir_fd:
                    os.replace(path.name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                else:
                    raise AtbError("descriptor-relative config replacement unavailable")
                renamed = True
                if os.name != "nt" and hasattr(os, "fchmod") and expected.st_mode & preserve_mode_mask != 0o600:
                    os.fchmod(output.fileno(), expected.st_mode & preserve_mode_mask)
        finally:
            if not renamed:
                if os.name == "nt":
                    output.close()
                _check_parent(directory)
                current = directory.info(path.name)
                if current is not None and os.path.samestat(info, current):
                    os.unlink(temporary, dir_fd=parent_fd)
        return backup


def validate_command(command: str) -> str:
    """Validate a single executable path without interpreting quotes or escapes."""
    if not command.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in command):
        raise AtbError("--command must be a non-empty executable path without control characters")
    return command


def run(args: argparse.Namespace, repo: Path | None) -> int:
    """Render a plan without filesystem writes unless --apply requests a change."""
    client = getattr(args, "client", None) or args.install or args.uninstall
    operation = getattr(args, "mcp_action", None)
    status = operation == "status"
    if status and args.apply:
        raise AtbError("mcp status is read-only and cannot use --apply")
    scope = scope_for(client, args.scope)
    remove = bool(args.uninstall) or operation in ("uninstall", "status")
    fmt = "toml" if client == "codex" else "json"
    server_args = mcp_server._mcp_args(repo, read_only=args.read_only, scan_only=args.scan_only, sample=args.demo)
    command = getattr(args, "mcp_command", None)
    entry = mcp_server.client_config_entry(
        client, server_args, command="atb" if command is None else validate_command(command),
    )
    hint_parts: list[str] = []
    if args.target is not None:
        import shlex

        hint_parts.append(f" --target {shlex.quote(str(args.target))}")
    elif args.scope is not None:
        hint_parts.append(f" --scope {scope}")
    uninstall_flags = "".join(hint_parts)
    try:
        target = _target(client, scope, args.target, repo)
        with _parent(target, create=False) as directory:
            original, expected = _read(directory, target.name) if directory else (None, None)
        text = original.decode("utf-8") if original is not None else None
        if fmt == "toml":
            action, merged, preview = _toml_edit(text, entry, remove)
        else:
            action, merged, preview = _json_edit(
                client, text, entry, remove, uninstall_flags=uninstall_flags,
            )
        if status:
            # The removal preview distinguishes presence even for a custom executable.
            action = "installed" if action == "remove" else "absent"
            preview = f"{_NAME}: {action}"
        content = merged.encode("utf-8")
        if len(content) > _MAX_CONFIG_BYTES:
            raise AtbError("edited config exceeds 1 MiB")
        applied = args.apply and action in ("create", "update", "remove")
        backup = _write(target, original, expected, content) if applied else None
    except (OSError, ValueError, RuntimeError) as exc:
        raise AtbError(f"cannot safely edit {client} {fmt.upper()} config: {exc}") from exc

    if args.json:
        print(json.dumps({
            "client": client, "scope": scope, "target": str(target), "format": fmt,
            "action": action, "applied": applied, "backup_path": str(backup) if backup else None,
            "entry": None if remove else entry, "preview": preview,
        }, ensure_ascii=False))
    else:
        print(f"{client} ({scope}) — {action}: {target}")
        print(preview)
        if not args.apply and not status:
            print("Dry-run only — pass --apply to write atomically (automatic backup created).")
        elif backup:
            print(f"Backup: {backup}")
    return 0
