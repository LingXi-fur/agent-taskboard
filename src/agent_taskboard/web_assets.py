"""Bounded HTTP reuse for the console's packaged scripts, styles and translations."""

from __future__ import annotations

import hashlib
import re
import threading
import zipfile
from pathlib import Path


def accepts_gzip(header: str) -> bool:
    """Explicit gzip preferences override a wildcard, including q=0."""
    wildcard = False
    for part in header.lower().split(","):
        name, sep, quality = part.strip().partition(";")
        name = name.strip()
        if name not in {"gzip", "*"}:
            continue
        weight = re.fullmatch(r"\s*q\s*=\s*([01](?:\.[0-9]{0,3})?)\s*", quality)
        allowed = not sep or (weight is not None and 0 < float(weight[1]) <= 1)
        if name == "gzip":
            return allowed
        wildcard = allowed
    return wildcard


def _version(source):
    if isinstance(source, Path):
        st = source.stat()
        return (source, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    if isinstance(source, zipfile.Path):
        # The open archive is immutable for the life of the packaged app.
        return source.root, source.at
    return object()  # Unknown resource loader. Always re-read.


def _matches(header: str, tag: str) -> bool:
    # GET uses weak comparison (RFC 9110, section 13.1.2). Ours are hex.
    return header.strip() == "*" or any(
        item.strip().removeprefix("W/") == tag[2:] for item in header.split(",")
    )


class AssetStore:
    """One slot per whitelisted filename. Never retain an HTML page or API data."""

    def __init__(self):
        self._cache: dict[str, tuple[object, str, bytes | None]] = {}
        self._lock = threading.Lock()

    def get(self, filename: str, source, compress: bool, validators: str) -> tuple[str, bytes | None]:
        with self._lock:
            version = _version(source)
            cached = self._cache.get(filename)
            if cached and version == cached[0]:
                _, tag, zipped = cached
                if _matches(validators, tag):
                    return tag, None
                if compress and zipped is not None:
                    return tag, zipped
            raw = source.read_bytes()
            tag = 'W/"' + hashlib.sha256(raw).hexdigest() + '"'
            # A plain request, e.g. from the launcher, must not evict gzip.
            zipped = cached[2] if cached and cached[1] == tag else None
            self._cache[filename] = version, tag, zipped
            if _matches(validators, tag):
                return tag, None
            if not compress:
                return tag, raw
            if zipped is None:
                import gzip

                zipped = gzip.compress(raw, compresslevel=4, mtime=0)
                if len(zipped) <= 256 * 1024:
                    self._cache[filename] = version, tag, zipped
            return tag, zipped
