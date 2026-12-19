"""The trial isolation profile: create arguments, and field-by-field verification.

Every attempt runs two containers on its own internal network:

- the **software under test** (SUT): untrusted candidate code, sandboxed runtime only;
- the **driver**: operator code from an approved driver registry, which reaches the SUT
  at the fixed name ``sut`` and writes results to ``/out``.

Both are read-only, capability-free, non-root, resource-bounded, log-less and have no
DNS resolver, no route out and no host gateway. Nothing from the worker (identity,
state, Docker socket, environment) is passed in. ``verify_container`` compares the
daemon's own view of each created container with the profile; any difference refuses
the attempt. There is no degraded mode.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass

from bagel_mcp.sink.publish.trials.engine import Engine, EngineError

LABEL = "bagel.trial.execution"
# Which executor created a resource (a digest of its state root). Recovery and survivor
# checks touch only their own executor's resources, so a developer's LocalBackend and
# the fleet trial worker on one Docker daemon can never remove each other's trials.
OWNER_LABEL = "bagel.trial.owner"
INHIBIT_IPV4 = "com.docker.network.bridge.inhibit_ipv4"
MIN_ENGINE = (27, 1)  # first Docker Engine release with bridge inhibit_ipv4
SUBNET_PREFIX = 28
NETWORK_ATTEMPTS = 8
SYSCTLS = {"net.ipv6.conf.all.disable_ipv6": "1"}
OUT = "/out"
MODEL_TARGET = "/opt/fleet-model"
ENV_PARAMS = "BAGEL_TRIAL_PARAMS"
ENV_SUT = "BAGEL_TRIAL_SUT"
# Host resources the runtime itself needs on top of the guest's budget. gVisor's
# sentry, gofer and systrap stubs run as host processes and threads inside the
# container's cgroup and are charged to its PID and memory limits. Without headroom
# a guest storm starves the sentry and the whole sandbox dies with a bare exit code.
# The obligation's ``pids`` and ``memory_bytes`` stay the guest budget: the guest is
# held to ``pids`` by RLIMIT_NPROC, and the container's cgroup limits add this
# overhead. The defaults scale with the engine's CPU count (the sentry runs a
# thread per CPU); an operator can override them in the profile.
RUNSC_PID_BASE = 64
RUNSC_PIDS_PER_CPU = 4
# Under systrap every guest task is backed by host tasks (a stub per address space
# plus its threads), so the headroom grows with the guest budget, not only with CPUs.
RUNSC_HOST_TASKS_PER_GUEST_PID = 2
RUNSC_MEMORY_OVERHEAD = 128 * 2**20
# Only the platform may be chosen. Debug, strace and debug-log flags would turn guest
# syscall volume into host log writes and undo the log bound, so they are refused.
SAFE_RUNSC_ARG = re.compile(r"--platform=(systrap|ptrace|kvm)")
SHM_BYTES = 64 * 2**20
PROFILE_VERSION = 1


class IsolationError(ValueError):
    """Isolation could not be verified; the attempt must not run."""


@dataclass(frozen=True)
class EngineFacts:
    """What preflight established about the local engine."""

    version: tuple[int, int]
    runtimes: dict
    platform: str
    docker_root: str
    ncpu: int


def _version(text: str) -> tuple[int, int]:
    match = re.match(r"(\d+)\.(\d+)", text or "")
    if not match:
        raise IsolationError("Container engine version is unknown.")
    return int(match.group(1)), int(match.group(2))


def preflight(engine: Engine) -> EngineFacts:
    """Fail closed unless the engine can enforce every part of the profile."""
    try:
        server = engine.json(["version", "--format", "{{json .Server}}"])
        info = engine.json(["info", "--format", "{{json .}}"])
    except (EngineError, ValueError) as exc:
        raise IsolationError("Container engine is unavailable.") from exc
    if not isinstance(server, dict) or not isinstance(info, dict):
        raise IsolationError("Container engine is unavailable.")
    names = [c.get("Name") for c in server.get("Components") or [] if isinstance(c, dict)]
    if "Engine" not in names:
        raise IsolationError("Only Docker Engine is supported for trial isolation.")
    version = _version(server.get("Version", ""))
    if version < MIN_ENGINE:
        raise IsolationError(
            "Docker Engine 27.1 or newer is required to keep the gateway off trial networks."
        )
    security = info.get("SecurityOptions") or []
    if not any(str(item).startswith("name=seccomp") for item in security):
        raise IsolationError("The engine does not enforce seccomp.")
    if info.get("OSType") != "linux":
        raise IsolationError("Trials require a Linux engine.")
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(info.get("Architecture"), "")
    if not arch:
        raise IsolationError("Unsupported engine architecture.")
    root = info.get("DockerRootDir")
    if not isinstance(root, str) or not root.startswith("/"):
        raise IsolationError("Engine data root is unknown.")
    ncpu = info.get("NCPU")
    if type(ncpu) is not int or ncpu < 1:
        raise IsolationError("Engine CPU count is unknown.")
    return EngineFacts(
        version=version,
        runtimes=dict(info.get("Runtimes") or {}),
        platform="linux/" + arch,
        docker_root=root,
        ncpu=ncpu,
    )


def verify_runtime(name: str, facts: EngineFacts, role: str) -> dict:
    """Check the pinned runtime exists and really is that binary; return its evidence."""
    entry = facts.runtimes.get(name)
    if not isinstance(entry, dict):
        raise IsolationError(f"The pinned {role} runtime {name} is not installed.")
    path = str(entry.get("path") or "")
    args = [str(a) for a in entry.get("runtimeArgs") or []]
    if path.rsplit("/", 1)[-1] != name:
        raise IsolationError(f"The {role} runtime {name} does not point at a {name} binary.")
    if name == "runsc" and any(not SAFE_RUNSC_ARG.fullmatch(a) for a in args):
        raise IsolationError("runsc is configured with arguments that weaken the sandbox.")
    if name == "runc" and args:
        raise IsolationError("runc must not carry extra runtime arguments.")
    return {"name": name, "path": path, "args": args}


def overheads(
    runtime: str, facts: EngineFacts, pid_override: int | None, memory_override: int | None
) -> tuple[dict, int]:
    """Return the runtime's (PID headroom policy, memory headroom) above the guest budget.

    The PID policy is a formula over the guest budget and the host's CPU count, so the
    profile digest is the same for every guest budget and every host size.
    """
    if runtime != "runsc":
        return {"fixed": 0}, 0
    if pid_override is not None:
        policy = {"fixed": pid_override}
    else:
        policy = {
            "base": RUNSC_PID_BASE,
            "per_cpu": RUNSC_PIDS_PER_CPU,
            "per_guest_pid": RUNSC_HOST_TASKS_PER_GUEST_PID,
        }
    return policy, RUNSC_MEMORY_OVERHEAD if memory_override is None else memory_override


def pid_headroom(policy: dict, guest_pids: int, ncpu: int) -> int:
    """Apply a PID headroom policy to a guest budget on a host with ``ncpu`` CPUs."""
    if "fixed" in policy:
        return policy["fixed"]
    return policy["base"] + policy["per_cpu"] * ncpu + policy["per_guest_pid"] * guest_pids


def profile_digest(sut: dict, driver: dict) -> str:
    """Digest the isolation profile a trial runs under (what the obligation must name)."""
    from bagel_mcp.sink.publish.trials.contract import digest

    def portable(role: dict) -> dict:
        # Host-specific facts (the runtime binary's path, the CPU count) are checked
        # locally and recorded as evidence, but kept out of the digest, so one approval
        # covers every robot with the same profile whatever its hardware.
        return {k: role[k] for k in ("name", "args", "pid_overhead", "memory_overhead")}

    description = {
        "version": PROFILE_VERSION,
        "sut": portable(sut),
        "driver": portable(driver),
        "network": {"internal": True, "ipv6": False, "inhibit_ipv4": True, "dns": "none"},
        "container": {
            "read_only": True,
            "cap_drop": "ALL",
            "security_opt": ["no-new-privileges"],
            "log_driver": "none",
            "sysctls": SYSCTLS,
            "shm_bytes": SHM_BYTES,
        },
    }
    return "sha256:" + digest(description)


@dataclass(frozen=True)
class NetworkPlan:
    """One attempt's internal network and fixed addresses."""

    name: str
    subnet: str
    gateway: str
    sut_ip: str
    driver_ip: str
    dns_ip: str


