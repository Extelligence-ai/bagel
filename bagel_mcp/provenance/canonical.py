"""Canonical JSON and SHA-256 content identity.

Moved unchanged from ``bagel_mcp.sink.publish.delivery.contract``, which
re-exports these same function objects. The output bytes are a wire contract
shared with the fleet service (``contract-v1.json``): do not change them.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json


def canonical(value: object) -> str:
    """Serialize the finite JSON contract deterministically."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def digest(value: object) -> str:
    """Return the SHA-256 content identity of a JSON value."""
    return hashlib.sha256(canonical(value).encode()).hexdigest()
