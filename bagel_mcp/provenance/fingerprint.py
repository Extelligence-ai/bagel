"""Source content identity with a stat-keyed cache.

A full SHA-256 is computed once per file version. The cache entry is keyed by the
file's real path and holds the same ``file_version`` tuple capture stamps use
(dev, inode, mtime_ns, ctime_ns), so an unchanged file is never re-read.
``lookup`` never hashes or writes: previews use it.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path

from bagel_mcp.provenance.canonical import digest
from bagel_mcp.provenance.codes import ProvenanceError

CHUNK = 1024 * 1024
DEFAULT_MAX_ENTRIES = 10_000
STABLE_ATTEMPTS = 3


class SourceChangedError(ProvenanceError):
    """The source kept changing while it was hashed; no fingerprint is claimed."""


def file_version(path: Path) -> list[int]:
    """Return [dev, ino, mtime_ns, ctime_ns] for a path."""
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def sha256_file(path: Path, progress: Callable[[int], None] | None = None) -> str:
    """Stream a file's SHA-256 in 1 MiB chunks, reporting bytes read."""
    sha = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(CHUNK), b""):
            sha.update(block)
            if progress is not None:
                progress(len(block))
    return sha.hexdigest()


class FingerprintCache:
    """Per-file SHA-256 cache under a directory, LRU-bounded by entry count."""

    def __init__(self, directory: Path | str, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        """Use `directory` for entries; nothing is created until the first store."""
        self.directory = Path(directory)
        self.max_entries = max_entries

    def _entry(self, path: Path) -> Path:
        return self.directory / (hashlib.sha256(os.fsencode(path)).hexdigest() + ".json")

    def lookup(self, path: Path | str) -> str | None:
        """Return the cached SHA-256 if the file is unchanged. Never hashes or writes."""
        path = Path(path).resolve()
        try:
            entry = json.loads(self._entry(path).read_text())
            if entry["file_version"] == file_version(path) and isinstance(entry["sha256"], str):
                return entry["sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return None

    def fingerprint(self, path: Path | str, progress: Callable[[int], None] | None = None) -> str:
        """Return the file's SHA-256, hashing only on a cache miss."""
        path = Path(path).resolve()
        cached = self.lookup(path)
        if cached is not None:
            return cached
        # A digest is only valid for one stable file version: bytes rewritten
        # mid-read could hash to content that never existed as a whole file.
        for _ in range(STABLE_ATTEMPTS):
            version = file_version(path)
            sha = sha256_file(path, progress)
            if file_version(path) == version:
                self._store(path, {"sha256": sha, "file_version": version})
                return sha
        raise SourceChangedError(f"{path.name} kept changing while it was hashed")

    def _store(self, path: Path, entry: dict) -> None:
        from bagel_mcp.provenance.atomic import atomic_write

        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            atomic_write(self._entry(path), entry)
            self._evict()
        except OSError:
            return  # derived data: a failed cache write never fails the run

    def _evict(self) -> None:
        entries = sorted(self.directory.glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
        for stale in entries[: max(0, len(entries) - self.max_entries)]:
            stale.unlink(missing_ok=True)


def _snapshot(root: Path, files: list[Path]) -> dict[str, list[int]]:
    """Map each file's relative path to its version and size."""
    return {p.relative_to(root).as_posix(): [*file_version(p), p.stat().st_size] for p in files}


def _tree(local: Path, cache: FingerprintCache, progress: Callable[[int], None] | None) -> dict:
    """Hash a directory as one consistent snapshot, or raise SourceChangedError.

    Per-file stability is not enough: files hashed at different moments could
    combine versions that never coexisted. The listing and every file version
    are captured before hashing and must be unchanged afterwards.
    """
    for _ in range(STABLE_ATTEMPTS):
        files = sorted(p for p in local.rglob("*") if p.is_file())
        before = _snapshot(local, files)
        pairs = [[p.relative_to(local).as_posix(), cache.fingerprint(p, progress)] for p in files]
        after_files = sorted(p for p in local.rglob("*") if p.is_file())
        if after_files == files and _snapshot(local, after_files) == before:
            return {
                "sha256": digest(pairs),
                "hash_kind": "tree",
                "size_bytes": sum(size for *_, size in before.values()),
            }
    raise SourceChangedError(f"{local.name} kept changing while it was hashed")


def source(
    path: str, cache: FingerprintCache, progress: Callable[[int], None] | None = None
) -> dict:
    """Return ``{sha256, hash_kind, size_bytes}`` for a source path or URL.

    Files hash fully; directories hash as a tree of (relative path, sha256) from
    one consistent snapshot; anything else (URLs, databases) is ``hash_kind: "none"``.
    """
    local = Path(path)
    if local.is_file():
        sha = cache.fingerprint(local, progress)
        return {"sha256": sha, "hash_kind": "full", "size_bytes": local.stat().st_size}
    if local.is_dir():
        return _tree(local, cache, progress)
    return {"sha256": None, "hash_kind": "none", "size_bytes": None}


def cached_source(path: str, cache: FingerprintCache) -> dict | None:
    """Return the source fingerprint from the cache only (no hashing), or None."""
    local = Path(path)
    if local.is_file():
        sha = cache.lookup(local)
        if sha is None:
            return None
        return {"sha256": sha, "hash_kind": "full", "size_bytes": local.stat().st_size}
    if local.is_dir():
        files = sorted(p for p in local.rglob("*") if p.is_file())
        pairs = []
        for file in files:
            sha = cache.lookup(file)
            if sha is None:
                return None
            pairs.append([file.relative_to(local).as_posix(), sha])
        return {
            "sha256": digest(pairs),
            "hash_kind": "tree",
            "size_bytes": sum(p.stat().st_size for p in files),
        }
    return None
