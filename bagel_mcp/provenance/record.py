"""Run records (``bagel.run.v1``): schema, identity, attempts and idempotent writes.

One JSON record per run key lives in a ``_runs`` directory, named by the SHA-256
of the full key. The record separates three parts:

* ``identity``: the only input to a local key (``local:`` + digest[:32]);
* ``context``: descriptive (locator, parents, fleet link, batch id);
* ``attempts``: what each execution produced, pinned to an output manifest.

Records never claim or replace ownership; capture stamps stay authoritative.
Writes are idempotent: the same identity and the same result is a no-op apart
from a ``reproduced`` count; a different result appends an attempt classified as
``code_changed``, ``arch_changed``, ``platform_changed``, ``unknown_code`` or
``unexplained_same_code``. A different
identity under the same file fails closed.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import filelock
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bagel_mcp.provenance import keys, manifest
from bagel_mcp.provenance.canonical import canonical, digest
from bagel_mcp.provenance.codes import RECORD_ERROR, ProvenanceError

SCHEMA = "bagel.run.v1"
MAX_RECORD_BYTES = 1024 * 1024
LOCAL_KEEP_ATTEMPTS = 5
Mismatch = Literal[
    "code_changed", "arch_changed", "platform_changed", "unknown_code", "unexplained_same_code"
]


class RecordError(ProvenanceError):
    """A record failed validation or a write was refused."""

    code = RECORD_ERROR


class RecordConflictError(RecordError):
    """The stored record has a different key or identity: fail closed."""


class AmbiguousAttemptError(RecordError):
    """Several attempts exist and the caller did not select one."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Source(_Model):
    """The source log's content identity."""

    kind: str
    sha256: str | None
    hash_kind: Literal["full", "tree", "none"]
    size_bytes: int | None


class Step(_Model):
    """One task or gate, by validated config digest."""

    name: str
    module: str
    config_digest: str
    effective_digest: str | None = None


class PipelineIdentity(_Model):
    """The pipeline's config identity."""

    name: str
    config_digest: str
    tasks: list[Step]
    gates: list[Step] = Field(default_factory=list)


class Code(_Model):
    """Code identity (see ``code_identity``)."""

    bagel_version: str
    build_id: str | None = None
    vcs_ref: str | None
    dirty: bool | None
    dirty_digest: str | None = None
    libs: dict[str, str] | None = None
    # CPU architecture (``platform.machine()``). None only in records written before
    # it was recorded.
    machine: str | None = None
    # OS (``platform.system()``). None only in records written before it was recorded.
    system: str | None = None


class Calibration(_Model):
    """A calibration by content digest."""

    sensor_id: str
    digest: str


class FleetLink(_Model):
    """The fleet's own ids for a managed capture."""

    target_id: str
    bagel_event_id: str
    pipeline_revision: str


class Identity(_Model):
    """Identity-bearing inputs. Local runs: source + pipeline; managed: fleet link."""

    code: Code
    source: Source | None = None
    pipeline: PipelineIdentity | None = None
    calibration: list[Calibration] = Field(default_factory=list)
    nonce: str | None = None
    fleet: FleetLink | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Identity:
        local = self.source is not None and self.pipeline is not None
        if local == (self.fleet is not None):
            raise ValueError("identity is either local (source + pipeline) or fleet")
        return self


