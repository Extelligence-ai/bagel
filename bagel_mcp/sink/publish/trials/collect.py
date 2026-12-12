"""Collect a finished attempt's outputs into worker-owned storage.

Runs only after every container of the attempt is gone, so nothing can still be
writing. Files are opened relative to a directory descriptor with ``O_NOFOLLOW``;
only regular, single-link files with plain names are accepted. Each accepted file
is **copied** and hashed as it is copied, and limits count the bytes actually
copied, never ``st_size``. Only the copies are stamped; driver-chosen paths are
never blessed in place.

The collector runs inside the application worker, so its *work* is bounded too,
not only what it keeps: every entry it visits (kept, refused or discarded) counts
against ``output_files``, every byte it writes (kept or discarded) counts against
``output_total_bytes``, and directories are streamed, never listed whole.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9._-]{1,128}")
MAX_DEPTH = 4
CHUNK = 1024 * 1024


@dataclass
class Collection:
    """What collection kept and refused."""

    files: list[dict] = field(default_factory=list)
    rejected_entries: int = 0
    truncated: bool = False
    copied_bytes: int = 0
    directories: int = 0
    visited_entries: int = 0  # work: every entry looked at, kept or not
    written_bytes: int = 0  # work: every byte written, kept or discarded

    def manifest(self) -> dict:
        """Return a JSON-serializable summary."""
        return {
            "files": self.files,
            "rejected_entries": self.rejected_entries,
            "truncated": self.truncated,
            "copied_bytes": self.copied_bytes,
        }


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte: os.write may write less than asked (for example near ENOSPC)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("Short write while copying an output.")
        view = view[written:]


def _copy(source_fd: int, target: Path, budget: int) -> tuple[str, int, bool]:
    """Copy at most ``budget`` bytes; return (sha256, copied, complete)."""
    digest = hashlib.sha256()
    copied = 0
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        while True:
            chunk = os.read(source_fd, min(CHUNK, budget - copied + 1))
            if not chunk:
                break
            if copied + len(chunk) > budget:
                return digest.hexdigest(), copied, False
            _write_all(fd, chunk)
            digest.update(chunk)
            copied += len(chunk)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(target, 0o400)
    return digest.hexdigest(), copied, True


def collect(source: Path, destination: Path, limits: dict) -> Collection:
    """Copy accepted outputs from ``source`` into ``destination`` within ``limits``.

    The walk is depth-first and closes each directory descriptor as soon as its
    entries are processed, so open descriptors are bounded by ``MAX_DEPTH`` rather
    than by how many siblings a driver creates (the collector shares the
    application worker's descriptor limit).
    """
    result = Collection()
    destination.mkdir(parents=True, exist_ok=True)
    try:
        root = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return result
    _walk(root, "", 0, destination, limits, result)
    # scandir order is filesystem order: sort so the manifest (and its hash) is the
    # same for every collection of the same outputs, retries and recovery included.
    result.files.sort(key=lambda f: f["path"])
    return result


def _walk(  # noqa: PLR0913 -- one bounded walk step
    dir_fd: int, prefix: str, depth: int, destination: Path, limits: dict, result: Collection
) -> None:
    """Process one directory (taking ownership of ``dir_fd``), recursing into subdirectories."""
    try:
        try:
            entries = os.scandir(dir_fd)  # streamed: a flooded directory is never held whole
        except OSError:
            result.rejected_entries += 1
            return
        with entries:
            for entry in entries:
                if result.visited_entries >= limits["output_files"]:
                    result.truncated = True  # the work budget is spent: stop walking
                    return
                result.visited_entries += 1
                _entry(dir_fd, entry.name, prefix, depth, destination, limits, result)
    finally:
        os.close(dir_fd)


def _entry(  # noqa: PLR0913 -- one bounded walk step
    dir_fd: int,
    name: str,
    prefix: str,
    depth: int,
    destination: Path,
    limits: dict,
    result: Collection,
) -> None:
    """Accept, refuse or descend into one directory entry."""
    relative = prefix + name
    if not NAME.fullmatch(name) or name in (".", ".."):
        result.rejected_entries += 1
        return
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=dir_fd)
    except OSError:  # symlinks (ELOOP), vanished or unreadable entries
        result.rejected_entries += 1
        return
    try:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and depth + 1 < MAX_DEPTH:
            # Directories count against the entry budget like every other entry.
            result.directories += 1
            (destination / relative).mkdir(exist_ok=True)
            child, fd = fd, -1  # _walk owns and closes it
            _walk(child, relative + "/", depth + 1, destination, limits, result)
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            result.rejected_entries += 1
            return
        # Bytes already written, kept or discarded, are spent: oversized outputs
        # cannot each get a fresh budget.
        budget = min(
            limits["output_file_bytes"], limits["output_total_bytes"] - result.written_bytes
        )
        target = destination / relative
        sha, copied, complete = _copy(fd, target, budget)
        result.written_bytes += copied
        if not complete:
            target.unlink(missing_ok=True)
            result.rejected_entries += 1
            result.truncated = True
            return
        result.copied_bytes += copied
        result.files.append({"path": relative, "sha256": sha, "size_bytes": copied})
    finally:
        if fd >= 0:
            os.close(fd)
