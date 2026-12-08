"""Bounded retention for *local* run records.

Local roots keep at most ``max_records`` records and ``max_bytes`` of record JSON
plus output manifests, oldest first. Outputs themselves are never deleted. When a
pruned attempt's outputs still exist with a matching SHA-256 they are reported as
``orphaned`` rows (for the derived index), not forgotten.

Managed (fleet) release roots are never pruned here: refused outright.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import filelock

from bagel_mcp.provenance import keys, record

DEFAULT_MAX_RECORDS = 10_000
DEFAULT_MAX_BYTES = 64 * 1024 * 1024


class ManagedRootError(ValueError):
    """Local retention was pointed at a managed fleet release."""


@dataclass(frozen=True)
class Orphan:
    """An output whose attempt was pruned but whose bytes still exist."""

    run_id: str
    attempt: int
    path: str
    role: str
    sha256: str


def refuse_managed(directory: Path, fleet_directory: Path | str | None) -> None:
    """Raise if `directory` resolves inside the fleet delivery directory."""
    if fleet_directory and Path(directory).resolve().is_relative_to(
        Path(fleet_directory).resolve()
    ):
        raise ManagedRootError("managed release records are never pruned by local retention")


def orphans(
    records_dir: Path,
    base: Path,
    run: record.RunRecord,
    attempts: tuple[record.Attempt, ...] | list[record.Attempt],
) -> list[Orphan]:
    """Return outputs of `attempts` that still exist on disk with matching bytes."""
    return [
        Orphan(run.run_id, attempt.attempt, output.path, output.role, output.sha256)
        for attempt in attempts
        for output in record.surviving_outputs(records_dir, run.run_id, attempt, base)
    ]


def _records(records_dir: Path) -> list[tuple[int, Path, int]]:
    """(mtime_ns, path, bytes incl. manifests) for each record, oldest first."""
    entries = []
    for path in records_dir.glob("*.json"):
        try:
            raw = json.loads(path.read_text())
            pins = [keys.manifest_name(raw["run_id"], a["attempt"]) for a in raw["attempts"]]
            size = path.stat().st_size + sum(
                (records_dir / p).stat().st_size for p in pins if (records_dir / p).is_file()
            )
            entries.append((path.stat().st_mtime_ns, path, size))
        except (OSError, ValueError, KeyError, TypeError):
            entries.append((path.stat().st_mtime_ns, path, path.stat().st_size))
    return sorted(entries)


def prune(
    records_dir: Path | str,
    base: Path | str,
    *,
    fleet_directory: Path | str | None,
    max_records: int = DEFAULT_MAX_RECORDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> list[Orphan]:
    """Prune the oldest local records over either limit; return orphaned outputs."""
    records_dir, base = Path(records_dir), Path(base)
    refuse_managed(records_dir, fleet_directory)
    entries = _records(records_dir)
    count, total = len(entries), sum(size for _, _, size in entries)
    found: list[Orphan] = []
    for _, path, size in entries:
        if count <= max_records and total <= max_bytes:
            break
        # Same per-record lock as record.write: never prune a record mid-write,
        # and re-read it inside the lock so a just-committed attempt is seen.
        with filelock.FileLock(str(path) + ".lock", timeout=30):
            try:
                run = record.read(records_dir, json.loads(path.read_text())["run_id"])
            except FileNotFoundError:
                count, total = count - 1, total - size
                continue
            except (OSError, ValueError, KeyError, TypeError, record.ProvenanceError):
                run = None
            if run is not None:
                found.extend(orphans(records_dir, base, run, run.attempts))
                for attempt in run.attempts:
                    # Derived from the key and attempt, never from a stored string.
                    name = keys.manifest_name(run.run_id, attempt.attempt)
                    (records_dir / name).unlink(missing_ok=True)
            path.unlink(missing_ok=True)
        count, total = count - 1, total - size
    return found
