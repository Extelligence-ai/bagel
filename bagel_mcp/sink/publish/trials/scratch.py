"""Scratch storage: a dedicated, loop-mounted, fixed-size ext4 filesystem.

Trial drivers write only into a per-attempt directory on this filesystem, so a
driver can never fill the state, identity, artifact or engine data disks.

The application worker drives the host engine through its socket, so bind-mount
sources are **host** paths. The operator mounts the scratch image on the host at
``scratch_host_path`` and bind-mounts it into the worker at ``scratch_mount``.
When the worker runs in a container it proves that mapping by inspecting itself.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from bagel_mcp.sink.publish.trials.engine import Engine, EngineError
from bagel_mcp.sink.publish.trials.isolation import IsolationError

CONTAINER_ID = re.compile(r"/containers/([0-9a-f]{64})/")
LOOP_DEVICE = re.compile(r"/dev/loop\d+")


@dataclass(frozen=True)
class MountEntry:
    """One line of /proc/self/mountinfo, reduced to what we check."""

    root: str
    mount_point: str
    fstype: str
    source: str


def _unescape(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), value)


def parse_mountinfo(text: str) -> list[MountEntry]:
    """Parse mountinfo; optional fields end at the ' - ' separator."""
    entries = []
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        fields = left.split()
        tail = right.split()
        if len(fields) < 5 or len(tail) < 2:  # noqa: PLR2004 -- mountinfo field counts
            continue
        entries.append(
            MountEntry(
                root=_unescape(fields[3]),
                mount_point=_unescape(fields[4]),
                fstype=tail[0],
                source=_unescape(tail[1]),
            )
        )
    return entries


def containerized() -> bool:
    """Whether this worker runs inside a container."""
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def own_container_id(mountinfo: str) -> str:
    """Find this container's id from its engine-managed resolv.conf/hostname mounts."""
    ids = {m.group(1) for m in CONTAINER_ID.finditer(mountinfo)}
    if len(ids) != 1:
        raise IsolationError("Could not identify the worker's own container.")
    return ids.pop()


def _within(child: str, parent: str) -> bool:
    child_path, parent_path = Path(child), Path(parent)
    return child_path == parent_path or parent_path in child_path.parents


def verify(  # noqa: C901, PLR0913 -- every input is an independent fact under test
    engine: Engine,
    scratch_host_path: str,
    scratch_mount: str,
    scratch_max_bytes: int,
    protected: tuple[Path, ...],
    docker_root: str,
    *,
    in_container: bool | None = None,
    mountinfo: str | None = None,
) -> None:
    """Fail closed unless scratch is a dedicated, bounded loop ext4 at the declared host path."""
    in_container = containerized() if in_container is None else in_container
    mountinfo = Path("/proc/self/mountinfo").read_text() if mountinfo is None else mountinfo
    if _within(docker_root, scratch_host_path) or _within(scratch_host_path, docker_root):
        raise IsolationError("Scratch must not overlap the engine data root.")
    if in_container:
        try:
            own = engine.inspect("container", own_container_id(mountinfo))
        except EngineError as exc:
            raise IsolationError("Could not inspect the worker's own container.") from exc
        sources = [
            m.get("Source")
            for m in (own or {}).get("Mounts") or []
            if m.get("Destination") == scratch_mount and m.get("Type") == "bind"
        ]
        if sources != [scratch_host_path]:
            raise IsolationError("Worker scratch mount does not come from scratch_host_path.")
    elif scratch_mount != scratch_host_path:
        raise IsolationError("Outside a container, scratch_mount must equal scratch_host_path.")
    entries = [e for e in parse_mountinfo(mountinfo) if e.mount_point == scratch_mount]
    if not entries:
        raise IsolationError("Scratch is not a separate mount.")
    entry = entries[-1]  # the topmost mount at that point is the one in effect
    if entry.fstype != "ext4" or not LOOP_DEVICE.fullmatch(entry.source):
        raise IsolationError("Scratch must be a loop-mounted ext4 image.")
    stat = os.statvfs(scratch_mount)
    if stat.f_blocks * stat.f_frsize > scratch_max_bytes:
        raise IsolationError("Scratch filesystem is larger than scratch_max_bytes.")
    scratch_dev = os.stat(scratch_mount).st_dev
    for path in protected:  # worker state and identity
        if Path(path).exists() and os.stat(path).st_dev == scratch_dev:
            raise IsolationError(
                "Scratch must not share a filesystem with worker state or identity."
            )