def plan_network(execution_id: str, pool: str, offset: int = 0) -> NetworkPlan:
    """Carve a /28 for this attempt; ``offset`` walks to the next slot on a clash."""
    network = ipaddress.ip_network(pool)
    slots = 2 ** (SUBNET_PREFIX - network.prefixlen)
    index = (int(hashlib.sha256(execution_id.encode()).hexdigest(), 16) + offset) % slots
    # Computed directly: a broad pool (a /8 has ~1M slots) is never materialized.
    size = 2 ** (network.max_prefixlen - SUBNET_PREFIX)
    subnet = type(network)((int(network.network_address) + index * size, SUBNET_PREFIX))
    hosts = list(subnet.hosts())  # a /28: 14 addresses
    return NetworkPlan(
        name="bagel-trial-" + execution_id[4:20],
        subnet=str(subnet),
        gateway=str(hosts[0]),  # reserved by IPAM; inhibit_ipv4 keeps it off the host bridge
        sut_ip=str(hosts[1]),
        driver_ip=str(hosts[2]),
        dns_ip=str(hosts[-1]),  # never assigned: no resolver exists, so nothing forwards
    )


def network_args(plan: NetworkPlan, execution_id: str, owner: str | None = None) -> list[str]:
    """Arguments for ``docker network create``."""
    return [
        "network",
        "create",
        "--driver",
        "bridge",
        "--internal",
        "--ipv6=false",
        "--subnet",
        plan.subnet,
        "--gateway",
        plan.gateway,
        "--opt",
        INHIBIT_IPV4 + "=true",
        "--label",
        f"{LABEL}={execution_id}",
        *(["--label", f"{OWNER_LABEL}={owner}"] if owner else []),
        plan.name,
    ]


