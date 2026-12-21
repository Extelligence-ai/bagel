"""Capture-time ownership metadata kept outside uploadable artifact storage."""

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import BinaryIO

from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import FleetNotEnrolledError
from bagel_mcp.sink.publish.identity import _atomic_write, load_identity


def directory() -> Path:
    """Use persistent device metadata storage, independent of artifact selection."""
    if settings.CAPTURE_OWNERSHIP_DIRECTORY:
        root = Path(settings.CAPTURE_OWNERSHIP_DIRECTORY)
    else:
        root = Path(settings.FLEET_DELIVERY_DIRECTORY).parent / "capture-ownership"
    if root.resolve().is_relative_to(Path(settings.ARTIFACT_DIRECTORY).resolve()):
        raise ValueError("Capture metadata must remain outside the artifact directory.")
    return root


def current_owner(directory: Path | None = None) -> dict | None:
    """Return a known installation, never infer ownership for unpaired/legacy data.

    ``directory`` is the identity directory to read; the default is
    ``FLEET_IDENTITY_DIRECTORY``. Workers pass the identity they were given.
    """
    try:
        identity = load_identity(
            Path(directory) if directory is not None else Path(settings.FLEET_IDENTITY_DIRECTORY)
        )
    except (OSError, ValueError, FleetNotEnrolledError):
        return None
    installation = getattr(identity, "installation_id", None)
    if not installation:
        return None
    return {
        "tenant_id": identity.tenant,
        "robot_id": identity.robot_id,
        "installation_id": installation,
    }


def fingerprint(path: Path, source: BinaryIO | None = None) -> str:
    """Bind the metadata to the actual recorded bytes."""
    if source is None:
        with path.open("rb") as opened:
            return fingerprint(path, opened)
    source.seek(0)
    digest = hashlib.sha256()
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
    source.seek(0)
    return digest.hexdigest()


def metadata_path(path: Path) -> Path:
    """Locate a capture record without placing sidecars in upload sources."""
    return directory() / (hashlib.sha256(str(path.resolve()).encode()).hexdigest() + ".json")


def stamp(path: Path, owner: dict | None) -> None:
    """Record the owner snapshotted before writing, once output is complete."""
    path = Path(path)
    if not path.is_file():
        return
    record_path = metadata_path(path)
    # Never leave a previous enrollment stamp valid if replacement fails.
    record_path.unlink(missing_ok=True)
    with path.open("rb") as source:
        record = {
            "owner": owner,
            "sha256": fingerprint(path, source),
            "file_version": file_version(source),
        }
    _atomic_write(
        record_path,
        json.dumps(record).encode(),
        mode=0o600,
    )


def file_version(source: BinaryIO) -> list[int]:
    """Distinguish byte-identical rewrites when metadata storage is unavailable."""
    stat = os.fstat(source.fileno())
    return [stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns]


def recorded_owner(path: Path, source: BinaryIO | None = None) -> dict | None:
    """Unstamped, changed or unknown captures remain local for reconciliation."""
    if source is None:
        try:
            with path.open("rb") as opened:
                return recorded_owner(path, opened)
        except OSError:
            return None
    try:
        record = json.loads(metadata_path(path).read_text())
        if record.get("file_version") != file_version(source) or record["sha256"] != fingerprint(
            path, source
        ):
            return None
        owner = record["owner"]
        if not isinstance(owner, dict) or not all(
            owner.get(k) for k in ("tenant_id", "robot_id", "installation_id")
        ):
            return None
        return owner
    except (OSError, ValueError, KeyError, TypeError):
        return None


def stamp_outputs(paths: list[Path], owner: dict | None) -> list[Path]:
    """Stamp completed output files; unknown ownership invalidates any prior stamp.

    A file that fails is left unstamped (not uploadable) and the rest are still
    stamped. Returns the paths that failed, for callers that must act on them.
    """
    failed = []
    for path in paths:
        try:
            if owner is not None or metadata_path(Path(path)).exists():
                stamp(Path(path), owner)
        except (OSError, ValueError):
            failed.append(path)
            logging.warning(
                "Capture ownership metadata unavailable; "
                "output retained locally for reconciliation."
            )
    return failed
