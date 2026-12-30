"""Per-attempt output manifests (``bagel.run.outputs.v1``).

A long run can produce tens of thousands of outputs, so the per-output list lives
in a zstd Parquet file beside the JSON record instead of inside it. The JSON pins
the manifest's file name, SHA-256, size and row count; a reader verifies all of
them, the size cap, the schema and the embedded run id and attempt before any
``path`` row is used. Manifests hold no wall-clock values.
"""

from __future__ import annotations

import hashlib
import io
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from bagel_mcp.provenance import keys
from bagel_mcp.provenance.canonical import digest
from bagel_mcp.provenance.codes import MANIFEST_OVERSIZE, RECORD_ERROR, ProvenanceError

SCHEMA = "bagel.run.outputs.v1"
MAX_BYTES = 8 * 1024 * 1024
PATH_BASES = ("artifact_directory", "release")
COLUMNS = pa.schema(
    [
        pa.field("path", pa.string(), nullable=False),
        pa.field("task", pa.string(), nullable=False),
        pa.field("asof", pa.float64(), nullable=False),
        pa.field("role", pa.string(), nullable=False),
        pa.field("sha256", pa.string(), nullable=False),
        pa.field("size_bytes", pa.int64(), nullable=False),
    ]
)


class ManifestTooLargeError(ProvenanceError):
    """The serialized manifest exceeds the cap; the record is refused."""

    code = MANIFEST_OVERSIZE


class ManifestInvalidError(ProvenanceError):
    """A manifest failed verification; none of its rows may be used."""

    code = RECORD_ERROR


@dataclass(frozen=True)
class Output:
    """One output file of an attempt, relative to the manifest's path base."""

    path: str
    task: str
    asof: float
    role: str
    sha256: str
    size_bytes: int


def result_digest(outputs: list[Output]) -> str:
    """Digest of the sorted (path, sha256) pairs: what an attempt produced."""
    return digest(sorted([o.path, o.sha256] for o in outputs))


def summary(outputs: list[Output]) -> list[dict]:
    """Per-task output counts and roles, for the bounded JSON record."""
    tasks: dict[str, Counter] = {}
    for output in outputs:
        tasks.setdefault(output.task, Counter())[output.role] += 1
    return [
        {"task": task, "count": sum(roles.values()), "roles": dict(sorted(roles.items()))}
        for task, roles in sorted(tasks.items())
    ]


def _check_path(path: str) -> None:
    parts = path.split("/")
    if not path or path.startswith("/") or "\\" in path or any(p in ("", ".", "..") for p in parts):
        raise ManifestInvalidError(f"output path {path!r} must be a plain relative path")


def build(key: keys.RunKey, attempt: int, path_base: str, outputs: list[Output]) -> bytes:
    """Serialize a manifest, refusing it in memory when it exceeds the cap."""
    if path_base not in PATH_BASES:
        raise ValueError(f"path_base must be one of {PATH_BASES}")
    ordered = sorted(outputs, key=lambda o: o.path)
    paths = [o.path for o in ordered]
    if len(set(paths)) != len(paths):
        raise ManifestInvalidError("output paths must be unique within an attempt")
    for path in paths:
        _check_path(path)
    table = pa.Table.from_pylist([o.__dict__ for o in ordered], schema=COLUMNS)
    table = table.replace_schema_metadata(
        {
            "bagel.schema": SCHEMA,
            "bagel.run_id": str(key),
            "bagel.attempt": str(attempt),
            "bagel.path_base": path_base,
        }
    )
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression="zstd")
    data = buffer.getvalue()
    if len(data) > MAX_BYTES:
        raise ManifestTooLargeError(
            f"output manifest is {len(data)} bytes for {len(ordered)} outputs; the cap is "
            f"{MAX_BYTES}. Use a coarser cadence or split the source."
        )
    return data


def reference(key: keys.RunKey, attempt: int, data: bytes, rows: int) -> dict:
    """Return the pin the JSON record stores for a manifest."""
    return {
        "file": keys.manifest_name(key, attempt),
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "rows": rows,
    }


def read(directory: Path, key: keys.RunKey, attempt: int, pin: dict) -> tuple[str, pa.Table]:
    """Verify and return (path_base, table) for a pinned manifest.

    Order: name, size cap and pinned size before opening, SHA-256 before parsing,
    then schema, embedded metadata, row count and path rules.
    """
    name = keys.manifest_name(key, attempt)
    if pin.get("file") != name:
        raise ManifestInvalidError("manifest name does not match its run id and attempt")
    path = Path(directory) / name
    try:
        size = path.stat().st_size
    except OSError as error:
        raise ManifestInvalidError("manifest is missing") from error
    if size > MAX_BYTES or size != pin.get("size_bytes"):
        raise ManifestInvalidError("manifest size is over the cap or differs from its pin")
    with path.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != pin.get("sha256"):
        raise ManifestInvalidError("manifest bytes do not match their pinned SHA-256")
    table = pq.read_table(io.BytesIO(data))
    metadata = {k.decode(): v.decode() for k, v in (table.schema.metadata or {}).items()}
    if not table.schema.remove_metadata().equals(COLUMNS):
        raise ManifestInvalidError("manifest columns do not match bagel.run.outputs.v1")
    if (
        metadata.get("bagel.schema") != SCHEMA
        or metadata.get("bagel.run_id") != str(key)
        or metadata.get("bagel.attempt") != str(attempt)
        or metadata.get("bagel.path_base") not in PATH_BASES
    ):
        raise ManifestInvalidError("manifest metadata does not match its record")
    if table.num_rows != pin.get("rows"):
        raise ManifestInvalidError("manifest row count does not match its pin")
    paths = table.column("path").to_pylist()
    if len(set(paths)) != len(paths):
        raise ManifestInvalidError("manifest repeats an output path")
    for output_path in paths:
        _check_path(output_path)
    return metadata["bagel.path_base"], table


def outputs(table: pa.Table) -> list[Output]:
    """Convert a verified manifest table back into outputs."""
    return [Output(**row) for row in table.to_pylist()]
