"""Small private JSON files on the data volume."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

REGISTRATION_FILE = "registration.json"  # present once Tesla has accepted this domain


def read_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None


def write_json(path: Path, payload: Any) -> None:
    """Atomic, owner-only write. A half-written token file would lose a single-use refresh token."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")  # created with mode 0600
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
