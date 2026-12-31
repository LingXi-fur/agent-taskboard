"""Read-only SQLite paths shared by the database adapters."""

import os
from pathlib import Path
from urllib.parse import quote


def sqlite_uri(path: Path) -> str:
    raw = os.fspath(path)
    if raw.startswith(("\\\\", "//")):
        # Keep the UNC server in the path. SQLite expects an empty authority.
        uri = "file://" + quote(raw.replace("\\", "/"))
    elif raw[1:3] in (":\\", ":/"):
        uri = "file:///" + raw[:2] + quote(raw[2:].replace("\\", "/"))
    else:
        uri = Path(path).absolute().as_uri()
    return uri + "?mode=ro"
