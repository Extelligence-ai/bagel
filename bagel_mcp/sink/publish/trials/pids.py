"""Detect a trial container hitting its PID limit, as a distinct ``pids_exceeded`` outcome.

The kernel counts every refused fork in the container cgroup's ``pids.events``
(``max <n>``). Under gVisor ``runsc`` the limit also bounds the sandbox's own host
threads, so a guest fork storm can take the whole sandbox down with a bare exit
code. The cgroup disappears with the container, so it is watched while the
container runs. The watcher re-reads on a kernel change notification, and also
on a short timer, because notification on cgroup files is best effort.

The cgroup tree must be readable. A containerized worker needs the host's
``/sys/fs/cgroup`` mounted read-only, at ``host_cgroup_root`` in the trial profile.
If a running container's cgroup cannot be found, the attempt is stopped: the
executor does not run trials it cannot classify.
"""

from __future__ import annotations

import os
import select
import threading
from pathlib import Path

POLL_MS = 100
FIND_DEPTH = 4


def find_cgroup(root: Path, container_id: str) -> Path | None:
    """Locate the container's cgroup directory (cgroup v2 or the v1 pids hierarchy)."""
    if len(container_id) < 12:  # noqa: PLR2004 -- Docker short id length
        return None
    bases = [root / "pids", root] if (root / "pids").is_dir() else [root]
    for base in bases:
        frontier = [base]
        for _ in range(FIND_DEPTH):
            following = []
            for directory in frontier:
                try:
                    entries = list(os.scandir(directory))
                except OSError:
                    continue
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if container_id in entry.name and (Path(entry.path) / "pids.events").exists():
                        return Path(entry.path)
                    following.append(Path(entry.path))
            frontier = following
    return None


def max_events(path: Path) -> int | None:
    """Return the ``max`` count from a pids.events file, or None if it is gone."""
    try:
        text = path.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "max" and value.strip().isdigit():
            return int(value)
    return None


def oom_kills(path: Path) -> int | None:
    """Return the ``oom_kill`` count from a cgroup v2 memory.events file, if present."""
    try:
        text = path.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "oom_kill" and value.strip().isdigit():
            return int(value)
    return None


class PidsWatch:
    """Watch one container cgroup until stopped or the cgroup disappears."""

    def __init__(self, cgroup: Path) -> None:
        """Start watching ``pids.events`` (and ``memory.events`` on cgroup v2)."""
        self.path = cgroup / "pids.events"
        self.memory_path = cgroup / "memory.events"
        self.exceeded = False
        self.events = 0
        self.oom_kills = 0
        self._stop = threading.Event()
        self._check()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _check(self) -> bool:
        count = max_events(self.path)
        if count is None:
            return False
        kills = oom_kills(self.memory_path)
        if kills:
            self.oom_kills = max(self.oom_kills, kills)
        if count > 0:
            self.exceeded = True
            self.events = max(self.events, count)
        return True

    def _run(self) -> None:
        poller = select.poll()
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except OSError:
            return
        try:
            poller.register(fd, select.POLLPRI | select.POLLERR)
            while not self._stop.is_set():
                poller.poll(POLL_MS)
                if not self._check():
                    return
        finally:
            os.close(fd)

    def stop(self) -> None:
        """Take a final reading and stop the thread."""
        self._check()
        self._stop.set()
        self._thread.join(timeout=1)
