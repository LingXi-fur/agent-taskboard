"""Advisory positions from two Git diffs against the same ancestor.

Only base coordinates and a reason for missing coordinates leave the scanner.
Patches and their in-memory fingerprints are never put in a report.
"""

from __future__ import annotations

import hashlib
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import gitops
from .errors import GitError

MAX_BYTES = 512 * 1024
MAX_HUNKS = 120
BATCH = 16
_HEADER = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")
Span = tuple[int, int]  # old start, old count. A count of 0 is the gap *after* start.


@dataclass(frozen=True)
class Patch:
    spans: tuple[Span, ...]
    fingerprint: bytes


def parse_patch(data: bytes) -> Patch | str:
    if len(data) > 3 * MAX_BYTES:
        return "large"
    if b"\0" in data:
        return "binary"
    rows = data.split(b"\n")
    if sum(line.startswith(b"diff --git ") for line in rows) != 1:
        return "unavailable"
    spans = []
    for row in rows:
        if row.startswith((b"Binary files ", b"GIT binary patch")):
            return "binary"
        if row.startswith((b"new file mode ", b"deleted file mode ", b"old mode ", b"new mode ")):
            return "structure"
        if row.startswith(b"@@"):
            match = _HEADER.match(row)
            if not match:
                return "unavailable"
            start, count = int(match[1]), int(match[2] or b"1")
            if (count and not start) or (spans and _interval((start, count))[0] <= _interval(spans[-1])[1]):
                return "unavailable"
            spans.append((start, count))
            if len(spans) > MAX_HUNKS:
                return "many_hunks"
    if not spans:
        return "unavailable"
    return Patch(tuple(spans), hashlib.sha256(data).digest())


def _interval(span: Span) -> tuple[int, int]:
    # Even positions are original lines, odd positions are insertion points.
    start, count = span
    if not count:
        return 2 * start + 1, 2 * start + 1
    return 2 * start, 2 * (start + count - 1)


