"""Operator-owned trial profile: the local ceiling no obligation can widen.

The profile is the ``trials`` block of the application worker's read-only
configuration. Trials are opt-in: without ``"enabled": true`` the worker never
constructs a trial executor.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from bagel_mcp.sink.publish.trials import contract

MIN_PREFIX = 3
# One pinned runtime per role. The software under test is untrusted candidate code
# and runs only under gVisor runsc. The driver is operator code from an approved
# driver registry, so it may use runsc or runc. There is no list and no fallback.
SUT_RUNTIMES = ("runsc",)
DRIVER_RUNTIMES = ("runsc", "runc")
# A dedicated, high uid pair (driver, SUT = +1): not distroless "nonroot" (65532) or
# "nobody" (65534), whose processes RLIMIT_NPROC would otherwise count under runc.
DEFAULT_SANDBOX_UID = 2_147_400_000
BAGEL_UID = 1000  # the Bagel MCP server's uid in the shipped images
# distroless "nonroot" and "nobody": other containers on the host often run as these,
# and RLIMIT_NPROC under runc would count their processes against the trial.
SHARED_IMAGE_UIDS = frozenset({65532, 65534})
DEFAULT_NETWORK_POOL = "10.213.0.0/16"
CEILING_KEYS = (*contract.LIMITS, "offline_grace_seconds")
MAX_PID_OVERHEAD = 4096
MAX_MEMORY_OVERHEAD = 2**31


def _entry_ok(entry: object) -> bool:
    """Accept a namespace ending in ``/``, one repository, or one image pinned by ``@sha256``."""
    if not isinstance(entry, str) or len(entry) < MIN_PREFIX:
        return False
    if "@" in entry:
        return bool(contract.IMAGE.match(entry))
    if entry.endswith("/"):
        return True
    return "/" in entry and bool(contract.IMAGE.match(f"{entry}@sha256:{'0' * 64}"))


def _prefixes(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(_entry_ok(p) for p in value):
        raise ValueError(
            f"{name} must list registry/repository prefixes ending in /, "
            "repositories, or images pinned by @sha256."
        )
    return tuple(value)


def _admits(entries: tuple[str, ...], image: str) -> bool:
    """``image`` is under a namespace entry, of a repository entry, or a pinned entry itself."""
    for entry in entries:
        if entry.endswith("/"):
            if image.startswith(entry):
                return True
        elif "@" in entry:
            if image == entry:
                return True
        elif image.startswith(entry + "@"):
            return True
    return False


def _absolute(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or ".." in PurePosixPath(value).parts
    ):
        raise ValueError(f"{name} must be an absolute path without '..'.")
    return str(PurePosixPath(value))


@dataclass(frozen=True)
class TrialProfile:
    """Validated local trial policy."""

    driver_registry_prefixes: tuple[str, ...]
    software_registry_prefixes: tuple[str, ...]
    sut_runtime: str
    driver_runtime: str
    scratch_host_path: str
    scratch_mount: str
    scratch_max_bytes: int
    capture_state_directory: str
    limits_ceiling: dict = field(hash=False)
    sim_only: bool = True
    sandbox_uid: int = DEFAULT_SANDBOX_UID
    network_pool: str = DEFAULT_NETWORK_POOL
    host_cgroup_root: str = "/sys/fs/cgroup"
    operator_sut_allowed: bool = False  # runtime_class "operator" (runc SUT) needs an opt-in
    capture_compatible: bool = False  # with the obligation's flag, lets a trial run beside capture
    capture_installed: bool = True  # an explicit operator statement that capture is not installed
    pid_overhead: int | None = None  # None: sized from the engine's CPU count
    memory_overhead: int | None = None

    @classmethod
    def from_config(cls, config: dict) -> TrialProfile | None:  # noqa: C901, PLR0912 -- one closed validation
        """Return the profile, or None when trials are not enabled."""
        block = config.get("trials")
        if block is None or block.get("enabled") is not True:
            return None
        allowed = {
            "enabled",
            "sim_only",
            "driver_registry_prefixes",
            "software_registry_prefixes",
            "runtimes",
            "scratch_host_path",
            "scratch_mount",
            "scratch_max_bytes",
            "capture_state_directory",
            "limits_ceiling",
            "sandbox_uid",
            "network_pool",
            "host_cgroup_root",
            "runtime_pid_overhead",
            "runtime_memory_overhead",
            "capture_compatible",
            "capture_installed",
        }
        if set(block) - allowed:
            raise ValueError("Unsupported trial profile fields.")
        if block.get("sim_only", True) is not True:
            raise ValueError("Only sim trials are supported; sim_only must stay true.")
        runtimes = block.get("runtimes", {"sut": "runsc", "driver": "runsc"})
        if not isinstance(runtimes, dict) or not {"sut", "driver"} <= set(runtimes) <= {
            "sut",
            "driver",
            "operator_sut",
        }:
            raise ValueError("runtimes must pin exactly one runtime for sut and driver.")
        if runtimes.get("operator_sut", "runc") != "runc":
            raise ValueError("Operator-class software under test may only use runc.")
        if runtimes["sut"] not in SUT_RUNTIMES:
            raise ValueError("The software under test runs only under runsc.")
        if runtimes["driver"] not in DRIVER_RUNTIMES:
            raise ValueError("The driver runtime must be runsc or runc.")
        ceiling = block.get("limits_ceiling")
        if not isinstance(ceiling, dict) or set(ceiling) != set(CEILING_KEYS):
            raise ValueError("limits_ceiling must set every trial limit.")
        for key in contract.LIMITS:
            low, high = contract.LIMITS[key]
            contract._integer(ceiling[key], low, high, "ceiling " + key)
        contract._integer(
            ceiling["offline_grace_seconds"],
            1,
            contract.MAX_OFFLINE_GRACE_SECONDS,
            "ceiling offline_grace_seconds",
        )
        size = block.get("scratch_max_bytes")
        contract._integer(size, 2**24, 2**42, "scratch_max_bytes")
        uid = block.get("sandbox_uid", DEFAULT_SANDBOX_UID)
        contract._integer(uid, 1001, 2**31 - 3, "sandbox_uid")
        if {uid, uid + 1} & {BAGEL_UID, os.getuid()}:
            raise ValueError("sandbox_uid must differ from the worker's and Bagel's uids.")
        if {uid, uid + 1} & SHARED_IMAGE_UIDS:
            raise ValueError(
                "sandbox_uid must not be a uid common images run as (65532 nonroot, 65534 nobody)."
            )
        pool = ipaddress.ip_network(block.get("network_pool", DEFAULT_NETWORK_POOL))
        if pool.version != 4 or not pool.is_private or pool.prefixlen > 24:  # noqa: PLR2004
            raise ValueError("network_pool must be a private IPv4 range of at least /24.")
        pid_overhead = block.get("runtime_pid_overhead")
        if pid_overhead is not None:
            contract._integer(pid_overhead, 0, MAX_PID_OVERHEAD, "runtime_pid_overhead")
        memory_overhead = block.get("runtime_memory_overhead")
        if memory_overhead is not None:
            contract._integer(memory_overhead, 0, MAX_MEMORY_OVERHEAD, "runtime_memory_overhead")
        return cls(
            driver_registry_prefixes=_prefixes(
                block.get("driver_registry_prefixes"), "driver_registry_prefixes"
            ),
            software_registry_prefixes=_prefixes(
                block.get("software_registry_prefixes"), "software_registry_prefixes"
            ),
            sut_runtime=runtimes["sut"],
            driver_runtime=runtimes["driver"],
            scratch_host_path=_absolute(block.get("scratch_host_path"), "scratch_host_path"),
            scratch_mount=_absolute(block.get("scratch_mount"), "scratch_mount"),
            scratch_max_bytes=size,
            capture_state_directory=_absolute(
                block.get("capture_state_directory"), "capture_state_directory"
            ),
            limits_ceiling=dict(ceiling),
            sandbox_uid=uid,
            network_pool=str(pool),
            host_cgroup_root=_absolute(
                block.get("host_cgroup_root", "/sys/fs/cgroup"), "host_cgroup_root"
            ),
            operator_sut_allowed="operator_sut" in runtimes,
            capture_compatible=block.get("capture_compatible", False) is True,
            capture_installed=block.get("capture_installed", True) is not False,
            pid_overhead=pid_overhead,
            memory_overhead=memory_overhead,
        )

    def check_limits(self, limits: dict) -> None:
        """Refuse an obligation whose limits exceed the local ceiling."""
        for key in contract.LIMITS:
            if limits[key] > self.limits_ceiling[key]:
                raise ValueError(f"Trial limit {key} exceeds the local ceiling.")

    def sut_runtime_for(self, runtime_class: str) -> str:
        """Map the obligation's runtime_class to this robot's pinned SUT runtime."""
        if runtime_class == "candidate":
            return self.sut_runtime
        if runtime_class == "operator" and self.operator_sut_allowed:
            return "runc"
        raise ValueError("This robot does not run operator-class software under test.")

    def check_images(self, body: dict) -> None:
        """Both images must come from locally approved registries."""
        if not _admits(self.driver_registry_prefixes, body["driver_image"]):
            raise ValueError("Driver image is not from a locally approved driver registry.")
        if not _admits(self.software_registry_prefixes, body["software_image"]):
            raise ValueError("Software image is not from a locally approved registry.")
