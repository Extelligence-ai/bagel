"""Neutral atomic JSON journal writer for the trial executor.

Same semantics as the delivery supervisor's ``atomic()`` (fsync file and directory,
mode 0600, atomic rename), without importing the capture supervisor. Replace with
``bagel_mcp.provenance.atomic`` once that module lands on this branch.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def atomic(path: Path | str, value: object) -> None:
    """Persist ``value`` by atomic replacement, flushing file and directory."""
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as handle:
        json.dump(value, handle, sort_keys=True, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def load(path: Path) -> dict:
    """Read a journal."""
    return json.loads(path.read_text())
