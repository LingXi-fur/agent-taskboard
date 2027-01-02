"""Cross-platform clipboard copy helper for ``atb prompt --copy`` and ``atb dispatch --copy``.

Backends tried by platform:
- macOS: ``pbcopy`` (UTF-8 stdin with UTF-8 locale).
- Windows: ``clip.exe`` (UTF-16LE with BOM so Chinese/Unicode never garbles),
  falling back to PowerShell ``Set-Clipboard`` (UTF-8 stdin).
- Linux / other Unix: ``wl-copy``, ``xclip -selection clipboard``,
  ``xsel --clipboard --input`` (UTF-8 stdin, tried in order).
- SSH sessions (``SSH_CONNECTION`` set and stdout is a TTY): OSC 52 terminal
  escape sequence (UTF-8 base64) so remote shells write to the local terminal
  clipboard.

When no backend is available or all backends fail, ``copy_text`` returns
``ClipboardResult(ok=False)`` so callers can fall back to printing the text
with exit code 0.
"""

from __future__ import annotations

import base64
import codecs
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TextIO

_PWSH_SET_CLIPBOARD = (
    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
    "[Console]::In.ReadToEnd() | Set-Clipboard"
)


@dataclass(frozen=True)
class ClipboardResult:
    """Outcome of a clipboard copy attempt."""

    ok: bool
    backend: str | None = None


def _platform_commands(platform: str) -> list[tuple[list[str], str]]:
    """Return ``(argv, encoding_mode)`` candidates for ``platform``."""
    if platform == "darwin":
        return [(["pbcopy"], "utf-8-macos")]
    if platform in ("win32", "cygwin") or platform.startswith("win"):
        return [
            (["clip.exe"], "utf-16le-bom"),
            (
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PWSH_SET_CLIPBOARD],
                "utf-8",
            ),
            (
                ["pwsh", "-NoProfile", "-NonInteractive", "-Command", _PWSH_SET_CLIPBOARD],
                "utf-8",
            ),
        ]
    return [
        (["wl-copy"], "utf-8"),
        (["xclip", "-selection", "clipboard"], "utf-8"),
        (["xsel", "--clipboard", "--input"], "utf-8"),
    ]


_MAX_OSC52_RAW_BYTES = 74_994


def _encode_payload(text: str, mode: str) -> bytes:
    """Encode ``text`` for the selected clipboard backend."""
    if mode == "utf-16le-bom":
        return codecs.BOM_UTF16_LE + text.encode("utf-16-le", errors="replace")
    return text.encode("utf-8", errors="replace")


def _subprocess_env(base_env: Mapping[str, str], mode: str) -> dict[str, str]:
    """Build subprocess environment ensuring UTF-8 locale on macOS."""
    env = dict(base_env)
    if mode == "utf-8-macos":
        lc_all = env.get("LC_ALL", "")
        if lc_all and "utf" not in lc_all.lower():
            env.pop("LC_ALL", None)
        lc_ctype = env.get("LC_CTYPE", "")
        if "utf" not in lc_ctype.lower():
            env["LC_CTYPE"] = "UTF-8"
        if not env.get("LANG"):
            env["LANG"] = "en_US.UTF-8"
    return env


def _try_osc52(text: str, stream: TextIO | None) -> bool:
    """Emit an OSC 52 escape sequence to ``stream`` when it is a TTY."""
    if stream is None:
        return False
    isatty = getattr(stream, "isatty", None)
    if isatty is None:
        return False
    try:
        if not isatty():
            return False
        raw = text.encode("utf-8", errors="replace")
        if len(raw) > _MAX_OSC52_RAW_BYTES:
            return False
        b64 = base64.b64encode(raw).decode("ascii")
        stream.write(f"\x1b]52;c;{b64}\x07")
        stream.flush()
    except (OSError, ValueError):
        return False
    return True


def copy_text(
    text: str,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    stream: TextIO | None = None,
    timeout: float = 5.0,
) -> ClipboardResult:
    """Copy ``text`` to the system clipboard, returning ``ClipboardResult``."""
    plat = sys.platform if platform is None else platform
    active_env = os.environ if env is None else env
    run_cmd = subprocess.run if runner is None else runner
    out_stream = sys.stdout if stream is None else stream

    if active_env.get("SSH_CONNECTION"):
        if _try_osc52(text, out_stream):
            return ClipboardResult(ok=True, backend="osc52")

    def _find_bin(name: str) -> str | None:
        if which is not None:
            return which(name)
        if env is not None and "PATH" in active_env:
            return shutil.which(name, path=active_env["PATH"])
        return shutil.which(name)

    for argv, mode in _platform_commands(plat):
        if not _find_bin(argv[0]):
            continue
        payload = _encode_payload(text, mode)
        cmd_env = _subprocess_env(active_env, mode)
        try:
            proc = run_cmd(
                argv,
                input=payload,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=cmd_env,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0:
            return ClipboardResult(ok=True, backend=argv[0])

    return ClipboardResult(ok=False, backend=None)
