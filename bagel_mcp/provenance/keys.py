"""Typed run keys: grammar, parsing, prefix matching and storage names.

A key is descriptive only. It is never ownership or admission authority, and the
fleet upload manifest's ``run_id`` stays the raw ``target_id``.

    key            = namespace ":" body
    fleet body     = target_id "/" bagel_event_id
    target_id      = "tgt_" 32 lowercase hex      (issued by the fleet control plane)
    bagel_event_id = 32 lowercase hex             (uuid4().hex, minted per capture)
    other body     = 32 lowercase hex             (local, batch, legacy)

Components are checked with ``fullmatch`` and never lowercased, stripped or
otherwise normalized: a key outside the grammar is rejected, never sanitized.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from bagel_mcp.provenance.codes import INVALID_KEY, ProvenanceError

NAMESPACES = ("fleet", "local", "batch", "legacy")
TARGET_ID = re.compile(r"tgt_[0-9a-f]{32}")
EVENT_ID = re.compile(r"[0-9a-f]{32}")
HEX32 = re.compile(r"[0-9a-f]{32}")
MAX_KEY = 128


class InvalidKeyError(ProvenanceError):
    """A run key, or one of its components, is outside the grammar."""

    code = INVALID_KEY


@dataclass(frozen=True)
class RunKey:
    """A parsed run key."""

    namespace: str
    body: str
    target_id: str | None = None
    event_id: str | None = None

    def __str__(self) -> str:
        """Render the canonical key string."""
        return f"{self.namespace}:{self.body}"


def _check_segments(key: str) -> None:
    # Holds by construction for this grammar; kept explicit so a future widening
    # cannot silently admit path-like ids.
    if key.startswith(".") or any(part in ("", ".", "..") for part in key.split("/")):
        raise InvalidKeyError("run key contains an empty, '.' or '..' segment")


def parse(key: object) -> RunKey:
    """Parse and validate a full run key."""
    if not isinstance(key, str) or not key.isascii() or len(key) > MAX_KEY:
        raise InvalidKeyError("run key must be a short ASCII string")
    _check_segments(key)
    namespace, separator, body = key.partition(":")
    if not separator or namespace not in NAMESPACES:
        raise InvalidKeyError("run key namespace must be fleet, local, batch or legacy")
    if namespace == "fleet":
        target_id, slash, event_id = body.partition("/")
        if not slash:
            raise InvalidKeyError("fleet key needs target_id/bagel_event_id")
        return fleet(target_id, event_id)
    if not HEX32.fullmatch(body):
        raise InvalidKeyError(f"{namespace} key body must be 32 lowercase hex characters")
    return RunKey(namespace, body)


def fleet(target_id: object, event_id: object) -> RunKey:
    """Build the descriptive fleet key from the issued target and capture event ids."""
    if not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id):
        raise InvalidKeyError("target_id is not an issued capture target (tgt_ + 32 hex)")
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
        raise InvalidKeyError("bagel_event_id must be 32 lowercase hex characters")
    return RunKey("fleet", f"{target_id}/{event_id}", target_id, event_id)


def from_digest(namespace: str, digest: str) -> RunKey:
    """Build a local, batch or legacy key from a SHA-256 hex digest (first 32 chars)."""
    if namespace not in ("local", "batch", "legacy"):
        raise InvalidKeyError("only local, batch and legacy keys come from digests")
    return parse(f"{namespace}:{digest[:32]}")


def matches(key: RunKey, query: str) -> bool:
    """Match a full key, or a ``fleet:<target_id>`` prefix by exact component."""
    if isinstance(query, str) and query.startswith("fleet:") and "/" not in query:
        target = query[len("fleet:") :]
        if not TARGET_ID.fullmatch(target):
            raise InvalidKeyError("fleet prefix must be fleet:tgt_ + 32 hex")
        return key.namespace == "fleet" and key.target_id == target
    return str(parse(query)) == str(key)


def storage_name(key: RunKey | str) -> str:
    """Return the record file name: the SHA-256 of the full typed key."""
    return hashlib.sha256(str(key).encode("ascii")).hexdigest() + ".json"


def manifest_name(key: RunKey | str, attempt: int) -> str:
    """Return the per-attempt output manifest file name."""
    if type(attempt) is not int or attempt < 1:
        raise ValueError("attempt must be a positive integer")
    seed = f"{key}\n{attempt}".encode("ascii")
    return hashlib.sha256(seed).hexdigest() + ".outputs.parquet"