def verify_network(inspected: dict | None, plan: NetworkPlan, members: set[str] | None) -> None:
    """Require an internal, IPv4-only, host-gateway-less network that only we use."""
    problems = []
    if not inspected:
        raise IsolationError("Trial network is missing.")
    if inspected.get("Driver") != "bridge":
        problems.append("driver")
    if inspected.get("Internal") is not True:
        problems.append("internal")
    if inspected.get("EnableIPv6") is not False:
        problems.append("ipv6")
    if (inspected.get("Options") or {}).get(INHIBIT_IPV4) != "true":
        problems.append("inhibit_ipv4")
    configs = (inspected.get("IPAM") or {}).get("Config") or []
    if [c.get("Subnet") for c in configs] != [plan.subnet]:
        problems.append("subnet")
    if members is not None and set((inspected.get("Containers") or {}).keys()) != members:
        problems.append("endpoints")
    if problems:
        raise IsolationError("Trial network failed verification: " + ", ".join(problems))


@dataclass(frozen=True)
class ContainerPlan:
    """Everything that defines one container's isolation."""

    name: str
    role: str  # "sut" or "driver"
    image_id: str
    runtime: str
    uid: int
    limits: dict
    tmpfs_bytes: int
    network: NetworkPlan
    env: dict
    mounts: tuple[tuple[str, str, str, bool], ...]  # (type, source, target, read_only)
    pid_overhead: int = 0
    memory_overhead: int = 0

    @property
    def pids_limit(self) -> int:
        """Return the container PID limit: the guest budget plus runtime headroom."""
        return self.limits["pids"] + self.pid_overhead

    @property
    def memory_limit(self) -> int:
        """Return the container memory limit: the guest budget plus runtime overhead."""
        return self.limits["memory_bytes"] + self.memory_overhead

    @property
    def ip(self) -> str:
        """Return the container's fixed address."""
        return self.network.sut_ip if self.role == "sut" else self.network.driver_ip


def _tmpfs(size: int) -> str:
    return f"rw,noexec,nosuid,size={size}"


