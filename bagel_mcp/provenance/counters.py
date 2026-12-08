"""Cumulative, persisted provenance counters for one managed release.

They live in ``<release>/artifacts/_runs/counters.state``: excluded from scans and
uploads, counted in the release budget, never pruned. The capture worker (record
omissions) and the supervisor's upload loop (request sizes and refusals) update
them under a file lock. Every execution event carries a snapshot, so a later
capture never erases an earlier omission.

Light imports only: the supervisor's upload loop uses this module.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import filelock

from bagel_mcp.provenance import codes
from bagel_mcp.provenance.atomic import atomic_write

RECORDS_DIRNAME = "_runs"
COUNTERS_NAME = "counters.state"
BUCKETS = (("lt_4k", 4 * 1024), ("4k_6k", 6 * 1024), ("6k_8k", None))


def records_dir(release: Path | str) -> Path:
    """Return a release's run-records directory."""
    return Path(release) / "artifacts" / RECORDS_DIRNAME


def _empty() -> dict:
    return {
        "run_records_omitted": dict.fromkeys(codes.RECORD_OMISSIONS, 0),
        "uploads_refused": {codes.REQUEST_OVERSIZE: 0},
        "upload_request_bytes": {"max": 0, "buckets": {**{b: 0 for b, _ in BUCKETS}, "refused": 0}},
    }


class Counters:
    """Cumulative, persisted provenance counters for one release."""

    def __init__(self, release: Path | str) -> None:
        """Bind to a release directory; nothing is created until the first update."""
        self.path = records_dir(Path(release)) / COUNTERS_NAME

    @classmethod
    def for_artifacts(cls, artifact_directory: Path | str) -> Counters:
        """Bind to ``<artifact_directory>/_runs`` (pipeline tasks know only that)."""
        counters = cls.__new__(cls)
        counters.path = Path(artifact_directory) / RECORDS_DIRNAME / COUNTERS_NAME
        return counters

    def observe_request(self, nbytes: int, refused: bool) -> None:
        """``UploadClient`` observer: count a request size or refusal."""
        self.request(nbytes, refused=refused)

    def snapshot(self) -> dict:
        """Return the current counters (zeros when none were written)."""
        state = _empty()
        try:
            stored = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return state
        for group, values in state.items():
            if isinstance(stored.get(group), dict):
                values.update(
                    {k: v for k, v in stored[group].items() if k in values and type(v) is int}
                )
        buckets = stored.get("upload_request_bytes", {}).get("buckets")
        if isinstance(buckets, dict):
            state["upload_request_bytes"]["buckets"].update(
                {k: v for k, v in buckets.items() if k in state["upload_request_bytes"]["buckets"]}
            )
        return state

    def _update(self, change: Callable[[dict], None]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with filelock.FileLock(str(self.path) + ".lock", timeout=10):
            state = self.snapshot()
            change(state)
            atomic_write(self.path, state)

    def omitted(self, code: str) -> None:
        """Count one omitted run record."""
        if code not in codes.RECORD_OMISSIONS:
            code = codes.RECORD_ERROR
        self._update(
            lambda s: s["run_records_omitted"].__setitem__(code, s["run_records_omitted"][code] + 1)
        )

    def request(self, nbytes: int, *, refused: bool) -> None:
        """Record one fleet request body size (and a local oversize refusal)."""

        def change(state: dict) -> None:
            sizes = state["upload_request_bytes"]
            sizes["max"] = max(sizes["max"], nbytes)
            if refused:
                sizes["buckets"]["refused"] += 1
                state["uploads_refused"][codes.REQUEST_OVERSIZE] += 1
                return
            for name, limit in BUCKETS:
                if limit is None or nbytes < limit:
                    sizes["buckets"][name] += 1
                    break

        self._update(change)
