"""Atomic JSON journal writes.

Moved unchanged from ``bagel_mcp.sink.publish.delivery.main.atomic``, which
re-exports this same function object. Serialization is ``json.dump`` with
``sort_keys=True, allow_nan=False`` (not ``canonical``): journal bytes on robots
already in the field must stay identical. This is a durability helper, separate
from digest identity.

Standard library only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def atomic_write(path: Path | str, value: object) -> None:
    """Persist a journal by atomic replacement, flushing file and directory."""
    path = Path(path)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as f:
        json.dump(value, f, sort_keys=True, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
