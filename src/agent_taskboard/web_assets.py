"""Bounded HTTP reuse for the console's packaged scripts, styles and translations."""

from __future__ import annotations

import gzip
import hashlib
import re
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path


_QVALUE_RE = re.compile(r"^(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)$")
_ETAG_TOKEN_RE = re.compile(r'(?:W/)?"(?:[^"\\]|\\.)*"')


def accepts_gzip(header: str | None) -> bool:
    """Return True when Accept-Encoding permits gzip per RFC 9110 §12.4.2/12.5.3."""
    if not header:
        return False
    gzip_q: float | None = None
    star_q: float | None = None
    for raw_item in header.split(","):
        parts = [p.strip() for p in raw_item.split(";") if p.strip()]
        if not parts:
            continue
        coding = parts[0].lower()
        if coding not in ("gzip", "x-gzip", "*"):
            continue
        q = 1.0
        valid = True
        for param in parts[1:]:
            if "=" in param:
                k, v = param.split("=", 1)
                if k.strip().lower() == "q":
                    q_str = v.strip()
                    if not _QVALUE_RE.fullmatch(q_str):
                        valid = False
                    else:
                        q = float(q_str)
                    break
        if not valid:
            continue
        if coding in ("gzip", "x-gzip"):
            if q <= 0.0:
                gzip_q = 0.0
            elif gzip_q is None:
                gzip_q = q
            elif gzip_q > 0.0:
                gzip_q = max(gzip_q, q)
        elif coding == "*":
            if q <= 0.0:
                star_q = 0.0
            elif star_q is None:
                star_q = q
            elif star_q > 0.0:
                star_q = max(star_q, q)
    if gzip_q is not None:
        return gzip_q > 0.0
    if star_q is not None:
        return star_q > 0.0
    return False


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison for If-None-Match on safe GET/HEAD requests."""
    if not if_none_match:
        return False
    stripped = if_none_match.strip()
    if stripped == "*":
        return True
    for match in _ETAG_TOKEN_RE.finditer(stripped):
        tag = match.group(0)
        if tag.startswith("W/"):
            tag = tag[2:]
        if tag == etag:
            return True
    return False


def _version(source):
    if isinstance(source, Path):
        st = source.stat()
        return (source, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    if isinstance(source, zipfile.Path):
        # The open archive is immutable for the life of the packaged app.
        return source.root, source.at
    return object()  # Unknown resource loader. Always re-read.


@dataclass(frozen=True)
class _Entry:
    version: object
    raw_tag: str
    gzip_tag: str | None = None
    zipped: bytes | None = None


class AssetStore:
    """One slot per packaged asset. Never retain HTML, API data or uncompressed bytes."""

    def __init__(self):
        self._cache: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def get(
        self, filename: str, source, compress: bool, validators: str | None,
    ) -> tuple[str, bytes | None, bool]:
        """Select the representation before validation. None means send 304."""
        with self._lock:
            version = _version(source)
            entry = self._cache.get(filename)
            if entry and entry.version == version:
                if compress and entry.gzip_tag:
                    if etag_matches(validators, entry.gzip_tag):
                        return entry.gzip_tag, None, True
                    if entry.zipped is not None:
                        return entry.gzip_tag, entry.zipped, True
                elif not compress and etag_matches(validators, entry.raw_tag):
                    return entry.raw_tag, None, False

            raw = source.read_bytes()
            tag = '"' + hashlib.sha256(raw).hexdigest() + '"'
            # A plain request must not evict an unchanged compressed copy.
            if not entry or entry.version != version or entry.raw_tag != tag:
                entry = _Entry(version, tag)
                self._cache[filename] = entry
            if compress:
                zipped = gzip.compress(raw, compresslevel=5, mtime=0)
                if len(zipped) < len(raw):
                    tag = '"' + hashlib.sha256(zipped).hexdigest() + '-gzip"'
                    self._cache[filename] = _Entry(
                        version, entry.raw_tag, tag, zipped if len(zipped) <= 256 * 1024 else None,
                    )
                    return tag, None if etag_matches(validators, tag) else zipped, True
            return tag, None if etag_matches(validators, tag) else raw, False
