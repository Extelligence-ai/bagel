"""Managed (fleet) capture records and cumulative provenance counters.

A managed capture's record is written after its outputs are stamped and
enqueued, inside a guard: any failure becomes an omission with a stable code,
and never changes the capture's status, event id, stamps, receipts or uploads.

Omissions are counted in the release's cumulative counters (``counters.py``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bagel_mcp.provenance import codes, keys, manifest, record
from bagel_mcp.provenance.code_identity import CodeIdentity
from bagel_mcp.provenance.counters import Counters, records_dir

log = logging.getLogger(__name__)

DEFAULT_RECORDS_SHARE = 0.05  # of the release quota


class QuotaReachedError(codes.ProvenanceError):
    """The release budget or the records sublimit has no room."""

    code = codes.QUOTA_REACHED


def records_limit(config: dict, quota: int) -> int:
    """Return the records sublimit: configured, else 5% of the quota; always inside it.

    An invalid value falls back to the default instead of failing preparation.
    """
    default = int(quota * DEFAULT_RECORDS_SHARE)
    value = config.get("run_records_max_bytes")
    if value is None:
        return default
    if type(value) is not int or not 0 <= value <= quota:
        # Provenance must never block a deployment: fall back, loudly.
        log.warning("run_records_max_bytes is invalid; using 5%% of the capture quota.")
        return default
    return value


@dataclass(frozen=True)
class Capture:
    """What a completed managed capture produced (paths relative to the release)."""

    target_id: str
    event_id: str
    pipeline_revision: str
    task: str
    asof: float
    artifacts: list[dict]


class ManagedRecorder:
    """Write one ``fleet:`` record per completed capture, never failing the capture."""

    def __init__(
        self,
        release: Path | str,
        *,
        quota: int,
        sublimit: int,
        code: CodeIdentity,
        used_bytes: Callable[[], int],
    ) -> None:
        """Bind to a release, its budget and the code identity computed at preparation."""
        self.release = Path(release)
        self.quota, self.sublimit, self.code = quota, sublimit, code
        self.used_bytes = used_bytes
        self.counters = Counters(self.release)

    def _check_budget(self, nbytes: int) -> None:
        directory = records_dir(self.release)
        records = sum(p.stat().st_size for p in directory.glob("*") if p.is_file())
        if records + nbytes > self.sublimit:
            raise QuotaReachedError("run records sublimit reached")
        if self.used_bytes() + nbytes >= self.quota:
            raise QuotaReachedError("release storage quota reached")

    def _write(self, capture: Capture) -> None:
        key = keys.fleet(capture.target_id, capture.event_id)
        # Refuse before record.write creates anything (its per-key lock file):
        # with a full sublimit, omitted captures must not keep adding files.
        self._check_budget(1)
        identity = record.Identity(
            code=record.Code(**self.code.identity),
            fleet=record.FleetLink(
                target_id=capture.target_id,
                bagel_event_id=capture.event_id,
                pipeline_revision=capture.pipeline_revision,
            ),
        )
        outputs = [
            manifest.Output(
                path=item["path"],
                task=capture.task,
                asof=float(capture.asof),
                role=Path(item["path"]).suffix.lstrip(".") or "file",
                sha256=item["sha256"],
                size_bytes=int(item["bytes"]),
            )
            for item in capture.artifacts
        ]
        record.write(
            records_dir(self.release),
            identity,
            outputs,
            path_base="release",
            key=key,
            context={
                "fleet": {
                    "run_id": capture.target_id,
                    "bagel_event_id": capture.event_id,
                    "pipeline_revision": capture.pipeline_revision,
                }
            },
            code_detail=self.code.detail,
            keep_attempts=None,
            check_budget=self._check_budget,
        )

    def record(self, capture: Capture) -> dict:
        """Write the record; return ``run_record`` fields. Never raises."""
        try:
            self._write(capture)
        except codes.ProvenanceError as error:
            code = error.code
        except Exception:  # any other failure is an omission, never a failed capture
            code = codes.RECORD_ERROR
        else:
            return {"run_record": "written"}
        log.warning("Run record omitted: %s", code)
        try:
            self.counters.omitted(code)
        except Exception:
            log.warning("Run record omission could not be counted.")
        return {"run_record": "omitted", "run_record_code": code}

    def snapshot(self) -> dict:
        """Return counters for an execution event; empty if unreadable."""
        try:
            return self.counters.snapshot()
        except Exception:
            return {}