class ManifestPin(_Model):
    """How the JSON record pins its output manifest."""

    file: str = Field(pattern=r"^[0-9a-f]{64}\.outputs\.parquet$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)
    rows: int = Field(ge=0)


class Outputs(_Model):
    """Bounded summary of an attempt's outputs."""

    count: int
    by_task: list[dict[str, Any]]
    manifest: ManifestPin


class Attempt(_Model):
    """One execution's result under a run key."""

    attempt: int = Field(ge=1)
    outputs: Outputs
    calibration_written: list[Calibration] = Field(default_factory=list)
    result_digest: str
    code_detail: dict[str, Any] = Field(default_factory=dict)
    execution: dict[str, Any] = Field(default_factory=dict)
    mismatch: Mismatch | None = None


class Edge(_Model):
    """A typed link to another item."""

    type: Literal["came_from", "used", "part_of", "contains", "tested"]
    to: str


class RunRecord(_Model):
    """A validated ``bagel.run.v1`` record."""

    schema_: Literal["bagel.run.v1"] = Field(alias="schema")
    run_id: str
    identity: Identity
    context: dict[str, Any] = Field(default_factory=dict)
    attempts: list[Attempt] = Field(min_length=1)
    reproducible: bool
    edges: list[Edge] = Field(default_factory=list)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("run_id")
    @classmethod
    def _valid_key(cls, value: str) -> str:
        keys.parse(value)
        return value

    def dump(self) -> dict:
        """Return the JSON form (with ``schema``)."""
        return self.model_dump(mode="json", by_alias=True)


def identity_digest(identity: Identity) -> str:
    """Canonical digest of the identity projection."""
    return digest(identity.model_dump(mode="json"))


def local_key(identity: Identity) -> keys.RunKey:
    """Return the content-addressed key of a local run."""
    if identity.fleet is not None:
        raise ValueError("fleet runs use the fleet key, not a digest")
    return keys.from_digest("local", identity_digest(identity))


def reproducible(identity: Identity) -> bool:
    """Only a known, clean commit over a hashable source is reproducible."""
    code = identity.code
    if not code.vcs_ref or code.dirty is not False:
        return False
    if identity.fleet is not None:
        return True
    return identity.source is not None and identity.source.hash_kind != "none"


PLATFORM_KEYS = ("machine", "system")


def _platform_mismatch(before: dict, after: dict) -> Mismatch | None:
    """``arch_changed`` or ``platform_changed`` if only the platform differs, else None."""
    if any(side.get(key) is None for side in (before, after) for key in PLATFORM_KEYS):
        return None

    def rest(detail: dict) -> dict:
        return {k: v for k, v in detail.items() if k not in PLATFORM_KEYS}

    if rest(before) != rest(after):
        return None
    if before["system"] != after["system"]:
        return "platform_changed"
    return "arch_changed"


def classify(previous: Attempt, detail: dict, identity: Identity) -> Mismatch:
    """Classify a different result under the same identity.

    Float outputs legitimately differ in the last bits between platforms. A detail that
    differs only in ``machine`` is ``arch_changed``; one that differs in ``system``
    (alone or with ``machine``) is ``platform_changed``. Both need ``machine`` and
    ``system`` on both sides; a detail without them (an older record) is
    ``code_changed``. The identity carries the platform too, so these are reached only
    when the identity cannot tell the two runs apart; they keep such a pair out of
    ``unexplained_same_code``.
    """
    if previous.code_detail != detail:
        return _platform_mismatch(previous.code_detail, detail) or "code_changed"
    if not reproducible(identity):
        return "unknown_code"
    return "unexplained_same_code"


def _load(path: Path) -> RunRecord | None:
    """Read one record file: bounded and schema-checked. None if absent."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if size > MAX_RECORD_BYTES:
        raise RecordError(f"run record is {size} bytes; the cap is {MAX_RECORD_BYTES}")
    with path.open("rb") as source:
        data = source.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise RecordError("run record grew past the cap while it was read")
    try:
        raw = json.loads(data)
    except ValueError as error:
        raise RecordError("run record is not JSON") from error
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise RecordError("run record has an unknown schema")
    try:
        return RunRecord.model_validate(raw)
    except ValueError as error:
        raise RecordError(f"run record failed validation: {error}") from error


def read(directory: Path | str, key: keys.RunKey | str) -> RunRecord | None:
    """Read a record by key: bounded, schema-checked and key-verified. None if absent."""
    key = keys.parse(str(key))
    record = _load(Path(directory) / keys.storage_name(key))
    if record is not None and record.run_id != str(key):
        raise RecordConflictError("run record key does not match its file name")
    return record


def read_path(path: Path | str) -> RunRecord | None:
    """Read a record file found by listing; its stored key must hash to its name.

    Callers that discover records by globbing must use this, never the
    ``run_id`` inside the file: a tampered record could name another run.
    """
    path = Path(path)
    record = _load(path)
    if record is not None and keys.storage_name(record.run_id) != path.name:
        raise RecordConflictError("run record key does not hash to its file name")
    return record


def select(record: RunRecord, attempt: int | Literal["latest"] | None = None) -> Attempt:
    """Pick an attempt explicitly; never implicitly when there are several."""
    attempts = {a.attempt: a for a in record.attempts}
    if attempt == "latest":
        return attempts[max(attempts)]
    if attempt is None:
        if len(attempts) == 1:
            return next(iter(attempts.values()))
        mismatches = sorted({a.mismatch for a in record.attempts if a.mismatch})
        raise AmbiguousAttemptError(
            f"ambiguous: {len(attempts)} attempts (mismatch: {', '.join(mismatches) or 'none'});"
            " pass attempt=<n> or attempt='latest'"
        )
    if type(attempt) is not int or attempt not in attempts:
        raise RecordError(f"attempt {attempt!r} does not exist")
    return attempts[attempt]


@dataclass(frozen=True)
class WriteResult:
    """What a write did."""

    run_id: str
    attempt: int
    status: Literal["created", "reproduced", "new_attempt"]
    mismatch: Mismatch | None
    dropped: tuple[Attempt, ...] = ()
    orphaned: tuple[manifest.Output, ...] = ()


def _write_bytes(path: Path, data: bytes) -> None:
    """Atomically replace `path` with `data`, never leaving a temporary behind."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _serialize(record: RunRecord) -> bytes:
    data = canonical(record.dump()).encode()
    if len(data) > MAX_RECORD_BYTES:
        raise RecordError(f"run record would be {len(data)} bytes; the cap is {MAX_RECORD_BYTES}")
    return data


def write(  # noqa: PLR0913 -- one argument per record part
    directory: Path | str,
    identity: Identity,
    outputs: list[manifest.Output],
    *,
    path_base: str,
    key: keys.RunKey | None = None,
    context: dict | None = None,
    code_detail: dict | None = None,
    execution: dict | None = None,
    calibration_written: list[Calibration] | None = None,
    edges: list[Edge] | None = None,
    keep_attempts: int | None = LOCAL_KEEP_ATTEMPTS,
    output_base: Path | str | None = None,
    check_budget: Callable[[int], None] | None = None,
) -> WriteResult:
    """Record one execution idempotently.

    Everything is serialized and size-checked in memory before any file is
    created; the manifest is written before the JSON that pins it. Managed
    callers pass ``keep_attempts=None`` (attempts are never dropped).
    When attempts are dropped, their outputs that still exist under
    ``output_base`` with matching bytes are returned as ``orphaned``, read from
    their manifests before those are deleted.
    ``check_budget(nbytes)`` is called with the bytes about to be written, before
    any file is created, and may raise to refuse the write.
    """
    if key is None:
        key = local_key(identity)
    elif identity.fleet is None and str(key) != str(local_key(identity)):
        raise RecordConflictError("a local run key must be the digest of its identity")
    directory = Path(directory)
    detail = code_detail or {}
    digest_ = manifest.result_digest(outputs)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / keys.storage_name(key)
    with filelock.FileLock(str(path) + ".lock", timeout=30):
        existing = read(directory, key)
        if existing is not None and identity_digest(existing.identity) != identity_digest(identity):
            raise RecordConflictError("a different identity is stored under this run key")
        if existing is not None:
            latest = select(existing, "latest")
            if latest.result_digest == digest_:
                _ensure_manifest(directory, key, latest, path_base, outputs)
                execution_ = {
                    **latest.execution,
                    "reproduced": latest.execution.get("reproduced", 0) + 1,
                }
                attempts = [
                    a.model_copy(update={"execution": execution_}) if a is latest else a
                    for a in existing.attempts
                ]
                _write_bytes(path, _serialize(existing.model_copy(update={"attempts": attempts})))
                return WriteResult(str(key), latest.attempt, "reproduced", latest.mismatch)
            number, mismatch = latest.attempt + 1, classify(latest, detail, identity)
        else:
            number, mismatch = 1, None
        data = manifest.build(key, number, path_base, outputs)
        attempt = Attempt(
            attempt=number,
            outputs=Outputs(
                count=len(outputs),
                by_task=manifest.summary(outputs),
                manifest=ManifestPin(**manifest.reference(key, number, data, len(outputs))),
            ),
            calibration_written=calibration_written or [],
            result_digest=digest_,
            code_detail=detail,
            execution=execution or {},
            mismatch=mismatch,
        )
        attempts = [*(existing.attempts if existing else []), attempt]
        dropped: list[Attempt] = []
        if keep_attempts is not None and len(attempts) > keep_attempts:
            dropped, attempts = attempts[:-keep_attempts], attempts[-keep_attempts:]
        record = RunRecord(
            schema=SCHEMA,
            run_id=str(key),
            identity=identity,
            context=(context or {}) if existing is None else existing.context,
            attempts=attempts,
            reproducible=reproducible(identity),
            edges=(edges or []) if existing is None else existing.edges,
        )
        body = _serialize(record)
        if check_budget is not None:
            check_budget(len(data) + len(body))
        manifest_path = directory / keys.manifest_name(key, number)
        _write_bytes(manifest_path, data)
        try:
            _write_bytes(path, body)
        except BaseException:
            manifest_path.unlink(missing_ok=True)
            raise
        orphaned = _discard(directory, key, dropped, output_base)
    return WriteResult(
        str(key),
        number,
        "created" if existing is None else "new_attempt",
        mismatch,
        tuple(dropped),
        tuple(orphaned),
    )


def _ensure_manifest(
    directory: Path,
    key: keys.RunKey,
    attempt: Attempt,
    path_base: str,
    outputs: list[manifest.Output],
) -> None:
    """Before counting a reproduction, make sure the attempt's manifest still verifies.

    A missing or corrupted manifest is restored from the supplied outputs when the
    rebuilt bytes match the pin exactly; otherwise the write is refused, never
    reported as reproduced over an unreadable run.
    """
    pin = attempt.outputs.manifest.model_dump()
    try:
        manifest.read(directory, key, attempt.attempt, pin)
    except manifest.ManifestInvalidError:
        data = manifest.build(key, attempt.attempt, path_base, outputs)
        if manifest.reference(key, attempt.attempt, data, len(outputs)) != pin:
            raise RecordError(
                "the pinned manifest is unreadable and cannot be restored byte-identically"
            ) from None
        _write_bytes(directory / keys.manifest_name(key, attempt.attempt), data)


def _discard(
    directory: Path, key: keys.RunKey, dropped: list[Attempt], output_base: Path | str | None
) -> list[manifest.Output]:
    """Collect dropped attempts' surviving outputs, then delete their manifests."""
    orphaned: list[manifest.Output] = []
    if output_base is not None:
        for old in dropped:
            orphaned.extend(surviving_outputs(directory, key, old, Path(output_base)))
    for old in dropped:
        # Derived from the key and attempt, never from a stored (editable) string.
        (directory / keys.manifest_name(key, old.attempt)).unlink(missing_ok=True)
    return orphaned


def surviving_outputs(
    directory: Path, key: keys.RunKey | str, attempt: Attempt, base: Path
) -> list[manifest.Output]:
    """Return outputs of `attempt` still on disk under `base` with matching SHA-256."""
    from bagel_mcp.provenance.fingerprint import sha256_file

    try:
        _, table = manifest.read(
            Path(directory),
            keys.parse(str(key)),
            attempt.attempt,
            attempt.outputs.manifest.model_dump(),
        )
    except ProvenanceError:
        return []  # an unverifiable manifest names nothing we can vouch for
    found = []
    root = base.resolve()
    for output in manifest.outputs(table):
        path = base / output.path
        if not path.resolve().is_relative_to(root):
            continue  # a symlink out of the base is never read
        if path.is_file() and sha256_file(path) == output.sha256:
            found.append(output)
    return found


def read_outputs(
    directory: Path | str, record: RunRecord, attempt: Attempt
) -> tuple[str, list[manifest.Output]]:
    """Return (path_base, outputs) of a selected attempt after full verification."""
    key = keys.parse(record.run_id)
    path_base, table = manifest.read(
        Path(directory), key, attempt.attempt, attempt.outputs.manifest.model_dump()
    )
    return path_base, manifest.outputs(table)