def intersections(a: tuple[Span, ...], b: tuple[Span, ...]) -> tuple[str, list[list[int]]]:
    """Walk ordered hunks once. Include every shared line range or insertion gap."""
    if not a or not b:
        return "unknown", []
    i = j = 0
    shared = []
    near = False
    while i < len(a) and j < len(b):
        left, right = _interval(a[i])
        first, last = _interval(b[j])
        lo, hi = max(left, first), min(right, last)
        if lo <= hi:
            shared.append([lo // 2, 0 if lo % 2 else (hi - lo) // 2 + 1])
        elif lo - hi <= 2:
            near = True
        if right <= last:
            i += 1
        if last <= right:
            j += 1
    return ("overlap" if shared else "adjacent" if near else "separate"), shared


def _read_group(cwd: Path, base: str, tip: str | None, names: list[str]) -> dict[str, Patch | str]:
    data = gitops.line_diff(cwd, base, tip, names)
    if len(names) == 1:
        return {names[0]: parse_patch(data)}
    # diff.orderFile and Git path quoting make positional zipping unsafe.
    expected = {f"diff --git a/{n} b/{n}".encode(): n for n in names}
    found = {}
    for chunk in re.split(rb"(?m)(?=^diff --git )", data):
        if not chunk:
            continue
        name = expected.get(chunk.partition(b"\n")[0])
        if not name or name in found:
            raise GitError("unexpected file header")
        found[name] = parse_patch(chunk)
    return found


def _stamp(root: Path, name: str) -> tuple[int, ...] | str:
    path = root / name
    try:
        if path.resolve() != path or not path.is_relative_to(root):
            return "structure"
        info = path.lstat()
    except (OSError, RuntimeError):
        return "unavailable"
    if not stat.S_ISREG(info.st_mode):
        return "structure"
    if info.st_size > MAX_BYTES:
        return "large"
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class Checkout:
    """Share one status snapshot across batches. Verify it after reading both sides."""

    path: Path
    status: dict[str, str]
    stamps: dict[str, tuple[int, ...]] = field(default_factory=dict)

    def changed(self, file: str | None) -> bool:
        try:
            entries = gitops.uncommitted_entries(self.path)
        except (OSError, GitError):
            return True
        now = {p: xy for xy, paths in entries for p in paths}
        if file is None:
            changed = self.status != now
        else:
            changed = self.status.get(file) != now.get(file)
        return changed or any(old != _stamp(self.path, name) for name, old in self.stamps.items())


def _read_side(
    root: Path, base: str, tip: str, checkout: Checkout | None, names: list[str],
    sizes: dict[bytes, int],
    *,
    side_cache: dict[tuple[str, str, int | None, str], Patch | str] | None = None,
) -> dict[str, Patch | str]:
    """Read working files for pending comparisons and pinned objects otherwise."""
    result: dict[str, Patch | str] = {}
    cache_scope = id(checkout) if checkout is not None else None
    uncached: list[str] = []
    if side_cache is not None:
        for name in names:
            key = (base, tip, cache_scope, name)
            if key in side_cache:
                result[name] = side_cache[key]
            else:
                uncached.append(name)
    else:
        uncached = list(names)
    if not uncached:
        return result

    fresh: dict[str, Patch | str] = {}
    other_sizes = gitops.blob_sizes(root, tip, uncached) if checkout is None else {}
    ready = []
    for name in uncached:
        raw = name.encode()
        if raw not in sizes or (checkout is None and raw not in other_sizes):
            fresh[name] = "structure"
        elif sizes[raw] > MAX_BYTES or (checkout is None and other_sizes[raw] > MAX_BYTES):
            fresh[name] = "large"
        elif checkout is not None and checkout.status.get(name, "") not in ("", " M", "M "):
            # In particular MM has two different drafts. Never hide the staged version.
            fresh[name] = "index_or_structure"
        else:
            if checkout is not None:
                stamp = _stamp(checkout.path, name)
                if isinstance(stamp, str):
                    fresh[name] = stamp
                    continue
                checkout.stamps.setdefault(name, stamp)
            ready.append(name)
    if ready:
        fresh.update(_read_group(checkout.path if checkout else root, base, None if checkout else tip, ready))
    if side_cache is not None:
        for name in uncached:
            side_cache[(base, tip, cache_scope, name)] = fresh.get(name, "unavailable")
    result.update(fresh)
    return result


def _groups(names: list[str]):
    simple = []
    for name in names:
        if re.search(r'[\x00-\x1f\x7f"\\]', name) or len(name.encode()) > 512:
            yield [name]
        else:
            simple.append(name)
    for start in range(0, len(simple), BATCH):
        yield simple[start:start + BATCH]


def compare(
    root: Path, base: str | None, a: str, b: str, names: list[str],
    left: Checkout | None = None, right: Checkout | None = None,
    *,
    base_sizes_cache: dict[tuple[str, str], int | None] | None = None,
    side_cache: dict[tuple[str, str, int | None, str], Patch | str] | None = None,
) -> dict[str, tuple[dict, bytes]]:
    """Return hints plus private evidence for stale handoff detection."""
    results = {}
    allowed = []
    for name in names:
        path = Path(name)
        if not base:
            reason = "ambiguous_base"
        elif (not name or path.anchor or ".." in path.parts or "\ufffd" in name
              or "\0" in name or ".git" in path.parts):
            reason = "structure"
        else:
            allowed.append(name)
            continue
        results[name] = ({"position": "unknown", "reason": reason}, b"")

    for group in _groups(allowed):
        assert base is not None
        try:
            if base_sizes_cache is not None:
                missing = [name for name in group if (base, name) not in base_sizes_cache]
                if missing:
                    fetched = gitops.blob_sizes(root, base, missing)
                    for name in missing:
                        base_sizes_cache[(base, name)] = fetched.get(name.encode())
                sizes = {
                    name.encode(): size
                    for name in group
                    if (size := base_sizes_cache[(base, name)]) is not None
                }
            else:
                sizes = gitops.blob_sizes(root, base, group)
            first = _read_side(root, base, a, left, group, sizes, side_cache=side_cache)
            second = _read_side(root, base, b, right, group, sizes, side_cache=side_cache)
        except (GitError, OSError):
            for name in group:
                results[name] = ({"position": "unknown", "reason": "unavailable"}, b"")
            continue
        for name in group:
            x, y = first.get(name, "unavailable"), second.get(name, "unavailable")
            if isinstance(x, str) or isinstance(y, str):
                reason = x if isinstance(x, str) else y
                results[name] = ({"position": "unknown", "reason": reason}, b"")
                continue
            position, shared = intersections(x.spans, y.spans)
            if x.fingerprint == y.fingerprint:
                position = "identical"
            hints = {
                "position": position,
                "a_ranges": [list(s) for s in x.spans],
                "b_ranges": [list(s) for s in y.spans],
                "shared": shared,
            }
            results[name] = (hints, x.fingerprint + y.fingerprint)
    return results