def create_args(plan: ContainerPlan, execution_id: str, owner: str | None = None) -> list[str]:
    """Arguments for ``docker create``. The image is referenced by its verified id."""
    limits = plan.limits
    args = [
        "create",
        "--name",
        plan.name,
        "--label",
        f"{LABEL}={execution_id}",
        *(["--label", f"{OWNER_LABEL}={owner}"] if owner else []),
        "--label",
        "bagel.trial.role=" + plan.role,
        "--runtime",
        plan.runtime,
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        f"{plan.uid}:{plan.uid}",
        "--pids-limit",
        str(plan.pids_limit),
        "--memory",
        str(plan.memory_limit),
        "--memory-swap",
        str(plan.memory_limit),
        "--ulimit",
        f"nproc={limits['pids']}:{limits['pids']}",
        "--shm-size",
        str(SHM_BYTES),
        "--cpus",
        str(limits["cpus"]),
        "--tmpfs",
        "/tmp:" + _tmpfs(plan.tmpfs_bytes),  # noqa: S108 -- the container's own bounded tmpfs
        "--log-driver",
        "none",
        "--cgroupns",
        "private",
        "--ipc",
        "private",
        "--restart",
        "no",
        "--network",
        plan.network.name,
        "--ip",
        plan.ip,
        "--dns",
        plan.network.dns_ip,
        "--dns-search",
        ".",
        "--dns-option",
        "ndots:0",
    ]
    for key, value in SYSCTLS.items():
        args += ["--sysctl", f"{key}={value}"]
    if plan.role == "driver":
        args += ["--add-host", f"sut:{plan.network.sut_ip}"]
    for kind, source, target, read_only in plan.mounts:
        spec = f"type={kind},src={source},dst={target}"
        args += ["--mount", spec + (",readonly" if read_only else "")]
    for key, value in sorted(plan.env.items()):
        args += ["--env", f"{key}={value}"]
    args.append(plan.image_id)
    return args


def _env(values: list[str] | None) -> dict:
    result = {}
    for item in values or []:
        key, _, value = item.partition("=")
        result[key] = value
    return result


def _mounts(items: list[dict] | None, source_key: str, target_key: str) -> set:
    found = set()
    for item in items or []:
        if item.get("Type") == "volume" and item.get("Name"):
            source = item["Name"]  # the runtime view shows the volume's data path as Source
        else:
            source = item.get(source_key) or ""
        read_only = bool(item.get("ReadOnly")) or item.get("RW") is False
        found.add((item.get("Type"), source, item.get(target_key), read_only))
    return found


def expected_env(plan: ContainerPlan, image_env: list[str] | None) -> dict:
    """Return the image's own environment plus exactly the trial variables."""
    return {**_env(image_env), **plan.env}


