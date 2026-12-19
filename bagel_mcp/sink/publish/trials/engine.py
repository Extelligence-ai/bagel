"""Thin, bounded Docker CLI wrapper for trial execution.

Every call has a timeout. Output is size-limited where it comes from an image
(``docker cp``). Docker stderr can name registries; it is never put in reports.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from typing import Protocol

DOCKER = shutil.which("docker") or "/usr/local/bin/docker"
DEFAULT_TIMEOUT = 20


class EngineError(RuntimeError):
    """A Docker operation failed; the message names only the operation."""


class Pull(Protocol):
    """A background image pull."""

    def poll(self) -> int | None:
        """Return the exit code, or None while running."""

    def kill(self) -> None:
        """Stop the pull."""


class Engine:
    """Run fixed Docker CLI operations with explicit bounds."""

    def __init__(self, docker: str = DOCKER) -> None:
        """Use the given Docker CLI binary."""
        self.docker = docker

    def run(
        self, args: list[str], *, timeout: float = DEFAULT_TIMEOUT, check: bool = True
    ) -> bytes:
        """Run one Docker command and return its stdout."""
        try:
            result = subprocess.run(  # noqa: S603 -- fixed Docker CLI, validated argv, no shell
                [self.docker, *args], capture_output=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise EngineError("Docker operation timed out: " + args[0]) from exc
        if check and result.returncode:
            raise EngineError("Docker operation failed: " + " ".join(args[:2]))
        return result.stdout

    def run_limited(
        self, args: list[str], limit: int, *, timeout: float = DEFAULT_TIMEOUT
    ) -> bytes:
        """Run a command whose stdout comes from an image; refuse more than ``limit`` bytes."""
        process = subprocess.Popen(  # noqa: S603 -- fixed Docker CLI, validated argv, no shell
            [self.docker, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        timer = threading.Timer(timeout, process.kill)  # a hung read cannot block the tick
        timer.start()
        try:
            data = process.stdout.read(limit + 1)
            if len(data) > limit:
                raise EngineError("Docker output exceeded its limit: " + args[0])
            process.wait(timeout=timeout)
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
        if process.returncode:
            raise EngineError("Docker operation failed: " + args[0])
        return data

    def pull(self, image: str, platform: str) -> Pull:
        """Start a background pull; the caller polls it on later ticks."""
        return subprocess.Popen(  # noqa: S603 -- fixed Docker CLI, validated argv, no shell
            [self.docker, "pull", "--quiet", "--platform", platform, image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def spawn(self, args: list[str]) -> Pull:
        """Start a Docker command detached; the caller polls it on later ticks."""
        return subprocess.Popen(  # noqa: S603 -- fixed Docker CLI, validated argv, no shell
            [self.docker, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    def json(self, args: list[str], timeout: float = DEFAULT_TIMEOUT) -> object:
        """Run a command that prints JSON."""
        return json.loads(self.run(args, timeout=timeout))

    def inspect(self, kind: str, name: str, timeout: float = DEFAULT_TIMEOUT) -> dict | None:
        """Inspect one object, or None when the daemon reports it absent."""
        out = self.run([kind, "inspect", name], timeout=timeout, check=False)
        if not out.strip():
            return None
        value = json.loads(out)
        return value[0] if value else None

    def labelled(self, kind: str, label: str) -> list[str]:
        """List ids of containers or networks carrying ``label``."""
        if kind == "container":
            args = [
                "container",
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                "label=" + label,
            ]
        else:
            args = ["network", "ls", "--quiet", "--no-trunc", "--filter", "label=" + label]
        return [line for line in self.run(args).decode().split() if line]
