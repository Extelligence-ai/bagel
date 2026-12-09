"""Collect a finished attempt's outputs into worker-owned storage.

Runs only after every container of the attempt is gone, so nothing can still be
writing. Files are opened relative to a directory descriptor with ``O_NOFOLLOW``;
only regular, single-link files with plain names are accepted. Each accepted file
is **copied** and hashed as it is copied, and limits count the bytes actually
copied, never ``st_size``. Only the copies are stamped; driver-chosen paths are
never blessed in place.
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


def collect(source: Path, destination: Path, limits: dict) -> Collection:  # noqa: C901, PLR0912, PLR0915 -- one bounded walk
    """Copy accepted outputs from ``source`` into ``destination`` within ``limits``."""
    result = Collection()
    destination.mkdir(parents=True, exist_ok=True)
    try:
        root = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return result
    stack: list[tuple[int, str, int]] = [(root, "", 0)]
    try:
        while stack:
            dir_fd, prefix, depth = stack.pop()
            try:
                entries = sorted(os.listdir(dir_fd))
            except OSError:
                result.rejected_entries += 1
                os.close(dir_fd)
                continue
            for name in entries:
                relative = prefix + name
                if not NAME.fullmatch(name) or name in (".", ".."):
                    result.rejected_entries += 1
                    continue
                try:
                    fd = os.open(
                        name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY,
                        dir_fd=dir_fd,
                    )
                except OSError:  # symlinks (ELOOP), vanished or unreadable entries
                    result.rejected_entries += 1
                    continue
                info = os.fstat(fd)
                if stat.S_ISDIR(info.st_mode) and depth + 1 < MAX_DEPTH:
                    # Directories count against the entry limit too: nothing is recreated
                    # on the state filesystem without bound.
                    if len(result.files) + result.directories >= limits["output_files"]:
                        os.close(fd)
                        result.rejected_entries += 1
                        result.truncated = True
                        continue
                    result.directories += 1
                    (destination / relative).mkdir(exist_ok=True)
                    stack.append((fd, relative + "/", depth + 1))
                    continue
                try:
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        result.rejected_entries += 1
                        continue
                    if len(result.files) + result.directories >= limits["output_files"]:
                        result.rejected_entries += 1
                        result.truncated = True
                        continue
                    budget = min(
                        limits["output_file_bytes"],
                        limits["output_total_bytes"] - result.copied_bytes,
                    )
                    target = destination / relative
                    sha, copied, complete = _copy(fd, target, budget)
                    if not complete:
                        target.unlink(missing_ok=True)
                        result.rejected_entries += 1
                        result.truncated = True
                        continue
                    result.copied_bytes += copied
                    result.files.append({"path": relative, "sha256": sha, "size_bytes": copied})
                finally:
                    os.close(fd)
            os.close(dir_fd)
    finally:
        for dir_fd, _, _ in stack:
            os.close(dir_fd)
    return result
