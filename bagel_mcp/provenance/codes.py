"""Stable provenance codes (``bagel.provenance.codes.v1``).

These strings are a documented contract: fleet attention views key on them.
Never rename one; only add new codes.
"""

from __future__ import annotations

SCHEMA = "bagel.provenance.codes.v1"

QUOTA_REACHED = "quota_reached"
INVALID_KEY = "invalid_key"
MANIFEST_OVERSIZE = "manifest_oversize"
RECORD_ERROR = "record_error"
REQUEST_OVERSIZE = "request_oversize"

ALL = (QUOTA_REACHED, INVALID_KEY, MANIFEST_OVERSIZE, RECORD_ERROR, REQUEST_OVERSIZE)
# Codes that omit a run record (the cumulative `run_records_omitted` counter keys).
RECORD_OMISSIONS = (QUOTA_REACHED, INVALID_KEY, MANIFEST_OVERSIZE, RECORD_ERROR)


class ProvenanceError(Exception):
    """A provenance failure carrying one stable code."""

    code = RECORD_ERROR

    def __init__(self, message: str, code: str | None = None) -> None:
        """Attach the stable code (defaults to the class code)."""
        super().__init__(message)
        if code is not None:
            if code not in ALL:
                raise ValueError(f"unknown provenance code {code!r}")
            self.code = code
