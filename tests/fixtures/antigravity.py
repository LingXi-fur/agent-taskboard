"""Synthetic Antigravity conversation databases for tests.

Antigravity stores protobuf messages inside SQLite. These helpers encode the
few fields :mod:`agent_taskboard.adapters.antigravity` reads and write a small
conversation database, so tests never touch the real ``~/.gemini`` store.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _key(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _bytes_field(field: int, value: bytes) -> bytes:
    return _key(field, 2) + _varint(len(value)) + value


def _varint_field(field: int, value: int) -> bytes:
    return _key(field, 0) + _varint(value)


def _kv(key: str, value: bytes) -> bytes:
    return _bytes_field(20, _bytes_field(1, key.encode("utf-8")) + _bytes_field(2, value))


def step_metadata(
    timestamp: int,
    *,
    nanos: int = 0,
    tool: str = "",
    args: dict | None = None,
) -> bytes:
    """One ``steps.metadata`` blob: time at 1.1, tool call at field 4."""
    blob = _bytes_field(
        1, _varint_field(1, timestamp) + _varint_field(2, nanos)
    )
    if tool:
        call = (
            _bytes_field(1, b"call-1")
            + _bytes_field(2, tool.encode("utf-8"))
            + _bytes_field(3, json.dumps(args or {}, ensure_ascii=False).encode("utf-8"))
        )
        blob += _bytes_field(4, call)
    return blob


def gen_data(
    *,
    input: int,
    output: int,
    cache_read: int,
    model: str,
    step_index: int | None,
    request_id: str | None = None,
) -> bytes:
    """One ``gen_metadata.data`` blob: usage at 1.4, model at 1.19, kv at 1.20."""
    usage = (
        _varint_field(2, input)
        + _varint_field(3, output)
        + _varint_field(5, cache_read)
    )
    outer = _bytes_field(4, usage) + _bytes_field(19, model.encode("utf-8"))
    if step_index is not None:
        outer += _kv("last_step_index", str(step_index).encode("ascii"))
    if request_id is not None:
        outer += _kv("request_id", request_id.encode("utf-8"))
    return _bytes_field(1, outer)


def write_conversation(
    path: Path,
    steps: list[tuple[int, bytes]],
    calls: list[tuple[int, bytes]],
) -> None:
    """Write one conversation database; ``steps``/``calls`` are (idx, blob)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE steps (
                idx integer, step_type integer, status integer, metadata blob,
                PRIMARY KEY (idx)
            );
            CREATE TABLE gen_metadata (
                idx integer, data blob, PRIMARY KEY (idx)
            );
            """
        )
        connection.executemany(
            "INSERT INTO steps (idx, step_type, status, metadata) VALUES (?, 132, 3, ?)",
            steps,
        )
        connection.executemany(
            "INSERT INTO gen_metadata (idx, data) VALUES (?, ?)",
            calls,
        )
        connection.commit()
    finally:
        connection.close()


def conversation(path: Path, *, timestamp: int = 1796000000,
                 paths: list[str] | None = None, calls: list[dict] | None = None) -> None:
    """Convenience fixture: steps every minute, one model call per step."""
    tool_paths = paths or []
    steps = [(0, step_metadata(timestamp))]
    for offset, value in enumerate(tool_paths, start=1):
        steps.append((offset, step_metadata(
            timestamp + offset * 60,
            tool="read_file",
            args={"Path": value},
        )))
    gen_calls = []
    for index, call in enumerate(calls or [], start=1):
        gen_calls.append((index, gen_data(**call)))
    write_conversation(path, steps, gen_calls)