def verify_container(  # noqa: PLR0915 -- one closed, field-by-field comparison
    inspected: dict | None, plan: ContainerPlan, image_env: list[str] | None
) -> None:
    """Compare the daemon's view of a created container with the plan, field by field."""
    if not inspected:
        raise IsolationError(f"Trial {plan.role} container is missing.")
    host = inspected.get("HostConfig") or {}
    config = inspected.get("Config") or {}
    limits = plan.limits
    problems = []

    def expect(name: str, ok: bool) -> None:
        if not ok:
            problems.append(name)

    expect("Runtime", host.get("Runtime") == plan.runtime)
    expect("Privileged", host.get("Privileged") is False)
    expect("ReadonlyRootfs", host.get("ReadonlyRootfs") is True)
    expect("CapDrop", [c.upper() for c in host.get("CapDrop") or []] in (["ALL"], ["CAP_ALL"]))
    expect("CapAdd", not host.get("CapAdd"))
    security = [str(s) for s in host.get("SecurityOpt") or []]
    expect("SecurityOpt", security == ["no-new-privileges"])
    expect("MaskedPaths", bool(host.get("MaskedPaths")))
    expect("ReadonlyPaths", bool(host.get("ReadonlyPaths")))
    expect("GroupAdd", not host.get("GroupAdd"))
    expect("CgroupParent", host.get("CgroupParent") in ("", None))
    expect("OomScoreAdj", host.get("OomScoreAdj") in (0, None))
    expect("ShmSize", host.get("ShmSize") == SHM_BYTES)
    nproc = limits["pids"]
    expect(
        "Ulimits",
        [(u.get("Name"), u.get("Soft"), u.get("Hard")) for u in host.get("Ulimits") or []]
        == [("nproc", nproc, nproc)],
    )
    expect("Devices", not host.get("Devices"))
    expect("DeviceRequests", not host.get("DeviceRequests"))
    expect("DeviceCgroupRules", not host.get("DeviceCgroupRules"))
    expect("PidsLimit", host.get("PidsLimit") == plan.pids_limit)
    expect("Memory", host.get("Memory") == plan.memory_limit)
    expect("MemorySwap", host.get("MemorySwap") == plan.memory_limit)
    expect("NanoCpus", host.get("NanoCpus") == limits["cpus"] * 1_000_000_000)
    expect("OomKillDisable", not host.get("OomKillDisable"))
    expect("Tmpfs", host.get("Tmpfs") == {"/tmp": _tmpfs(plan.tmpfs_bytes)})  # noqa: S108
    expect("LogConfig", (host.get("LogConfig") or {}).get("Type") == "none")
    expect("UsernsMode", host.get("UsernsMode") in ("", None))
    expect("CgroupnsMode", host.get("CgroupnsMode") == "private")
    expect("PidMode", host.get("PidMode") in ("", None))
    expect("IpcMode", host.get("IpcMode") == "private")
    expect("UTSMode", host.get("UTSMode") in ("", None))
    expect("Sysctls", host.get("Sysctls") == SYSCTLS)
    expect("NetworkMode", host.get("NetworkMode") == plan.network.name)
    expect("Dns", host.get("Dns") == [plan.network.dns_ip])
    expect("DnsSearch", host.get("DnsSearch") == ["."])
    expect("DnsOptions", host.get("DnsOptions") == ["ndots:0"])
    hosts = [f"sut:{plan.network.sut_ip}"] if plan.role == "driver" else []
    expect("ExtraHosts", (host.get("ExtraHosts") or []) == hosts)
    expect("PortBindings", not host.get("PortBindings"))
    expect("PublishAllPorts", not host.get("PublishAllPorts"))
    expect("Binds", not host.get("Binds"))
    expect("VolumesFrom", not host.get("VolumesFrom"))
    expect("Links", not host.get("Links"))
    expect("RestartPolicy", (host.get("RestartPolicy") or {}).get("Name") in ("no", ""))
    wanted = set(plan.mounts)
    expect("HostConfig.Mounts", _mounts(host.get("Mounts"), "Source", "Target") == wanted)
    expect("Mounts", _mounts(inspected.get("Mounts"), "Source", "Destination") == wanted)
    expect("Image", inspected.get("Image") == plan.image_id)
    expect("User", config.get("User") == f"{plan.uid}:{plan.uid}")
    expect("Env", _env(config.get("Env")) == expected_env(plan, image_env))
    expect("ExposedPorts", plan.role == "sut" or not config.get("ExposedPorts"))
    if problems:
        raise IsolationError(
            f"Trial {plan.role} container failed verification: " + ", ".join(sorted(problems))
        )


def verify_image(inspected: dict | None, pinned: str) -> str:
    """Check the pin and refuse image VOLUMEs; return the verified image id."""
    if not inspected:
        raise IsolationError("Pinned image is not present.")
    sha = pinned.split("@", 1)[1]
    repository = pinned.split("@", 1)[0]
    if not any(
        isinstance(ref, str) and ref == repository + "@" + sha
        for ref in inspected.get("RepoDigests") or []
    ):
        raise IsolationError("Image digest could not be verified against its pin.")
    if (inspected.get("Config") or {}).get("Volumes"):
        # An image VOLUME would give the container a writable host volume outside scratch.
        raise IsolationError("Trial images must not declare VOLUME mounts.")
    image_id = inspected.get("Id")
    if not isinstance(image_id, str) or not image_id.startswith("sha256:"):
        raise IsolationError("Image id is unknown.")
    return image_id


def params_env(params: dict, sut_port: int) -> dict:
    """Return the only variables a trial driver receives."""
    return {
        ENV_PARAMS: json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
        ENV_SUT: f"sut:{sut_port}",
    }
